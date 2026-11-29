"""ВАТС МегаФон: приём звонков от АТС (REST API «Интеграция с CRM»).

АТС шлёт POST на /api/telephony/megafon с полем cmd и ключом CRM в crm_token:
- event   — звонок идёт: INCOMING, ACCEPTED, COMPLETED, CANCELLED, OUTGOING, TRANSFERRED;
- history — звонок закончился: статус, длительность, ссылка на запись;
- contact — АТС спрашивает, кто звонит: отвечаем имя клиента и логин ответственного менеджера;
- rating  — оценка звонка клиентом.
Поля сверены с описанием платформы ВАТС; точный формат МегаФона — PDF из кабинета
(«Настройки → Интеграция с CRM → Ваша CRM / REST API»). Незнакомые поля не ломают приём.
"""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from .clock import now
from .config import get_settings
from .models import DELETED_STATUS, Call, Lead, User
from .phones import format_phone, normalize_phone

STATUS_NAMES = {
    "success": "Success", "missed": "Missed", "cancel": "Cancel", "busy": "Busy",
    "notavailable": "NotAvailable", "notallowed": "NotAllowed", "notfound": "NotFound",
}
STATUS_RU = {"Success": "состоялся", "Missed": "пропущен", "Cancel": "сорвался", "Busy": "занято",
             "NotAvailable": "недоступен", "NotAllowed": "запрещён", "NotFound": "нет номера"}


def _s(v) -> str:
    return "" if v is None else str(v).strip()


def parse_start(raw: str) -> datetime | None:
    """«20170703T121110Z» (UTC) → местное время без tzinfo, как в базе панели."""
    raw = _s(raw)
    for fmt in ("%Y%m%dT%H%M%SZ", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%d %H:%M:%S"):
        try:
            dt = datetime.strptime(raw, fmt)
        except ValueError:
            continue
        if raw.endswith("Z"):
            dt = dt.replace(tzinfo=timezone.utc).astimezone(get_settings().tz).replace(tzinfo=None)
        return dt
    return None


def find_manager(s: Session, data: dict) -> User | None:
    """Сотрудник АТС → менеджер панели: по полю «логин в АТС» (логин, внутренний или прямой номер)."""
    keys = {k.lower() for k in (_s(data.get("user")), _s(data.get("ext")), _s(data.get("telnum"))) if k}
    if not keys:
        return None
    for u in s.scalars(select(User).where(User.ats_login != "")):
        if u.ats_login.strip().lower() in keys:
            return u
    tel = normalize_phone(_s(data.get("telnum")))
    if tel:
        for u in s.scalars(select(User).where(User.phone != "")):
            if normalize_phone(u.phone) == tel:
                return u
    return None


def find_lead(s: Session, norm: str) -> Lead | None:
    """Последняя заявка клиента с этим номером (удалённые не считаем)."""
    if not norm:
        return None
    return s.scalars(select(Lead).where(Lead.phone_norm == norm, Lead.status != DELETED_STATUS)
                     .order_by(Lead.created_at.desc())).first()


def _call(s: Session, callid: str) -> Call:
    c = s.scalar(select(Call).where(Call.callid == callid))
    if not c:
        c = Call(callid=callid, started_at=now())
        s.add(c)
    return c


def _fill(s: Session, c: Call, data: dict) -> None:
    phone = _s(data.get("phone"))
    if phone:
        c.phone, c.phone_norm = phone[:32], normalize_phone(phone)
    for field, key, size in (("diversion", "diversion", 32), ("ats_user", "user", 64), ("ext", "ext", 16),
                             ("group_name", "groupRealName", 128)):
        if _s(data.get(key)):
            setattr(c, field, _s(data.get(key))[:size])
    mgr = find_manager(s, data)
    if mgr:
        c.manager_id = mgr.id
    if c.lead_id is None:
        lead = find_lead(s, c.phone_norm)
        if lead:
            c.lead_id = lead.id


def handle(s: Session, data: dict) -> dict:
    """Разбирает команду АТС. Возвращает JSON-ответ для АТС."""
    cmd = _s(data.get("cmd")).lower()
    callid = _s(data.get("callid"))
    if cmd == "contact":
        lead = find_lead(s, normalize_phone(_s(data.get("phone"))))
        if not lead:
            return {}
        out = {"contact_name": lead.name or format_phone(lead.phone_norm)}
        if lead.manager and lead.manager.ats_login:
            out["responsible"] = lead.manager.ats_login
        return out
    if not callid:
        return {"ok": False, "error": "нет callid"}
    if cmd == "event":
        c = _call(s, callid)
        _fill(s, c, data)
        c.state = _s(data.get("type")).upper()[:16]
        if _s(data.get("direction")) in ("in", "out"):
            c.direction = _s(data["direction"])
        elif c.state == "OUTGOING":
            c.direction = "out"
        s.flush()
        return {"ok": True, "id": c.id}
    if cmd == "history":
        c = _call(s, callid)
        _fill(s, c, data)
        c.direction = "out" if _s(data.get("type")).lower() == "out" else "in"
        c.status = STATUS_NAMES.get(_s(data.get("status")).lower(), _s(data.get("status"))[:16])
        start = parse_start(data.get("start"))
        if start:
            c.started_at = start
        try:
            c.duration_sec = int(float(_s(data.get("duration")) or 0))
        except ValueError:
            pass
        if _s(data.get("link")):
            c.record_url = _s(data.get("link"))
        if _s(data.get("rating")):
            _set_rating(c, data.get("rating"))
        s.flush()
        return {"ok": True, "id": c.id}
    if cmd == "rating":
        c = _call(s, callid)
        _fill(s, c, data)
        _set_rating(c, data.get("rating"))
        s.flush()
        return {"ok": True, "id": c.id}
    return {"ok": True, "ignored": cmd}


def _set_rating(c: Call, raw) -> None:
    try:
        c.rating = int(float(_s(raw)))
    except ValueError:
        pass


def call_out(c: Call) -> dict:
    return {
        "id": c.id, "callid": c.callid, "started_at": c.started_at.isoformat(), "direction": c.direction,
        "status": c.status,
        "status_text": "не дозвонились" if c.direction == "out" and c.status in ("Missed", "Cancel") else
                       STATUS_RU.get(c.status, c.state.lower() if c.state else ""),
        "answered": c.status == "Success" if c.status else None,
        "phone": format_phone(c.phone_norm) or c.phone, "phone_norm": c.phone_norm, "diversion": c.diversion,
        "duration_sec": c.duration_sec, "record_url": c.record_url, "rating": c.rating,
        "manager": c.manager.name if c.manager else "", "manager_id": c.manager_id,
        "ats_user": c.ats_user, "lead_id": c.lead_id,
    }


def calls_for_lead(s: Session, lead: Lead) -> list[dict]:
    """Звонки по заявке: привязанные к ней и все звонки с её номера."""
    q = select(Call).where(or_(Call.lead_id == lead.id, *( [Call.phone_norm == lead.phone_norm] if lead.phone_norm else [])))
    return [call_out(c) for c in s.scalars(q.order_by(Call.started_at.desc()).limit(100))]
