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

import ipaddress
import logging
import re
import socket
from datetime import date, datetime, time, timedelta, timezone
from urllib.parse import urlsplit

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from .clock import now
from .config import get_settings
from .models import DELETED_STATUS, Call, Lead, User
from .phones import format_phone, normalize_phone

log = logging.getLogger("zayavki.telephony")

STATUS_NAMES = {
    "success": "Success", "missed": "Missed", "cancel": "Cancel", "busy": "Busy",
    "notavailable": "NotAvailable", "notallowed": "NotAllowed", "notfound": "NotFound", "failed": "Failed",
    "noanswer": "NoAnswer", "no_answer": "NoAnswer",
}
STATUS_RU = {"Success": "состоялся", "Missed": "пропущен", "Cancel": "сорвался", "Busy": "занято",
             "NotAvailable": "недоступен", "NotAllowed": "запрещён", "NotFound": "нет номера", "Failed": "не состоялся",
             "NoAnswer": "без ответа"}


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


def ats_name(login: str) -> str:
    """Логин АТС без адреса: в кабинете он показан как liana@vats….megapbx.ru, а в звонках приходит liana."""
    return (login or "").strip().lower().split("@")[0]


def find_manager(s: Session, data: dict) -> User | None:
    """Сотрудник АТС → менеджер панели: по полю «логин в АТС» (логин, внутренний или прямой номер)."""
    keys = {ats_name(k) for k in (_s(data.get("user")), _s(data.get("ext")), _s(data.get("telnum"))) if k}
    if not keys:
        return None
    for u in s.scalars(select(User).where(User.ats_login != "")):
        if ats_name(u.ats_login) in keys:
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
        c = Call(callid=callid, started_at=now(), source="hook")
        s.add(c)
    return c


def relink_manager(s: Session, u: User) -> int:
    """Менеджеру вписали «Логин в АТС» — его прежние звонки (уже загруженные) привязываем к нему."""
    login = ats_name(u.ats_login)
    if not login:
        return 0
    n = 0
    for c in s.scalars(select(Call).where(Call.manager_id.is_(None), Call.ats_user != "")):
        if ats_name(c.ats_user) == login:
            c.manager_id = u.id
            n += 1
    return n


def _fill(s: Session, c: Call, data: dict) -> None:
    phone = _s(data.get("phone"))
    if phone:
        c.phone, c.phone_norm = phone[:32], normalize_phone(phone)[:16]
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


def call_out(c: Call, *, export: bool = False) -> dict:
    """Звонок для панели. Ссылку АТС на запись панель браузеру не отдаёт: запись играет через
    /api/calls/<id>/record — под входом в панель и без скачивания. Консоли (export) ссылка нужна."""
    missed = bool(c.status) and c.status != "Success"
    out = {
        "id": c.id, "callid": c.callid, "started_at": c.started_at.isoformat(), "direction": c.direction,
        "status": c.status,
        "status_text": "не дозвонились" if c.direction == "out" and missed else
                       STATUS_RU.get(c.status, c.state.lower() if c.state else ""),
        "answered": c.status == "Success" if c.status else None,
        "phone": format_phone(c.phone_norm) or c.phone, "phone_norm": c.phone_norm, "diversion": c.diversion,
        "duration_sec": c.duration_sec, "rating": c.rating,
        "has_record": bool(c.record_url), "record_src": f"/api/calls/{c.id}/record" if c.record_url else "",
        "manager": c.manager.name if c.manager else "", "manager_id": c.manager_id,
        "manager_color": c.manager.color if c.manager else "",
        "ats_user": c.ats_user, "group_name": c.group_name, "lead_id": c.lead_id,
    }
    if export:
        out["record_url"] = c.record_url
    return out


def _with_banquet(d: dict, lead: Lead | None) -> dict:
    """«manager» — тот, кто говорил (сотрудник АТС, чей «Логин в АТС» вписан менеджеру). Банкетный менеджер
    заявки клиента — отдельно, в «lead_manager»: это часто другой человек, подменять одного другим нельзя."""
    if lead is not None and lead.manager:
        d["lead_manager"], d["lead_manager_color"] = lead.manager.name, lead.manager.color
    return d


# учётные записи АТС, за которыми сидит не один человек: имя из справочника АТС, а если его нет — это
ATS_ALIASES = {"admin": "Админы"}


def ats_names(s: Session) -> dict[str, str]:
    from .models import AtsUser

    names = dict(ATS_ALIASES)
    for u in s.scalars(select(AtsUser)):
        if u.name:
            names[ats_name(u.login)] = u.name
    return names


def _with_speaker(d: dict, names: dict[str, str]) -> dict:
    """Кто говорил. speaker_kind: manager — менеджер панели (его «Логин в АТС» совпал); ats — учётная запись АТС,
    не закреплённая за менеджером (администраторы, общий телефон): в списке она помечается отдельно."""
    if d["manager"]:
        d["speaker"], d["speaker_kind"] = d["manager"], "manager"
    else:
        login = ats_name(d["ats_user"])
        d["speaker"], d["speaker_kind"] = names.get(login) or d["ats_user"] or d["group_name"] or "", "ats"
    return d


def fetch_ats_users(k: dict) -> list[dict]:
    """GET https://<адрес АТС>/crmapi/v1/users — сотрудники АТС (логин, имя, внутренний номер)."""
    import httpx

    if not ats_configured(k):
        raise AtsError("Не заданы адрес АТС и ключ АТС")
    try:
        r = httpx.get(f"https://{k['ats_domain']}/crmapi/v1/users", headers={"X-API-KEY": k["ats_key"]}, timeout=20)
    except httpx.HTTPError as e:
        raise AtsError(f"АТС не ответила: {type(e).__name__}") from e
    if r.status_code != 200:
        raise AtsError(f"АТС ответила {r.status_code}: {r.text[:200]}")
    try:
        data = r.json()
    except ValueError as e:
        raise AtsError("АТС ответила не списком сотрудников: " + r.text[:200]) from e
    if isinstance(data, dict):
        data = data.get("items") or data.get("users") or data.get("data") or []
    return [x for x in data if isinstance(x, dict)] if isinstance(data, list) else []


def save_ats_users(s: Session, items: list[dict]) -> int:
    from .models import AtsUser

    n = 0
    for it in items:
        login = ats_name(_s(it.get("login") or it.get("user") or it.get("username")))[:64]
        if not login:
            continue
        name = _s(it.get("name") or it.get("display_name") or it.get("fullname")
                  or " ".join(x for x in (_s(it.get("first_name")), _s(it.get("last_name"))) if x))[:128]
        row = s.get(AtsUser, login) or AtsUser(login=login)
        row.name, row.ext = name, _s(it.get("ext") or it.get("extension"))[:32]
        s.add(row)
        n += 1
    s.flush()
    return n


def sync_ats_users(s: Session, k: dict) -> int | None:
    """Обновляет справочник сотрудников АТС. Не получилось — не мешаем остальному, вернём None."""
    try:
        with s.begin_nested():
            return save_ats_users(s, fetch_ats_users(k))
    except Exception:
        log.exception("Сотрудники АТС не загрузились")
        return None


def calls_for_lead(s: Session, lead: Lead) -> list[dict]:
    """История разговоров в карточке: звонки, привязанные к заявке, и все звонки с её номера."""
    q = select(Call).where(or_(Call.lead_id == lead.id, *( [Call.phone_norm == lead.phone_norm] if lead.phone_norm else [])))
    names = ats_names(s)
    return [_with_speaker(_with_banquet(call_out(c), lead), names)
            for c in s.scalars(q.order_by(Call.started_at.desc()).limit(100))]


# ---------------------------------------------------------------- вкладка «Записи разговоров»

def list_calls(s: Session, *, d1: date | None, d2: date | None, manager_id: int | None = None, direction: str = "",
               kind: str = "", q: str = "", limit: int = 200, offset: int = 0) -> dict:
    """Звонки за период с отборами. kind: missed — неотвеченные, answered — состоявшиеся, record — с записью.
    q — цифры номера или имя клиента из заявки."""
    conds = []
    if d1:
        conds.append(Call.started_at >= datetime.combine(d1, time.min))
    if d2:
        conds.append(Call.started_at < datetime.combine(d2 + timedelta(days=1), time.min))
    # отбор по менеджеру: его звонки (говорил он) и звонки по его заявкам
    if manager_id == -1:
        conds.append(Call.manager_id.is_(None))
        conds.append(or_(Call.lead_id.is_(None), Call.lead_id.in_(select(Lead.id).where(Lead.manager_id.is_(None)))))
    elif manager_id:
        conds.append(or_(Call.manager_id == manager_id, Call.lead_id.in_(select(Lead.id).where(Lead.manager_id == manager_id))))
    if direction in ("in", "out"):
        conds.append(Call.direction == direction)
    q = (q or "").strip()
    if q:
        digits = "".join(ch for ch in q if ch.isdigit())
        if len(digits) >= 3:
            # «8 916…» и «+7 916…» — один номер: первую 7 или 8 при поиске можно не учитывать
            pats = [Call.phone_norm.like(f"%{digits}%")]
            if digits[0] in "78" and len(digits) >= 4:
                pats.append(Call.phone_norm.like(f"%{digits[1:]}%"))
            conds.append(or_(*pats))
        else:
            # имя клиента — из заявок с тем же номером (SQLite не умеет lower() для кириллицы — сравниваем в Python)
            low = q.lower()
            norms = {p for p, n in s.execute(select(Lead.phone_norm, Lead.name).where(Lead.phone_norm != ""))
                     if low in (n or "").lower()}
            conds.append(Call.phone_norm.in_(norms or {"-"}))
    base = select(Call).where(*conds)
    missed = (Call.status != "") & (Call.status != "Success")
    row = s.execute(select(
        func.count(Call.id),
        func.sum(func.coalesce(Call.duration_sec, 0)),
    ).where(*conds)).one()

    def cnt(*extra) -> int:
        return s.scalar(select(func.count(Call.id)).where(*conds, *extra)) or 0

    stats = {"total": row[0] or 0, "talk_sec": int(row[1] or 0), "incoming": cnt(Call.direction == "in"),
             "outgoing": cnt(Call.direction == "out"), "missed": cnt(missed, Call.direction == "in"),
             "with_record": cnt(Call.record_url != "")}
    if kind == "missed":
        base = base.where(missed)
    elif kind == "answered":
        base = base.where(Call.status == "Success")
    elif kind == "record":
        base = base.where(Call.record_url != "")
    found = s.scalar(select(func.count()).select_from(base.subquery())) or 0
    rows = list(s.scalars(base.order_by(Call.started_at.desc(), Call.id.desc()).limit(limit).offset(offset)))
    # имя клиента и статус — из привязанной заявки или последней заявки с этим номером
    leads: dict[int, Lead] = {}
    ids = {c.lead_id for c in rows if c.lead_id}
    if ids:
        leads = {l.id: l for l in s.scalars(select(Lead).where(Lead.id.in_(ids)))}
    by_phone: dict[str, Lead] = {}
    norms = {c.phone_norm for c in rows if c.phone_norm and not c.lead_id}
    if norms:
        for l in s.scalars(select(Lead).where(Lead.phone_norm.in_(norms), Lead.status != DELETED_STATUS)
                           .order_by(Lead.created_at)):
            by_phone[l.phone_norm] = l
    out, names = [], ats_names(s)
    for c in rows:
        d = call_out(c)
        lead = leads.get(c.lead_id) or by_phone.get(c.phone_norm)
        if lead and lead.status == DELETED_STATUS:
            lead = None
        d["lead_id"] = lead.id if lead else None
        d["client"] = (lead.name or "") if lead else ""
        d["lead_status"] = (lead.status or "") if lead else ""
        out.append(_with_speaker(_with_banquet(d, lead), names))
    return {"calls": out, "found": found, "stats": stats}


# ---------------------------------------------------------------- запись разговора: откуда панель её берёт

def record_url_ok(url: str) -> bool:
    """Запись панель скачивает сама (и отдаёт браузеру), поэтому адрес проверяем: только http(s),
    не внутренний адрес сервера, а если задан ZAYAVKI_MEGAFON_RECORD_HOSTS — только эти домены."""
    try:
        u = urlsplit(url)
    except ValueError:
        return False
    host = (u.hostname or "").lower()
    if u.scheme not in ("http", "https") or not host:
        return False
    allowed = get_settings().megafon_record_hosts
    if allowed and not any(host == h or host.endswith("." + h) for h in allowed):
        return False
    try:
        infos = socket.getaddrinfo(host, u.port or (443 if u.scheme == "https" else 80), type=socket.SOCK_STREAM)
    except OSError:
        return False
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
            return False
    return True


KEY_NAMES = ("crm_token", "ats_domain", "ats_key")


def keys(s: Session) -> dict:
    """Ключи ВАТС: те, что передала консоль («Подключения → ВАТС МегаФон», лежат в настройках панели),
    а если их нет — из .env сервера (ZAYAVKI_MEGAFON_…)."""
    from .models import Setting

    cfg = get_settings()
    env = {"crm_token": cfg.megafon_crm_token, "ats_domain": cfg.megafon_ats_domain, "ats_key": cfg.megafon_ats_key}
    out = {}
    for name in KEY_NAMES:
        row = s.get(Setting, "megafon_" + name)
        out[name] = (row.value if row and row.value else env[name]) or ""
    return out


def ats_domain_of(value: str) -> str:
    """Из «https://vats123.megapbx.ru/crmapi/v1» (так адрес показан в кабинете) — «vats123.megapbx.ru».
    Чужой домен не принимаем: по этому адресу панель отправляет ключ АТС."""
    v = (value or "").strip().lower()
    host = (urlsplit(v if "//" in v else "//" + v).hostname or "")
    if not re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)*\.megapbx\.ru", host):
        raise ValueError("Адрес АТС должен быть вида vats….megapbx.ru")
    return host


def save_keys(s: Session, *, crm_token: str = "", ats_url: str = "", ats_key: str = "") -> list[str]:
    """Сохраняет непустые ключи; возвращает, что изменилось."""
    from .models import Setting

    new = {"crm_token": crm_token.strip(), "ats_key": ats_key.strip(),
           "ats_domain": ats_domain_of(ats_url) if ats_url.strip() else ""}
    if new["crm_token"] and len(new["crm_token"]) < 8:
        raise ValueError("Ключ CRM слишком короткий: нужно не меньше 8 символов")
    changed = []
    for name, value in new.items():
        if not value:
            continue
        if len(value) > 255:
            raise ValueError("Слишком длинное значение")
        row = s.get(Setting, "megafon_" + name)
        if row is None:
            s.add(Setting(key="megafon_" + name, value=value))
            changed.append(name)
        elif row.value != value:
            row.value = value
            changed.append(name)
    s.flush()
    return changed


def status(s: Session, *, days: int = 7, probe: bool = False, today: date | None = None) -> dict:
    """Состояние подключения и короткая статистика звонков — для консоли и вкладки «Записи разговоров»."""
    from .models import User

    k = keys(s)
    today = today or datetime.now(get_settings().tz).date()
    d1 = today - timedelta(days=max(1, days) - 1)
    res = list_calls(s, d1=d1, d2=today, limit=1)
    since = datetime.combine(d1, time.min)
    by_manager = []
    for uid, total, talk in s.execute(
            select(Call.manager_id, func.count(Call.id), func.sum(func.coalesce(Call.duration_sec, 0)))
            .where(Call.started_at >= since).group_by(Call.manager_id)):
        u = s.get(User, uid) if uid else None
        by_manager.append({"manager": u.name if u else "Без менеджера", "calls": total, "talk_sec": int(talk or 0)})
    by_manager.sort(key=lambda x: -x["calls"])
    out = {"webhook": bool(k["crm_token"]), "ats": ats_configured(k), "ats_domain": k["ats_domain"],
           "last_call_at": (lambda d: d.isoformat() if d else None)(s.scalar(select(func.max(Call.started_at)))),
           "calls_total": s.scalar(select(func.count(Call.id))) or 0,
           "days": days, "stats": res["stats"], "by_manager": by_manager,
           "managers_with_login": s.scalar(select(func.count(User.id)).where(User.ats_login != "", User.active.is_(True))) or 0,
           "unlinked_users": sorted({u for u in s.scalars(select(Call.ats_user).where(
               Call.manager_id.is_(None), Call.ats_user != "").distinct().limit(30))} - {
               x for x in s.scalars(select(Call.ats_user).where(Call.ats_user != "").distinct())
               if ats_name(x) in {ats_name(l) for l in s.scalars(select(User.ats_login).where(User.ats_login != ""))}})}
    if probe and out["ats"]:
        try:
            fetch_history(today, today, k=k, limit=1)
            out["ats_check"] = "ok"
        except AtsError as e:
            out["ats_check"] = str(e)
    return out


def record_auth_headers(url: str, k: dict) -> dict:
    """Ключ АТС подставляем только для адресов самой АТС (на случай, если запись отдаётся по ключу)."""
    host = (urlsplit(url).hostname or "").lower()
    if k["ats_key"] and k["ats_domain"] and host == k["ats_domain"]:
        return {"X-API-KEY": k["ats_key"]}
    return {}


# ---------------------------------------------------------------- история звонков из АТС (панель → АТС)

class AtsError(Exception):
    pass


def env_keys() -> dict:
    cfg = get_settings()
    return {"crm_token": cfg.megafon_crm_token, "ats_domain": cfg.megafon_ats_domain, "ats_key": cfg.megafon_ats_key}


def ats_configured(k: dict | None = None) -> bool:
    k = k or env_keys()
    return bool(k["ats_domain"] and k["ats_key"])


def fetch_history(day_from: date, day_to: date, *, k: dict | None = None, limit: int = 2000) -> list[dict]:
    """GET https://<адрес АТС>/crmapi/v1/history/json — звонки за период (время в UTC), ключ в X-API-KEY."""
    import httpx

    cfg = get_settings()
    k = k or env_keys()
    if not ats_configured(k):
        raise AtsError("Не заданы адрес АТС и ключ АТС: впишите их в консоли, «Подключения → ВАТС МегаФон»")
    tz = cfg.tz
    start = datetime.combine(day_from, time.min, tzinfo=tz).astimezone(timezone.utc)
    end = datetime.combine(day_to + timedelta(days=1), time.min, tzinfo=tz).astimezone(timezone.utc) - timedelta(seconds=1)
    try:
        r = httpx.get(f"https://{k['ats_domain']}/crmapi/v1/history/json",
                      params={"start": start.strftime("%Y%m%dT%H%M%SZ"), "end": end.strftime("%Y%m%dT%H%M%SZ"),
                              "type": "all", "limit": limit},
                      headers={"X-API-KEY": k["ats_key"]}, timeout=30)
    except httpx.HTTPError as e:
        raise AtsError(f"АТС не ответила: {type(e).__name__}") from e
    if r.status_code == 401:
        raise AtsError("АТС не приняла ключ (401): проверьте «ключ АТС» и что интеграция включена")
    if r.status_code != 200:
        raise AtsError(f"АТС ответила {r.status_code}: {r.text[:200]}")
    try:
        data = r.json()
    except ValueError as e:
        raise AtsError("АТС ответила не списком звонков: " + r.text[:200]) from e
    if isinstance(data, dict):
        items = data.get("items") or data.get("calls") or data.get("data")
        if items is None and (data.get("error") or data.get("message")):
            raise AtsError("АТС: " + str(data.get("error") or data.get("message"))[:200])
        data = items or []
    if not isinstance(data, list):      # null или строка вместо списка — за этот день звонков нет
        return []
    return [x for x in data if isinstance(x, dict)]


def import_history(s: Session, items: list[dict]) -> dict:
    """Записывает звонки из истории АТС. Уже известный звонок (тот же id или тот же номер, направление
    и начало в пределах полутора минут) не дублируется — в нём дополняются пустые длительность и запись."""
    added = updated = skipped = 0

    def one(it: dict) -> str:
        uid = _s(it.get("uid") or it.get("callid"))
        phone = _s(it.get("client") or it.get("phone"))
        start = parse_start(it.get("start"))
        if not uid or not start:
            return ""
        norm = normalize_phone(phone)
        direction = "out" if _s(it.get("type")).lower() == "out" else "in"
        c = s.scalar(select(Call).where(or_(Call.callid == uid, Call.history_uid == uid)))
        if not c and norm:
            # тот же звонок мог прийти сообщением АТС под другим id — сводим только с такими строками и только
            # один раз. Два звонка из самой истории (перезвон через минуту) — это два разных звонка.
            c = s.scalars(select(Call).where(
                Call.source == "hook", Call.history_uid == "", Call.phone_norm == norm, Call.direction == direction,
                Call.started_at >= start - timedelta(seconds=90), Call.started_at <= start + timedelta(seconds=90))).first()
            if c:
                c.history_uid = uid[:64]
        fresh = c is None
        if fresh:
            c = Call(callid=uid[:64], started_at=start)
            s.add(c)
        before = (c.status, c.duration_sec, c.record_url)
        _fill(s, c, {"phone": phone, "diversion": it.get("diversion"), "user": it.get("user"),
                     "groupRealName": it.get("group_name")})
        c.direction = direction
        if fresh:
            c.started_at = start
        st = _s(it.get("status")).lower()
        if st and (fresh or not c.status or c.status.lower() in STATUS_NAMES):
            c.status = STATUS_NAMES.get(st, _s(it.get("status"))[:16])   # заодно выправляет статусы прежних загрузок
        try:
            dur = int(float(_s(it.get("duration")) or 0))
        except ValueError:
            dur = 0
        if dur and not c.duration_sec:
            c.duration_sec = dur
        elif fresh:
            c.duration_sec = dur
        rec = _s(it.get("record") or it.get("link"))
        if rec and not c.record_url:
            c.record_url = rec
        if _s(it.get("rating")) and c.rating is None:
            _set_rating(c, it.get("rating"))
        s.flush()
        return "added" if fresh else "updated" if before != (c.status, c.duration_sec, c.record_url) else ""

    for it in items:
        try:
            with s.begin_nested():      # звонок с неожиданными данными пропускаем, остальные записываем
                res = one(it)
        except Exception:
            log.exception("История АТС: звонок не записан")
            skipped += 1
            continue
        added += res == "added"
        updated += res == "updated"
    return {"added": added, "updated": updated, "skipped": skipped, "seen": len(items)}
