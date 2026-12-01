"""Погода в городе проекта из Open-Meteo (бесплатно, без ключа): факт по дням и прогноз на 16 дней.

Нужна, чтобы сравнить погоду с заявками (вкладка «Дашборд») и предупредить о снегопаде или морозе.
Архив (archive-api) отстаёт от сегодняшнего дня на несколько дней, поэтому последние дни и прогноз
берём из обычного прогноза с past_days. Первый сбор забирает год истории.
"""
from __future__ import annotations

from datetime import date, timedelta

import httpx
from sqlalchemy import delete
from sqlalchemy.orm import Session

from ..config import get_settings
from ..models import SyncCursor, WeatherDay
from ..pipeline.normalize import today_local
from .base import Collector

ARCHIVE_URL = "https://archive-api.open-meteo.com/v1/archive"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
DAILY = ["temperature_2m_mean", "temperature_2m_min", "temperature_2m_max", "precipitation_sum", "rain_sum",
         "snowfall_sum", "pressure_msl_mean", "sunshine_duration"]
BACKFILL_DAYS = 365
RECENT_DAYS = 10  # последние дни — из прогноза с past_days: архив их ещё не выложил
FORECAST_DAYS = 16


class WeatherClient:
    def __init__(self, lat: str, lon: str, http: httpx.Client | None = None):
        self.lat, self.lon = lat, lon
        self.http = http or httpx.Client(timeout=60)

    def _get(self, url: str, **params) -> list[dict]:
        r = self.http.get(url, params={"latitude": self.lat, "longitude": self.lon, "daily": ",".join(DAILY),
                                       "timezone": "Europe/Moscow", **params})
        r.raise_for_status()
        d = r.json().get("daily") or {}
        out = []
        for i, day in enumerate(d.get("time") or []):
            out.append({"date": date.fromisoformat(day), **{k: (d.get(k) or [None] * (i + 1))[i] for k in DAILY}})
        return out

    def archive(self, d1: date, d2: date) -> list[dict]:
        return self._get(ARCHIVE_URL, start_date=d1.isoformat(), end_date=d2.isoformat())

    def recent_and_forecast(self) -> list[dict]:
        return self._get(FORECAST_URL, past_days=RECENT_DAYS, forecast_days=FORECAST_DAYS)


def _row(r: dict, forecast: bool) -> WeatherDay:
    def f(k):
        v = r.get(k)
        return float(v) if isinstance(v, (int, float)) else None

    sun = f("sunshine_duration")
    return WeatherDay(date=r["date"], temp_mean=f("temperature_2m_mean"), temp_min=f("temperature_2m_min"),
                      temp_max=f("temperature_2m_max"), precipitation=f("precipitation_sum"), rain=f("rain_sum"),
                      snowfall=f("snowfall_sum"), pressure=f("pressure_msl_mean"),
                      sunshine_h=round(sun / 3600, 2) if sun is not None else None, forecast=forecast)


class WeatherCollector(Collector):
    name = "weather"

    def __init__(self, client: WeatherClient | None = None):
        self._client = client

    def configured(self) -> bool:
        s = get_settings()
        return bool(self._client or (s.weather_lat.strip() and s.weather_lon.strip()))

    @property
    def client(self) -> WeatherClient:
        if self._client is None:
            s = get_settings()
            self._client = WeatherClient(s.weather_lat.strip(), s.weather_lon.strip())
        return self._client

    def collect(self, session: Session, date_from: date, date_to: date) -> int:
        today = today_local()
        key = f"weather:backfill:{get_settings().weather_lat}:{get_settings().weather_lon}"[:100]
        cursor = session.get(SyncCursor, key)
        rows: dict[date, WeatherDay] = {}
        start = today - timedelta(days=BACKFILL_DAYS) if cursor is None else date_from
        arch_to = min(date_to, today - timedelta(days=RECENT_DAYS))
        if start <= arch_to:
            for r in self.client.archive(start, arch_to):
                rows[r["date"]] = _row(r, False)
        for r in self.client.recent_and_forecast():
            rows[r["date"]] = _row(r, r["date"] >= today)  # сегодняшний день — ещё прогноз
        rows = {d: w for d, w in rows.items() if w.temp_mean is not None or w.precipitation is not None}
        if not rows:
            return 0
        session.execute(delete(WeatherDay).where(WeatherDay.date.in_(list(rows))))
        session.flush()
        session.add_all(rows.values())
        if cursor is None:
            session.add(SyncCursor(key=key, value=start.isoformat()))
        return len(rows)
