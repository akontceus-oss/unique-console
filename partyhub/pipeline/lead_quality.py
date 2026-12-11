"""Качество заявок по площадкам: сколько целевых, почему остальные не целевые, брони и конверсия.

Андрей 09.12.2026: «сегодня 7 заявок, квалифицированных 2 — откуда целевые, откуда нет». Целевые — как в
«Сводке» панели заявок. Не целевые делим по причине, а заявки, с которыми ещё не поговорили («новая»,
«написали, ждём ответа»), — отдельно: это не мусор, просто ещё не ясно.
Брони и конверсия — как в «Сводке»: брони из целевых заявок периода / целевые заявки.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta

from sqlalchemy import select

from ..config import load_rules
from ..models import Lead
from . import channels as C

BUCKETS = [  # ключ, подпись
    ("qualified", "Целевые"),
    ("pending", "Ещё не ясно"),
    ("no_contact", "Не дозвонились / пропали"),
    ("ride", "Просто покататься"),
    ("junk", "Нецелевые"),
]
RAW_BUCKET = {
    "новая": "pending", "написали, ждём ответа": "pending",
    "не дозвонились": "no_contact", "перестал отвечать": "no_contact",
    "просто покататься": "ride", "нецелевой лид": "junk",
}


def bucket_of(lead: Lead) -> str | None:
    """Корзина заявки; None — удалённая в панели (её нет и в «Сводке»)."""
    raw = (lead.status_raw or "").strip().lower()
    if raw == "удалена":
        return None
    if raw:
        return RAW_BUCKET.get(raw, "qualified")
    # заявка не из панели (звонок без заявки, Битрикс): спам — нецелевая, новая — ещё не ясно
    return {"spam": "junk", "new": "pending"}.get(lead.status, "qualified")


def lead_quality(session, d1: date, d2: date) -> list[dict]:
    """Строки по площадкам (+ «Все площадки» первой): заявки, корзины, брони из целевых, конверсия."""
    booked = set(load_rules()["leads"]["booked_statuses"])
    start, end = datetime.combine(d1, datetime.min.time()), datetime.combine(d2 + timedelta(days=1), datetime.min.time())
    leads = session.scalars(select(Lead).where(Lead.first_touch_at >= start, Lead.first_touch_at < end)).all()
    # Андрей 11.12: «Сайт (без рекламы)» — двумя строками, по сайтам
    from .site_breakdown import SITE_NAMES, lead_sites
    sites = lead_sites(session, d1, d2) if any(lead.source_channel == C.SITE for lead in leads) else {}
    agg: dict[str, dict] = defaultdict(lambda: {k: 0 for k, _ in BUCKETS} | {"leads": 0, "bookings": 0})
    for lead in leads:
        b = bucket_of(lead)
        if b is None:
            continue
        name = lead.source_channel or C.NONE
        if name == C.SITE:
            name = f"{C.SITE} · {SITE_NAMES[sites.get(lead.id, '')]}"
        for key in (name, "__all__"):
            a = agg[key]
            a["leads"] += 1
            a[b] += 1
            a["bookings"] += int(b == "qualified" and lead.status in booked)
    rows = []
    for name, a in agg.items():
        q = a["qualified"]
        rows.append({"source": "Все площадки" if name == "__all__" else name, "total": name == "__all__", **a,
                     "qualified_share": round(q / a["leads"], 4) if a["leads"] else None,
                     "conversion": round(a["bookings"] / q, 4) if q else None})
    rows.sort(key=lambda r: (not r["total"], r["source"] == C.NONE, -r["qualified"], -r["leads"]))
    return rows
