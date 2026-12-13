from datetime import date, datetime, timedelta


def test_gauges_order_and_weights(session):
    """Андрей 13.12: шкалы и веса — брони на 30 дней и праздники месяца главные, Директ — меньше."""
    from partyhub.pipeline.business_weather import WEIGHTS, business_weather

    g = business_weather(session, date(2026, 12, 11), {}, [])["gauges"]
    keys = [x["key"] for x in g]
    assert keys[:4] == ["bookings_ahead", "parties_month", "in_work", "conversion"]
    assert {x["key"]: x for x in g}["parties_month"]["label"] == "Праздники в декабре"
    assert sum(WEIGHTS.values()) == 100 and WEIGHTS["bookings_ahead"] > WEIGHTS["cpl"]


def test_season_norm_follows_last_year(session):
    """Норма дня — как год назад (тот же день недели, ±3 дня) × тренд: в новогодние каникулы — мало, это не провал."""
    from partyhub.models import PartyHistory
    from partyhub.pipeline.seasonality import Season, forecast, special_of

    d0 = date(2025, 11, 1)
    for i in range(120):  # ноябрь–февраль 2025/26: 4 в день, в каникулы 31.12–11.01 — по 1
        d = d0 + timedelta(days=i)
        n = 1 if date(2025, 12, 31) <= d <= date(2026, 1, 11) else 4
        session.add(PartyHistory(party_date=d, sold_date=d - timedelta(days=10), parties=n))
    for i in range(1, 92):  # последние 91 день 2026 — тоже 4 в день, тренд 1
        d = date(2026, 12, 11) - timedelta(days=i)
        if d >= date(2026, 9, 11):
            session.add(PartyHistory(party_date=d, sold_date=d - timedelta(days=10), parties=4))
    session.commit()
    s = Season(session, date(2026, 12, 11))
    assert abs(s.norm(date(2026, 12, 9)) - 4) < 0.6
    assert s.norm(date(2027, 1, 5)) < 2  # каникулы
    assert s.share(0) == 1 and s.share(30) < 0.2  # записываются за 10 дней
    assert special_of(date(2027, 1, 5))["kind"] == "new_year"
    f = forecast(session, date(2026, 12, 11))
    assert any(w["mark"] == "dip" for w in f["weeks"][:6])


def test_forecast_months_match_parties_chart(session):
    """Андрей 13.12.2026: «записано» в прогнозе = праздники на графике по месяцам; прогноз не меньше записанного."""
    from partyhub.models import PartyHistory
    from partyhub.pipeline.bookings_by_day import parties_by_month
    from partyhub.pipeline.seasonality import forecast

    today = date(2026, 12, 13)
    for i in range(500):
        d = date(2025, 9, 1) + timedelta(days=i)
        if d < date(2027, 1, 20):
            session.add(PartyHistory(party_date=d, sold_date=min(today, d - timedelta(days=12)), parties=3))
    session.commit()
    f = forecast(session, today)["months"]
    assert [(m["year"], m["month"]) for m in f[:2]] == [(2026, 12), (2027, 1)] and len(f) == 12
    chart = {(r["year"], r["month"]): r["parties"] for r in parties_by_month(session, today)}
    for m in f[:2]:
        assert m["booked"] == chart[(m["year"], m["month"])]
        assert m["forecast"] >= m["booked"]
    assert f[0]["year_ago"] == 93 and "Новогодние каникулы" in f[0]["special"]


def test_month_forecast_pickup_and_pace(session):
    """Андрей 13.12.2026: 13-го к декабрю прибавляем только то, что в прошлом году докупили на его оставшиеся дни после
    13-го, и меньше, если брони сейчас идут медленнее, чем год назад."""
    from partyhub.models import PartyHistory
    from partyhub.pipeline.seasonality import month_forecast

    today = date(2026, 12, 13)
    for i in range(400):  # прошлый год: на каждый день 2 праздника, один куплен за 20 дней, второй — за 3 дня
        d = date(2025, 11, 1) + timedelta(days=i)
        if d >= today:
            break
        session.add(PartyHistory(party_date=d, sold_date=d - timedelta(days=20), parties=1))
        session.add(PartyHistory(party_date=d, sold_date=d - timedelta(days=3), parties=1))
    for i in range(18):  # этот год: на оставшиеся дни декабря уже по одной брони, но продают вдвое медленнее
        d = today + timedelta(days=1 + i)
        session.add(PartyHistory(party_date=d, sold_date=d - timedelta(days=20), parties=1))
    session.commit()
    m = month_forecast(session, today, n_months=2)[0]
    assert m["factor_kind"] == "pace" and m["factor"] < 1
    assert m["pickup_ly"] is not None and m["pickup"] < m["pickup_ly"]
    assert m["forecast"] >= m["booked"]
