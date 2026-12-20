"""Брони по дням месяца с прошлыми годами (Андрей 11.12.2026).

День брони — как в плитке «Брони»: Lead.booked_at (предоплата в панели, запись в YCLIENTS), без него — день заявки.
Для месяца периода отдаём каждый год, где в этом месяце есть брони: так декабрь 2026 видно рядом с декабрём 2025 и 2024.
"""
from __future__ import annotations

import calendar
from collections import Counter
from datetime import date, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import load_rules
from ..config import get_settings
from ..models import BookingHistory, Lead, PartyHistory


def _per_day(session: Session, until: date) -> tuple[Counter, dict]:
    """Брони по дням до until: история из Google-таблицы «Брони» до её последнего дня, дальше — заявки консоли."""
    booked = set(load_rules()["leads"]["booked_statuses"])
    per: Counter = Counter()
    for booked_at, first, pk in session.execute(select(Lead.booked_at, Lead.first_touch_at, Lead.packages).where(Lead.status.in_(booked))):
        d = booked_at or (first.date() if first else None)
        if d and d <= until:
            per[d] += max(1, pk or 1)  # Андрей 19.12.2026: продано пакетов в день
    hist = dict(session.execute(select(BookingHistory.date, BookingHistory.bookings)).all()) if get_settings().module_on("bookings") else {}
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
    # Андрей 15.12.2026: рядом с бронями — заявки за день: все (без спама) и целевые (как в «Сводке» панели)
    from sqlalchemy import and_, case, func, or_

    from ..models import Lead

    m1 = date(y, month_of.month, 1)
    m2 = date(y, month_of.month, calendar.monthrange(y, month_of.month)[1])
    is_q = or_(Lead.qualified.is_(True), and_(Lead.qualified.is_(None), Lead.status.notin_(("new", "spam"))))
    lead_rows = session.execute(select(func.date(Lead.first_touch_at), func.count(), func.sum(case((is_q, 1), else_=0)))
                                .where(Lead.first_touch_at >= m1, Lead.first_touch_at < m2 + timedelta(days=1),
                                       Lead.status != "spam").group_by(func.date(Lead.first_touch_at))).all()
    per_lead = {(d if isinstance(d, date) else date.fromisoformat(str(d)[:10])): (int(n), int(q or 0)) for d, n, q in lead_rows}
    for r in rows:
        n, q = per_lead.get(date.fromisoformat(r["date"]), (0, 0))
        r["leads"], r["qualified"] = n, q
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


def party_pairs(session: Session) -> list[tuple[date, date, int]]:
    """Праздники: (день праздника, день продажи, сколько). Один источник и для «Праздников по месяцам», и для
    прогноза (Андрей 13.12.2026: в прогнозе «записано» расходилось с графиком — считали по-разному)."""
    rows = session.execute(select(PartyHistory.party_date, PartyHistory.sold_date, PartyHistory.parties)).all() \
        if get_settings().module_on("bookings") else []
    slots = panel_slots(session)
    if slots:
        # с месяца, где начинается журнал панели, — только журнал (как в панели), раньше — история YCLIENTS
        panel_from = min(p for p, _, _ in slots).replace(day=1)
        pairs: list[tuple[date, date, int]] = [(p, s, n) for p, s, n in rows if p < panel_from]
        pairs += [(p, s, n) for p, s, n in slots]
    else:
        cutoff = max((r[1] for r in rows), default=None)
        pairs = [(p, s, n) for p, s, n in rows]
        booked = set(load_rules()["leads"]["booked_statuses"])
        for party, sold, first, pk in session.execute(select(Lead.party_date, Lead.booked_at, Lead.first_touch_at, Lead.packages)
                                                      .where(Lead.status.in_(booked), Lead.party_date.is_not(None))):
            sold = sold or (first.date() if first else None)
            if sold is None or (cutoff and sold <= cutoff):
                continue  # до перехода на панель — праздник уже есть в истории YCLIENTS
            pairs.append((party, sold, max(1, pk or 1)))
    return pairs


def parties_by_month(session: Session, today: date) -> list[dict]:
    """Праздники по месяцам — по дате праздника (Андрей 11.12.2026), включая записанные на будущие дни.

    До последнего дня истории YCLIENTS (по дню продажи) — история, дальше — брони панели с датой праздника.
    sold_by_today — сколько праздников этого месяца было записано к тому же числу (для сравнения с прошлым годом).
    """
    pairs = party_pairs(session)
    if not pairs:
        return []
    total: Counter = Counter()
    for p, s, n in pairs:
        if s <= today:
            total[(p.year, p.month)] += n
    last = max(total) if total else (today.year, today.month)
    first = min(total) if total else (today.year, today.month)
    out = []
    y, m = first
    while (y, m) <= max(last, (today.year, today.month)):
        # к этому же числу: для месяца, который в этом цикле ещё идёт или впереди (с текущего месяца на год вперёд),
        # прошлогодние строки режем по «сегодня минус k лет» — сколько было записано на тот момент
        cycle_year = today.year if m >= today.month else today.year + 1
        k = cycle_year - y
        cut = today if k <= 0 else _shift_years(today, -k)
        sold_by = sum(n for p, s_, n in pairs if (p.year, p.month) == (y, m) and s_ <= cut)
        # Андрей 13.12.2026: праздник — тот, что уже прошёл; бронь — праздник впереди
        passed = sum(n for p, s_, n in pairs if (p.year, p.month) == (y, m) and p < today and s_ <= today)
        out.append({"year": y, "month": m, "parties": total.get((y, m), 0), "sold_by_today": sold_by, "passed": passed,
                    "current": (y, m) == (today.year, today.month), "future": (y, m) > (today.year, today.month),
                    "as_of": today.isoformat()})
        y, m = (y, m + 1) if m < 12 else (y + 1, 1)
    return out


def _shift_years(d: date, years: int) -> date:
    try:
        return d.replace(year=d.year + years)
    except ValueError:  # 29 февраля
        return d.replace(year=d.year + years, day=28)


# статусы, с которыми журнал записи панели не показывает бронь (zayavki/app/booking.py)
SLOT_EXCLUDED = {"отказ", "далеко", "нецелевой лид", "просто покататься", "другое", "удалена",
                 "отмена с возвратом", "отмена без возврата", "бесплатная бронь"}


def panel_slots(session: Session) -> list[tuple[date, date, int]]:
    """Праздники в журнале записи панели (Андрей 12.12.2026: консоль должна совпадать с панелью):
    (день праздника, день продажи) для заявок с датой, временем и комнатой брони."""
    from ..models import CrmRecord

    out = []
    for slot, booked, created, raw, pk in session.execute(
            select(CrmRecord.slot_date, CrmRecord.booked_at, CrmRecord.created_at, CrmRecord.status_raw, CrmRecord.packages)
            .where(CrmRecord.entity == "panel", CrmRecord.slot_date.is_not(None))):
        if (raw or "").strip().lower() in SLOT_EXCLUDED:
            continue
        out.append((slot, booked or created.date(), max(1, pk or 1)))  # Андрей 19.12.2026: считаем пакеты
    return out
