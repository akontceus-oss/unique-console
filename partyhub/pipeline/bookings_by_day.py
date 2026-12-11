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


def _per_day(session: Session, until: date) -> tuple[Counter, dict]:
    """Брони по дням до until: история из Google-таблицы «Брони» до её последнего дня, дальше — заявки консоли."""
    booked = set(load_rules()["leads"]["booked_statuses"])
    per: Counter = Counter()
    for booked_at, first in session.execute(select(Lead.booked_at, Lead.first_touch_at).where(Lead.status.in_(booked))):
        d = booked_at or (first.date() if first else None)
        if d and d <= until:
            per[d] += 1
    hist = dict(session.execute(select(BookingHistory.date, BookingHistory.bookings)).all())
    if hist:
        h1, h2 = min(hist), max(hist)
        for d in [d for d in per if h1 <= d <= h2]:
            del per[d]
        for d, n in hist.items():
            if d <= until and n:
                per[d] = n
    return per, hist


def bookings_by_day(session: Session, month_of: date) -> dict:
    """Месяц периода по дням — только текущий год (Андрей 11.12: сравнение лет — на «Бронях по месяцам»)."""
    per, hist = _per_day(session, month_of.replace(day=calendar.monthrange(month_of.year, month_of.month)[1]))
    y = month_of.year
    rows = [{"year": y, "day": day, "date": date(y, month_of.month, day).isoformat(),
             "bookings": per.get(date(y, month_of.month, day), 0), "current": True}
            for day in range(1, calendar.monthrange(y, month_of.month)[1] + 1)]
    target = float((load_rules().get("economics") or {}).get("daily_bookings_target") or 4)
    return {"rows": rows, "target": target, "month": month_of.month, "year": month_of.year,
            "history_until": max(hist).isoformat() if hist else None}


def bookings_by_month(session: Session, today: date) -> list[dict]:
    """Брони по месяцам всех лет, где они есть (Андрей 11.12.2026): месяц к месяцу прошлых лет.
    У текущего месяца — ещё и сколько было к этому же числу в прошлые годы (partial_prev)."""
    per, _ = _per_day(session, today)
    by: Counter = Counter()
    for d, n in per.items():
        by[(d.year, d.month)] += n
    if not by:
        return []
    years = sorted({y for y, _ in by} | {today.year})
    out = []
    for y in years:
        for m in range(1, 13):
            if (y, m) > (today.year, today.month):
                break
            row = {"year": y, "month": m, "bookings": by.get((y, m), 0), "current": (y, m) == (today.year, today.month)}
            if m == today.month and y < today.year:
                day = min(today.day, calendar.monthrange(y, m)[1])
                row["to_same_day"] = sum(per.get(date(y, m, k), 0) for k in range(1, day + 1))
            out.append(row)
    first = min(by)
    return [r for r in out if (r["year"], r["month"]) >= first]
