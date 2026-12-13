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
from .models import DELETED_STATUS, PROCESSED_REACTION, Lead, Notice, Shift, User, setting_on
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
    # 1б) менеджер проставил статус — реакция на сообщение «Новая заявка» (в любое время суток)
    if setting_on(s, "tg_react"):
        global _unreacted
        if not _unreacted:                     # после запуска — снять ошибочные 💯 (один раз)
            unreact_wrong(s, api)
            _unreacted = True
        react_processed(s, api)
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


def processed(lead: Lead, s=None) -> bool:
    """С заявкой начали работать после сообщения о ней: взяли, поставили статус, отметили действие,
    написали комментарий или поменяли любое поле. Повтор — считается только то, что после нового сообщения."""
    if lead.status == DELETED_STATUS:
        return False
    t = lead.new_msg_at
    if t is None:                                    # сообщения до 01.12 — по-старому
        return lead.status != "новая" or lead.last_action_at is not None or lead.taken_at is not None
    # строго позже сообщения и позже появления заявки: то, что записала сама панель при приёме заявки, не считается
    after = max(t, lead.created_at) if lead.created_at else t
    return any(x and x > after for x in (lead.taken_at, lead.touched_at, lead.last_action_at, lead.status_at))


def react(api, mid: int, emoji: str = PROCESSED_REACTION) -> None:
    api("setMessageReaction", message_id=mid,
        reaction=json.dumps([{"type": "emoji", "emoji": emoji}], ensure_ascii=False))


def react_processed(s, api=None) -> None:
    """Реакция только на сообщение «Новая заявка». На напоминания «не обработана» — нет: их бот сам исправляет («✅ Взята»)."""
    for lead in s.scalars(select(Lead).where(Lead.new_msg_id.is_not(None), Lead.new_msg_reacted.is_not(True))):
        if not processed(lead, s):
            continue
        try:
            react(api or _api, lead.new_msg_id)
        except Exception as e:
            log.warning("Telegram: реакция не поставлена: %s", type(e).__name__)
            continue
        lead.new_msg_reaction, lead.new_msg_reacted = PROCESSED_REACTION, True



_unreacted = False


def unreact_wrong(s, api=None) -> None:
    """Один раз после исправления: снять 💯, поставленную по ошибке на нетронутые заявки (как №390)."""
    for lead in s.scalars(select(Lead).where(Lead.new_msg_id.is_not(None), Lead.new_msg_reacted.is_(True),
                                             Lead.new_msg_at.is_not(None), Lead.status == "новая")):
        if processed(lead, s):
            continue
        try:
            (api or _api)("setMessageReaction", message_id=lead.new_msg_id, reaction="[]")
        except Exception as e:
            log.warning("Telegram: реакция не снята: %s", type(e).__name__)
            continue
        lead.new_msg_reaction, lead.new_msg_reacted = "", False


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
    # отмечаем только старшего менеджера — расписание ставит она; руководителей не дёргаем (Андрей, 06.12.2026)
    who = [mention(u) for u in s.scalars(select(User).where(User.role == "senior", User.active))]
    text = f"‼️ <b>Расписание на следующую неделю ({week}) {what}</b>\nСегодня последний день."
    if who:
        text += "\n" + " ".join(who)
    try:
        api("sendMessage", text=text, parse_mode="HTML")
    except Exception as e:
        log.warning("Telegram: напоминание о расписании не отправлено: %s", type(e).__name__)


AGAIN_MINUTES = 30   # клиент написал ещё раз, а с ним не связались столько рабочих минут — зовём менеджеров смены


def again_text(s, lead: Lead, at: datetime) -> str:
    """«Клиент написал ещё раз 30 минут назад — с ним не связались»: менеджер заявки и менеджеры сегодняшней смены."""
    from .models import MANAGER_ROLES
    from .assign import shift_day
    ids = set(s.scalars(select(Shift.manager_id).where(Shift.day == shift_day(at))))
    on = [u for u in s.scalars(select(User).where(User.id.in_(ids), User.role.in_(MANAGER_ROLES), User.active)) if u.id != lead.manager_id]
    who = " ".join(mention(u) for u in on) or mention(lead.manager)
    rows = [f"🔔 <b>Клиент написал ещё раз {_dur(work_minutes(lead.bumped_at, at))} назад — с ним не связались</b>",
            " · ".join(x for x in (f"№{lead.id}", format_phone(lead.phone_norm) or lead.phone, escape(lead.name or "")) if x)]
    if lead.manager:
        rows.append(f"Менеджер заявки: {mention(lead.manager)}")
    rows.append(f"{who} — свяжитесь, пожалуйста, с клиентом: отметьте действие или напишите комментарий в карточке")
    return "\n".join(rows)


def check_again(s, at: datetime, api=_api) -> None:
    """Повторное обращение без ответа 30 рабочих минут — сообщение в чат с отметкой менеджеров смены (Андрей, 13.12.2026).
    Связались (действие, комментарий, статус) — дописываем «✅ С клиентом связались» в то же сообщение."""
    from .flags import is_again
    for lead in s.scalars(select(Lead).where(Lead.again_tg.is_not(None))):
        info = json.loads(lead.again_tg)
        if info.get("done") or (is_again(lead) and lead.bumped_at.isoformat() == info.get("bumped")):
            continue
        when = lead.touched_at or at
        try:
            api("editMessageText", message_id=info["mid"], parse_mode="HTML", text=info["text"] + f"\n✅ С клиентом связались в {when:%H:%M}")
        except Exception as e:
            log.warning("Telegram: не дописал «связались»: %s", type(e).__name__)
        info["done"] = True
        lead.again_tg = json.dumps(info, ensure_ascii=False)
    if not (WORK_FROM <= at.hour < WORK_TO) or not setting_on(s, "tg_overdue"):
        return
    q = select(Lead).where(Lead.bumped_at.is_not(None), Lead.status != DELETED_STATUS,
                           (Lead.touched_at.is_(None)) | (Lead.touched_at < Lead.bumped_at))
    for lead in s.scalars(q):
        info = json.loads(lead.again_tg) if lead.again_tg else {}
        if info.get("bumped") == lead.bumped_at.isoformat() or work_minutes(lead.bumped_at, at) < AGAIN_MINUTES:
            continue                       # об этом обращении уже написали или ещё рано
        text = again_text(s, lead, at)
        try:
            mid = api("sendMessage", text=text, parse_mode="HTML", disable_web_page_preview="true")["message_id"]
        except Exception as e:
            log.warning("Telegram: «написал ещё раз» не отправлено: %s", type(e).__name__)
            continue
        lead.again_tg = json.dumps({"bumped": lead.bumped_at.isoformat(), "mid": mid, "text": text}, ensure_ascii=False)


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
                check_again(s, at)
                check_schedule(s, at)
                flush_bookings(s, at)
        except Exception as e:
            log.warning("Напоминания: %s", type(e).__name__)
        time.sleep(60)


def start() -> None:
    if os.environ.get("ZAYAVKI_TG_BOT_TOKEN") and os.environ.get("ZAYAVKI_TG_BOOKING_CHAT"):
        threading.Thread(target=_loop, daemon=True, name="tg-alerts").start()
