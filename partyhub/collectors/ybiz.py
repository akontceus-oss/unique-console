"""Карточка организации в Яндекс Бизнесе через Метрику (Андрей 13.12.2026).

У каждой карточки в Яндекс Бизнесе есть свой счётчик Метрики («Дараванд - Խաչատուր Աբովյանի փողոց, 46», сайт yandex.ru/maps).
Визиты этого счётчика — просмотры карточки, источник визита — откуда пришли (прямые, переходы с сайтов, реклама, поиск).
Цели счётчика созданы Яндексом: make-call, make-route, site, whatsapp, telegram, booking, request-form-submit…
Токен — тот же, что у Метрики сайта; счётчики карточек — YBIZ_COUNTER_ID (через запятую).
"""
from __future__ import annotations

from datetime import date

from sqlalchemy.orm import Session

from ..config import get_settings
from ..pipeline import ybiz
from .base import Collector
from .metrika import MetrikaClient

# идентификатор цели Яндекс Бизнеса → наша метрика
GOALS = {"make-call": "call", "make-route": "route", "site": "site", "whatsapp": "messenger", "telegram": "messenger",
         "viber": "messenger", "vkontakte": "messenger", "booking": "booking", "request-form-submit": "form"}


def counter_ids() -> list[str]:
    return [c.strip() for c in (get_settings().ybiz_counter_id or "").split(",") if c.strip().isdigit()]


class YbizCollector(Collector):
    name = "ybiz"

    def __init__(self, client: MetrikaClient | None = None):
        self._client = client

    def configured(self) -> bool:
        return bool(self._client or (get_settings().metrika_token and counter_ids()))

    @property
    def client(self) -> MetrikaClient:
        if self._client is None:
            self._client = MetrikaClient.for_token(get_settings().metrika_token)
        return self._client

    def collect(self, session: Session, date_from: date, date_to: date) -> int:
        acc: dict[tuple, int] = {}
        for cid in counter_ids():
            goals = [(g["id"], GOALS[g["identifier"]]) for g in self.client.goals(cid) if g.get("identifier") in GOALS][:18]
            metrics = ["ym:s:visits"] + [f"ym:s:goal{gid}reaches" for gid, _ in goals]
            rows = self.client.stat(date_from, date_to, ["ym:s:date", "ym:s:lastTrafficSource"], metrics, ids=cid)
            for r in rows:
                try:
                    d = date.fromisoformat(str(r["keys"][0])[:10])
                except ValueError:
                    continue
                src = str(r["keys"][1] or "other").lower()
                vals = [int(float(v or 0)) for v in r["metrics"]]
                for key in ((d, "views", ""), (d, "views", src)):
                    acc[key] = acc.get(key, 0) + vals[0]
                for (_, m), v in zip(goals, vals[1:]):
                    acc[(d, m, "")] = acc.get((d, m, ""), 0) + v
        rows = [{"date": d, "metric": m, "service": s, "value": v} for (d, m, s), v in acc.items()]
        # дни без визитов Метрика не отдаёт — записываем нули, чтобы перезаписать старые значения
        known = {r["date"] for r in rows}
        from datetime import timedelta

        d = date_from
        while d <= date_to:
            if d not in known:
                rows.append({"date": d, "metric": "views", "service": "", "value": 0})
            d += timedelta(days=1)
        ybiz.save(session, rows, metrics=["views", *sorted(set(GOALS.values()))], days=(date_from, date_to))
        return len(rows)
