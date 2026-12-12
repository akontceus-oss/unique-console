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


def test_parties_by_month(session):
    """Андрей 11.12: праздники по месяцам — по дате праздника; история YCLIENTS до перехода на панель, дальше панель."""
    from partyhub.models import PartyHistory
    from partyhub.pipeline.bookings_by_day import parties_by_month

    session.add_all([PartyHistory(party_date=date(2025, 12, 20), sold_date=date(2025, 12, 5), parties=2),   # к 11.12.2025 — да
                     PartyHistory(party_date=date(2025, 12, 27), sold_date=date(2025, 12, 15), parties=3),  # к 11.12.2025 — нет
                     PartyHistory(party_date=date(2026, 12, 19), sold_date=date(2026, 11, 2), parties=4),
                     PartyHistory(party_date=date(2026, 11, 7), sold_date=date(2026, 11, 30), parties=1)])
    mk = lambda party, booked: Lead(phone=None, status="prepaid", party_date=party, booked_at=booked,
                                    first_touch_at=datetime(2026, 11, 1, 12), last_touch_at=datetime(2026, 11, 1, 12),
                                    channel="form", source_label="Сайт", source_channel="Сайт")
    session.add_all([mk(date(2026, 12, 20), date(2026, 12, 3)),    # продано в панели после истории — считаем
                     mk(date(2026, 12, 19), date(2026, 11, 2)),    # перенесено из YCLIENTS — уже в истории
                     mk(date(2027, 1, 10), date(2026, 12, 9))])
    session.commit()
    rows = {(r["year"], r["month"]): r for r in parties_by_month(session, date(2026, 12, 11))}
    assert rows[(2026, 12)]["parties"] == 5 and rows[(2026, 12)]["current"]
    assert rows[(2025, 12)]["parties"] == 5 and rows[(2025, 12)]["sold_by_today"] == 2
    assert rows[(2027, 1)]["parties"] == 1 and rows[(2027, 1)]["future"]
    assert rows[(2026, 11)]["parties"] == 1


def test_parties_follow_panel_journal(session):
    """Андрей 12.12: праздники в консоли = журнал панели (дата, время, комната), без отказов и удалённых."""
    from partyhub.models import CrmRecord, PartyHistory
    from partyhub.pipeline.bookings_by_day import parties_by_month
    from partyhub.pipeline.business_weather import _booked_count

    rec = lambda ext, slot, raw, booked=None: CrmRecord(entity="panel", external_id=ext, phone="79000000000", status_raw=raw,
                                                        status="prepaid", created_at=datetime(2026, 11, 20, 12), slot_date=slot, booked_at=booked)
    session.add_all([rec("1", date(2026, 12, 5), "бронь оплачена", date(2026, 11, 25)),
                     rec("2", date(2026, 12, 6), "бронь оплачена", date(2026, 12, 3)),
                     rec("3", date(2026, 12, 7), "отказ"),
                     rec("4", None, "бронь оплачена"),                       # дата праздника без слота — не в журнале
                     PartyHistory(party_date=date(2026, 12, 9), sold_date=date(2026, 11, 2), parties=5),  # перекрыто журналом
                     PartyHistory(party_date=date(2026, 11, 9), sold_date=date(2026, 11, 2), parties=3)])
    session.add(Lead(phone=None, status="prepaid", party_date=date(2026, 12, 10), booked_at=date(2026, 12, 1),
                     first_touch_at=datetime(2026, 11, 1, 12), last_touch_at=datetime(2026, 11, 1, 12),
                     channel="form", source_label="Сайт", source_channel="Сайт"))  # не из журнала — не считаем
    session.commit()
    rows = {(r["year"], r["month"]): r for r in parties_by_month(session, date(2026, 12, 4))}
    assert rows[(2026, 12)]["parties"] == 2 and rows[(2026, 12)]["sold_by_today"] == 2 and rows[(2026, 11)]["parties"] == 3
    assert _booked_count(session, date(2026, 12, 1), date(2026, 12, 31)) == 2
