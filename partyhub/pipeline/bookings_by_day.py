"""Брони по дням месяца с прошлыми годами (Андрей 11.12.2026).

День брони — как в плитке «Брони»: Lead.booked_at (предоплата в панели, запись в YCLIENTS), без него — день заявки.
Для месяца периода отдаём каждый год, где в этом месяце есть брони: так декабрь 2026 видно рядом с декабрём 2025 и 2024.
"""
from __future__ import annotations

import calendar
from collections import Counter
from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import load_rules
from ..models import BookingHistory, Lead


def bookings_by_day(session: Session, month_of: date) -> dict:
    booked = set(load_rules()["leads"]["booked_statuses"])
    per: Counter = Counter()
    for booked_at, first in session.execute(select(Lead.booked_at, Lead.first_touch_at).where(Lead.status.in_(booked))):
        d = booked_at or (first.date() if first else None)
        if d and d.month == month_of.month and d.year <= month_of.year:
            per[d] += 1
    # история из Google-таблицы «Брони»: до её последнего дня числа берём оттуда (в панели этих лет нет)
    hist = dict(session.execute(select(BookingHistory.date, BookingHistory.bookings)).all())
    if hist:
        h1, h2 = min(hist), max(hist)
        for d in [d for d in per if h1 <= d <= h2]:
            del per[d]
        for d, n in hist.items():
            if d.month == month_of.month and d.year <= month_of.year and n:
                per[d] = n
    years = sorted({d.year for d in per} | {month_of.year})
    rows = []
    for y in years:
        last = calendar.monthrange(y, month_of.month)[1]
        for day in range(1, last + 1):
            d = date(y, month_of.month, day)
            rows.append({"year": y, "day": day, "date": d.isoformat(), "bookings": per.get(d, 0),
                         "current": y == month_of.year})
    target = float((load_rules().get("economics") or {}).get("daily_bookings_target") or 4)
    return {"rows": rows, "target": target, "month": month_of.month, "year": month_of.year,
            "history_until": max(hist).isoformat() if hist else None}
