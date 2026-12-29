import asyncio
import hashlib
import hmac
import json
import os
import re
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session, object_session

from . import auth, booking
from .assign import find_repeat, next_day_no, pick_manager, shift_day, shifts_now
from .clock import now
from .config import get_settings
from .db import get_session, init_engine, session_scope
from . import promos, push, tg_alerts, tg_booking
from .handover import handover
from .manager_stats import month_stats, period_stats, prev_month, salary
from .flags import NEXT_SHIFT, resolve_all_next_shift, resolve_next_shift
from .flags import FLAG_ORDER, FLAGS, board_group, booking_missing, in_waitlist, is_again, is_alert, is_stale, lead_flag, work_minutes
from .models import ACTION_KINDS, ACTION_RESULTS, BOOKED_STATUS, SETTINGS, PushSub, Setting, TariffDay, setting_on
from .models import (
    BOOKING_TIMES,
    CONTACT_CHANNELS,
    DEFAULT_SOURCES,
    HIDDEN_SOURCES,
    OWNER_SOURCE,
    SOURCE_RENAMES,
    PACKAGES,
    PRICES,
    PREPAID_PRESETS,
    REFUSAL_REASONS, NONTARGET_REASONS, REASON_STATUSES, REASON_RENAMES,
    ROLES,
    MANAGER_ROLES,
    SCHEDULE_ROLES,
    STAFF_ROLES,
    TOP_ROLES,
    ROOMS,
    SITE_LABELS,
    SITE_URLS,
    CLOSED_STATUSES,
    DELETED_STATUS,
    SHOWS,
    STATUSES,
    WAITING_STATUSES,
    MERGE_STATUSES,
    OPEN_STATUSES,
    FIRST_TOUCH,
    FIRST_TOUCH_WORDS,
    FIRST_TOUCH_STOP,
    OLD_STATUS_RENAMES,
    Lead,
    LeadEvent,
    Shift,
    Employee,
    Source,
    User,
)
from .phones import format_phone, normalize_phone
from . import telephony

STATIC = Path(__file__).parent / "static"



def by_source(query, source_id: int | None):
    """Фильтр «Источник» (разработчик и директор, 07.12.2026): id источника; -1 — канал не указан."""
    if source_id is None:
        return query
    return query.where(Lead.source_id.is_(None)) if source_id == -1 else query.where(Lead.source_id == source_id)

def create_app(database_url: str | None = None) -> FastAPI:
    init_engine(database_url)
    with _session() as s:
        seed_sources(s)
        for old, new in OLD_STATUS_RENAMES.items():          # «не дозвонились» → «не отвечает»
            s.execute(update(Lead).where(Lead.status == old).values(status=new))
        for old, new in REASON_RENAMES.items():              # переименованные причины отказа
            s.execute(update(Lead).where(Lead.refusal_reason == old).values(refusal_reason=new))
        tg_booking.mark_existing(s)
        push.mark_existing(s)
        booking.load_tariffs(s)
        tg_booking.refresh_room_order(s)
        backfill_booking_at(s)
        backfill_status_at(s)
        fix_maps_marked_as_direct(s)
        backfill_prepaid_at(s)
        fix_people_values(s)
        backfill_first_touch(s)
        release_closed_bookings(s)
    tg_alerts.start()                   # напоминания в Telegram (если бот настроен)
    if get_settings().promos_url:
        promos.start()                  # акции для карточки — с сайта, раз в 15 минут
    app = FastAPI(title="Заявки CrazyDrift", docs_url=None, redoc_url=None)
    register(app)
    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app


class _session:
    def __enter__(self) -> Session:
        self.s = get_session()
        return self.s

    def __exit__(self, exc_type, *_):
        if exc_type is None:
            self.s.commit()
        else:
            self.s.rollback()
        self.s.close()


def db():
    s = get_session()
    try:
        yield s
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()


def release_booking(s: Session, lead: Lead, user: User | None, at: datetime) -> bool:
    """Снять бронь: время освобождается, бронь уходит в «Удалённые» журнала (оттуда её можно вернуть)."""
    if not (lead.booking_date or lead.booking_time or lead.booking_room):
        return False
    saved = {"booking_date": lead.booking_date.isoformat() if lead.booking_date else "",
             "booking_time": lead.booking_time, "booking_room": lead.booking_room, "booking_hours": lead.booking_hours or 3,
             "booking_room_hours": lead.booking_room_hours or "", "booking_room_packages": lead.booking_room_packages or "",
             "extra_before": lead.extra_before or 0, "extra_after": lead.extra_after or 0}
    s.add(LeadEvent(lead_id=lead.id, user_id=user.id if user else None, field="booking_deleted",
                    old=json.dumps(saved, ensure_ascii=False), new="", at=at))
    lead.booking_date, lead.booking_time, lead.booking_room, lead.booking_hours, lead.booking_at = None, "", "", None, None
    lead.booking_room_hours = lead.booking_room_packages = ""
    lead.extra_before = lead.extra_after = None
    return True


def release_closed_bookings(s: Session) -> None:
    """Отказы, нецелевые и удалённые не держат время в журнале: их брони — в архив (раньше они висели невидимо)."""
    closed = CLOSED_STATUSES - {DELETED_STATUS}           # удалённая заявка вернётся вместе со своей бронью
    for lead in s.scalars(select(Lead).where(Lead.status.in_(closed), Lead.booking_date.is_not(None))):
        release_booking(s, lead, None, now())


def backfill_booking_at(s: Session) -> None:
    """Брони, поставленные до учёта «сутки без предоплаты»: время постановки — из истории (последняя
    правка даты, времени или комнаты брони), иначе — время заявки. Делается один раз: дальше поле заполнено."""
    q = select(Lead).where(Lead.booking_at.is_(None), Lead.booking_date.is_not(None), Lead.booking_room != "")
    for lead in s.scalars(q):
        last = s.scalar(select(func.max(LeadEvent.at)).where(LeadEvent.lead_id == lead.id,
                        LeadEvent.field.in_(("booking_date", "booking_time", "booking_room"))))
        lead.booking_at = last or lead.created_at


def backfill_first_touch(s: Session) -> None:
    """Заявки, где действие уже отметили («позвонил / написал / СМС» → «не ответил» или «жду ответа»),
    а статус так и остался «новая», — получают голубя «написали, ждём ответа» (Андрей, 01.12.2026)."""
    at = now()
    q = select(Lead).where(Lead.status == "новая", Lead.last_action_result.in_(("noanswer", "waiting")))
    for lead in s.scalars(q):
        s.add(LeadEvent(lead_id=lead.id, field="status", old=lead.status, new=FIRST_TOUCH, at=at))
        lead.status, lead.status_at = FIRST_TOUCH, lead.last_action_at or at


def fix_maps_marked_as_direct(s: Session) -> None:
    """Заявки с меткой Яндекс Карт, которым раньше ставился канал «Яндекс Директ» (№509, 13.12.2026), — на «Яндекс Карты».
    Трогаем только канал, выставленный по метке: если менеджер сменил его руками на другой — не меняем."""
    maps = s.scalar(select(Source).where(Source.name == "Яндекс Карты"))
    direct = s.scalar(select(Source).where(Source.name == "Яндекс Директ"))
    if not maps or not direct:
        return
    for lead in s.scalars(select(Lead).where(Lead.source_id == direct.id, Lead.utm_source != "")):
        if _is_maps(lead.utm_source):
            s.add(LeadEvent(lead_id=lead.id, field="source", old=direct.name, new=maps.name, at=now()))
            lead.source_id = maps.id


def backfill_status_at(s: Session) -> None:
    """Для старых заявок: когда ставили статус — из истории (последняя смена статуса).
    Если статус не меняли — поле пустое (доска берёт время заявки). Время заявки сюда не пишем:
    иначе бот принимал нетронутую заявку за обработанную и ставил 💯 (заявка №390, 02.12)."""
    last = dict(s.execute(select(LeadEvent.lead_id, func.max(LeadEvent.at)).where(LeadEvent.field == "status")
                          .group_by(LeadEvent.lead_id)).all())
    for lead in s.scalars(select(Lead).where(Lead.status_at.is_not(None), Lead.status_at == Lead.created_at)):
        if lead.id not in last:
            lead.status_at = None                          # прошлое ошибочное заполнение временем заявки
    for lead in s.scalars(select(Lead).where(Lead.status_at.is_(None), Lead.id.in_(list(last)))) if last else []:
        lead.status_at = last[lead.id]


PAID_RE = re.compile(r"(?:оплат\w*|оплачен\w*|предоплат\w*\s+внесен\w*)\s*✅?\s*(\d{1,2})(?:\.(\d{1,2})(?!\d)|\s+(январ|феврал|март|апрел|ма[яй]|июн|июл|август|сентябр|октябр|ноябр|декабр))",
                     re.IGNORECASE)
PAID_MONTHS = ["январ", "феврал", "март", "апрел", "ма", "июн", "июл", "август", "сентябр", "октябр", "ноябр", "декабр"]
IMPORTED_BEFORE = datetime(2026, 12, 1)


def paid_day_from_text(text: str) -> date | None:
    """«Оплатила 29.11», «Бронь оплачена 7 ноября», «Предоплата внесена 01.11» → дата оплаты (2026 год)."""
    m = PAID_RE.search(text or "")
    if not m:
        return None
    month = int(m[2]) if m[2] else next(i + 1 for i, w in enumerate(PAID_MONTHS) if m[3].lower().startswith(w))
    try:
        return date(2026, month, int(m[1]))
    except ValueError:
        return None


PAID_DAY_ATTEMPT = "prepaid_at_attempt"


def paid_day_locked(user: User, lead: Lead, at: datetime) -> bool:
    """День оплаты брони прошёл — менеджеры и администраторы его не меняют (иначе бронь зачтут дважды:
    в ноябре и, после переноса, в декабре). Руководитель может, но это видно в «Сводке»."""
    # дату, поставленную сегодня, можно поправить и стереть весь день — даже если она в прошлом (ошиблись при вводе)
    set_today = lead.prepaid_set_at is not None and shift_day(lead.prepaid_set_at) >= shift_day(at)
    return user.role not in TOP_ROLES and lead.prepaid_at is not None and lead.prepaid_at < shift_day(at) and not set_today


def cancels_list(s: Session, d0: date, d1: date) -> list[dict]:
    """Отказы от праздника за период (по дню отмены): с возвратом и без (Андрей 20.12.2026)."""
    a, b = datetime.combine(d0, datetime.min.time()), datetime.combine(d1, datetime.min.time())
    out = []
    for l in s.scalars(select(Lead).where(Lead.cancel_kind != "", Lead.cancelled_at >= a, Lead.cancelled_at < b)
                       .order_by(Lead.cancelled_at)):
        ev = s.scalars(select(LeadEvent).where(LeadEvent.lead_id == l.id, LeadEvent.field == "booking_cancelled")
                       .order_by(LeadEvent.id.desc())).first()
        was = json.loads(ev.old or "{}") if ev else {}
        out.append({"lead_id": l.id, "no": l.day_no or l.id, "name": l.name, "kind": l.cancel_kind,
                    "manager": l.manager.name if l.manager else "", "amount": l.prepaid_amount or 0,
                    "party": was.get("booking_date", ""), "at": l.cancelled_at.isoformat()})
    return out


def paid_moves(s: Session, month: date, until: date | None = None) -> list[dict]:
    """Для «Сводки»: переносы и снятия оплаченных броней после дня оплаты, попытки перенести дату оплаты.
    month — начало периода; until — конец (не включая), по умолчанию — конец месяца."""
    start = datetime.combine(month, datetime.min.time())
    end = datetime.combine(until, datetime.min.time()) if until else datetime(month.year + (month.month == 12), month.month % 12 + 1, 1)
    q = (select(LeadEvent).where(LeadEvent.at >= start, LeadEvent.at < end, LeadEvent.user_id.is_not(None),
                                 or_(LeadEvent.field.in_(("prepaid_at", PAID_DAY_ATTEMPT)),
                                     (LeadEvent.field == "status") & (LeadEvent.old == BOOKED_STATUS)))
         .order_by(LeadEvent.at.desc()))
    out = []
    for e in s.scalars(q):
        lead = s.get(Lead, e.lead_id)
        if not lead:
            continue
        if e.field == "prepaid_at":
            if not e.old or e.old == e.new:
                continue                                     # первая постановка даты — это не перенос
            what = f"дата оплаты {_dm(e.old)} → {_dm(e.new) if e.new else 'снята'}"
        elif e.field == PAID_DAY_ATTEMPT:
            what = f"пытались перенести дату оплаты {_dm(e.old)} → {_dm(e.new)} (не дали)"
        else:
            if not lead.prepaid_at or lead.prepaid_at >= shift_day(e.at):
                continue                                     # сняли в тот же день, когда оплатили, — не сигнал
            what = f"снята оплаченная бронь (оплата {lead.prepaid_at:%d.%m}): статус → «{e.new}»"
        out.append({"lead_id": lead.id, "name": lead.name or "", "at": e.at.isoformat(timespec="minutes"),
                    "who": e.user.name if e.user else "", "manager": lead.manager.name if lead.manager else "", "what": what})
    return out


def _dm(v: str) -> str:
    d = parse_date(v)
    return f"{d:%d.%m.%Y}" if d else v


def backfill_prepaid_at(s: Session) -> None:
    """Перенесённым из таблицы броням (до 1.12.2026) — дата предоплаты: из комментария («Оплатила 29.11»),
    иначе день заявки. По ней бронь стоит на доске в дне оплаты. Только где даты ещё нет."""
    q = select(Lead).where(Lead.status == BOOKED_STATUS, Lead.prepaid_at.is_(None), Lead.created_at < IMPORTED_BEFORE)
    at = now()
    for lead in s.scalars(q):
        day = paid_day_from_text(lead.manager_comment) or lead.created_at.date()
        lead.prepaid_at = day
        s.add(LeadEvent(lead_id=lead.id, field="prepaid_at", old="", new=day.isoformat(), at=at))


def seed_sources(s: Session) -> None:
    """Пустая база получает весь список. В работающую дописываются новые каналы.
    Новый порядок и группы (25.11, с «Поиском Google») применяются один раз — когда «Поиск Google»
    появляется в базе впервые; дальше скрытые и переименованные администратором не трогаем."""
    existing = {name for (name,) in s.execute(select(Source.name))}
    if OWNER_SOURCE[1] not in existing:
        s.add(Source(group=OWNER_SOURCE[0], name=OWNER_SOURCE[1], order=2000))
    if not existing:
        for i, (group, name) in enumerate(DEFAULT_SOURCES):
            s.add(Source(group=group, name=name, order=i))
        return
    for old, new in SOURCE_RENAMES.items():
        src = s.scalar(select(Source).where(Source.name == old))
        if src and new not in existing:
            src.name = new
            existing.add(new)
    relayout = "Поиск Google" not in existing
    top = s.scalar(select(func.max(Source.order))) or 0
    for group, name in DEFAULT_SOURCES:
        if name not in existing:
            top += 1
            s.add(Source(group=group, name=name, order=top))
    if relayout:
        s.flush()
        by_name = {src.name: src for src in s.scalars(select(Source))}
        for i, (group, name) in enumerate(DEFAULT_SOURCES):
            by_name[name].group, by_name[name].order, by_name[name].active = group, i, True
        for i, name in enumerate(HIDDEN_SOURCES):
            if name in by_name:
                by_name[name].active, by_name[name].order = False, 1000 + i


# ---------------------------------------------------------------- доступ


# кэш записей разговоров: последние ~300 МБ, старые удаляются сами
RECORD_CACHE = Path(os.environ.get("ZAYAVKI_RECORD_CACHE", "/tmp/zayavki-records"))
RECORD_CACHE_MB = 300


def _record_cache_trim() -> None:
    files = sorted((f for f in RECORD_CACHE.glob("*.*") if f.suffix != ".part"), key=lambda f: f.stat().st_mtime, reverse=True)
    total = 0
    for f in files:
        total += f.stat().st_size
        if total > RECORD_CACHE_MB * 1024 * 1024:
            f.unlink(missing_ok=True)


def current_user(request: Request, s: Session = Depends(db)) -> User:
    return user_from_cookie(request, s)


def user_from_cookie(request: Request, s: Session) -> User:
    payload = auth.read_token(request.cookies.get(auth.COOKIE, ""))
    if not payload:
        raise HTTPException(401, "Нужно войти")
    user = s.get(User, payload["u"])
    if not user or not user.active or user.password_hash[-12:] != payload.get("p"):
        raise HTTPException(401, "Нужно войти")
    return user


def owner(user: User = Depends(current_user)) -> User:
    """Разработчик или директор (удаление заявок, сводка)."""
    if user.role not in TOP_ROLES:
        raise HTTPException(403, "Только для руководителя")
    return user


def staff(user: User = Depends(current_user)) -> User:
    """Администратор, директор или разработчик."""
    if user.role not in STAFF_ROLES:
        raise HTTPException(403, "Только для администратора")
    return user


def scheduler(user: User = Depends(current_user)) -> User:
    """Кто ведёт расписание смен: старший банкетный менеджер, директор, разработчик."""
    if user.role not in SCHEDULE_ROLES:
        raise HTTPException(403, "Расписание ведёт старший банкетный менеджер")
    return user


FIRST_TOUCH_RE = re.compile(r"(?<![а-яa-z])(?:" + "|".join(FIRST_TOUCH_WORDS) + r")(?![а-яa-z])")
FIRST_TOUCH_STOP_RE = re.compile(r"(?<![а-яa-z])(?:" + "|".join(FIRST_TOUCH_STOP) + r")(?![а-яa-z])")


def first_touch_text(text: str) -> bool:
    """В комментарии — попытка связаться без ответа: «написала в тг», «не берёт трубку», «смс, не читает»."""
    t = (text or "").lower().replace("ё", "е")
    return bool(FIRST_TOUCH_RE.search(t)) and not FIRST_TOUCH_STOP_RE.search(t)


def on_shift_today(s: Session, user: User) -> bool:
    return bool(s.scalar(select(Shift.id).where(Shift.day == shift_day(now()), Shift.manager_id == user.id)))


AGAIN_SQL = Lead.bumped_at.isnot(None) & (Lead.touched_at.is_(None) | (Lead.touched_at < Lead.bumped_at))


def shift_viewer(user: User, lead: Lead) -> bool:
    """Менеджер сегодняшней смены видит чужую повторную заявку («клиент написал ещё раз»), пока с клиентом не связались:
    может отметить действие и написать комментарий, остальное меняет её менеджер."""
    from sqlalchemy.orm import object_session
    s = object_session(lead)
    return (user.role in MANAGER_ROLES and lead.manager_id != user.id and is_again(lead)
            and s is not None and on_shift_today(s, user))


def can_see(user: User, lead: Lead) -> bool:
    return user.role in STAFF_ROLES or lead.manager_id == user.id or shift_viewer(user, lead)


def can_manage(user: User, lead: Lead) -> bool:
    """Править заявку и её бронь. Администратор видит все заявки, но управляет только теми, что создал сам;
    в чужих пишет только комментарий администратора."""
    if user.role == "admin":
        return lead.created_by_id == user.id
    return user.role in STAFF_ROLES or lead.manager_id == user.id      # менеджер смены в чужой повторной — только комментарий и действие


# ---------------------------------------------------------------- разбор значений


def parse_date(v) -> date | None:
    if v in (None, ""):
        return None
    if isinstance(v, date):
        return v
    v = str(v).strip()
    for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d.%m.%y"):
        try:
            return datetime.strptime(v, fmt).date()
        except ValueError:
            pass
    raise HTTPException(422, f"Не понял дату: {v}")


def parse_dt(v) -> datetime | None:
    if v in (None, ""):
        return None
    v = str(v).strip().replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%d.%m.%Y %H:%M"):
        try:
            return datetime.strptime(v, fmt)
        except ValueError:
            pass
    raise HTTPException(422, f"Не понял дату и время: {v}")


def parse_hm(v: str) -> str:
    try:
        return datetime.strptime(str(v).strip(), "%H:%M").strftime("%H:%M")
    except ValueError:
        raise HTTPException(422, f"Время в формате ЧЧ:ММ: {v}")


def _tint(v) -> str:
    """Цвет карточки: только #rrggbb или пусто (сбросить)."""
    v = str(v or "").strip().lower()
    if v and not re.fullmatch(r"#[0-9a-f]{6}", v):
        raise HTTPException(422, "Цвет — в виде #rrggbb")
    return v


def _str(v) -> str:
    return "" if v is None else str(v).strip()


# ClientID Метрики в заявке с сайта: свой сайт шлёт ym_client_id, Тильда — строку COOKIES
# (галочка «Передавать Cookies» в настройках вебхука), в ней _ym_uid и utm-метки.
CLIENT_ID_KEYS = ("ym_client_id", "client_id", "clientid", "metrika_client_id", "_ym_uid", "ym_uid")


def parse_cookies(raw) -> dict:
    out = {}
    for part in _str(raw).split(";"):
        k, _, v = part.strip().partition("=")
        if k and v:
            out[k.strip().lower()] = v.strip()
    return out


def client_id_from(data: dict) -> str:
    """ClientID из полей заявки (ключи уже в нижнем регистре). Только цифры: _ym_uid — число из 10–30 цифр."""
    cookies = parse_cookies(data.get("cookies"))
    for k in CLIENT_ID_KEYS:
        v = _str(data.get(k) or cookies.get(k))
        if re.fullmatch(r"\d{10,30}", v):
            return v
    return ""


def add_client_id(lead: Lead, cid: str) -> None:
    ids = (lead.ym_client_ids or "").split()
    if cid and cid not in ids:
        lead.ym_client_ids = " ".join(ids + [cid])[-255:].strip()


def _room_hours(v) -> str:
    """{"Монако": 6, "Сингапур": 3} или та же строка JSON → строка JSON только с нашими комнатами, 3–12 часов."""
    if isinstance(v, str):
        try:
            v = json.loads(v or "{}")
        except ValueError:
            v = {}
    out = {r: max(3, min(12, _int(h) or 3)) for r, h in (v or {}).items() if r in ROOMS}
    return json.dumps(out, ensure_ascii=False) if out else ""


def _room_packages(v) -> str:
    """{"Монако": "Стандарт"} или строка JSON → строка JSON только с нашими комнатами и пакетами."""
    if isinstance(v, str):
        try:
            v = json.loads(v or "{}")
        except ValueError:
            v = {}
    out = {r: p for r, p in (v or {}).items() if r in ROOMS and p in PACKAGES}
    return json.dumps(out, ensure_ascii=False) if out else ""


def _hours_param(hours: str, rooms: list[str]) -> dict[str, int]:
    """Параметр hours: «6» (всем комнатам) или «Монако:6,Сингапур:3» → минуты по комнатам."""
    own, default = {}, 3
    for part in str(hours or "").split(","):
        name, _, h = part.rpartition(":")
        if name:
            own[name.strip()] = _int(h) or 3
        elif part.strip():
            default = _int(part) or 3
    return {r: max(3, own.get(r, default)) * 60 for r in rooms}


def _int(v) -> int | None:
    if v in (None, ""):
        return None
    try:
        return int(str(v).replace(" ", ""))
    except ValueError:
        raise HTTPException(422, f"Нужно число: {v}")


# ---------------------------------------------------------------- вывод


def user_out(u: User) -> dict:
    return {
        "id": u.id, "login": u.login, "name": u.name, "role": u.role, "phone": u.phone,
        "telegram": u.telegram, "color": u.color, "active": u.active, "ats_login": u.ats_login or "",
        # разработчику таблица доступна, пока он сам её не выключил; остальным — если он разрешил
        "allow_table": (not u.hide_table) if u.role == "owner" else bool(u.allow_table),
        "sound_off": bool(u.sound_off) and u.role in STAFF_ROLES,
        "push_bookings": not u.push_bookings_off, "push_leads": not u.push_leads_off,
    }


def _user_name(lead: Lead, user_id: int | None) -> str:
    s = object_session(lead)
    u = s.get(User, user_id) if s and user_id else None
    return u.name if u else ""


def lead_out(lead: Lead, at: datetime) -> dict:
    def d(v):
        return v.isoformat() if v else None

    return {
        "id": lead.id,
        "cancel_kind": lead.cancel_kind or "", "cancelled_at": d(lead.cancelled_at), "free": bool(lead.free),
        "created_at": d(lead.created_at),
        "day_no": lead.day_no,
        "channel": lead.channel,
        "phone": format_phone(lead.phone_norm) or lead.phone,
        "phone_norm": lead.phone_norm,
        "created_by_id": lead.created_by_id,
        "employee_id": lead.employee_id,
        "moved_from": _user_name(lead, lead.moved_from_id) if lead.moved_at else None,
        "moved_at": d(lead.moved_at),
        "group": board_group(lead, at),
        "booking_missing": booking_missing(lead, at),
        "waitlist": in_waitlist(lead, at) and lead.status not in CLOSED_STATUSES,   # бронь с контактом видна и в «Брони», и в листе ожидания
        "last_action": {"at": d(lead.last_action_at), "kind": lead.last_action_kind, "result": lead.last_action_result}
                       if lead.last_action_at and lead.last_action_kind else None,
        "actions_count": lead.actions_count or 0,
        "name": lead.name,
        "source_id": lead.source_id,
        "source": f"{lead.source.group} · {lead.source.name}" if lead.source else "",
        "source_text": lead.source_text,
        "utm": {k: getattr(lead, "utm_" + k) for k in ("source", "medium", "campaign", "content", "term")},
        "holiday_date": d(lead.holiday_date),
        "holiday_text": lead.holiday_text,
        "holiday_dates": holiday_dates_of(lead),
        "admin_comment": lead.admin_comment,
        "manager_id": lead.manager_id,
        "manager": lead.manager.name if lead.manager else "",
        "late": lead.late,
        "taken_at": d(lead.taken_at),
        "status": lead.status,
        "refusal_reason": lead.refusal_reason, "refusal_note": lead.refusal_note,
        "contact_channel": lead.contact_channel,
        "child_age": lead.child_age,
        "kids": lead.kids,
        "adults": lead.adults,
        "package": lead.package,
        "next_contact_at": d(lead.next_contact_at),
        "next_shift_wait": lead.next_shift_from is not None,   # «Следующая смена», ждём расписание
        "excursion_at": d(lead.excursion_at),
        "manager_comment": lead.manager_comment,
        "review": lead.review, "tint": lead.tint or "",
        "booking_date": d(lead.booking_date),
        "booking_time": lead.booking_time,
        "booking_room": lead.booking_room,
        "booking_show": lead.booking_show,
        "booking_hours": lead.booking_hours or 3,
        "extra_before": lead.extra_before or 0, "extra_after": lead.extra_after or 0,
        "booking_room_hours": booking.room_hours(lead),
        "booking_room_packages": booking.room_packages(lead),
        "hold": booking.hold(lead, at),
        "prepaid_at": d(lead.prepaid_at), "prepaid_set_at": d(lead.prepaid_set_at),
        "prepaid_amount": lead.prepaid_amount,
        "updated_at": d(lead.updated_at),
        "flag": lead_flag(lead, at),
        "alert": is_alert(lead, at),
        "stale": is_stale(lead, at),
        "tags": [t for t in (lead.tags or "").split(",") if t],
        "merged_count": lead.merged_count or 0,
        "bumped_at": d(lead.bumped_at),
        "status_at": d(lead.status_at),
        # клиент написал ещё раз, а менеджер после этого заявку не трогал — поднять наверх
        "again": bool(lead.bumped_at and (lead.touched_at is None or lead.touched_at < lead.bumped_at)),
        "prev": _prev_info(lead),
    }


def _prev_info(lead: Lead) -> dict | None:
    """Прошлая заявка того же клиента (больше суток назад): кто вёл и чем кончилось."""
    if not lead.prev_lead_id:
        return None
    s = object_session(lead)
    p = s.get(Lead, lead.prev_lead_id) if s else None
    if not p:
        return None
    return {"id": p.id, "created_at": p.created_at.isoformat(), "manager": p.manager.name if p.manager else "",
            "status": p.status, "copied": list(prefill_fields(p, lead.created_at))}


def _extra_minutes(v) -> int | None:
    """Доп. время брони: 0–180 минут шагом 15; 0 — нет."""
    n = max(0, min(180, _int(v) or 0))
    return n - n % 15 or None


# поля, которые можно править в таблице, и как их разбирать
EDITABLE = {
    "name": _str, "phone": _str, "source_id": _int, "source_text": _str,
    "holiday_date": parse_date, "holiday_text": _str, "admin_comment": _str,
    "status": _str, "refusal_reason": _str, "refusal_note": _str, "contact_channel": _str,
    "child_age": _str, "kids": _str, "adults": _str, "package": _str,
    "next_contact_at": parse_dt, "excursion_at": parse_dt, "manager_comment": _str, "review": _str, "tint": _tint,
    "booking_date": parse_date, "booking_time": _str, "booking_room": _str, "booking_show": _str, "tags": _str,
    "booking_hours": lambda v: max(3, min(12, _int(v) or 3)),
    "booking_room_hours": lambda v: _room_hours(v),
    "booking_room_packages": lambda v: _room_packages(v),
    "extra_before": lambda v: _extra_minutes(v), "extra_after": lambda v: _extra_minutes(v),
    "prepaid_at": parse_date, "prepaid_amount": _int,
    "manager_id": _int,
}
# правка этих полей = менеджер поработал с заявкой (снимает «Просрочено»)
WORK_FIELDS = set(EDITABLE) - {"manager_id"}


def holiday_dates_of(lead: Lead) -> list[str]:
    """Все даты праздника: несколько дат хранятся в holiday_text как «14.11.2026, 15.11.2026»."""
    out = []
    for part in (lead.holiday_text or "").split(","):
        d = parse_date(part.strip()) if part.strip() else None
        if not d:
            out = []
            break
        out.append(d.isoformat())
    if not out and lead.holiday_date:
        out = [lead.holiday_date.isoformat()]
    return sorted(set(out))


def expand_holiday_dates(data: dict) -> dict:
    """holiday_dates: [..] → holiday_date (самая ранняя) и holiday_text (все, если их несколько)."""
    if "holiday_dates" not in data:
        return data
    data = dict(data)
    raw = data.pop("holiday_dates") or []
    if isinstance(raw, str):
        raw = raw.split(",")
    days = sorted({d for d in (parse_date(str(x).strip()) for x in raw if str(x).strip()) if d})
    if len(days) != len([x for x in raw if str(x).strip()]):
        raise HTTPException(422, "Не понял дату праздника")
    data["holiday_date"] = days[0].isoformat() if days else ""
    data["holiday_text"] = ", ".join(d.strftime("%d.%m.%Y") for d in days) if len(days) > 1 else ""
    return data


def apply_changes(s: Session, lead: Lead, data: dict, user: User | None, at: datetime) -> list[str]:
    changed = []
    data = expand_holiday_dates(data)
    for field, raw in data.items():
        if field not in EDITABLE:
            raise HTTPException(422, f"Поле нельзя менять: {field}")
        if field == "next_contact_at" and raw == NEXT_SHIFT:
            # «Следующая смена»: есть смена в расписании — сразу её день, нет — ждём расписание в листе ожидания
            old = lead.next_contact_at
            lead.next_contact_at, lead.next_shift_from = None, shift_day(at)
            resolve_next_shift(lead)
            s.add(LeadEvent(lead_id=lead.id, user_id=user.id if user else None, field=field, old="" if old is None else str(old),
                            new=str(lead.next_contact_at) if lead.next_contact_at else "следующая смена", at=at))
            changed.append(field)
            continue
        value = EDITABLE[field](raw)
        if field == "next_contact_at" and lead.next_shift_from is not None:
            lead.next_shift_from = None                # выбрали дату или очистили — ожидание смены снимается
            if value is None:
                s.add(LeadEvent(lead_id=lead.id, user_id=user.id if user else None, field=field, old="следующая смена", new="", at=at))
                changed.append(field)
                continue
        if field == "source_id" and value and user and user.role != "owner" and value != lead.source_id:
            src = s.get(Source, value)
            if src and src.name == OWNER_SOURCE[1]:
                raise HTTPException(403, "Канал «Не определено» ставит только владелец")
        if field == "status" and value not in STATUSES:
            raise HTTPException(422, f"Нет такого статуса: {value}")
        # комментарии: у администратора и банкетного менеджера — каждый свою колонку, владелец — обе
        if user and field == "admin_comment" and user.role in MANAGER_ROLES:
            raise HTTPException(403, "Комментарий администратора заполняет администратор")
        if user and field == "manager_comment" and user.role == "admin":
            raise HTTPException(403, "Комментарий банкетного менеджера заполняет банкетный менеджер")
        if field == "manager_id":
            if user and user.role in MANAGER_ROLES:
                raise HTTPException(403, "Передать заявку другому менеджеру может администратор")
            if value is not None:
                m = s.get(User, value)
                if not m or not m.active:
                    raise HTTPException(422, "Менеджер не найден")
        if field == "source_id" and value is not None and not s.get(Source, value):
            raise HTTPException(422, "Источник не найден")
        if field == "phone":
            norm = normalize_phone(value)
            if value and not norm:
                raise HTTPException(422, "Не похоже на номер телефона")
            if norm != lead.phone_norm:
                s.add(LeadEvent(lead_id=lead.id, user_id=user.id if user else None, field="phone", old=lead.phone_norm, new=norm, at=at))
                changed.append("phone")
            lead.phone, lead.phone_norm = value, norm
            continue
        old = getattr(lead, field)
        if old == value:
            continue
        setattr(lead, field, value)
        s.add(LeadEvent(lead_id=lead.id, user_id=user.id if user else None, field=field,
                        old="" if old is None else str(old), new="" if value is None else str(value), at=at))
        changed.append(field)
    if "status" in changed or (changed and user):
        lead.status_at = at          # последнее изменение заявки человеком (статус, канал, бронь…) — по нему день в «Ждём» и «Закрыты»
    if "status" in changed and user and user.role != "admin":
        lead.last_action_at = at                       # смена статуса — тоже работа с заявкой: на доске она уходит вниз
    if set(changed) & WORK_FIELDS:
        lead.touched_at = at
        if lead.taken_at is None and user and user.id == lead.manager_id:
            lead.taken_at = at
    if "status" in changed and lead.status == BOOKED_STATUS and lead.cancel_kind:
        lead.cancel_kind, lead.cancelled_at = "", None   # отменённую бронь вернули — отмены больше нет
    if "status" in changed:                            # причина — только у отказа и нецелевого, и из своего списка
        if lead.refusal_reason not in REASON_STATUSES.get(lead.status, []):
            lead.refusal_reason = ""
        if lead.status not in REASON_STATUSES:
            lead.refusal_note = ""
    # доплату за сопровождающих убрали крестиком в калькуляторе; поменяли их число — доплата снова считается
    if "adults" in changed and NO_ADULT_FEE in (lead.tags or "").split(","):
        lead.tags = ",".join(t for t in lead.tags.split(",") if t and t != NO_ADULT_FEE)
    # отказ, нецелевой, удалена — время в журнале освобождается, бронь — в «Удалённые»
    if "status" in changed and lead.status in CLOSED_STATUSES - {DELETED_STATUS} and release_booking(s, lead, user, at):
        changed.append("booking_released")
    # бронь поставили или перенесли — с этого момента сутки на предоплату
    if set(changed) & {"booking_date", "booking_time", "booking_room"}:
        lead.booking_at = at if (lead.booking_date and lead.booking_time and lead.booking_room) else None
    return changed


def create_lead(s: Session, data: dict, user: User | None, channel: str, at: datetime) -> tuple[Lead, dict]:
    phone = _str(data.get("phone"))
    norm = normalize_phone(phone)
    if not norm:
        raise HTTPException(422, "Нужен телефон клиента")
    manager_id = _int(data.get("manager_id"))
    if manager_id is not None:
        m = s.get(User, manager_id)
        if not m or not m.active:
            raise HTTPException(422, "Менеджер не найден")
        res = {"manager_id": manager_id, "late": False, "reason": "manual"}
        late = not any(sh.manager_id == manager_id for sh in shifts_now(s, at))
    else:
        a = pick_manager(s, at, norm)
        manager_id, late = a.manager_id, a.late
        res = {"manager_id": a.manager_id, "late": a.late, "reason": a.reason}
    lead = Lead(
        created_at=at, channel=channel, created_by_id=user.id if user else None,
        phone=phone, phone_norm=norm, manager_id=manager_id, late=late,
        day_no=next_day_no(s, manager_id, at),
    )
    s.add(lead)
    s.flush()
    fields = {k: v for k, v in expand_holiday_dates(data).items() if k in EDITABLE and k not in ("phone", "manager_id", "status")}
    apply_changes(s, lead, fields, None, at)
    prev = s.scalars(select(Lead).where(Lead.phone_norm == norm, Lead.id != lead.id, Lead.status != DELETED_STATUS,
                                        Lead.created_at >= at - REPEAT_WINDOW)      # пометка о прошлой — за 30 дней
                     .order_by(Lead.created_at.desc())).first()
    if prev:
        lead.prev_lead_id = prev.id
        for f in prefill_fields(prev, at):   # что клиент уже рассказывал — не спрашиваем заново
            if not getattr(lead, f) and getattr(prev, f):
                setattr(lead, f, getattr(prev, f))
    lead.touched_at = None
    for k in ("source", "medium", "campaign", "content", "term"):
        setattr(lead, "utm_" + k, _str(data.get("utm_" + k))[:250])
    s.add(LeadEvent(lead_id=lead.id, user_id=user.id if user else None, field="created",
                    new=f"{channel}; менеджер {manager_id or '—'} ({res['reason']})", at=at))
    s.flush()
    return lead, res


# Что подтягивать из прошлой заявки клиента:
# — имя и способ связи — всегда (это про человека, не про праздник);
# — возраст, участники, сопровождающие, пакет — только если прошлая заявка ещё в работе и не старше 30 дней
#   (тот же праздник обсуждаем). Закрытая (отказ, нецелевой, покататься, бронь) или старая — это другой праздник.
PREFILL_ALWAYS = ("name", "contact_channel")
PREFILL_SAME_PARTY = ("child_age", "kids", "adults", "package")
SAME_PARTY_DAYS = 30


def prefill_fields(prev: Lead, at: datetime) -> tuple[str, ...]:
    same_party = prev.status in OPEN_STATUSES and prev.created_at >= at - timedelta(days=SAME_PARTY_DAYS)
    return PREFILL_ALWAYS + (PREFILL_SAME_PARTY if same_party else ())
MERGE_WINDOW = timedelta(hours=24)
REPEAT_WINDOW = timedelta(days=30)        # повторное обращение: объединение и пометка о прошлой — в течение 30 дней
EXCURSION_TAG = "экскурсия"


NO_ADULT_FEE = "без доплаты за сопровождающих"   # метка заявки: доплату за сопровождающих в калькуляторе не берём


def has_excursion(*texts: str) -> bool:
    return any("экскурс" in (t or "").lower() for t in texts)


def add_tag(lead: Lead, tag: str) -> None:
    tags = [t for t in (lead.tags or "").split(",") if t]
    if tag not in tags:
        lead.tags = ",".join(tags + [tag])


CANCEL_CODE = "cancel_booking"


UNDO_PAID_MIN = 15          # отметили «оплачено» по ошибке — снять можно в течение 15 минут, без окна отмены


def booked_cancel_guard(s: Session, user: User, lead: Lead, body: dict, at: datetime) -> dict:
    """Андрей 27.12.2026 (Анастасия №566): оплаченную бронь нельзя «тихо» снять — сменить статус, стереть сумму
    или дату предоплаты. Отменить праздник можно только через окно «с возвратом предоплаты или без» (POST …/cancel).
    Возвращает body без стирания даты предоплаты; на снятие брони — 409 с code=cancel_booking."""
    if lead.status != BOOKED_STATUS or user.role in TOP_ROLES:
        return body
    last = s.scalars(select(LeadEvent).where(LeadEvent.lead_id == lead.id, LeadEvent.field == "status",
                                             LeadEvent.new == BOOKED_STATUS).order_by(LeadEvent.at.desc())).first()
    if last and last.at and at - last.at <= timedelta(minutes=UNDO_PAID_MIN):
        return body
    new_status = _str(body.get("status")) if "status" in body else BOOKED_STATUS
    no_money = "prepaid_amount" in body and not _int(body.get("prepaid_amount"))
    if (new_status and new_status != BOOKED_STATUS) or no_money:
        raise HTTPException(409, {"code": CANCEL_CODE, "lead_id": lead.id,
                                  "text": "Это оплаченная бронь. Чтобы отменить праздник, выберите: с возвратом предоплаты или без"})
    if "prepaid_at" in body and not parse_date(_str(body.get("prepaid_at"))):
        body = {k: v for k, v in body.items() if k != "prepaid_at"}   # дату оплаты у оплаченной брони не стирают
    return body


def paid_twin_check(s: Session, lead: Lead, body: dict, at: datetime) -> None:
    """Андрей 20.12.2026 (дубль №440/№441): отмечают «бронь оплачена», а у этого клиента уже есть оплаченная бронь
    на тот же праздник (или у этой заявки даты брони нет) — спрашиваем, не дубль ли. «Всё равно отметить» —
    confirm_duplicate. Другая дата брони — другой праздник, не мешаем."""
    if _str(body.get("status")) != BOOKED_STATUS or lead.status == BOOKED_STATUS or body.get("confirm_duplicate"):
        return
    mine = parse_date(_str(body.get("booking_date"))) if "booking_date" in body else lead.booking_date
    for t in s.scalars(select(Lead).where(Lead.phone_norm == lead.phone_norm, Lead.id != lead.id, Lead.status == BOOKED_STATUS)):
        if t.booking_date and t.booking_date < at.date():
            continue                                    # прошедший праздник — это была другая история
        if mine and t.booking_date and mine != t.booking_date:
            continue
        when = f" на {t.booking_date:%d.%m}" if t.booking_date else ""
        raise HTTPException(409, {"code": "duplicate_paid", "twin": t.id,
                                  "text": f"Похоже на дубль: у этого клиента уже оплачена бронь — заявка №{t.day_no or t.id}{when}"
                                          f"{f' ({t.manager.name})' if t.manager else ''}."})


def find_recent(s: Session, norm: str, at: datetime) -> Lead | None:
    """Повторная заявка клиента вливается в прошлую:
    — прошлая в режиме ожидания (новая, информация отправлена, обсуждаем, думает, экскурсия, не отвечает) — в течение 30 дней;
    — прошлая «бронь оплачена» — если обращение до дня праздника включительно.
    Отказ, нецелевой, покататься, бронь после праздника — новая заявка (с пометкой о прошлой, если она была за 30 дней)."""
    last = s.scalars(select(Lead).where(Lead.phone_norm == norm, Lead.status != DELETED_STATUS)
                     .order_by(Lead.created_at.desc())).first()
    if not last:
        return None
    if last.status == BOOKED_STATUS:          # бронь оплачена: до дня праздника включительно — та же история
        return last if last.booking_date and at.date() <= last.booking_date else None
    if last.status in MERGE_STATUSES and max(last.created_at, last.bumped_at or last.created_at) >= at - REPEAT_WINDOW:
        return last
    return None


def merge_into(s: Session, lead: Lead, payload: dict, channel: str, at: datetime, client_id: str = "") -> None:
    """Повторная заявка клиента: пустые поля дополняем, в комментарий — строка о новой заявке,
    заявка поднимается наверх у своего менеджера (bumped_at). ClientID и метки повторной заявки
    сохраняются в событии merged: консоль покажет её отдельным касанием в пути клиента."""
    add_client_id(lead, client_id)
    fields = {k: v for k, v in expand_holiday_dates(payload).items() if k in EDITABLE and k not in ("phone", "manager_id", "status")}
    for k, v in fields.items():
        if k == "admin_comment":
            continue
        cur = getattr(lead, k)
        if (cur is None or cur == "") and v not in (None, "", []):
            setattr(lead, k, EDITABLE[k](v) if k not in ("holiday_dates",) else v)
    lines = [x for x in (payload.get("source_text"), payload.get("admin_comment")) if x]
    lead.admin_comment = ((lead.admin_comment or "").rstrip() + f"\n+ ещё заявка {at:%d.%m %H:%M}"
                          + (": " + " · ".join(lines) if lines else "")).strip()
    lead.merged_count = (lead.merged_count or 0) + 1
    lead.bumped_at = at
    s.add(LeadEvent(lead_id=lead.id, field="merged", new=json.dumps({"channel": channel, "form": payload.get("source_text", ""),
                    "comment": payload.get("admin_comment", "")[:500], "ym_client_id": client_id,
                    **{k: payload.get(k) for k in ("utm_source", "utm_medium", "utm_campaign") if payload.get(k)}},
                    ensure_ascii=False), at=at))


def duplicates(s: Session, norm: str, exclude: int | None = None) -> list[dict]:
    if not norm:
        return []
    q = select(Lead).where(Lead.phone_norm == norm, Lead.status != DELETED_STATUS).order_by(Lead.created_at.desc()).limit(5)
    if exclude:
        q = q.where(Lead.id != exclude)
    return [
        {"id": l.id, "created_at": l.created_at.isoformat(), "manager": l.manager.name if l.manager else "",
         "manager_id": l.manager_id, "status": l.status, "name": l.name}
        for l in s.scalars(q)
    ]


# ---------------------------------------------------------------- маршруты


def register(app: FastAPI) -> None:
    @app.get("/")
    def index():
        # к style.css и app.js дописываем версию (время изменения файла): после обновления
        # панели браузер сразу берёт новые файлы, а не старые из кэша
        html = (STATIC / "index.html").read_text(encoding="utf-8")
        for f in ("style.css", "sounds.js", "app.js", "calls.js"):
            html = html.replace(f"/static/{f}\"", f"/static/{f}?v={int((STATIC / f).stat().st_mtime)}\"")
        return HTMLResponse(html, headers={"Cache-Control": "no-cache"})

    @app.get("/sw.js")
    def service_worker():
        # фоновый помощник уведомлений должен отдаваться из корня сайта, иначе браузер не даст ему работать
        return FileResponse(STATIC / "sw.js", media_type="application/javascript", headers={"Cache-Control": "no-cache"})

    # --- уведомления на телефон (Web Push)

    @app.get("/api/push/key")
    def push_key(user: User = Depends(current_user), s: Session = Depends(db)):
        return {"key": push.keys(s)[1]}

    @app.post("/api/push/subscribe")
    def push_subscribe(body: dict, user: User = Depends(current_user), s: Session = Depends(db)):
        endpoint, k = _str(body.get("endpoint")), body.get("keys") or {}
        if not endpoint.startswith("https://") or not k.get("p256dh") or not k.get("auth"):
            raise HTTPException(422, "Браузер не дал подписку на уведомления")
        sub = s.scalar(select(PushSub).where(PushSub.endpoint == endpoint)) or PushSub(endpoint=endpoint, created_at=now())
        sub.user_id, sub.p256dh, sub.auth = user.id, _str(k["p256dh"])[:255], _str(k["auth"])[:255]
        s.add(sub)
        return {"ok": True}

    @app.post("/api/push/unsubscribe")
    def push_unsubscribe(body: dict, user: User = Depends(current_user), s: Session = Depends(db)):
        sub = s.scalar(select(PushSub).where(PushSub.endpoint == _str(body.get("endpoint")), PushSub.user_id == user.id))
        if sub:
            s.delete(sub)
        return {"ok": True}

    @app.post("/api/push/test")
    def push_test(user: User = Depends(current_user), s: Session = Depends(db)):
        return {"sent": push.send(s, "Уведомления включены", "Сюда будут приходить новые брони", tag="test", user_id=user.id)}

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    # --- вход

    @app.post("/api/login")
    def login(body: dict, response: Response, s: Session = Depends(db)):
        user = s.scalar(select(User).where(User.login == _str(body.get("login")).lower()))
        if not user or not user.active or not auth.check_password(_str(body.get("password")), user.password_hash):
            raise HTTPException(401, "Неверный логин или пароль")
        response.set_cookie(auth.COOKIE, auth.make_token(user.id, user.password_hash), httponly=True,
                            samesite="lax", secure=get_settings().cookie_secure, max_age=auth.SESSION_DAYS * 86400)
        return user_out(user)

    @app.post("/api/logout")
    def logout(response: Response):
        response.delete_cookie(auth.COOKIE)
        return {"ok": True}

    @app.patch("/api/me")
    def patch_me(body: dict, user: User = Depends(current_user), s: Session = Depends(db)):
        """Свои настройки. Звук выключать могут разработчик, директор и администраторы — не банкетные менеджеры."""
        if "sound_off" in body:
            if user.role not in STAFF_ROLES:
                raise HTTPException(403, "Банкетным менеджерам звук не отключается")
            user.sound_off = bool(body["sound_off"])
        # уведомления на телефон: каждый выбирает себе сам — брони и/или новые заявки
        if "push_bookings" in body:
            user.push_bookings_off = not body["push_bookings"]
        if "push_leads" in body:
            user.push_leads_off = not body["push_leads"]
        # фото профиля: картинка, уменьшенная в браузере; "" — убрать
        if "avatar" in body:
            v = _str(body["avatar"])
            if v and (not v.startswith("data:image/") or len(v) > 400_000):
                raise HTTPException(422, "Фото не подходит: нужна картинка до 300 КБ")
            user.avatar = v or None
        s.flush()
        return {**user_out(user), "avatar": user.avatar or ""}

    @app.get("/api/me")
    def me(user: User = Depends(current_user)):
        return {**user_out(user), "avatar": user.avatar or ""}

    @app.post("/api/me/password")
    def change_password(body: dict, response: Response, user: User = Depends(current_user), s: Session = Depends(db)):
        if not auth.check_password(_str(body.get("old")), user.password_hash):
            raise HTTPException(422, "Старый пароль не подходит")
        new = _str(body.get("new"))
        if len(new) < 6:
            raise HTTPException(422, "Пароль от 6 символов")
        u = s.get(User, user.id)
        u.password_hash = auth.hash_password(new)
        response.set_cookie(auth.COOKIE, auth.make_token(u.id, u.password_hash), httponly=True, samesite="lax",
                            secure=get_settings().cookie_secure, max_age=auth.SESSION_DAYS * 86400)
        return {"ok": True}

    # --- справочники

    @app.get("/api/meta")
    def meta(user: User = Depends(current_user), s: Session = Depends(db)):
        at = now()
        sources = s.scalars(select(Source).order_by(Source.order, Source.id)).all()
        managers = s.scalars(select(User).where(User.role.in_(MANAGER_ROLES)).order_by(User.name)).all()
        on_shift = shifts_now(s, at)
        return {
            "now": at.isoformat(),
            "statuses": STATUSES, "packages": PACKAGES, "refusal_reasons": REFUSAL_REASONS, "nontarget_reasons": NONTARGET_REASONS,
            "contact_channels": CONTACT_CHANNELS, "flags": FLAGS, "flag_order": FLAG_ORDER,
            "action_kinds": ACTION_KINDS, "action_results": ACTION_RESULTS,
            "booking_times": [{"group": g, "times": t} for g, t in BOOKING_TIMES],
            "rooms": ROOMS, "shows": SHOWS, "prepaid_presets": PREPAID_PRESETS, "prices": PRICES, "tariff_days": {d.isoformat(): k for d, k in booking.TARIFFS.items()}, "sites": SITE_LABELS, "site_urls": SITE_URLS,
            "employees": [{"id": x.id, "name": x.name, "active": x.active}
                          for x in s.scalars(select(Employee).order_by(Employee.name))],
            "sources": [{"id": x.id, "group": x.group, "name": x.name, "active": x.active} for x in sources],
            "managers": [{"id": m.id, "name": m.name, "color": m.color, "active": m.active} for m in managers],
            "on_shift": [{"manager_id": sh.manager_id, "name": sh.manager.name} for sh in on_shift],
            "shift_change": f"{get_settings().shift_change_hour:02d}:00",
            # акции: идут сейчас — в окошке карточки; все известные — чтобы у старой заявки была видна её акция
            "promos": promos.active(at.date()), "promos_all": promos.all_promos(),
        }

    # --- заявки

    @app.get("/api/leads")
    def list_leads(
        request: Request,
        manager_id: int | None = None,
        source_id: int | None = None,
        flag: str | None = None,
        status: str | None = None,
        q: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        limit: int = 500,
        user: User = Depends(current_user),
        s: Session = Depends(db),
    ):
        at = now()
        handover(s, at)                       # необработанные новые с прошлой смены — сегодняшнему менеджеру
        query = select(Lead).order_by(Lead.created_at.desc())
        if user.role in MANAGER_ROLES:
            # своё + чужие повторные, пока я на смене: клиент написал ещё раз — его видит и менеджер смены
            query = query.where(or_(Lead.manager_id == user.id, AGAIN_SQL) if on_shift_today(s, user) else Lead.manager_id == user.id)
        elif manager_id:
            query = query.where(Lead.manager_id == manager_id)
        if status:
            query = query.where(Lead.status == status)
        else:
            query = query.where(Lead.status != DELETED_STATUS)   # удалённые — только в фильтре «Удалённые»
        query = by_source(query, source_id)
        if q:
            like = f"%{q.strip()}%"
            digits = normalize_phone(q) or "".join(ch for ch in q if ch.isdigit())
            conds = [Lead.name.ilike(like), Lead.admin_comment.ilike(like), Lead.manager_comment.ilike(like)]
            if len(digits) >= 4:
                conds.append(Lead.phone_norm.contains(digits[-10:]))
            # по номеру заявки: «441», «№441», «#441» (Андрей 20.12.2026) — это сквозной номер, он же в шапке карточки
            num = q.strip().lstrip("№#").strip()
            if num.isdigit() and len(num) <= 6:
                conds.append(Lead.id == int(num))
            query = query.where(or_(*conds))
        df, dt = (None, None) if q else (parse_date(date_from), parse_date(date_to))   # поиск — по всем датам
        if df:
            query = query.where(Lead.created_at >= datetime.combine(df, datetime.min.time()))
        if dt:
            query = query.where(Lead.created_at < datetime.combine(dt + timedelta(days=1), datetime.min.time()))
        leads = list(s.scalars(query).all())
        # «Жёлтые» заявки поднимаются в смену своего менеджера: в день его смены они видны
        # в таблице группой «Перенесено на смену», даже если фильтр дат их не захватывает.
        today = shift_day(at)
        on_shift = set(s.scalars(select(Shift.manager_id).where(Shift.day == today)))
        carry_q = select(Lead).where(Lead.status.in_(WAITING_STATUSES), Lead.manager_id.in_(on_shift))
        if user.role in MANAGER_ROLES:
            carry_q = carry_q.where(Lead.manager_id == user.id)
        elif manager_id:
            carry_q = carry_q.where(Lead.manager_id == manager_id)
        if not (status or q) and on_shift:
            seen = {l.id for l in leads}
            leads += [l for l in s.scalars(carry_q) if l.id not in seen]
        rows = []
        for l in leads:
            r = lead_out(l, at)
            r["carry"] = l.status in WAITING_STATUSES and l.manager_id in on_shift and shift_day(l.created_at) < today
            # мигает только в день смены своего менеджера
            r["stale"] = r["stale"] and l.manager_id in on_shift
            rows.append(r)
        counters = Counter(r["flag"] for r in rows if r["flag"])
        if flag:
            rows = [r for r in rows if r["flag"] == flag]
        return {"now": at.isoformat(), "counters": {f: counters.get(f, 0) for f in FLAG_ORDER},
                "total": len(rows), "leads": rows[:limit]}

    @app.get("/api/leads/check-phone")
    def check_phone(phone: str, user: User = Depends(current_user), s: Session = Depends(db)):
        norm = normalize_phone(phone)
        at = now()
        a = pick_manager(s, at, norm)
        mgr = s.get(User, a.manager_id) if a.manager_id else None
        recent = find_recent(s, norm, at) if norm else None
        return {"phone_norm": norm, "valid": bool(norm), "formatted": format_phone(norm),
                "duplicates": duplicates(s, norm),
                "merge_into": {"id": recent.id, "day_no": recent.day_no, "created_at": recent.created_at.isoformat(),
                               "manager": recent.manager.name if recent.manager else ""} if recent else None,
                "suggested": {"manager_id": a.manager_id, "manager": mgr.name if mgr else "", "late": a.late, "reason": a.reason}}

    @app.post("/api/leads")
    def new_lead(body: dict, user: User = Depends(current_user), s: Session = Depends(db)):
        at = now()
        # администратор обязан указать, кто из сотрудников оставил заявку (если список сотрудников заведён)
        emp = s.get(Employee, _int(body.get("employee_id")) or 0)
        if body.get("employee_id") and (not emp or not emp.active):
            raise HTTPException(422, "Сотрудник не найден")
        if user.role == "admin" and not emp and s.scalar(select(Employee).where(Employee.active)):
            raise HTTPException(422, "Выберите, кто оставил заявку")
        # тот же клиент за последние 24 часа — дополняем его заявку, новую строку не заводим
        recent = find_recent(s, normalize_phone(_str(body.get("phone"))), at)
        if recent and can_see(user, recent):
            merge_into(s, recent, body, "manual", at)
            if emp and not recent.employee_id:
                recent.employee_id = emp.id
            if has_excursion(_str(body.get("admin_comment"))):
                add_tag(recent, EXCURSION_TAG)
            s.flush()
            tg_booking.sync(recent)
            return {"lead": lead_out(recent, at), "merged": True,
                    "assignment": {"manager_id": recent.manager_id, "late": recent.late, "reason": "merged"}}
        lead, res = create_lead(s, body, user, "manual", at)
        lead.employee_id = emp.id if emp else None
        if has_excursion(_str(body.get("admin_comment"))):
            add_tag(lead, EXCURSION_TAG)
        s.commit()                       # поток бота запишет id сообщения в уже сохранённую заявку
        tg_booking.manual(lead, user, emp)
        push.lead(lead, author_id=user.id)
        tg_booking.sync(lead)
        return {"lead": lead_out(lead, at), "assignment": res}

    @app.get("/api/leads/{lead_id}")
    def get_lead(lead_id: int, user: User = Depends(current_user), s: Session = Depends(db)):
        lead = s.get(Lead, lead_id)
        if not lead or not can_see(user, lead):
            raise HTTPException(404, "Заявка не найдена")
        at = now()
        resolve_next_shift(lead)
        events = s.scalars(select(LeadEvent).where(LeadEvent.lead_id == lead_id).order_by(LeadEvent.at, LeadEvent.id)).all()
        nxt = s.scalar(select(Shift.day).where(Shift.manager_id == lead.manager_id, Shift.day > shift_day(at)).order_by(Shift.day)) \
            if lead.manager_id else None
        return {"lead": lead_out(lead, at), "duplicates": duplicates(s, lead.phone_norm, exclude=lead.id),
                "next_shift": nxt.isoformat() if nxt else None,   # следующая смена менеджера заявки — для «Следующего контакта»
                "history": [{"at": e.at.isoformat(), "user": e.user.name if e.user else "система", "field": e.field,
                             "old": e.old, "new": e.new} for e in events]}

    @app.get("/api/board")
    def board(manager_id: int | None = None, status: str | None = None, date_from: str | None = None,
              date_to: str | None = None, source_id: int | None = None,
              user: User = Depends(current_user), s: Session = Depends(db)):
        """Доска заявок (и таблица — те же данные). Рабочие колонки — «Новые», «Нужно действие», «Ждём клиента» —
        и лист ожидания видны всегда, период на них не действует: заявка уходит из них только в бронь,
        в закрытые или в лист ожидания (Андрей, 02.12.2026). Период — только для «Брони» и «Закрыты»."""
        at = now()
        handover(s, at)
        resolve_all_next_shift(s)        # появилось расписание — «Следующая смена» встаёт на день смены
        done = CLOSED_STATUSES | {BOOKED_STATUS}
        df, dt = parse_date(date_from), parse_date(date_to)
        lo = datetime.combine(df, datetime.min.time()) if df else datetime.min
        hi = datetime.combine(dt + timedelta(days=1), datetime.min.time()) if dt else datetime.max
        # оплаченные брони — все: недозаполненные висят в «Нужно действие» за любое время
        query = select(Lead).where(or_(Lead.status.notin_(done), Lead.status == BOOKED_STATUS,
                                       (Lead.created_at >= lo) & (Lead.created_at < hi),
                                       (Lead.status_at >= lo) & (Lead.status_at < hi)))
        query = query.where(Lead.status == status) if status else query.where(Lead.status != DELETED_STATUS)
        query = by_source(query, source_id)
        if user.role in MANAGER_ROLES:
            # своё + чужие повторные, пока я на смене: клиент написал ещё раз — его видит и менеджер смены
            query = query.where(or_(Lead.manager_id == user.id, AGAIN_SQL) if on_shift_today(s, user) else Lead.manager_id == user.id)
        elif manager_id:
            query = query.where(Lead.manager_id == manager_id)
        rows = [lead_out(l, at) for l in s.scalars(query.order_by(Lead.created_at))]
        # «Ждём клиента» и «Закрыты» — по дню последнего изменения (нет его — по дню заявки);
        def in_days(day: str | None) -> bool:
            return bool(day) and (not df or day[:10] >= df.isoformat()) and (not dt or day[:10] <= dt.isoformat())

        def in_period(r):
            # оплаченная бронь — только в дне (месяце) оплаты, «Дата предоплаты»: оплатили 29.11 — бронь в ноябре,
            # не в декабре, даже если праздник в декабре; правки её не двигают (Андрей, 01.12)
            if r["status"] == BOOKED_STATUS and r.get("prepaid_at"):
                return in_days(r["prepaid_at"])
            return lo.isoformat() <= (r["status_at"] or r["created_at"]) < hi.isoformat()
        for r in rows:
            r["in_period"] = in_period(r)      # для «Брони» и «Закрыты»: бронь в выбранном периоде (по дате предоплаты)
        return {"now": at.isoformat(), "leads": [r for r in rows if r["group"] in ("new", "act", "wait", "later") or r["waitlist"] or r["in_period"]]}

    @app.post("/api/leads/{lead_id}/action")
    def lead_action(lead_id: int, body: dict, user: User = Depends(current_user), s: Session = Depends(db)):
        """Менеджер отметил, что сделал с клиентом: позвонил или написал, и что получилось."""
        lead = s.get(Lead, lead_id)
        if not lead or not can_see(user, lead):
            raise HTTPException(404, "Заявка не найдена")
        if not can_manage(user, lead) and not shift_viewer(user, lead):
            raise HTTPException(403, "Действие отмечает менеджер заявки")
        kind, result = _str(body.get("kind")), _str(body.get("result"))
        if kind not in ACTION_KINDS or result not in ACTION_RESULTS:
            raise HTTPException(422, "Выберите действие и что получилось")
        at = now()
        # новая заявка, написали/позвонили, а клиент ещё не ответил — статус «написали, ждём ответа»
        if lead.status == "новая" and result in ("waiting", "noanswer") and can_manage(user, lead):
            apply_changes(s, lead, {"status": FIRST_TOUCH}, user, at)
        lead.last_action_at, lead.last_action_kind, lead.last_action_result = at, kind, result
        lead.actions_count = (lead.actions_count or 0) + 1
        lead.touched_at = at
        if lead.taken_at is None:
            lead.taken_at = at
        s.add(LeadEvent(lead_id=lead.id, user_id=user.id, field="action", old=kind, new=result, at=at))
        s.flush()
        return {"lead": lead_out(lead, at)}

    @app.post("/api/leads/{lead_id}/view")
    def lead_view(lead_id: int, body: dict, user: User = Depends(current_user), s: Session = Depends(db)):
        """Сколько времени карточка была открыта — пишется в историю заявки."""
        lead = s.get(Lead, lead_id)
        if not lead or not can_see(user, lead):
            raise HTTPException(404, "Заявка не найдена")
        sec = min(_int(body.get("seconds")) or 0, 4 * 3600)
        if sec >= 5:
            s.add(LeadEvent(lead_id=lead.id, user_id=user.id, field="viewed", new=str(sec), at=now()))
        return {"ok": True}

    @app.patch("/api/leads/{lead_id}")
    def patch_lead(lead_id: int, body: dict, user: User = Depends(current_user), s: Session = Depends(db)):
        lead = s.get(Lead, lead_id)
        if not lead or not can_see(user, lead):
            raise HTTPException(404, "Заявка не найдена")
        viewer = shift_viewer(user, lead)
        auto_touch = (lead.status == "новая" and "status" not in body and "prepaid_amount" not in body
                      and first_touch_text(_str(body.get("manager_comment"))))
        if not can_manage(user, lead) and set(body) - ({"manager_comment"} if viewer else {"admin_comment"}):
            raise HTTPException(403, "В чужой заявке можно только написать комментарий")
        at = now()
        if paid_day_locked(user, lead, at) and "prepaid_at" in body:
            new_day = parse_date(_str(body.get("prepaid_at")))
            if new_day and new_day != lead.prepaid_at:
                # попытка перенести оплату прошедшего дня — не даём и показываем руководителю в «Сводке»
                s.add(LeadEvent(lead_id=lead.id, user_id=user.id, field=PAID_DAY_ATTEMPT,
                                old=lead.prepaid_at.isoformat(), new=new_day.isoformat(), at=at))
                s.commit()
                raise HTTPException(403, f"Дата оплаты {lead.prepaid_at:%d.%m} уже прошла — изменить её может только руководитель")
            body = {k: v for k, v in body.items() if k != "prepaid_at"}   # сняли сумму или статус — день оплаты остаётся
        body = booked_cancel_guard(s, user, lead, body, at)
        paid_twin_check(s, lead, body, at)
        body = {k: v for k, v in body.items() if k != "confirm_duplicate"}
        touched = lead.touched_at
        changed = apply_changes(s, lead, body, user, at)
        if "prepaid_at" in changed:
            lead.prepaid_set_at = at if lead.prepaid_at else None
        if viewer:
            lead.touched_at = touched
        if auto_touch and "manager_comment" in changed and can_manage(user, lead) and lead.status == "новая":
            changed += apply_changes(s, lead, {"status": FIRST_TOUCH}, user, at)   # «написала в тг, не читает» → голубь        # комментарий менеджера смены не снимает «клиент написал ещё раз» — снимает отмеченное действие
        if "manager_id" in changed:
            lead.taken_at = None
            lead.late = False
        # в Telegram — не на каждое нажатие (поставили 5 000 и сразу сняли — ничего не уйдёт),
        # а когда карточку закрыли (POST …/tg-flush) или через 3 минуты после последней правки
        if changed:
            lead.tg_dirty_at = at
        s.flush()
        return {"lead": lead_out(lead, at), "changed": changed}

    @app.post("/api/leads/{lead_id}/tg-flush")
    def tg_flush(lead_id: int, user: User = Depends(current_user), s: Session = Depends(db)):
        """Карточку закрыли — отправить в Telegram итог по брони, если он поменялся."""
        lead = s.get(Lead, lead_id)
        if not lead or not can_see(user, lead):
            raise HTTPException(404, "Заявка не найдена")
        if lead.tg_dirty_at:
            tg_booking.sync(lead)
            lead.tg_dirty_at = None
        return {"ok": True}

    # --- удаление заявки (тестовой, дубля): статус «удалена», прежний статус — в истории; можно вернуть

    @app.post("/api/leads/{lead_id}/delete")
    def delete_lead(lead_id: int, user: User = Depends(owner), s: Session = Depends(db)):
        lead = s.get(Lead, lead_id)
        if not lead:
            raise HTTPException(404, "Заявка не найдена")
        if lead.status == DELETED_STATUS:
            raise HTTPException(422, "Заявка уже удалена")
        at = now()
        s.add(LeadEvent(lead_id=lead.id, user_id=user.id, field="lead_deleted", old=lead.status, new=DELETED_STATUS, at=at))
        lead.status = DELETED_STATUS
        s.flush()
        tg_booking.sync(lead)
        return {"lead": lead_out(lead, at)}

    @app.post("/api/leads/{lead_id}/restore")
    def restore_lead(lead_id: int, user: User = Depends(owner), s: Session = Depends(db)):
        lead = s.get(Lead, lead_id)
        if not lead or lead.status != DELETED_STATUS:
            raise HTTPException(404, "Удалённая заявка не найдена")
        ev = s.scalars(select(LeadEvent).where(LeadEvent.lead_id == lead.id, LeadEvent.field == "lead_deleted")
                       .order_by(LeadEvent.at.desc(), LeadEvent.id.desc())).first()
        at = now()
        lead.status = ev.old if ev and ev.old in STATUSES else "новая"
        s.add(LeadEvent(lead_id=lead.id, user_id=user.id, field="lead_restored", old=DELETED_STATUS, new=lead.status, at=at))
        s.flush()
        tg_booking.sync(lead)
        return {"lead": lead_out(lead, at)}

    # --- удаление брони с возможностью вернуть
    # Бронь (дата, время, комната) снимается с заявки, а её прежние значения пишутся в историю
    # событием booking_deleted. Возврат — событие booking_restored со ссылкой на удаление.

    BOOKING_SLOT = ("booking_date", "booking_time", "booking_room", "booking_hours", "booking_room_hours", "booking_room_packages",
                    "extra_before", "extra_after")

    @app.post("/api/leads/{lead_id}/booking/delete")
    def delete_booking(lead_id: int, user: User = Depends(current_user), s: Session = Depends(db)):
        lead = s.get(Lead, lead_id)
        if not lead or not can_see(user, lead):
            raise HTTPException(404, "Заявка не найдена")
        if not can_manage(user, lead):
            raise HTTPException(403, "Чужую бронь может снять только её менеджер")
        if not (lead.booking_date or lead.booking_time or lead.booking_room):
            raise HTTPException(422, "У заявки нет брони")
        if lead.status == BOOKED_STATUS and user.role not in TOP_ROLES:   # оплаченная — только отменой праздника (с возвратом или без)
            raise HTTPException(409, {"code": CANCEL_CODE, "lead_id": lead.id,
                                      "text": "Это оплаченная бронь. Снять её можно только отменой праздника: с возвратом предоплаты или без"})
        at = now()
        release_booking(s, lead, user, at)
        lead.touched_at = at
        s.flush()
        tg_booking.sync(lead)
        return {"lead": lead_out(lead, at)}

    @app.post("/api/leads/{lead_id}/free")
    def free_booking(lead_id: int, body: dict, user: User = Depends(current_user), s: Session = Depends(db)):
        """Бесплатная бронь (свои, блогеры, бартер) — только разработчик и директор. Время в журнале держится как
        у оплаченной, но заявка не считается в сводке, зарплате и статистике."""
        if user.role not in TOP_ROLES:
            raise HTTPException(403, "Отметить бронь бесплатной может только директор")
        lead = s.get(Lead, lead_id)
        if not lead or not can_see(user, lead):
            raise HTTPException(404, "Заявка не найдена")
        on, at = bool(body.get("on")), now()
        if bool(lead.free) != on:
            s.add(LeadEvent(lead_id=lead.id, user_id=user.id, field="free", old="да" if lead.free else "", new="да" if on else "", at=at))
            lead.free, lead.updated_at = on, at
        s.flush()
        tg_booking.sync(lead)
        return {"lead": lead_out(lead, at)}

    @app.post("/api/leads/{lead_id}/cancel")
    def cancel_booking(lead_id: int, body: dict, user: User = Depends(current_user), s: Session = Depends(db)):
        """Отмена праздника — менеджер своей брони, директор, разработчик (Андрей 27.12.2026: окно должно выскакивать
        и у банкетного менеджера). keep: предоплата остаётся у нас (бронь засчитывается менеджеру, без пакета);
        refund: предоплату вернули (бронь не засчитывается). Время в журнале освобождается. Кто отменил — в истории,
        все отмены — в «Сводке» у руководителя."""
        kind = _str(body.get("kind"))
        if kind not in ("keep", "refund"):
            raise HTTPException(422, "Выберите: с возвратом предоплаты или без")
        lead = s.get(Lead, lead_id)
        if not lead or not can_see(user, lead):
            raise HTTPException(404, "Заявка не найдена")
        if user.role not in TOP_ROLES and not can_manage(user, lead):
            raise HTTPException(403, "Отменить бронь может её менеджер или директор")
        if lead.status != BOOKED_STATUS:
            raise HTTPException(422, "Отменить можно только оплаченную бронь")
        at = now()
        was = {"booking_date": lead.booking_date.isoformat() if lead.booking_date else "", "booking_time": lead.booking_time,
               "booking_room": lead.booking_room, "booking_room_packages": lead.booking_room_packages or "", "kind": kind}
        s.add(LeadEvent(lead_id=lead.id, user_id=user.id, field="booking_cancelled", old=json.dumps(was, ensure_ascii=False),
                        new="без возврата" if kind == "keep" else "с возвратом", at=at))
        release_booking(s, lead, user, at)
        apply_changes(s, lead, {"status": "отказ", "refusal_reason": "отменили праздник",
                                "refusal_note": "предоплата остаётся у нас" if kind == "keep" else "предоплату вернули"}, user, at)
        lead.cancel_kind, lead.cancelled_at, lead.touched_at = kind, at, at
        s.flush()
        tg_booking.sync(lead)
        return {"lead": lead_out(lead, at)}

    def _deleted_events(s: Session, user: User) -> list[LeadEvent]:
        restored = {e.new for e in s.scalars(select(LeadEvent).where(LeadEvent.field == "booking_restored"))}
        q = select(LeadEvent).where(LeadEvent.field == "booking_deleted").order_by(LeadEvent.at.desc(), LeadEvent.id.desc())
        out = []
        for e in s.scalars(q.limit(500)):
            lead = s.get(Lead, e.lead_id)
            if str(e.id) not in restored and lead and can_see(user, lead):
                out.append(e)
        return out

    @app.get("/api/bookings/deleted")
    def deleted_bookings(user: User = Depends(current_user), s: Session = Depends(db)):
        out = []
        for e in _deleted_events(s, user)[:200]:
            lead, b = s.get(Lead, e.lead_id), json.loads(e.old or "{}")
            out.append({"event_id": e.id, "lead_id": lead.id, "deleted_at": e.at.isoformat(),
                        "deleted_by": e.user.name if e.user else "", **b, "name": lead.name,
                        "phone": format_phone(lead.phone_norm) or lead.phone, "package": lead.package,
                        "manager": lead.manager.name if lead.manager else "", "status": lead.status,
                        "has_booking": bool(lead.booking_date)})
        return out

    @app.post("/api/bookings/deleted/{event_id}/restore")
    def restore_booking(event_id: int, force: bool = False, user: User = Depends(current_user), s: Session = Depends(db)):
        e = s.get(LeadEvent, event_id)
        if not e or e.field != "booking_deleted" or e not in _deleted_events(s, user):
            raise HTTPException(404, "Удалённая бронь не найдена")
        lead, b = s.get(Lead, e.lead_id), json.loads(e.old or "{}")
        if not can_manage(user, lead):
            raise HTTPException(403, "Чужую бронь может вернуть только её менеджер")
        if lead.booking_date:
            raise HTTPException(409, "У заявки уже стоит другая бронь — сначала удалите её")
        day, start = parse_date(b.get("booking_date")), booking.parse_hm(b.get("booking_time", ""))
        if day and start is not None and booking.rooms_of(b.get("booking_room")):
            rooms = booking.rooms_of(b["booking_room"])
            mins = {r: h * 60 for r, h in json.loads(_room_hours(b.get("booking_room_hours")) or "{}").items()}
            warns = booking.check_rooms(booking.day_bookings(s, day, lead.id), day, rooms, start,
                                        {r: mins.get(r, (b.get("booking_hours") or 3) * 60) for r in rooms},
                                        before=b.get("extra_before") or 0, after=b.get("extra_after") or 0)
            if any(w["level"] == "red" for w in warns) and not force:
                return JSONResponse({"conflict": True, "warnings": warns}, status_code=409)
        at = now()
        apply_changes(s, lead, {k: b.get(k, 3 if k == "booking_hours" else 0 if k.startswith("extra_") else "") for k in BOOKING_SLOT}, user, at)
        s.add(LeadEvent(lead_id=lead.id, user_id=user.id, field="booking_restored", new=str(e.id), at=at))
        s.flush()
        tg_booking.sync(lead)
        return {"lead": lead_out(lead, at)}

    @app.post("/api/leads/{lead_id}/take")
    def take_lead(lead_id: int, user: User = Depends(current_user), s: Session = Depends(db)):
        lead = s.get(Lead, lead_id)
        if not lead or not can_see(user, lead):
            raise HTTPException(404, "Заявка не найдена")
        at = now()
        if lead.taken_at is None and can_manage(user, lead):
            lead.taken_at = at
            lead.touched_at = at
            if lead.manager_id is None and user.role in MANAGER_ROLES:
                lead.manager_id = user.id
            s.add(LeadEvent(lead_id=lead.id, user_id=user.id, field="taken", new=at.isoformat(), at=at))
        return {"lead": lead_out(lead, at)}

    @app.get("/api/notifications")
    def notifications(since: str, user: User = Depends(current_user), s: Session = Depends(db)):
        """Для уведомлений в браузере: новые заявки и подошедшие контакты с момента since."""
        at = now()
        since_dt = parse_dt(since) or at - timedelta(minutes=1)
        mine = Lead.manager_id == user.id
        new_q = select(Lead).where(Lead.created_at > since_dt, Lead.created_at <= at)
        again_q = select(Lead).where(Lead.bumped_at > since_dt, Lead.bumped_at <= at)
        waiting_q = select(Lead).where(Lead.status == "новая", Lead.taken_at.is_(None),
                                       Lead.created_at <= at - timedelta(minutes=get_settings().new_lead_alert_minutes))
        alert_min = get_settings().new_lead_alert_minutes     # ночью сирены нет: считаем только рабочие минуты 10:00–22:00
        due_q = select(Lead).where(Lead.next_contact_at > since_dt, Lead.next_contact_at <= at)
        if user.role in MANAGER_ROLES:
            new_q, due_q, waiting_q = new_q.where(mine), due_q.where(mine), waiting_q.where(mine)
            again_q = again_q.where(mine | AGAIN_SQL) if on_shift_today(s, user) else again_q.where(mine)
        else:
            due_q = due_q.where(mine)
        return {"now": at.isoformat(),
                "new": [lead_out(l, at) for l in s.scalars(new_q)],
                "due": [lead_out(l, at) for l in s.scalars(due_q)],
                "again": [lead_out(l, at) for l in s.scalars(again_q)],
                # новые заявки, которые не взяли дольше порога: у менеджера звучит сирена, пока не возьмёт
                "waiting": [{"id": l.id, "name": l.name, "phone": format_phone(l.phone_norm) or l.phone,
                             "manager": l.manager.name if l.manager else "",
                             "minutes": work_minutes(l.created_at, at)}
                            for l in s.scalars(waiting_q) if work_minutes(l.created_at, at) >= alert_min]}

    # --- журнал записи (брони комнат)

    def _booking_out(l: Lead, user: User, room: str) -> dict:
        start, minutes = booking.parse_hm(l.booking_time), booking.room_hours(l).get(room, 3) * 60
        out = {"id": l.id, "room": room, "rooms": booking.rooms_of(l.booking_room), "minutes": minutes,
               "start": booking.hm(start), "end": booking.hm(start + minutes),
               "before": l.extra_before or 0, "after": l.extra_after or 0,
               "package": booking.room_packages(l).get(room) or l.package, "status": l.status, "manager": l.manager.name if l.manager else "",
               "paid": booking.is_paid(l), "hold": booking.hold(l), "own": can_see(user, l)}
        if out["own"]:  # чужие брони менеджер видит только как «занято»
            out.update({"name": l.name, "phone": format_phone(l.phone_norm) or l.phone, "child_age": l.child_age,
                        "kids": l.kids, "adults": l.adults, "show": l.booking_show, "prepaid_amount": l.prepaid_amount})
        return out

    @app.get("/api/journal")
    def journal(date: str, exclude_id: int | None = None, user: User = Depends(current_user), s: Session = Depends(db)):
        """exclude_id — заявка, бронь которой сейчас выбирают в журнале: её сохранённую бронь не показываем."""
        day = parse_date(date)
        leads = sorted((l for l in booking.day_leads(s, day) if l.id != exclude_id), key=lambda l: booking.parse_hm(l.booking_time))
        bookings = booking.day_bookings(s, day, exclude_id)
        return {"date": day.isoformat(), "weekend": booking.is_weekend(day), "rooms": ROOMS,
                "bookings": [_booking_out(l, user, r) for l in leads for r in booking.rooms_of(l.booking_room)],
                "slots": {r: booking.slots(bookings, day, r) for r in ROOMS},
                "party_minutes": booking.PARTY, "cleaning_minutes": booking.CLEANING, "gap_minutes": booking.ROOM_GAP}

    @app.get("/api/journal/month")
    def journal_month(month: str, user: User = Depends(current_user), s: Session = Depends(db)):
        """Сколько броней в каждый день месяца — точки в календаре журнала."""
        first = parse_date(month + "-01")
        last = (first.replace(day=28) + timedelta(days=4)).replace(day=1)
        q = select(Lead.booking_date, Lead.booking_time).where(Lead.booking_date >= first, Lead.booking_date < last,
                                                              Lead.booking_room != "", Lead.status.not_in(CLOSED_STATUSES))
        days = Counter(d.isoformat() for d, t in s.execute(q) if booking.parse_hm(t) is not None)
        return {"month": first.strftime("%Y-%m"), "days": dict(days)}

    @app.get("/api/bookings/check")
    def booking_check(date: str, room: str, time: str, exclude_id: int | None = None, hours: str = "3",
                      before: int | None = None, after: int | None = None,
                      user: User = Depends(current_user), s: Session = Depends(db)):
        """Предупреждения для брони: комната занята, мало перерыва, старты близко, ломает сетку выходного.
        room — одна комната или несколько через «+»."""
        day, start, rooms = parse_date(date), booking.parse_hm(time), booking.rooms_of(room)
        if not day or not rooms or start is None:
            return {"warnings": []}
        own = s.get(Lead, exclude_id) if exclude_id else None    # доп. время — из самой заявки, если не передали
        b4 = before if before is not None else (own.extra_before or 0) if own else 0
        aft = after if after is not None else (own.extra_after or 0) if own else 0
        return {"warnings": booking.check_rooms(booking.day_bookings(s, day, exclude_id), day, rooms, start, _hours_param(hours, rooms),
                                                before=b4, after=aft)}

    @app.get("/api/bookings/slots")
    def booking_slots(date: str, room: str, exclude_id: int | None = None, hours: int = 3,
                      user: User = Depends(current_user), s: Session = Depends(db)):
        day = parse_date(date)
        if not day or room not in ROOMS:
            return {"slots": []}
        return {"slots": booking.slots(booking.day_bookings(s, day, exclude_id), day, room, max(3, hours) * 60)}

    @app.get("/api/bookings/free")
    def booking_free(date: str, exclude_id: int | None = None, user: User = Depends(current_user), s: Session = Depends(db)):
        """Свободные 3-часовые слоты дня по комнатам — те же «+ 10:00», что журнал подсказывает (быстрая бронь из карточки)."""
        day = parse_date(date)
        if not day:
            return {"rooms": {}}
        books = booking.day_bookings(s, day, exclude_id)
        return {"rooms": {r: [x["time"] for x in booking.slots(books, day, r) if x["hint"]] for r in ROOMS}}

    # --- менеджеры и пользователи

    @app.get("/api/users")
    def list_users(user: User = Depends(owner), s: Session = Depends(db)):
        return [user_out(u) for u in s.scalars(select(User).order_by(User.role, User.name))]

    @app.post("/api/users")
    def add_user(body: dict, user: User = Depends(owner), s: Session = Depends(db)):
        login_ = _str(body.get("login")).lower()
        role = _str(body.get("role")) or "manager"
        if role not in ROLES:
            raise HTTPException(422, "Роль: owner, admin или manager")
        if role in TOP_ROLES and user.role not in TOP_ROLES:
            raise HTTPException(403, "Владельца может добавить только владелец")
        if not login_ or not _str(body.get("name")):
            raise HTTPException(422, "Нужны логин и имя")
        if len(_str(body.get("password"))) < 6:
            raise HTTPException(422, "Пароль от 6 символов")
        if s.scalar(select(User).where(User.login == login_)):
            raise HTTPException(422, "Такой логин уже есть")
        u = User(login=login_, name=_str(body["name"]), role=role, password_hash=auth.hash_password(_str(body["password"])),
                 phone=_str(body.get("phone")), telegram=_str(body.get("telegram")), color=_str(body.get("color")) or "#4f7cff",
                 ats_login=_str(body.get("ats_login"))[:64])
        s.add(u)
        s.flush()
        return user_out(u)

    @app.patch("/api/users/{user_id}")
    def edit_user(user_id: int, body: dict, user: User = Depends(owner), s: Session = Depends(db)):
        u = s.get(User, user_id)
        if not u:
            raise HTTPException(404, "Не найден")
        if u.role in TOP_ROLES and user.role not in TOP_ROLES:
            raise HTTPException(403, "Владельца может менять только владелец")
        for f in ("name", "phone", "telegram", "color", "ats_login"):
            if f in body:
                setattr(u, f, _str(body[f])[:64] if f == "ats_login" else _str(body[f]))
        if "ats_login" in body:
            telephony.relink_manager(s, u)
        if "allow_table" in body:
            if user.role != "owner":
                raise HTTPException(403, "Таблицу разрешает только разработчик")
            if u.role == "owner":
                u.hide_table = not body["allow_table"]
            else:
                u.allow_table = bool(body["allow_table"])
        if "active" in body:
            if u.id == user.id and not body["active"]:
                raise HTTPException(422, "Нельзя отключить себя")
            u.active = bool(body["active"])
        if "role" in body:
            role = _str(body["role"])
            # Роли у существующих сотрудников меняет только разработчик
            if user.role != "owner":
                raise HTTPException(403, "Роль может менять только разработчик")
            if u.id == user.id and role != u.role:
                raise HTTPException(422, "Свою роль поменять нельзя")
            if role not in ROLES:
                raise HTTPException(422, "Нельзя поставить такую роль")
            u.role = role
        if _str(body.get("password")):
            if len(_str(body["password"])) < 6:
                raise HTTPException(422, "Пароль от 6 символов")
            u.password_hash = auth.hash_password(_str(body["password"]))
        return user_out(u)

    # --- расписание

    @app.get("/api/shifts")
    def list_shifts(month: str | None = None, user: User = Depends(current_user), s: Session = Depends(db)):
        at = now()
        first = parse_date((month or at.strftime("%Y-%m")) + "-01")
        last = (first.replace(day=28) + timedelta(days=4)).replace(day=1)
        # с запасом в неделю: в календаре видны и правятся дни соседних месяцев в первой и последней неделе
        rows = s.scalars(select(Shift).where(Shift.day >= first - timedelta(days=7), Shift.day < last + timedelta(days=7))
                         .order_by(Shift.day, Shift.start)).all()
        return [{"id": r.id, "day": r.day.isoformat(), "manager_id": r.manager_id, "manager": r.manager.name,
                 "color": r.manager.color, "start": r.start, "end": r.end} for r in rows]

    def check_past(user: User, days) -> None:
        """Прошедшие дни меняют только директор и разработчик — чтобы не путать, кто был на смене."""
        if user.role not in TOP_ROLES and any(d < now().date() for d in days):
            raise HTTPException(403, "Прошедшие дни меняют только директор и разработчик")

    def set_shift(s: Session, day, mid: int) -> None:
        """На смене один менеджер: ставим нового — прежний с этого дня снимается."""
        for old in s.scalars(select(Shift).where(Shift.day == day, Shift.manager_id != mid)).all():
            s.delete(old)
        if not s.scalar(select(Shift).where(Shift.day == day, Shift.manager_id == mid)):
            s.add(Shift(day=day, manager_id=mid))

    @app.put("/api/shifts")
    def put_shift(body: dict, user: User = Depends(scheduler), s: Session = Depends(db)):
        day = parse_date(body.get("day"))
        mid = _int(body.get("manager_id"))
        m = s.get(User, mid) if mid else None
        if not day or not m or m.role not in MANAGER_ROLES:
            raise HTTPException(422, "Нужны день и менеджер")
        check_past(user, [day])
        set_shift(s, day, mid)
        s.flush()
        return {"id": s.scalar(select(Shift.id).where(Shift.day == day, Shift.manager_id == mid))}

    @app.post("/api/shifts/bulk")
    def bulk_shifts(body: dict, user: User = Depends(scheduler), s: Session = Depends(db)):
        """Поставить (on=true) или снять (on=false) менеджера сразу на несколько дней."""
        mid = _int(body.get("manager_id"))
        m = s.get(User, mid) if mid else None
        days = [parse_date(d) for d in (body.get("days") or [])]
        if not m or m.role not in MANAGER_ROLES or not days or None in days or len(days) > 62:
            raise HTTPException(422, "Нужны менеджер и дни")
        on = bool(body.get("on", True))
        check_past(user, days)
        changed = 0
        for day in sorted(set(days)):
            sh = s.scalar(select(Shift).where(Shift.day == day, Shift.manager_id == mid))
            if on and not sh:
                set_shift(s, day, mid)
                changed += 1
            elif not on and sh:
                s.delete(sh)
                changed += 1
        return {"changed": changed}

    @app.delete("/api/shifts/{shift_id}")
    def delete_shift(shift_id: int, user: User = Depends(scheduler), s: Session = Depends(db)):
        sh = s.get(Shift, shift_id)
        if sh:
            check_past(user, [sh.day])
            s.delete(sh)
        return {"ok": True}

    @app.post("/api/shifts/copy-week")
    def copy_week(body: dict, user: User = Depends(scheduler), s: Session = Depends(db)):
        """Скопировать смены недели (с понедельника src) на неделю с понедельника dst. Занятые дни не трогает."""
        src, dst = parse_date(body.get("src")), parse_date(body.get("dst"))
        if not src or not dst:
            raise HTTPException(422, "Нужны две даты")
        check_past(user, [dst + timedelta(days=i) for i in range(7)])
        shift_days = (dst - src).days
        made = 0
        for sh in s.scalars(select(Shift).where(Shift.day >= src, Shift.day < src + timedelta(days=7))).all():
            day = sh.day + timedelta(days=shift_days)
            if not s.scalar(select(Shift).where(Shift.day == day)):          # день уже занят — не трогаем
                s.add(Shift(day=day, manager_id=sh.manager_id))
                made += 1
        return {"created": made}

    # --- источники «Как узнали»

    @app.post("/api/sources")
    def add_source(body: dict, user: User = Depends(owner), s: Session = Depends(db)):
        group, name = _str(body.get("group")), _str(body.get("name"))
        if not group or not name:
            raise HTTPException(422, "Нужны группа и название")
        order = (s.scalar(select(func.max(Source.order))) or 0) + 1
        src = Source(group=group, name=name, order=order)
        s.add(src)
        s.flush()
        return {"id": src.id}

    @app.patch("/api/sources/{source_id}")
    def edit_source(source_id: int, body: dict, user: User = Depends(owner), s: Session = Depends(db)):
        src = s.get(Source, source_id)
        if not src:
            raise HTTPException(404, "Не найден")
        for f in ("group", "name"):
            if f in body:
                setattr(src, f, _str(body[f]))
        if "active" in body:
            src.active = bool(body["active"])
        return {"ok": True}

    # --- настройки: только разработчик

    # --- календарь тарифов: смотреть могут все, менять — разработчик, директор, старший менеджер

    @app.get("/api/tariffs")
    def tariffs(user: User = Depends(current_user), s: Session = Depends(db)):
        booking.load_tariffs(s)
        return {"days": {d.isoformat(): k for d, k in booking.TARIFFS.items()}, "can_edit": user.role in SCHEDULE_ROLES}

    @app.put("/api/tariffs")
    def put_tariff(body: dict, user: User = Depends(current_user), s: Session = Depends(db)):
        """{"day": "2026-12-31", "kind": "weekend" | "weekday"}. Тариф совпал с обычным для этого дня недели — запись убирается."""
        if user.role not in SCHEDULE_ROLES:
            raise HTTPException(403, "Календарь тарифов меняют разработчик, директор и старший менеджер")
        day, kind = parse_date(_str(body.get("day"))), _str(body.get("kind"))
        if not day or kind not in ("weekend", "weekday"):
            raise HTTPException(422, "Нужны день и тариф: weekend или weekday")
        row = s.get(TariffDay, day)
        usual = "weekend" if day.weekday() in booking.WEEKEND else "weekday"
        if kind == usual:
            if row:
                s.delete(row)
        else:
            row = row or TariffDay(day=day)
            row.kind, row.user_id, row.at = kind, user.id, now()
            s.add(row)
        s.flush()
        booking.load_tariffs(s)
        booked = [l for l in booking.day_leads(s, day) if l.status == BOOKED_STATUS]
        return {"days": {d.isoformat(): k for d, k in booking.TARIFFS.items()}, "kind": kind,
                "bookings": len(booked), "mini": sum(1 for l in booked if "Мини" in (l.package or ""))}

    def developer(user: User = Depends(current_user)) -> User:
        if user.role != "owner":
            raise HTTPException(403, "Только для разработчика")
        return user

    @app.get("/api/settings")
    def get_settings_ep(user: User = Depends(developer), s: Session = Depends(db)):
        return [{"key": k, "title": t, "on": setting_on(s, k)} for k, t in SETTINGS.items()]

    @app.put("/api/settings")
    def put_settings_ep(body: dict, user: User = Depends(developer), s: Session = Depends(db)):
        for k, v in body.items():
            if k not in SETTINGS:
                raise HTTPException(422, "Нет такой настройки")
            row = s.get(Setting, k) or Setting(key=k)
            row.value = "1" if v else "0"
            s.add(row)
        s.flush()
        return [{"key": k, "title": t, "on": setting_on(s, k)} for k, t in SETTINGS.items()]

    # --- сотрудники (младшие администраторы): список ведёт администратор, в новой заявке выбирают «кто оставил»

    @app.post("/api/employees")
    def add_employee(body: dict, user: User = Depends(staff), s: Session = Depends(db)):
        name = " ".join(_str(body.get("name")).split())
        if not name:
            raise HTTPException(422, "Нужны имя и фамилия")
        if any(x.name.lower() == name.lower() for x in s.scalars(select(Employee))):
            raise HTTPException(422, "Такой сотрудник уже есть")
        e = Employee(name=name)
        s.add(e)
        s.flush()
        return {"id": e.id}

    @app.patch("/api/employees/{emp_id}")
    def edit_employee(emp_id: int, body: dict, user: User = Depends(staff), s: Session = Depends(db)):
        e = s.get(Employee, emp_id)
        if not e:
            raise HTTPException(404, "Не найден")
        if _str(body.get("name")):
            e.name = " ".join(_str(body["name"]).split())
        if "active" in body:
            e.active = bool(body["active"])
        return {"ok": True}

    # --- сводка для руководителя

    @app.get("/api/manager-stats")
    def manager_stats_ep(month: str | None = None, date_from: str | None = None, date_to: str | None = None,
                         user: User = Depends(current_user), s: Session = Depends(db)):
        """Итоги банкетных менеджеров за месяц и прошлый месяц для сравнения. Или за любой период
        (date_from–date_to: «Сегодня», даты из календаря) — тогда сравнение с таким же периодом перед ним."""
        today = now().date()
        df, dt = parse_date(date_from), parse_date(date_to)
        if df:
            dt = max(dt or df, df)
            n = (dt - df).days + 1
            end = dt + timedelta(days=1)
            return {"cur": period_stats(s, df, end, today), "prev": period_stats(s, df - timedelta(days=n), df, today),
                    "paid_moves": paid_moves(s, df, end) if user.role in TOP_ROLES else [],
                    "cancels": cancels_list(s, df, end) if user.role in TOP_ROLES else []}
        m = parse_date(month + "-01") if month and len(month) == 7 else None
        m = (m or today).replace(day=1)
        return {"cur": month_stats(s, m, today), "prev": month_stats(s, prev_month(m), today),
                "paid_moves": paid_moves(s, m) if user.role in TOP_ROLES else [],
                "cancels": cancels_list(s, m, (m.replace(day=28) + timedelta(days=4)).replace(day=1)) if user.role in TOP_ROLES else []}

    @app.get("/api/salary")
    def salary_ep(month: str | None = None, date_from: str | None = None, date_to: str | None = None,
                  user: User = Depends(current_user), s: Session = Depends(db)):
        """Вкладка «Зарплата» — только разработчик и директор."""
        if user.role not in TOP_ROLES:
            raise HTTPException(403, "Зарплата видна только разработчику и директору")
        today = now().date()
        df, dt = parse_date(date_from), parse_date(date_to)
        if not df:
            m = parse_date(month + "-01") if month and len(month) == 7 else None
            df = (m or today).replace(day=1)
            dt = date(df.year + (df.month == 12), df.month % 12 + 1, 1) - timedelta(days=1)
        return salary(s, df, max(dt or df, df) + timedelta(days=1), today)

    @app.get("/api/stats")
    def stats(date_from: str | None = None, date_to: str | None = None, user: User = Depends(staff), s: Session = Depends(db)):
        at = now()
        df = parse_date(date_from) or (at.date() - timedelta(days=30))
        dt = parse_date(date_to) or at.date()
        leads = s.scalars(select(Lead).where(Lead.created_at >= datetime.combine(df, datetime.min.time()),
                                             Lead.created_at < datetime.combine(dt + timedelta(days=1), datetime.min.time()),
                                             Lead.status != DELETED_STATUS)).all()

        def block(items):
            n = len(items)
            booked = sum(1 for l in items if l.status == "бронь оплачена")
            return {"leads": n, "booked": booked, "conversion": round(booked / n * 100, 1) if n else 0,
                    "refused": sum(1 for l in items if l.status == "отказ"),
                    "untaken": sum(1 for l in items if l.taken_at is None and l.status == "новая"),
                    "prepaid_sum": sum(l.prepaid_amount or 0 for l in items)}

        by_manager, by_source = {}, {}
        for l in leads:
            by_manager.setdefault(l.manager.name if l.manager else "без менеджера", []).append(l)
            by_source.setdefault(f"{l.source.group} · {l.source.name}" if l.source else (l.utm_source or "не указан"), []).append(l)
        return {"from": df.isoformat(), "to": dt.isoformat(), "total": block(leads),
                "managers": {k: block(v) for k, v in sorted(by_manager.items())},
                "sources": {k: block(v) for k, v in sorted(by_source.items(), key=lambda kv: -len(kv[1]))},
                "refusal_reasons": dict(Counter(l.refusal_reason or "не указана" for l in leads if l.status == "отказ"))}

    # --- приём заявок с сайтов

    @app.post("/api/intake")
    async def intake(request: Request):
        """Заявка с сайта. Тильда шлёт form-urlencoded, свои сайты и консоль могут слать JSON.

        Адрес: /api/intake?token=…&site=tilda-landing
        """
        token = request.query_params.get("token") or request.headers.get("x-intake-token", "")
        cfg = get_settings()
        if not cfg.intake_token or token != cfg.intake_token:
            raise HTTPException(403, "Неверный токен")
        if "json" in request.headers.get("content-type", ""):
            raw = await request.json()
        else:
            raw = dict((await request.form()).items())
        # Тильда при подключении вебхука присылает test=test
        if raw.get("test") == "test" and len(raw) <= 2:
            return {"ok": True, "test": True}
        # База здесь синхронная: в асинхронном обработчике запрос к ней останавливал бы весь сервер
        # (панель «висла» белым экраном, 15.12.2026). Поэтому дальше — в отдельном потоке.
        qsite = request.query_params.get("site")
        return await run_in_threadpool(_intake_db, raw, qsite)

    def _intake_db(raw: dict, qsite: str | None):
        with session_scope() as s:
            return _intake_save(s, raw, qsite)

    def _intake_save(s: Session, raw: dict, qsite: str | None):
        data = {k.lower(): v for k, v in raw.items()}
        for k, v in parse_cookies(data.get("cookies")).items():   # метки из cookies Тильды — если в полях их нет
            if k.startswith("utm_") and not data.get(k):
                data[k] = v
        cid = client_id_from(data)
        phone = data.get("phone") or data.get("телефон") or data.get("tel") or ""
        if not normalize_phone(str(phone)):
            return JSONResponse({"ok": False, "error": "нет телефона"}, status_code=422)
        comment_parts = [str(data[k]) for k in ("comment", "comments", "message", "комментарий", "textarea") if data.get(k)]
        site = qsite or _str(data.get("site")) or "site"
        payload = {
            "phone": phone,
            "name": _str(data.get("name") or data.get("имя")),
            "admin_comment": "\n".join(comment_parts),
            "source_text": _str(data.get("formname") or data.get("form")),   # название формы; сайт виден по channel
            **{"utm_" + k: _str(data.get("utm_" + k)) for k in ("source", "medium", "campaign", "content", "term")},
        }
        # поля формы своего сайта: дата, возраст, дети, пакет, способ связи (необязательные)
        payload.update(_intake_extras(data))
        src_name = _str(data.get("source_name"))
        if src_name:
            src = s.scalar(select(Source).where(Source.name == src_name))
            if src:
                payload["source_id"] = src.id
        if "source_id" not in payload:
            src = s.scalar(select(Source).where(Source.name == _source_by_utm(payload)))
            if src:
                payload["source_id"] = src.id
        at = now()
        excursion = has_excursion(payload.get("admin_comment", ""), payload.get("source_text", ""), _str(data.get("event")))
        # тот же клиент за последние 24 часа — не новая строка, а дополнение прежней заявки
        recent = find_recent(s, normalize_phone(str(phone)), at)
        if recent:
            from .tg_alerts import processed
            fresh = not recent.new_msg_reacted and not processed(recent)   # заявку ещё не взяли (id сообщения поток бота дождётся сам)
            merge_into(s, recent, payload, site[:32], at, cid)
            if excursion:
                add_tag(recent, EXCURSION_TAG)
            for tag in promos.tags_for([payload.get("admin_comment", ""), payload.get("source_text", ""), _str(data.get("promo"))], at.date()):
                add_tag(recent, tag)
            s.commit()
            tg_booking.site(recent, repeat=True, channel=site[:32], fresh=fresh)   # повтор: не взяли — дописываем в прежнее сообщение
            push.lead(recent, repeat=True)
            return {"ok": True, "id": recent.id, "merged": True}
        lead, res = create_lead(s, payload, None, site[:32], at)
        add_client_id(lead, cid)
        if excursion:
            add_tag(lead, EXCURSION_TAG)
        for tag in promos.tags_for([payload.get("admin_comment", ""), payload.get("source_text", ""), _str(data.get("promo"))], at.date()):
            add_tag(lead, tag)            # «Акция Лава-пол: …» с сайта — метка акции сама
        s.commit()                       # поток бота запишет id сообщения в уже сохранённую заявку
        tg_booking.site(lead)
        push.lead(lead)
        return {"ok": True, "id": lead.id, "assignment": res}

    # --- ВАТС МегаФон

    @app.post("/api/telephony/megafon")
    async def megafon(request: Request):
        """Звонки от ВАТС МегаФон. В кабинете АТС: «Интеграция с CRM → Ваша CRM / REST API»,
        адрес https://<панель>/api/telephony/megafon, ключ CRM = ZAYAVKI_MEGAFON_CRM_TOKEN."""
        cfg = get_settings()
        if "json" in request.headers.get("content-type", ""):
            raw = await request.json()
        else:
            raw = dict((await request.form()).items())
        if not isinstance(raw, dict):
            raise HTTPException(422, "Ожидается объект")
        token = _str(raw.get("crm_token")) or request.headers.get("x-crm-token", "")
        return await run_in_threadpool(_megafon_db, raw, token)    # база — в отдельном потоке, см. intake

    def _megafon_db(raw: dict, token: str):
        with session_scope() as s:
            crm_token = telephony.keys(s)["crm_token"]
            if not crm_token or not hmac.compare_digest(token.encode(), crm_token.encode()):
                raise HTTPException(401, "Неверный ключ CRM")
            return telephony.handle(s, raw)

    def need_export_token(token: str) -> None:
        cfg = get_settings()
        if not cfg.export_token or not hmac.compare_digest(token.encode(), cfg.export_token.encode()):
            raise HTTPException(403, "Неверный токен")

    @app.post("/api/telephony/settings")
    def telephony_settings(body: dict, x_export_token: str = Header(""), s: Session = Depends(db)):
        """Ключи ВАТС МегаФон передаёт консоль («Подключения → ВАТС МегаФон») — по токену выгрузки.
        Пустые поля не трогаем. В ответ — состояние подключения и проверка, отвечает ли АТС."""
        need_export_token(x_export_token)
        try:
            changed = telephony.save_keys(s, crm_token=_str(body.get("crm_token")), ats_url=_str(body.get("ats_url")),
                                          ats_key=_str(body.get("ats_key")))
        except ValueError as e:
            raise HTTPException(422, str(e))
        return {"changed": changed, **telephony.status(s, probe=True, today=now().date())}

    @app.get("/api/telephony/status")
    def telephony_status(days: int = 7, x_export_token: str = Header(""), s: Session = Depends(db)):
        need_export_token(x_export_token)
        return telephony.status(s, days=max(1, min(days, 92)), today=now().date())

    @app.get("/api/leads/{lead_id}/calls")
    def lead_calls(lead_id: int, user: User = Depends(current_user), s: Session = Depends(db)):
        """«История разговоров» в карточке: все звонки с номера клиента."""
        lead = s.get(Lead, lead_id)
        if not lead or not can_see(user, lead):
            raise HTTPException(404, "Заявка не найдена")
        return {"calls": telephony.calls_for_lead(s, lead)}

    # --- «Записи разговоров»: вкладка разработчика и директора

    def telephony_setup(s: Session) -> dict:
        st = telephony.status(s, today=now().date())
        return {k: st[k] for k in ("webhook", "ats", "last_call_at", "unlinked_users")}

    @app.get("/api/calls")
    def calls_list(date_from: str | None = None, date_to: str | None = None, manager_id: int | None = None,
                   direction: str = "", kind: str = "", q: str = "", limit: int = 200, offset: int = 0,
                   user: User = Depends(owner), s: Session = Depends(db)):
        d2 = parse_date(date_to) or now().date()
        d1 = parse_date(date_from) or d2
        out = telephony.list_calls(s, d1=d1, d2=d2, manager_id=manager_id, direction=direction, kind=kind, q=q,
                                   limit=max(1, min(limit, 500)), offset=max(0, offset))
        out.update(date_from=d1.isoformat(), date_to=d2.isoformat(), setup=telephony_setup(s))
        return out

    @app.post("/api/calls/sync")
    def calls_sync(body: dict, user: User = Depends(owner), s: Session = Depends(db)):
        """Догружает звонки из истории АТС за период (не больше 31 дня за раз)."""
        d2 = parse_date(body.get("date_to")) or now().date()
        d1 = parse_date(body.get("date_from")) or d2
        if d1 > d2:
            d1, d2 = d2, d1
        if (d2 - d1).days > 31:
            raise HTTPException(422, "Не больше 31 дня за один раз")
        total = {"added": 0, "updated": 0, "skipped": 0, "seen": 0}
        keys = telephony.keys(s)
        ats_users = telephony.sync_ats_users(s, keys)      # заодно имена сотрудников АТС
        day = d1
        try:
            while day <= d2:        # по дням: у истории АТС нет постраничной выдачи
                res = telephony.import_history(s, telephony.fetch_history(day, day, k=keys))
                for k in total:
                    total[k] += res[k]
                day += timedelta(days=1)
        except telephony.AtsError as e:
            raise HTTPException(502, str(e))
        return {**total, "ats_users": ats_users}

    def _record_info(call_id: int, request: Request):
        with session_scope() as s:
            user = user_from_cookie(request, s)
            c = s.get(telephony.Call, call_id)
            if not c or not c.record_url:
                raise HTTPException(404, "Записи нет")
            if user.role not in TOP_ROLES:
                leads = s.scalars(select(Lead).where(or_(Lead.id == (c.lead_id or 0),
                                                         Lead.phone_norm == (c.phone_norm or "-")))).all()
                if not any(can_see(user, l) for l in leads):
                    raise HTTPException(404, "Записи нет")
            name = f"razgovor-{c.started_at:%Y-%m-%d-%H%M}-{c.phone_norm or c.id}"
            return c.record_url, name, telephony.keys(s)

    @app.get("/api/calls/{call_id}/record")
    async def call_record(call_id: int, request: Request, dl: int = 0):
        """Запись разговора. Панель сама забирает файл у АТС и отдаёт его браузеру: запись играет прямо
        на странице, с перемоткой, и доступна только вошедшим — руководителю или тому, кто видит заявку клиента."""
        import httpx

        # база — в отдельном потоке и только на время проверки: пока играет запись, соединение с базой не держим
        url, name, keys = await run_in_threadpool(_record_info, call_id, request)
        if not await run_in_threadpool(telephony.record_url_ok, url):
            raise HTTPException(502, "Адрес записи не подходит")
        # Андрей 16.12.2026: запись играла 5–7 с и обрывалась, со второго раза — нормально. АТС отдаёт файл
        # медленно и не всегда целиком, а мы пересылали поток как есть. Теперь панель сначала забирает файл
        # целиком в кэш и отдаёт браузеру готовый — сразу полностью, с перемоткой; повторно — мгновенно.
        path, ctype = await _record_file(call_id, url, keys)
        ext = "wav" if "wav" in ctype else "ogg" if "ogg" in ctype else "mp3"
        out = {"Content-Disposition": f'{"attachment" if dl else "inline"}; filename="{name}.{ext}"',
               "Accept-Ranges": "bytes", "Cache-Control": "private, max-age=3600"}
        size = path.stat().st_size
        rng = re.fullmatch(r"bytes=(\d*)-(\d*)", (request.headers.get("range") or "").strip())
        if rng and (rng[1] or rng[2]):
            if rng[1]:
                a0, b0 = int(rng[1]), int(rng[2]) if rng[2] else size - 1
            else:                                   # bytes=-500 — последние 500 байт
                a0, b0 = max(0, size - int(rng[2])), size - 1
            b0 = min(b0, size - 1)
            if a0 > b0:
                return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
            with open(path, "rb") as f:
                f.seek(a0)
                data = f.read(b0 - a0 + 1)
            return Response(data, status_code=206, media_type=ctype,
                            headers={**out, "Content-Range": f"bytes {a0}-{b0}/{size}"})
        return FileResponse(path, media_type=ctype, headers=out)

    _record_locks: dict[int, asyncio.Lock] = {}

    async def _record_file(call_id: int, url: str, keys: dict):
        """Файл записи из кэша; нет в кэше — скачиваем у АТС целиком (по одному разу на запись)."""
        import httpx

        key = f"{call_id}-{hashlib.sha1(url.encode()).hexdigest()[:10]}"     # новая ссылка у звонка — новый файл
        lock = _record_locks.setdefault(call_id, asyncio.Lock())
        async with lock:
            RECORD_CACHE.mkdir(parents=True, exist_ok=True)
            cached = [f for f in RECORD_CACHE.glob(f"{key}.*") if f.suffix != ".part"]
            if cached and cached[0].stat().st_size:
                ext = cached[0].suffix[1:]
                return cached[0], {"wav": "audio/wav", "ogg": "audio/ogg"}.get(ext, "audio/mpeg")
            try:
                async with httpx.AsyncClient(timeout=httpx.Timeout(20, read=90), follow_redirects=False) as client:
                    up = await client.get(url, headers=telephony.record_auth_headers(url, keys))
            except httpx.HTTPError:
                raise HTTPException(502, "АТС не отдала запись — попробуйте ещё раз")
            if up.status_code != 200 or not up.content:
                code = up.status_code
                raise HTTPException(404 if code in (404, 410) else 502,
                                    "Запись удалена в АТС" if code in (404, 410) else f"АТС не отдала запись ({code})")
            ctype = up.headers.get("content-type", "")
            if not ctype.startswith("audio/"):
                ctype = "audio/wav" if url.lower().split("?")[0].endswith(".wav") else "audio/mpeg"
            ext = "wav" if "wav" in ctype else "ogg" if "ogg" in ctype else "mp3"
            path = RECORD_CACHE / f"{key}.{ext}"
            tmp = path.with_suffix(".part")
            tmp.write_bytes(up.content)
            tmp.replace(path)
            _record_cache_trim()
            return path, ctype

    # --- выгрузка для консоли

    @app.get("/api/export/calls")
    def export_calls(request: Request, updated_since: str | None = None, started_from: str | None = None,
                     started_to: str | None = None, s: Session = Depends(db)):
        """Звонки ВАТС для консоли: изменённые после updated_since или начатые в днях started_from…started_to."""
        token = request.query_params.get("token") or request.headers.get("x-export-token", "")
        cfg = get_settings()
        if not cfg.export_token or token != cfg.export_token:
            raise HTTPException(403, "Неверный токен")
        q = select(telephony.Call).order_by(telephony.Call.updated_at)
        since = parse_dt(updated_since)
        if since:
            q = q.where(telephony.Call.updated_at > since)
        d1, d2 = parse_date(started_from), parse_date(started_to)
        if d1:
            q = q.where(telephony.Call.started_at >= datetime.combine(d1, datetime.min.time()))
        if d2:
            q = q.where(telephony.Call.started_at < datetime.combine(d2 + timedelta(days=1), datetime.min.time()))
        return {"now": now().isoformat(), "calls": [telephony.call_out(c, export=True) for c in s.scalars(q.limit(5000))]}


    @app.get("/api/export/leads")
    def export_leads(request: Request, updated_since: str | None = None, created_from: str | None = None,
                     created_to: str | None = None, s: Session = Depends(db)):
        """Заявки для консоли: изменённые после updated_since или созданные в днях created_from…created_to."""
        token = request.query_params.get("token") or request.headers.get("x-export-token", "")
        cfg = get_settings()
        if not cfg.export_token or token != cfg.export_token:
            raise HTTPException(403, "Неверный токен")
        at = now()
        q = select(Lead).order_by(Lead.updated_at)
        since = parse_dt(updated_since)
        if since:
            q = q.where(Lead.updated_at > since)
        d1, d2 = parse_date(created_from), parse_date(created_to)
        if d1:
            q = q.where(Lead.created_at >= datetime.combine(d1, datetime.min.time()))
        if d2:
            q = q.where(Lead.created_at < datetime.combine(d2 + timedelta(days=1), datetime.min.time()))
        out = []
        leads = list(s.scalars(q.limit(5000)))
        # повторные заявки с сайта: когда пришли, с каким ClientID и метками — касания в пути клиента
        merges: dict[int, list[dict]] = {}
        ids = [l.id for l in leads if l.merged_count]
        for i in range(0, len(ids), 500):
            for ev in s.scalars(select(LeadEvent).where(LeadEvent.lead_id.in_(ids[i:i + 500]), LeadEvent.field == "merged")
                                .order_by(LeadEvent.at)):
                try:
                    info = json.loads(ev.new or "{}")
                except ValueError:
                    info = {}
                merges.setdefault(ev.lead_id, []).append(
                    {"at": ev.at.isoformat(timespec="seconds"), "channel": info.get("channel", ""),
                     **{k: info[k] for k in ("ym_client_id", "utm_source", "utm_medium", "utm_campaign") if info.get(k)}})
        for l in leads:
            r = lead_out(l, at)
            row = {k: r[k] for k in ("id", "created_at", "updated_at", "channel", "phone_norm", "name", "source", "utm",
                                     "manager", "status", "refusal_reason", "package", "booking_date", "booking_time", "booking_room",
                                     "prepaid_at", "prepaid_amount", "holiday_date")}
            # тег «Как узнали» отдельно группой и каналом: консоль считает по нему источник
            # время и комната брони — консоль по ним считает праздники как журнал панели (Андрей 19.12.2026:
            # без них консоль считала все заявки с датой праздника — 112 против 108 в панели)
            row["source_group"] = l.source.group if l.source else ""
            row["source_name"] = l.source.name if l.source else ""
            row["ym_client_ids"] = (l.ym_client_ids or "").split()
            row["merges"] = merges.get(l.id, [])
            # маркер отмены праздника для консоли (Андрей 20.12.2026): keep — предоплата осталась у нас
            # (бронь менеджеру в зачёт, 500 ₽), refund — вернули (не в зачёт); пусто — отмены нет
            row["cancel_kind"], row["cancelled_at"] = r["cancel_kind"], r["cancelled_at"]
            # бесплатная бронь (свои, бартер): консоль не считает её ни заявкой, ни бронью, ни праздником
            row["free"] = r["free"]
            # Андрей 19.12.2026: в консоли считаем пакеты — бронь на две комнаты или «Медиум + Премиум» = 2 пакета
            from .manager_stats import pkg_counts
            row["packages"] = max(1, sum(pkg_counts([l]).values())) if l.booking_date or l.package else 1
            out.append(row)
        return {"now": at.isoformat(), "leads": out}


# способ связи из формы сайта → значение «Куда писать» панели
INTAKE_CONTACTS = {"whatsapp": "WhatsApp", "telegram": "Telegram", "max": "МАКС", "макс": "МАКС",
                   "звонок": "звонок", "телефон": "звонок", "смс": "СМС", "sms": "СМС"}


def people_num(raw, field: str) -> str:
    """Из подписи сайта — только число, как в списке панели: «До 7 — входит в пакет» → «7», «8–10» → «10».
    Возраст — первое число. Нет числа — пусто (исходный текст сайт и так пишет в комментарий)."""
    nums = [int(x) for x in re.findall(r"\d+", _str(raw))]
    if not nums:
        return ""
    n = nums[0] if field == "child_age" else max(nums)
    return str(n) if 1 <= n <= 40 else ""


def fix_people_values(s: Session) -> None:
    """Один раз для уже пришедших заявок: «До 7 — входит в…» в участниках/возрасте → число."""
    for f in ("child_age", "kids", "adults"):
        col = getattr(Lead, f)
        for lead in s.scalars(select(Lead).where(col.is_not(None), col != "")):
            v = getattr(lead, f)
            if not v.isdigit():
                setattr(lead, f, people_num(v, f))


def _intake_extras(data: dict) -> dict:
    """Дата праздника, возраст, число детей, пакет и способ связи из заявки сайта.
    Что не разобрали — не теряем: уходит строкой в комментарий через поле comment самого сайта."""
    out = {}
    raw_date = _str(data.get("date") or data.get("holiday_date"))
    if raw_date:
        try:
            if parse_date(raw_date):
                out["holiday_date"] = raw_date
        except HTTPException:
            pass
    for key, field in (("age", "child_age"), ("kids", "kids"), ("adults", "adults")):
        n = people_num(data.get(key), field)
        if n:
            out[field] = n
    pkg = _str(data.get("pkg") or data.get("package"))
    if pkg in PACKAGES:
        out["package"] = pkg
    contact = INTAKE_CONTACTS.get(_str(data.get("contact")).lower())
    if contact:
        out["contact_channel"] = contact
    return out


# utm_source заявки с сайта → канал «Как узнали». Ключ ищется в метке целиком или как её часть
# («kp.ru», «2gis_promo»), регистр не важен. Всё, что похоже на Яндекс, — Яндекс Директ.
UTM_SOURCES = {
    "instagram": "Instagram", "ig": "Instagram",
    "2gis": "2ГИС", "dgis": "2ГИС",
    "ozon": "Реклама на Ozon",
    "vk": "Группа ВКонтакте", "vkontakte": "Группа ВКонтакте",
    "kp": "Комсомольская правда", "komsomolskaya": "Комсомольская правда", "komsomolka": "Комсомольская правда",
    "timeout": "Time Out", "time_out": "Time Out", "time-out": "Time Out",
    "google": "Поиск Google",
    "biglion": "Биглион",
}


MAPS_UTM = ("ya_maps", "yamaps", "ya-maps", "yandex_maps", "yandexmaps", "ymaps", "maps", "yandex.maps")


def _is_maps(src: str) -> bool:
    """Ссылка с карточки на Яндекс Картах (utm_source=ya_maps и т. п.) — это Яндекс Карты, а не Директ (Андрей, 13.12.2026)."""
    src = (src or "").lower().strip()
    return src in MAPS_UTM or "maps" in src


def _source_by_utm(p: dict) -> str:
    src = (p.get("utm_source") or "").lower().strip()
    if _is_maps(src):
        return "Яндекс Карты"
    if _is_direct(p):
        return "Яндекс Директ"
    key = re.sub(r"^(https?://)?(www\.)?", "", src).split("/")[0]
    if key in UTM_SOURCES:
        return UTM_SOURCES[key]
    for k, name in UTM_SOURCES.items():  # «kp.ru», «2gis_promo», «timeout-msk»
        if len(k) > 2 and k in key or re.match(rf"^{re.escape(k)}[._\-]", key):
            return name
    return "Сайт"


def _is_direct(p: dict) -> bool:
    src = (p.get("utm_source") or "").lower()
    return src in ("ya", "yd") or "yandex" in src or "direct" in src or src.startswith("ya_") or src.startswith("ya.")
