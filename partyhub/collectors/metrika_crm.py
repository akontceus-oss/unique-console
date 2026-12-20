"""Статусы заявок → Метрика как заказы CRM, чтобы Директ учился на качестве заявок, а не на их числе.

Метод: POST /cdp/api/v1/counter/{counterId}/data/simple_orders (упрощённые данные о заказах, CSV).
Документация: https://yandex.ru/dev/metrika/ru/data-import/simple-orders-data

Как статусы превращаются в цели Метрики (цели CRM Метрика создаёт сама после первой загрузки):
- в работе → IN_PROGRESS → цель «CRM: Заказ создан»;
- бронь, предоплата → PAID с суммой → «CRM: Заказ создан» и «CRM: Заказ оплачен»;
- отказ → CANCELLED, нецелевой → SPAM: целей нет, но в отчётах видно «отменён» и «спам».
Плюс своя цель «JavaScript-событие» `qualified_lead` («Квалифицированная заявка») — у всех живых
клиентов, в том числе у отказов «дорого», «далеко». На неё и на «CRM: Заказ оплачен» учится стратегия.

Заявка находит визиты в Метрике по ClientID (самое точное) и по телефону (нужно «Дополнительные
настройки отслеживания» в настройках счётчика). Заказ отправляется заново, только когда изменилось
что-то из отправляемого; id заказа — первое обращение заявки, он не меняется при пересборке.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from datetime import datetime, timedelta

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import get_settings, load_rules
from ..models import CrmOrderUpload, CrmRecord, Lead, SyncCursor, Touch
from ..pipeline.normalize import now_local

ORDERS_URL = "https://api-metrika.yandex.net/cdp/api/v1/counter/{counter}/data/simple_orders"
GOALS_URL = "https://api-metrika.yandex.net/management/v1/counter/{counter}/goals"
CURSOR = "metrika_crm_orders"

QUALIFIED_GOAL = "qualified_lead"
QUALIFIED_NAME = "Квалифицированная заявка"

# Статус панели заявок (в нижнем регистре) → (статус заказа в Метрике, квалифицированная ли заявка).
# None — не отправлять (заявку ещё не разобрали). «удалена» отправляется как SPAM, только если заказ уже
# уходил раньше (тестовые и дубли в Метрику не нужны вовсе).
PANEL_STATUSES: dict[str, tuple[str | None, bool]] = {
    "новая": (None, False),
    "не дозвонились": ("IN_PROGRESS", False),
    "перестал отвечать": ("IN_PROGRESS", False),
    "обсуждаем": ("IN_PROGRESS", True),
    "информация отправлена": ("IN_PROGRESS", True),
    "думает": ("IN_PROGRESS", True),
    "назначена экскурсия": ("IN_PROGRESS", True),
    "бронь оплачена": ("PAID", True),
    "отказ": ("CANCELLED", True),
    "далеко": ("CANCELLED", True),
    "другое": ("CANCELLED", True),
    "просто покататься": ("CANCELLED", False),
    "отмена с возвратом": ("CANCELLED", True),    # праздник отменили, предоплату вернули
    "отмена без возврата": ("PAID", True),        # праздник отменили, предоплата осталась у нас — бронь оформлена
    "бесплатная бронь": ("SPAM", False),          # свои, бартер: в Метрику не нужна (уходит, только если заказ уже был)
    "нецелевой лид": ("SPAM", False),
    "удалена": ("SPAM", False),
}
# Заявки не из панели (YCLIENTS, Битрикс24): по статусу платформы.
PLATFORM_STATUSES: dict[str, tuple[str | None, bool]] = {
    "new": (None, False),
    "in_progress": ("IN_PROGRESS", False),
    "booked": ("PAID", True),
    "prepaid": ("PAID", True),
    "done": ("PAID", True),
    "lost": ("CANCELLED", True),
    "spam": ("SPAM", False),
}
PAID_PLATFORM = ("booked", "prepaid", "done")


def config() -> dict:
    cfg = {"enabled": False, "every_minutes": 60, "max_age_days": 90, "qualified_goal": QUALIFIED_GOAL}
    cfg.update(load_rules().get("crm_orders") or {})
    return cfg


class MetrikaCrmClient:
    def __init__(self, token: str, counter_id: str, http: httpx.Client | None = None):
        if not token or not counter_id:
            raise ValueError("Не заданы METRIKA_TOKEN и METRIKA_COUNTER_ID")
        # заказы — в первый счётчик, как и офлайн-конверсии
        self.counter = str(counter_id).split(",")[0].strip()
        self.headers = {"Authorization": f"OAuth {token}"}
        self.http = http or httpx.Client(timeout=120)

    def upload_orders(self, csv_text: str) -> dict:
        r = self.http.post(ORDERS_URL.format(counter=int(self.counter)), headers=self.headers,
                           params={"merge_mode": "SAVE", "delimiter_type": "COMMA"},
                           files={"file": ("orders.csv", csv_text.encode("utf-8"), "text/csv")})
        if r.status_code >= 400:
            raise RuntimeError(f"Метрика ответила {r.status_code}: {r.text[:300]}")
        return r.json()

    def goals(self) -> list[dict]:
        r = self.http.get(GOALS_URL.format(counter=int(self.counter)), headers=self.headers)
        r.raise_for_status()
        return r.json().get("goals", [])

    def create_action_goal(self, identifier: str, name: str) -> dict:
        body = {"goal": {"name": name, "type": "action", "conditions": [{"type": "exact", "url": identifier}]}}
        r = self.http.post(GOALS_URL.format(counter=int(self.counter)), headers=self.headers, json=body)
        if r.status_code >= 400:
            raise RuntimeError(f"Метрика ответила {r.status_code}: {r.text[:300]}")
        return r.json().get("goal", {})


def client_from_settings() -> MetrikaCrmClient:
    s = get_settings()
    return MetrikaCrmClient(s.metrika_token, s.metrika_counter_id)


# ------------------------------------------------------------------ заказы ---
def _phone_digits(phone: str | None) -> str:
    return re.sub(r"\D", "", phone or "")


def _panel_raw_status(session: Session, lead: Lead) -> str | None:
    """Исходный статус панели заявок, если статус заявки взят из панели."""
    ext = lead.crm_external_id or ""
    if not ext.startswith("panel:"):
        return None
    rec = session.scalar(select(CrmRecord).where(CrmRecord.entity == "panel", CrmRecord.external_id == ext[6:]).limit(1))
    return (rec.status_raw or "").strip().lower() if rec else None


def classify(session: Session, lead: Lead) -> tuple[str | None, bool]:
    """(статус заказа или None — не отправлять, квалифицированная ли заявка)."""
    if lead.status in PAID_PLATFORM:  # дату брони вписали — это бронь, даже если статус в панели не сменили
        return "PAID", True
    raw = _panel_raw_status(session, lead)
    if raw is not None and raw in PANEL_STATUSES:
        return PANEL_STATUSES[raw]
    return PLATFORM_STATUSES.get(lead.status, (None, False))


def build_orders(session: Session) -> list[dict]:
    """Все заявки за окно, которые надо (пере)отправить: новый заказ или изменилось что-то из отправляемого."""
    cfg = config()
    since = now_local() - timedelta(days=int(cfg["max_age_days"]))
    goal = cfg["qualified_goal"]
    sent = {u.lead_key: u for u in session.scalars(select(CrmOrderUpload))}
    out = []
    for lead in session.scalars(select(Lead).where(Lead.last_touch_at >= since).order_by(Lead.first_touch_at)):
        touches = session.scalars(select(Touch).where(Touch.lead_id == lead.id).order_by(Touch.created_at)).all()
        if not touches:
            continue
        key = f"{touches[0].system}:{touches[0].external_id}"[:100]
        status, qualified = classify(session, lead)
        raw = _panel_raw_status(session, lead)
        if status is None or (raw == "удалена" and key not in sent):
            continue
        cids = list(dict.fromkeys(t.ym_client_id for t in touches if t.ym_client_id))
        phone = _phone_digits(lead.phone)
        if not cids and not phone:
            continue  # Метрике не за что зацепиться
        revenue = round(float(lead.amount or 0), 2) if status == "PAID" else 0.0
        row = {
            "id": key,
            "create_date_time": f"{lead.first_touch_at:%d.%m.%Y %H:%M}",
            "client_uniq_id": phone or key,
            "client_ids": ",".join(cids),
            "phones": phone,
            "order_status": status,
            "revenue": f"{revenue:g}" if revenue else "",
            "goals": goal if qualified else "",
        }
        sig = hashlib.sha1(json.dumps(row, sort_keys=True).encode()).hexdigest()
        prev = sent.get(key)
        if prev and prev.signature == sig and prev.validation != "FAILED":
            continue
        out.append({"row": row, "signature": sig, "qualified": qualified, "revenue": revenue})
    return out


COLUMNS = ["id", "create_date_time", "client_uniq_id", "client_ids", "phones", "order_status", "revenue", "goals"]


def to_csv(orders: list[dict]) -> str:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=COLUMNS, quoting=csv.QUOTE_MINIMAL, lineterminator="\n")
    w.writeheader()
    for o in orders:
        w.writerow(o["row"])
    return buf.getvalue()


def _cursor(session: Session) -> dict:
    row = session.get(SyncCursor, CURSOR)
    try:
        return json.loads(row.value) if row and row.value else {}
    except ValueError:
        return {}


def _save_cursor(session: Session, value: dict) -> None:
    text = json.dumps(value, ensure_ascii=False)[:255]
    row = session.get(SyncCursor, CURSOR)
    if row:
        row.value = text
    else:
        session.add(SyncCursor(key=CURSOR, value=text))


def due(session: Session) -> bool:
    """Пора ли отправлять: раз в every_minutes (по умолчанию раз в час)."""
    last = _cursor(session).get("at")
    if not last:
        return True
    try:
        return now_local() - datetime.fromisoformat(last) >= timedelta(minutes=int(config()["every_minutes"]))
    except ValueError:
        return True


def summary(orders: list[dict]) -> dict:
    by = {}
    for o in orders:
        by[o["row"]["order_status"]] = by.get(o["row"]["order_status"], 0) + 1
    return {"orders": len(orders), "by_status": by, "qualified": sum(1 for o in orders if o["qualified"])}


def upload(session: Session, client: MetrikaCrmClient | None = None, force: bool = False,
           dry_run: bool = False) -> dict:
    """Отправляет изменившиеся заказы одной загрузкой. dry_run — только посчитать, ничего не отправлять."""
    if not config().get("enabled") and not (force or dry_run):
        return {"skipped": "crm_orders.enabled = false"}
    if not (force or dry_run or due(session)):
        return {"skipped": "ещё не прошёл час"}
    orders = build_orders(session)
    res = summary(orders)
    if dry_run:
        return res
    at = now_local()
    if not orders:
        _save_cursor(session, {**_cursor(session), "at": at.isoformat(timespec="minutes"), "last": 0})
        session.flush()
        return res
    client = client or client_from_settings()
    resp = (client.upload_orders(to_csv(orders)) or {}).get("uploading") or {}
    upload_id = str(resp.get("uploading_id") or resp.get("id") or "")
    validation = str(resp.get("api_validation_status") or "")
    for o in orders:
        key = o["row"]["id"]
        u = session.get(CrmOrderUpload, key) or CrmOrderUpload(lead_key=key)
        u.signature, u.order_status, u.qualified = o["signature"], o["row"]["order_status"], o["qualified"]
        u.revenue, u.sent_at, u.uploading_id, u.validation = o["revenue"], at, upload_id, validation or None
        session.add(u)
    _save_cursor(session, {"at": at.isoformat(timespec="minutes"), "last": len(orders), "uploading": upload_id,
                           "validation": validation})
    session.flush()
    return {**res, "uploading_id": upload_id, "validation": validation}


# ------------------------------------------------------------------- цели ---
def goal_identifier(goal: dict) -> str:
    return next((c.get("url") or "" for c in goal.get("conditions") or [] if goal.get("type") == "action"), "")


def check(client: MetrikaCrmClient | None = None) -> dict:
    """Есть ли в счётчике цель квалифицированной заявки и цели CRM (их Метрика создаёт после первой загрузки)."""
    client = client or client_from_settings()
    goals = client.goals()
    ident = config()["qualified_goal"]
    qualified = next((g for g in goals if goal_identifier(g) == ident), None)
    crm = [g.get("name", "") for g in goals if str(g.get("name", "")).startswith("CRM")]
    return {"counter": client.counter, "qualified_goal": bool(qualified),
            "qualified_goal_id": str((qualified or {}).get("id", "")), "crm_goals": crm}


def setup_goals(client: MetrikaCrmClient | None = None) -> dict:
    """Создаёт цель «Квалифицированная заявка» (JavaScript-событие qualified_lead), если её нет."""
    client = client or client_from_settings()
    res = check(client)
    if res["qualified_goal"]:
        return {**res, "created": False}
    goal = client.create_action_goal(config()["qualified_goal"], QUALIFIED_NAME)
    return {**res, "qualified_goal": True, "qualified_goal_id": str(goal.get("id", "")), "created": True}
