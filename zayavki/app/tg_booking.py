"""Оповещение о брони в Telegram: предоплата отмечена и заполнены дата, время, комната.

Прежнее сообщение о брони удаляется (или зачёркивается), так что живых сообщений в чате столько же, сколько броней.

Что уже отправлено, хранится в lead.booking_sent (JSON). Поменяли бронь — уходит «Бронь изменена»
с прежними значениями; сняли предоплату, удалили бронь или заявку — «Бронь отменена».
Бот и чат — в .env сервера: ZAYAVKI_TG_BOT_TOKEN, ZAYAVKI_TG_BOOKING_CHAT. Нет их — ничего не шлём.
"""
import json
import logging
import os
import threading
import time
import urllib.parse
import urllib.request
from datetime import date, datetime
from html import escape

from sqlalchemy.orm import object_session

from .booking import hm, is_weekend, parse_hm, room_hours, short_gap
from .clock import now
from .models import BOOKED_STATUS, DELETED_STATUS, Lead, mixed_package
from .phones import format_phone

log = logging.getLogger(__name__)
MONTHS = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября", "ноября", "декабря"]
# поля сообщения: ключ → подпись
LINES = [("client", "Заказчик"), ("phone", "Номер"), ("date", "Дата"), ("time", "Время"), ("early", "Ранний заезд"),
         ("late", "Продление"), ("room", "Комната"),
         ("show", "Шоу"), ("package", "Пакет"), ("prepaid", "Предоплата"), ("gap", "Перерыв между праздниками")]
KEYS = ("date", "time", "early", "late", "room", "show", "package", "prepaid", "gap")   # их изменение — повод для «Бронь изменена»


def _day(d: date | datetime | None) -> str:
    return f"{d.day} {MONTHS[d.month - 1]}" if d else "—"


def _time(t: str, hours: int = 3) -> str:
    try:
        h, m = map(int, t.split(":"))
        return f"{t}–{(h + hours) % 24:02d}:{m:02d}" + (f" ({hours} ч)" if hours != 3 else "")
    except ValueError:
        return t or "—"


def snapshot(lead: Lead) -> dict | None:
    """Что должно быть в сообщении; None — брони нет (нет предоплаты, даты, времени или комнаты)."""
    if lead.status != BOOKED_STATUS or not (lead.booking_date and lead.booking_time and lead.booking_room):
        return None
    rh = room_hours(lead)
    # продление на час (+5000) в субботу или воскресенье — по согласованию
    ext = any(h % 3 for h in rh.values()) and lead.booking_date and is_weekend(lead.booking_date)
    paid = f"Оплачено ✅ {lead.prepaid_amount:,} ₽".replace(",", " ") if lead.prepaid_amount else "Оплачено ✅"
    snap = {"client": lead.name or "—", "phone": format_phone(lead.phone_norm) or lead.phone or "—",
            "date": _day(lead.booking_date), "time": _time(lead.booking_time, max(rh.values(), default=3)) + (", продление согласовано с Татьяной" if ext else ""),
            "room": lead.booking_room if len(set(rh.values())) <= 1 else " + ".join(f"{r} ({h} ч)" for r, h in rh.items()),
            "show": lead.booking_show or "выбирают", "prepaid": paid,
            "package": (lead.package + " (согласовано с Татьяной)" if mixed_package(lead.package) else lead.package) or "—"}
    start = parse_hm(lead.booking_time)
    if lead.extra_before and start is not None:     # только если есть — старые сообщения не меняются
        snap["early"] = f"с {hm(start - lead.extra_before)} (праздник с {hm(start)})"
    if lead.extra_after:
        snap["late"] = f"+{lead.extra_after} мин после праздника"
    sess = object_session(lead)
    gap = short_gap(sess, lead) if sess else None
    if gap is not None:
        snap["gap"] = f"{gap} мин (согласовано с Татьяной)"
    return snap


def message(lead: Lead, snap: dict, old: dict | None) -> str:
    # изменённая бронь — то же сообщение, исправленное на месте: заголовок прежний, ниже пометка, что и когда поменяли
    rows = ["<b>🎉 Бронь</b>" + (f" · ✏️ изменена {now().strftime('%d.%m %H:%M')}" if old else ""), f"Менеджер: {escape(lead.manager.name if lead.manager else '—')}",
            f"Бронь: заявка от {_day(lead.created_at)}"]
    for k, label in LINES:
        if k in ("gap", "early", "late") and not snap.get(k) and not (old or {}).get(k):
            continue                                   # перерыв обычный / доп. времени нет — строки нет
        v = escape(str(snap.get(k, "—")))
        if old and old.get(k) != snap.get(k):
            rows.append(f"<b>{label}: {v}</b> (было: {escape(str(old.get(k, '—')))})")
        else:
            rows.append(f"{label}: {v}")
    return "\n".join(rows)


def _api(method: str, **params):
    token = os.environ.get("ZAYAVKI_TG_BOT_TOKEN", "")
    data = urllib.parse.urlencode({**params, "chat_id": os.environ.get("ZAYAVKI_TG_BOOKING_CHAT", "")}).encode()
    with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/{method}", data=data, timeout=15) as r:
        return json.loads(r.read())["result"]


def _post(lead_id: int, text: str | None, old_id: int | None, old_text: str | None, cancel: bool) -> None:
    """В отдельном потоке. Бронь изменили — прежнее сообщение исправляется на месте (новое не шлём, чтобы
    не выглядело как ещё одна бронь; Андрей, 03.12.2026). Не получилось исправить (сообщение удалили вручную) —
    отправляем новое. Отмена — прежнее зачёркивается. Новая бронь — новое сообщение."""
    try:
        new_id = None
        if old_id and cancel:
            _api("editMessageText", message_id=old_id, parse_mode="HTML", text=f"<s>{old_text}</s>\n❌ <b>Бронь отменена</b>")
        elif old_id and text:
            try:
                _api("editMessageText", message_id=old_id, parse_mode="HTML", text=text, disable_web_page_preview="true")
                new_id = old_id
            except Exception:
                pass
        if text and not new_id:
            new_id = _api("sendMessage", text=text, parse_mode="HTML", disable_web_page_preview="true")["message_id"]
        from .db import session_scope
        with session_scope() as s:
            lead = s.get(Lead, lead_id)
            if lead:
                lead.booking_msg_id = new_id
    except Exception as e:                          # Telegram недоступен — не мешаем работе панели
        log.warning("Telegram: бронь не отправлена: %s", type(e).__name__)


def send(lead_id: int, text: str | None, old_id: int | None = None, old_text: str | None = None, cancel: bool = False) -> None:
    if not os.environ.get("ZAYAVKI_TG_BOT_TOKEN") or not os.environ.get("ZAYAVKI_TG_BOOKING_CHAT"):
        return
    threading.Thread(target=_post, args=(lead_id, text, old_id, old_text, cancel), daemon=True).start()


RETRY = (15, 45, 120, 300, 600)  # Telegram не ответил на «Новая заявка» — повторить через столько секунд (всего ~18 минут)
_LEAD_LOCK = threading.Lock()   # сообщения о заявках — по очереди: повтор ждёт, пока запишется id первого сообщения


def _bg(text: str, lead_id: int | None = None, merged: str | None = None) -> None:
    """В отдельном потоке: отправить сообщение о новой заявке и запомнить его id — потом на него встанет реакция.
    merged — повтор пришёл, пока заявку ещё не взяли: не новое сообщение, а исправляем прежнее (одно сообщение,
    одна реакция; Андрей, 06.12.2026). Не получилось исправить — шлём новое, как раньше.
    Telegram не ответил — пробуем ещё (RETRY): иначе менеджер узнал бы о заявке только из напоминания через час."""
    began = now()
    for pause in (0, *RETRY):
        if pause:
            time.sleep(pause)            # ждём без замка — другие заявки не задерживаем
        with _LEAD_LOCK:
            if pause and _not_needed(lead_id, began):
                return
            if _bg_locked(text, lead_id, merged):
                if pause:
                    log.warning("Telegram: заявка %s отправлена с повтора", lead_id)
                return
    log.warning("Telegram: заявка %s так и не отправлена", lead_id)


def _not_needed(lead_id: int | None, began: datetime) -> bool:
    """Пока ждали повтора, заявку взяли, удалили или о ней уже ушло другое сообщение — слать не нужно."""
    if lead_id is None:
        return False
    from .db import session_scope
    with session_scope() as s:
        lead = s.get(Lead, lead_id)
        return (not lead or lead.status == DELETED_STATUS
                or any(x and x >= began for x in (lead.new_msg_at, lead.taken_at, lead.last_action_at)))


def _bg_locked(text: str, lead_id: int | None, merged: str | None) -> bool:
    """True — сообщение ушло."""
    if merged and lead_id is not None:
        try:
            from .db import session_scope
            with session_scope() as s:
                lead = s.get(Lead, lead_id)
                mid = lead.new_msg_id if lead and not lead.new_msg_reacted else None
            if mid:
                _api("editMessageText", message_id=mid, text=merged, parse_mode="HTML", disable_web_page_preview="true")
                return True
        except Exception as e:
            log.warning("Telegram: не исправил сообщение о заявке, шлю новое: %s", type(e).__name__)
    try:
        mid = _api("sendMessage", text=text, parse_mode="HTML", disable_web_page_preview="true")["message_id"]
    except Exception as e:                          # Telegram недоступен — не мешаем работе панели
        log.warning("Telegram: заявка не отправлена: %s", type(e).__name__)
        return False
    if lead_id is None:
        return True
    try:
        from .db import session_scope
        with session_scope() as s:
            lead = s.get(Lead, lead_id)
            if lead:
                lead.new_msg_id, lead.new_msg_reacted, lead.new_msg_reaction = mid, False, ""
                lead.new_msg_at = now()
    except Exception as e:
        log.warning("Telegram: не запомнил сообщение о заявке: %s", type(e).__name__)
    return True


def manual_text(lead: Lead, author, employee=None) -> str:
    """Сообщение о заявке, которую завели вручную в панели."""
    from .tg_alerts import mention
    who = escape(author.name) + (f" ({escape(employee.name)})" if employee else "")
    rows = ["📝 <b>Новая заявка — добавлена вручную</b>",
            " · ".join(x for x in (f"№{lead.id}", format_phone(lead.phone_norm) or escape(lead.phone or ""), escape(lead.name or "")) if x),
            f"Добавил(а): {who}",
            f"Менеджер: {mention(lead.manager) if lead.manager else '—'}"]
    if lead.source:
        rows.append(f"Канал: {escape(lead.source.name)}")
    if lead.holiday_date:
        rows.append(f"Дата праздника: {_day(lead.holiday_date)}")
    if (lead.admin_comment or "").strip():
        c = lead.admin_comment.strip()
        rows.append(f"Комментарий: {escape(c[:300] + ('…' if len(c) > 300 else ''))}")
    return "\n".join(rows)


def manual(lead: Lead, author, employee=None) -> None:
    """Заявку добавили вручную — сообщение в чат (ползунок «Заявки, добавленные вручную» в «Настройках»)."""
    if not os.environ.get("ZAYAVKI_TG_BOT_TOKEN") or not os.environ.get("ZAYAVKI_TG_BOOKING_CHAT"):
        return
    from .models import setting_on
    s = object_session(lead)
    if s is not None and not setting_on(s, "tg_manual"):
        return
    threading.Thread(target=_bg, args=(manual_text(lead, author, employee), lead.id), daemon=True).start()


def site_text(lead: Lead, repeat: bool = False, site: str = "", merged: bool = False) -> str:
    """Сообщение о новой заявке с сайта (repeat — тот же клиент написал ещё раз, заявка влилась в прежнюю;
    merged — исправленное первое сообщение: заявку ещё не взяли, повторы дописаны в него)."""
    from .models import SITE_LABELS
    from .tg_alerts import mention
    label = escape(SITE_LABELS.get(site or lead.channel, site or lead.channel or "сайт"))
    n = (lead.merged_count or 0) + 1
    if merged:
        head = f"🆕 <b>Новая заявка — {escape(SITE_LABELS.get(lead.channel, lead.channel or 'сайт'))}</b>\n⧉ <b>Объединены {n} одинаковые заявки</b> — последняя: {label}"
    elif repeat:
        head = f"🔁 <b>Клиент написал ещё раз — {label}</b>\nЗаявка влилась в прежнюю ({escape(lead.status)}), обращений: {n}"
    else:
        head = f"🆕 <b>Новая заявка — {label}</b>"
    rows = [head,
            " · ".join(x for x in (f"№{lead.id}", format_phone(lead.phone_norm) or escape(lead.phone or ""), escape(lead.name or "")) if x),
            f"Менеджер: {mention(lead.manager) if lead.manager else '—'}" + (" · пришла вне смены" if lead.late else "")]
    if lead.source:
        rows.append(f"Канал: {escape(lead.source.name)}")
    if lead.holiday_date:
        rows.append(f"Дата праздника: {_day(lead.holiday_date)}")
    if (lead.admin_comment or "").strip():
        c = lead.admin_comment.strip()
        rows.append(f"Комментарий: {escape(c[:300] + ('…' if len(c) > 300 else ''))}")
    return "\n".join(rows)


def site(lead: Lead, repeat: bool = False, channel: str = "", fresh: bool = False) -> None:
    """Новая заявка с сайта (или повтор, влившийся в прежнюю) — сообщение в чат (ползунок «Заявки с сайтов»)."""
    if not os.environ.get("ZAYAVKI_TG_BOT_TOKEN") or not os.environ.get("ZAYAVKI_TG_BOOKING_CHAT"):
        return
    from .models import setting_on
    s = object_session(lead)
    if s is not None and not setting_on(s, "tg_site"):
        return
    # fresh — прежнюю заявку ещё не взяли: повтор дописывается в её сообщение, а не приходит отдельным
    merged = site_text(lead, repeat, channel, merged=True) if repeat and fresh else None
    threading.Thread(target=_bg, args=(site_text(lead, repeat, channel), lead.id, merged), daemon=True).start()


def sync(lead: Lead) -> None:
    """Вызывать после любых изменений заявки. В чате на каждую бронь одно живое сообщение:
    новая бронь — сообщение; изменили — оно исправляется на месте (у старой брони без сообщения — молчим);
    сняли предоплату, удалили бронь или заявку — старое зачёркивается с пометкой «Бронь отменена»."""
    from . import push
    push.booking(lead)              # уведомление на телефон — независимо от Telegram
    if not os.environ.get("ZAYAVKI_TG_BOT_TOKEN") or not os.environ.get("ZAYAVKI_TG_BOOKING_CHAT"):
        return                      # бот не настроен — ничего не помечаем, иначе бронь потом не уйдёт
    from sqlalchemy.orm import object_session
    from .models import setting_on
    s = object_session(lead)
    if s is not None and not setting_on(s, "tg_bookings"):
        return                      # выключено во вкладке «Настройки»
    old = json.loads(lead.booking_sent) if lead.booking_sent else None
    snap = snapshot(lead)
    if snap == old:
        return
    if snap and old and all(snap.get(k) == old.get(k) for k in KEYS):   # поменяли только имя или телефон — молча
        lead.booking_sent = json.dumps(snap, ensure_ascii=False)
        return
    if snap and old and not lead.booking_msg_id:
        # старая бронь, о которой бот не писал (перенесена в панель уже оплаченной): исправлять нечего, а новое
        # сообщение выглядело бы как ещё одна бронь — молчим при любой правке, в том числе при переносе даты,
        # времени и комнаты (Андрей, 04.12 и 09.12.2026)
        lead.booking_sent = json.dumps(snap, ensure_ascii=False)
        return
    old_text = message(lead, old, None) if old else None
    if snap is None:
        send(lead.id, None, lead.booking_msg_id, old_text, cancel=True)
        lead.booking_sent = ""
    else:
        send(lead.id, message(lead, snap, old), lead.booking_msg_id, old_text)
        lead.booking_sent = json.dumps(snap, ensure_ascii=False)


def refresh_room_order(s) -> None:
    """Один раз после смены порядка комнат: у броней на несколько комнат в сохранённом тексте сообщения
    комнаты шли в старом порядке («Сингапур (6 ч) + Барселона (3 ч)»). Комнаты те же — обновляем только запись,
    чтобы следующая правка такой брони не прислала ложное «Бронь изменена»."""
    from sqlalchemy import select
    from .models import Setting
    if s.get(Setting, "room_order_v2"):
        return
    names = lambda text: sorted(x.split(" (")[0].strip() for x in (text or "").split("+"))
    for lead in s.scalars(select(Lead).where(Lead.status == BOOKED_STATUS)):
        snap = snapshot(lead)
        for col in ("booking_sent", "push_sent"):
            raw = getattr(lead, col)
            if not raw or not snap:
                continue
            old = json.loads(raw)
            if old and old.get("room") != snap["room"] and names(old.get("room")) == names(snap["room"]):
                old["room"] = snap["room"]
                setattr(lead, col, json.dumps(old, ensure_ascii=False))
    s.add(Setting(key="room_order_v2", value="1"))


def mark_existing(s) -> None:
    """Брони, сделанные до включения оповещений, считаем уже отправленными (иначе любая правка
    старой брони прислала бы её в чат). У них колонка пустая (NULL) только один раз — после обновления."""
    from sqlalchemy import select
    for lead in s.scalars(select(Lead).where(Lead.booking_sent.is_(None))):
        snap = snapshot(lead)
        lead.booking_sent = json.dumps(snap, ensure_ascii=False) if snap else ""
