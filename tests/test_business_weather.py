"""«Погода в бизнесе»: шкалы, итог и прогноз броней на 30 дней."""
from datetime import date, datetime, timedelta

from partyhub.models import Lead
from partyhub.pipeline.business_weather import _score, business_weather, kind_of


def _lead(session, created, status="new", party=None):
    session.add(Lead(first_touch_at=created, last_touch_at=created, channel="form", source_label="SEO", status=status,
                     party_date=party))


def test_score_scale():
    assert _score(1.0) == 50 and _score(1.5) == 100 and _score(0.5) == 0 and _score(2.0) == 100 and _score(None) is None
    assert kind_of(80)[0] == "sun" and kind_of(60)[0] == "part" and kind_of(40)[0] == "cloud" and kind_of(10)[0] == "rain"


def test_business_weather_gauges_and_forecast(session):
    today = date(2026, 12, 1)
    # 20 праздников прошло за прошлые 30 дней, 15 впереди (из них 6 в субботу 5.12)
    for i in range(20):
        _lead(session, datetime(2026, 10, 20, 12), "prepaid", today - timedelta(days=1 + i))
    for i in range(9):
        _lead(session, datetime(2026, 11, 20, 12), "booked", today + timedelta(days=10 + i))
    for _ in range(6):
        _lead(session, datetime(2026, 11, 21, 12), "booked", date(2026, 12, 5))
    _lead(session, datetime(2026, 11, 21, 12), "lost", date(2026, 12, 5))  # отказ — не бронь
    # заявки: 14 за последнюю неделю, по 7 в каждой из 4 недель до неё
    for i in range(14):
        _lead(session, datetime(2026, 11, 24 + i % 7, 12))
    for i in range(28):
        _lead(session, datetime(2026, 10, 27) + timedelta(days=i, hours=12))
    session.flush()
    regions = [{"top10": 30, "prev_top10": 20}, {"top10": 10, "prev_top10": 20}]
    b = business_weather(session, today, {"leads_all": 100, "bookings_all": 30, "cpl": None, "cpb": None}, regions)
    g = {x["key"]: x for x in b["gauges"]}
    assert g["bookings_ahead"]["value"] == 15 and 20 <= g["bookings_ahead"]["score"] <= 35  # 15 против нормы ~17–20
    assert g["conversion"]["score"] == 50  # 30% при цели 30%
    assert g["seo"]["value"] == 0 and g["seo"]["score"] == 50
    assert g["cpl"]["score"] is None and g["cpb"]["score"] is None  # нет Директа — шкала не считается
    s = b["summary"]
    assert s["bookings_ahead"] == 15 and s["bookings_held"] == 20 and s["score"] is not None
    assert sum(w["bookings"] for w in b["weeks"]) == 15 and b["weeks"][0]["bookings"] == 6
    assert {d["day"]: d["bookings"] for d in b["weekdays"]}["Сб"] >= 6


def test_far_weeks_are_judged_by_lead_time(session):
    """Записываются за 5–15 дней: на третью неделю мало броней — это норма, а не провал."""
    today = date(2026, 12, 1)
    for i in range(60):  # история: 60 праздников за 90 дней, запись за 5–15 дней
        party = today - timedelta(days=1 + i)
        _lead(session, datetime.combine(party - timedelta(days=5 + i % 11), datetime.min.time()), "done", party)
    for i in range(6):  # впереди: ближайшая неделя забита, дальние почти пусты
        _lead(session, datetime(2026, 11, 28, 12), "booked", today + timedelta(days=i))
    _lead(session, datetime(2026, 11, 28, 12), "booked", today + timedelta(days=16))
    session.flush()
    b = business_weather(session, today, {"leads_all": 0, "bookings_all": 0}, [])
    w = b["weeks"]
    assert w[0]["expected"] > w[2]["expected"] > 0  # дальше — меньше ожидаемых броней
    assert w[3]["expected"] < 3 and w[3]["kind"] == "na"  # слишком мало, чтобы судить
    assert b["summary"]["bookings_expected"] < 20  # без поправки было бы 20 (60 праздников / 90 дней × 30)
