from datetime import date, datetime, timedelta


def test_gauges_order_and_weights(session):
    """Андрей 13.12: шкалы и веса — брони на 30 дней и праздники месяца главные, Директ — меньше."""
    from partyhub.pipeline.business_weather import WEIGHTS, business_weather

    g = business_weather(session, date(2026, 12, 11), {}, [])["gauges"]
    keys = [x["key"] for x in g]
    assert keys[:4] == ["bookings_ahead", "parties_month", "in_work", "conversion"]
    assert {x["key"]: x for x in g}["parties_month"]["label"] == "Пакеты в декабре"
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


def test_month_forecast_caps_full_weekends(session):
    """Андрей 14.12.2026: выходные бронируются быстрее — если выходной уже записан до максимума, на него ничего не добавляем."""
    from partyhub.models import PartyHistory
    from partyhub.pipeline.seasonality import month_forecast

    today = date(2026, 12, 14)  # понедельник
    for i in range(420):  # прошлые годы: в субботу 6 праздников, 3 из них куплены за 2 дня
        d = date(2025, 10, 1) + timedelta(days=i)
        if d >= today:
            break
        n = 6 if d.weekday() == 5 else 1
        session.add(PartyHistory(party_date=d, sold_date=d - timedelta(days=30), parties=n - (3 if n == 6 else 0)))
        if n == 6:
            session.add(PartyHistory(party_date=d, sold_date=d - timedelta(days=2), parties=3))
    sat = date(2026, 12, 19)
    session.add(PartyHistory(party_date=sat, sold_date=today - timedelta(days=10), parties=6))  # суббота уже полная
    session.commit()
    m = month_forecast(session, today, n_months=1)[0]
    w = {x["date"]: x for x in m["weekends"]}
    assert w["2026-12-19"]["booked"] == 6 and w["2026-12-19"]["cap"] == 6
    assert m["capped"] >= 3  # на полную субботу 3 «обычных поздних» не добавились


def test_bookings_by_day_has_leads_and_qualified(session):
    """Андрей 15.12.2026: в «Бронях по дням» — заявки за день: все (без спама) и целевые."""
    from datetime import datetime

    from partyhub.models import Lead
    from partyhub.pipeline.bookings_by_day import bookings_by_day

    at = datetime(2026, 12, 5, 12)
    for st, q in (("new", None), ("discussing", None), ("spam", None), ("discussing", False), ("new", True)):
        session.add(Lead(first_touch_at=at, last_touch_at=at, channel="form", source_label="x", status=st, qualified=q))
    session.flush()
    r = {x["date"]: x for x in bookings_by_day(session, date(2026, 12, 15))["rows"]}["2026-12-05"]
    assert (r["leads"], r["qualified"]) == (4, 2)


def test_packages_counted_everywhere(session):
    """Андрей 19.12.2026: в консоли считаем пакеты — бронь журнала на две комнаты = 2 пакета."""
    from datetime import datetime

    from partyhub.models import CrmRecord
    from partyhub.pipeline.bookings_by_day import parties_by_month

    for ext, pk in (("1", 1), ("2", 2)):
        session.add(CrmRecord(entity="panel", external_id=ext, phone="+7926000000" + ext, status_raw="бронь оплачена",
                              status="prepaid", created_at=datetime(2026, 12, 1, 10), booked_at=date(2026, 12, 1),
                              slot_date=date(2026, 12, 20), packages=pk))
    session.commit()
    dec = [r for r in parties_by_month(session, date(2026, 12, 19)) if (r["year"], r["month"]) == (2026, 12)][0]
    assert dec["parties"] == 3



def test_free_and_cancelled_panel_bookings(session):
    """Андрей 20.12.2026: бесплатная бронь панели — ни заявка, ни бронь, ни праздник; отмена директором —
    не праздник; без возврата — бронь оформлена, с возвратом — нет. Признаки панели главнее брони YCLIENTS."""
    from partyhub.collectors.zayavki import parse_leads
    from partyhub.models import CrmRecord, Lead
    from partyhub.pipeline.bookings_by_day import parties_by_month
    from partyhub.pipeline.business_weather import lead_funnel
    from partyhub.pipeline.merge import rebuild_leads
    from partyhub.pipeline.metrics import cancelled_bookings

    base = {"status": "бронь оплачена", "prepaid_at": "2026-12-02", "prepaid_amount": 5000, "created_at": "2026-12-01T10:00:00",
            "booking_date": "2026-12-20", "booking_time": "11:00", "booking_room": "Монако", "packages": 2}
    items = [
        {**base, "id": 1, "phone": "+79260000101"},
        {**base, "id": 2, "phone": "+79260000102", "free": True},
        {**base, "id": 3, "phone": "+79260000103", "status": "отказ", "booking_date": None, "booking_time": "", "booking_room": "",
         "holiday_date": "2026-12-20", "cancel_kind": "keep", "cancelled_at": "2026-12-05T12:00:00"},
        {**base, "id": 4, "phone": "+79260000104", "status": "отказ", "booking_date": None, "booking_time": "", "booking_room": "",
         "cancel_kind": "refund", "cancelled_at": "2026-12-06T12:00:00"},
    ]
    touches, recs = parse_leads(items, date(2026, 12, 1), date(2026, 12, 19))
    session.add_all(touches + recs)
    # бронь YCLIENTS у бесплатной заявки — всё равно не бронь
    session.add(CrmRecord(entity="booking", external_id="y2", phone="+79260000102", status="booked", created_at=datetime(2026, 12, 1, 11)))
    session.commit()
    rebuild_leads(session)
    session.commit()
    st = {l.phone[-1]: (l.status, l.party_date, l.booked_at) for l in session.query(Lead)}
    assert st["1"][0] == "prepaid" and st["2"][0] == "spam"
    assert st["3"] == ("prepaid", None, date(2026, 12, 2))      # бронь оформлена, праздника нет
    assert st["4"][0] == "lost" and st["4"][1] is None
    dec = [r for r in parties_by_month(session, date(2026, 12, 19)) if (r["year"], r["month"]) == (2026, 12)][0]
    assert dec["parties"] == 2                                   # только заявка 1, два пакета
    assert lead_funnel(session, date(2026, 12, 1), date(2026, 12, 19)) == (3, 3, 2)   # отмена без возврата — бронь дня отмены, как в панели
    assert cancelled_bookings(session, date(2026, 12, 1), date(2026, 12, 31)) == {"refund": 1, "keep": 1}
