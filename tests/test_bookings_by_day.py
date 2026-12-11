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
    assert by[(2026, 3)] == 2 and by[(2026, 5)] == 1 and by[(2026, 4)] == 0 and by[(2025, 3)] == 1
    assert {r["year"] for r in res["rows"]} == {2025, 2026} and len([r for r in res["rows"] if r["year"] == 2026]) == 31
    assert res["target"] == 4
