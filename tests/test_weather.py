"""Погода: сборщик Open-Meteo и связь погоды с заявками."""
from datetime import date, datetime, timedelta

import httpx
import numpy as np

from partyhub.collectors.weather import WeatherClient, WeatherCollector
from partyhub.models import Lead, WeatherDay
from partyhub.pipeline.weather import weather


def _daily(d1, n, snow=0.0):
    days = [d1 + timedelta(days=i) for i in range(n)]
    return {"time": [d.isoformat() for d in days], "temperature_2m_mean": [-2.0] * n, "temperature_2m_min": [-5.0] * n,
            "temperature_2m_max": [1.0] * n, "precipitation_sum": [snow] * n, "rain_sum": [0.0] * n,
            "snowfall_sum": [snow] * n, "pressure_msl_mean": [1012.0] * n, "sunshine_duration": [7200.0] * n}


def test_weather_collector_backfills_then_takes_recent_and_forecast(session, monkeypatch):
    from partyhub.collectors import weather as wmod

    monkeypatch.setattr(wmod, "today_local", lambda: date(2026, 12, 1))
    calls = []

    def handler(request):
        calls.append((request.url.host, dict(request.url.params)))
        if "archive" in request.url.host:
            d1 = date.fromisoformat(request.url.params["start_date"])
            d2 = date.fromisoformat(request.url.params["end_date"])
            return httpx.Response(200, json={"daily": _daily(d1, (d2 - d1).days + 1)})
        return httpx.Response(200, json={"daily": _daily(date(2026, 11, 21), 26, snow=3.0)})

    col = WeatherCollector(WeatherClient("55.75", "37.62", http=httpx.Client(transport=httpx.MockTransport(handler))))
    n = col.collect(session, date(2026, 11, 22), date(2026, 12, 1))
    assert calls[0][1]["start_date"] == "2025-12-01"  # первый сбор — год истории
    assert calls[1][1]["past_days"] == "10" and calls[1][1]["forecast_days"] == "16"
    assert n == session.query(WeatherDay).count() == 365 + 1 + 15
    today = session.query(WeatherDay).filter_by(date=date(2026, 12, 1)).one()
    assert today.forecast and today.snowfall == 3.0 and today.sunshine_h == 2.0
    assert not session.query(WeatherDay).filter_by(date=date(2026, 11, 25)).one().forecast
    # второй сбор: архив только за свой период, без дублей
    calls.clear()
    col.collect(session, date(2026, 11, 15), date(2026, 12, 1))
    assert calls[0][1]["start_date"] == "2026-11-15"
    assert session.query(WeatherDay).count() == 365 + 1 + 15


def test_snowfall_effect_on_leads_is_found(session):
    """Искусственные данные: каждый снежный день заявок вдвое меньше — расчёт это видит; давление — шум."""
    rng = np.random.default_rng(1)
    d1 = date(2026, 6, 4)
    for i in range(180):
        d = d1 + timedelta(days=i)
        snow = 4.0 if i % 6 == 0 else 0.0
        session.add(WeatherDay(date=d, temp_mean=float(rng.normal(0, 5)), temp_min=-3, temp_max=3, precipitation=snow,
                               rain=0.0, snowfall=snow, pressure=float(rng.normal(1013, 8)), sunshine_h=3.0))
        n = 5 if snow else 10
        for k in range(n):
            session.add(Lead(first_touch_at=datetime.combine(d, datetime.min.time()) + timedelta(hours=10, minutes=k),
                             last_touch_at=datetime.combine(d, datetime.min.time()), channel="form",
                             source_label="SEO", status="new"))
    session.flush()
    w = weather(session, d1 + timedelta(days=179), today=d1 + timedelta(days=180))
    a = w["leads"]
    assert a["n"] == 180 and not a["preliminary"]
    f = {x["factor"]: x for x in a["factors"]}
    assert f["snowfall"]["r"] < -0.5 and f["snowfall"]["strength"] == "заметная"
    assert f["pressure"]["strength"] in ("не видно", "слабая")
    ev = {e["event"]: e for e in a["events"]}
    assert ev["Снегопад (от 2 см)"]["effect"] < -0.3 and "меньше обычного" in ev["Снегопад (от 2 см)"]["text"]
    assert len(w["daily"]) == 60


def test_no_weather_no_analysis(session):
    w = weather(session, date(2026, 11, 30), today=date(2026, 12, 1))
    assert w["has_weather"] is False and w["leads"] is None and w["forecast"] == []


def test_weather_compares_with_search_visits_not_ads(session):
    """Заходы для сравнения с погодой — только из поиска: реклама зависит от бюджета."""
    from partyhub.models import TrafficStat

    d1 = date(2026, 6, 1)
    for i in range(40):
        d = d1 + timedelta(days=i)
        session.add(WeatherDay(date=d, temp_mean=15.0, temp_min=10, temp_max=20, precipitation=0.0, rain=0.0,
                               snowfall=0.0, pressure=1013.0, sunshine_h=8.0))
        session.add(TrafficStat(date=d, source="organic", engine="yandex", network="", visits=30, site="a.ru"))
        session.add(TrafficStat(date=d, source="ad", engine="", network="", visits=500, site="a.ru"))
    session.flush()
    w = weather(session, d1 + timedelta(days=39), today=d1 + timedelta(days=40))
    assert {x["visits"] for x in w["daily"] if x["visits"] is not None} == {30}


def test_random_event_difference_is_not_shown_as_effect(session):
    """Снег выпадает в случайные дни, заявки от него не зависят: разница не выдаётся за закономерность."""
    rng = np.random.default_rng(3)
    d1 = date(2026, 3, 1)
    for i in range(120):
        d = d1 + timedelta(days=i)
        snow = 3.0 if rng.random() < 0.1 else 0.0
        session.add(WeatherDay(date=d, temp_mean=0.0, temp_min=-2, temp_max=2, precipitation=snow, rain=0.0,
                               snowfall=snow, pressure=1013.0, sunshine_h=3.0))
        for k in range(int(rng.poisson(3)) + 1):
            session.add(Lead(first_touch_at=datetime.combine(d, datetime.min.time()) + timedelta(hours=10, minutes=k),
                             last_touch_at=datetime.combine(d, datetime.min.time()), channel="form",
                             source_label="SEO", status="new"))
    session.flush()
    ev = {e["event"]: e for e in weather(session, d1 + timedelta(days=119), today=d1 + timedelta(days=120))["leads"]["events"]}
    snow = ev["Снегопад (от 2 см)"]
    assert snow["p"] >= 0.05 and snow["effect"] is None
    assert "меньше обычного" not in snow["text"] or "случайностью" in snow["text"]


def test_weather_notes_for_main_news(session):
    """Андрей 13.12.2026: в «Главном за период» — дни с заметной погодой, когда заявки заметно отличались от обычного."""
    from datetime import date, datetime, timedelta

    from partyhub.models import Lead, WeatherDay
    from partyhub.pipeline.weather import weather_notes

    d0 = date(2026, 11, 1)
    for i in range(40):
        d = d0 + timedelta(days=i)
        snow = d == date(2026, 12, 6)
        session.add(WeatherDay(date=d, temp_mean=-3, snowfall=8 if snow else 0, precipitation=8 if snow else 0))
        for k in range(18 if snow else 8):
            at = datetime(d.year, d.month, d.day, 10, k)
            session.add(Lead(first_touch_at=at, last_touch_at=at, channel="form", source_label="x", status="new"))
    session.flush()
    notes = weather_notes(session, date(2026, 12, 1), date(2026, 12, 9))
    n = [x for x in notes if x["target"] == "leads"]
    assert len(n) == 1 and n[0]["date"] == "2026-12-06" and n[0]["value"] == 18 and n[0]["usual"] == 8 and "снег" in n[0]["weather"]
