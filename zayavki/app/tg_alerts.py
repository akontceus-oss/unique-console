"""Напоминания в Telegram (в чат броней), раз в минуту в отдельном потоке.

1. Новая заявка не обработана: через 60 и через 90 минут рабочего времени (10:00–22:00) после прихода.
   «Не обработана» — статус «новая», заявку не взяли и действие не отметили. Упоминается менеджер
   (@ник из поля «Telegram» во вкладке «Менеджеры»). Когда заявку возьмут, в сообщения дописывается «✅ Взята».
2. В воскресенье: если на следующую неделю есть дни без смен — «расписание не проставлено, сегодня последний день».
Ночью (с 22:00 до 10:00) бот молчит. Бот и чат — те же, что для броней (.env сервера).
"""
import json
import logging
import os
import re
import threading
import time
from datetime import date, datetime, timedelta
from html import escape

from sqlalchemy import select

from .clock import now
from .models import DELETED_STATUS, PROCESSED_REACTION, SCHEDULE_ROLES, Lead, Notice, Shift, User, setting_on
from .handover import handover
from .phones import format_phone

log = logging.getLogger(__name__)
WORK_FROM, WORK_TO = 10, 22          # график центра
STEPS = (60, 90)                     # через сколько минут рабочего времени напоминать
SCHEDULE_HOURS = (12, 19)            # воскресные напоминания о расписании
DOW = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]


def work_minutes(a: datetime, b: datetime) -> int:
    """Сколько минут между a и b пришлось на рабочее время 10:00–22:00."""
    total, day = 0.0, a.date()
    while day <= b.date():
        lo = max(a, datetime.combine(day, datetime.min.time()).replace(hour=WORK_FROM))
        hi = min(b, datetime.combine(day, datetime.min.time()).replace(hour=WORK_TO))
        total += max(0.0, (hi - lo).total_seconds())
        day += timedelta(days=1)
    return int(total // 60)


def untouched(lead: Lead) -> bool:
    return lead.status == "новая" and lead.taken_at is None and lead.last_action_at is None


def mention(user: User | None) -> str:
    """@ник, если он заполнен, иначе просто имя (без уведомления)."""
    if not user:
        return ""
    nick = re.sub(r"^(https?://)?(t\.me/|telegram\.me/)?@?", "", (user.telegram or "").strip())
    return f"@{nick}" if re.fullmatch(r"[A-Za-z0-9_]{5,32}", nick) else escape(user.name)


def _dur(m: int) -> str:
    return f"{m // 60} ч {m % 60:02d} мин" if m >= 60 else f"{m} мин"


def _when(dt: datetime, at: datetime) -> str:
    d = (at.date() - dt.date()).days
    return ("сегодня" if d == 0 else "вчера" if d == 1 else dt.strftime("%d.%m")) + f" в {dt:%H:%M}"


def _start(lead: Lead) -> datetime:
    """С какого момента считать: с прихода заявки или с переноса на новую смену."""
    return max(lead.created_at, lead.moved_at) if lead.moved_at else lead.created_at


def lead_text(lead: Lead, at: datetime, step: int) -> str:
    head = "Заявка не обработана" if step == 0 else "Повторно: заявка не обработана"
    src = lead.source.name if lead.source else (lead.utm_source or "канал не указан")
    rows = [f"‼️‼️ <b>{head} {_dur(work_minutes(_start(lead), at))}</b>",
            " · ".join(x for x in (f"№{lead.id}", format_phone(lead.phone_norm) or lead.phone, escape(lead.name or "")) if x),
            f"{escape(src)} · пришла {_when(lead.created_at, at)}"]
    if lead.manager:
        rows.append(f"Менеджер: {mention(lead.manager)}" + (" · перенесена с предыдущей смены" if lead.moved_at else ""))
    return "\n".join(rows)


def _api(method: str, **params):
    from .tg_booking import _api as api
    return api(method, **params)


def check_leads(s, at: datetime, api=_api) -> None:
    # 0) необработанные с прошлой смены — новому менеджеру; старые напоминания закрываем, отсчёт заново
    for lead in handover(s, at):
        info = json.loads(lead.overdue_tg) if lead.overdue_tg else None
        if info and not info.get("done"):
            for mid, text in info.get("msgs", []):
                try:
                    api("editMessageText", message_id=mid, parse_mode="HTML",
                        text=text + f"\n↪ Передана {escape(lead.manager.name if lead.manager else '')} — новая смена")
                except Exception as e:
                    log.warning("Telegram: не дописал «передана»: %s", type(e).__name__)
        lead.overdue_tg = None
    # 1) взяли заявку — дописываем «✅ Взята» в уже отправленные напоминания (в любое время суток)
    for lead in s.scalars(select(Lead).where(Lead.overdue_tg.is_not(None))):
        info = json.loads(lead.overdue_tg)
        if info.get("done") or untouched(lead):
            continue
        when = lead.taken_at or lead.last_action_at or at
        tail = f"\n✅ Взята в {when:%H:%M}" + (f", {escape(lead.manager.name)}" if lead.manager else "")
        if lead.status not in ("новая",) and not lead.taken_at and not lead.last_action_at:
            tail = f"\n✅ Обработана: «{escape(lead.status)}»"
        for mid, text in info.get("msgs", []):
            try:
                api("editMessageText", message_id=mid, parse_mode="HTML", text=text + tail)
            except Exception as e:
                log.warning("Telegram: не дописал «взята»: %s", type(e).__name__)
        info["done"] = True
        lead.overdue_tg = json.dumps(info, ensure_ascii=False)
    # 1б) менеджер проставил статус — реакция на сообщение «Новая заявка» и на напоминания (в любое время суток)
    if setting_on(s, "tg_react"):
        react_processed(s, at, api)
    # 2) новые напоминания — только в рабочее время и если включены во вкладке «Настройки»
    if not (WORK_FROM <= at.hour < WORK_TO) or not setting_on(s, "tg_overdue"):
        return
    q = select(Lead).where(Lead.status == "новая", Lead.taken_at.is_(None), Lead.last_action_at.is_(None))
    for lead in s.scalars(q):
        info = json.loads(lead.overdue_tg) if lead.overdue_tg else {"msgs": [], "done": False}
        step = len(info["msgs"])
        if step >= len(STEPS) or work_minutes(_start(lead), at) < STEPS[step]:
            continue
        if step and info.get("last") and (at - datetime.fromisoformat(info["last"])).total_seconds() < (STEPS[step] - STEPS[step - 1]) * 60:
            continue                         # старая заявка: второе напоминание не следом за первым
        text = lead_text(lead, at, step)
        try:
            mid = api("sendMessage", text=text, parse_mode="HTML", disable_web_page_preview="true")["message_id"]
        except Exception as e:
            log.warning("Telegram: напоминание не отправлено: %s", type(e).__name__)
            continue
        info["msgs"].append([mid, text])
        info["last"] = at.isoformat()
        lead.overdue_tg = json.dumps(info, ensure_ascii=False)


def processed(lead: Lead) -> bool:
    """Заявка обработана — как минимум проставлен статус."""
    return lead.status not in ("новая", DELETED_STATUS)


def react(api, mid: int) -> None:
    api("setMessageReaction", message_id=mid,
        reaction=json.dumps([{"type": "emoji", "emoji": PROCESSED_REACTION}], ensure_ascii=False))


def react_processed(s, at: datetime, api=_api) -> None:
    q = select(Lead).where(Lead.new_msg_id.is_not(None), Lead.new_msg_reacted.is_not(True))
    for lead in s.scalars(q):
        if not processed(lead):
            continue
        mids = [lead.new_msg_id]
        info = json.loads(lead.overdue_tg) if lead.overdue_tg else {}
        mids += [mid for mid, _ in info.get("msgs", [])]
        try:
            for mid in mids:
                react(api, mid)
        except Exception as e:
            log.warning("Telegram: реакция не поставлена: %s", type(e).__name__)
            continue
        lead.new_msg_reacted = True
    # напоминания о заявках, у которых нет сообщения «Новая заявка» (пришли до включения)
    old = select(Lead).where(Lead.new_msg_id.is_(None), Lead.overdue_tg.is_not(None), Lead.created_at >= at - timedelta(days=3))
    for lead in s.scalars(old):
        info = json.loads(lead.overdue_tg)
        if info.get("reacted") or not info.get("msgs") or not processed(lead):
            continue
        try:
            for mid, _ in info["msgs"]:
                react(api, mid)
        except Exception as e:
            log.warning("Telegram: реакция не поставлена: %s", type(e).__name__)
            continue
        info["reacted"] = True
        lead.overdue_tg = json.dumps(info, ensure_ascii=False)


def missing_days(s, today: date) -> list[date]:
    """Дни следующей недели (пн–вс), на которые не стоит ни одной смены."""
    days = [today + timedelta(days=i) for i in range(1, 8)]
    taken = set(s.scalars(select(Shift.day).where(Shift.day.in_(days))))
    return [d for d in days if d not in taken]


def check_schedule(s, at: datetime, api=_api) -> None:
    if at.weekday() != 6 or not (WORK_FROM <= at.hour < WORK_TO) or not setting_on(s, "tg_schedule"):
        return
    hour = max((h for h in SCHEDULE_HOURS if at.hour >= h), default=None)
    if hour is None:
        return
    key = f"schedule-{at:%Y-%m-%d}-{hour}"
    if s.get(Notice, key):
        return
    miss = missing_days(s, at.date())
    s.add(Notice(key=key, at=at))
    if not miss:
        return
    week = f"{at.date() + timedelta(days=1):%d.%m}–{at.date() + timedelta(days=7):%d.%m}"
    what = "не проставлено" if len(miss) == 7 else "проставлено не полностью. Нет смен: " + ", ".join(f"{DOW[d.weekday()]} {d:%d.%m}" for d in miss)
    who = [mention(u) for u in s.scalars(select(User).where(User.role.in_(SCHEDULE_ROLES - {"owner"}), User.active))]
    text = f"‼️ <b>Расписание на следующую неделю ({week}) {what}</b>\nСегодня последний день."
    if who:
        text += "\n" + " ".join(who)
    try:
        api("sendMessage", text=text, parse_mode="HTML")
    except Exception as e:
        log.warning("Telegram: напоминание о расписании не отправлено: %s", type(e).__name__)


def flush_bookings(s, at: datetime) -> None:
    """Брони, которые правили больше 3 минут назад и не отправили (карточку не закрыли), — в Telegram."""
    from .tg_booking import sync
    for lead in s.scalars(select(Lead).where(Lead.tg_dirty_at.is_not(None), Lead.tg_dirty_at <= at - timedelta(minutes=3))):
        sync(lead)
        lead.tg_dirty_at = None


def _loop() -> None:
    from .db import session_scope
    while True:
        try:
            with session_scope() as s:
                at = now()
                check_leads(s, at)
                check_schedule(s, at)
                flush_bookings(s, at)
        except Exception as e:
            log.warning("Напоминания: %s", type(e).__name__)
        time.sleep(60)


def start() -> None:
    if os.environ.get("ZAYAVKI_TG_BOT_TOKEN") and os.environ.get("ZAYAVKI_TG_BOOKING_CHAT"):
        threading.Thread(target=_loop, daemon=True, name="tg-alerts").start()
