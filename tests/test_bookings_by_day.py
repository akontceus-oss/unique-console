from datetime import date, datetime

from partyhub.models import Lead
from partyhub.pipeline.bookings_by_day import bookings_by_day


def test_bookings_by_day_years(session):
    """Андрей 11.12: брони по дням месяца, прошлые годы рядом, день — booked_at, без него — день заявки."""
    def lead(booked_at, first, status="prepaid"):
        session.add(Lead(phone=None, status=status, booked_at=booked_at, first_touch_at=first, last_touch_at=first, channel="form", source_label="Сайт", source_channel="Сайт"))
    lead(date(2026, 12, 3), datetime(2026, 11, 20, 12))
    lead(date(2026, 12, 3), datetime(2026, 12, 3, 12))
    lead(None, datetime(2026, 12, 5, 15))          # без booked_at — день заявки
    lead(date(2025, 12, 3), datetime(2025, 12, 1, 12))
    lead(date(2026, 12, 4), datetime(2026, 12, 4, 12), status="lost")  # не бронь
    lead(date(2027, 12, 1), datetime(2027, 12, 1, 12))                 # будущий год не берём
    session.commit()
    res = bookings_by_day(session, date(2026, 12, 11))
    by = {(r["year"], r["day"]): r["bookings"] for r in res["rows"]}
    assert by[(2026, 3)] == 2 and by[(2026, 5)] == 1 and by[(2026, 4)] == 0
    assert {r["year"] for r in res["rows"]} == {2026} and len(res["rows"]) == 31  # прошлые годы — на «Бронях по месяцам»
    assert res["target"] == 4


def test_bookings_by_month(session):
    """Андрей 11.12: брони по месяцам; у текущего месяца прошлого года — сколько было к этому же числу."""
    from partyhub.models import BookingHistory
    from partyhub.pipeline.bookings_by_day import bookings_by_month

    session.add_all([BookingHistory(date=date(2025, 12, 4), bookings=7), BookingHistory(date=date(2025, 12, 20), bookings=3),
                     BookingHistory(date=date(2025, 11, 5), bookings=2), BookingHistory(date=date(2026, 11, 30), bookings=1)])
    session.add(Lead(phone=None, status="prepaid", booked_at=date(2026, 12, 3), first_touch_at=datetime(2026, 12, 3, 12),
                     last_touch_at=datetime(2026, 12, 3, 12), channel="form", source_label="Сайт", source_channel="Сайт"))
    session.add(Lead(phone=None, status="prepaid", booked_at=date(2026, 11, 2), first_touch_at=datetime(2026, 11, 2, 12),
                     last_touch_at=datetime(2026, 11, 2, 12), channel="form", source_label="Сайт", source_channel="Сайт"))  # перекрыто историей
    session.commit()
    rows = {(r["year"], r["month"]): r for r in bookings_by_month(session, date(2026, 12, 11))}
    assert rows[(2025, 12)]["bookings"] == 10 and rows[(2025, 12)]["to_same_day"] == 7
    assert rows[(2026, 12)]["bookings"] == 1 and rows[(2026, 12)]["current"]
    assert rows[(2026, 11)]["bookings"] == 1 and rows[(2025, 11)]["bookings"] == 2
    assert min(rows) == (2025, 11) and (2027, 1) not in rows
