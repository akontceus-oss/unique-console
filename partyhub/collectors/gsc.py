"""Google Search Console: показы, клики и средняя позиция сайта в Google по дням, запросам, страницам и странам.

API: https://developers.google.com/webmaster-tools/v1/searchanalytics/query
Доступ — сервисный аккаунт Google: его почту (…@….iam.gserviceaccount.com) добавляют пользователем ресурса
в Search Console («Настройки → Пользователи и разрешения», права «Ограниченные»).

Два запроса на каждый период:
- по дням × страницам × странам × устройствам — честные итоги (Google не скрывает в них редкие запросы);
- то же плюс запрос — таблица запросов, брендовые запросы, языки.
Данные Google приходят с задержкой 2–3 дня и уточняются, поэтому пересобираем последние дни.
"""
from __future__ import annotations

from datetime import date
from urllib.parse import quote

import httpx
from sqlalchemy import delete
from sqlalchemy.orm import Session

from .. import google_auth
from ..config import get_settings
from ..models import GscStat
from .base import Collector

API = "https://searchconsole.googleapis.com/webmasters/v3"
SCOPE = "https://www.googleapis.com/auth/webmasters.readonly"
PAGE = 25000  # больше строк за запрос API не отдаёт


class GscClient:
    def __init__(self, site_url: str, http: httpx.Client | None = None, token_provider=None):
        if not site_url:
            raise ValueError("Не задан ресурс Search Console (GSC_SITE_URL): sc-domain:сайт.am или https://сайт.am/")
        self.site_url = site_url.strip()
        self.http = http or httpx.Client(timeout=90)
        self._token_provider = token_provider or (lambda http: google_auth.token(SCOPE, http))
        self._token: tuple[str, float] | None = None

    def _headers(self) -> dict:
        import time

        if not self._token or self._token[1] - 60 < time.time():
            self._token = self._token_provider(self.http)
        return {"Authorization": f"Bearer {self._token[0]}"}

    def _check(self, r: httpx.Response) -> dict:
        if r.status_code == 403:
            raise RuntimeError(f"Search Console: нет доступа к ресурсу {self.site_url}. Добавьте почту сервисного аккаунта "
                               f"{google_auth.service_account_email() or ''} пользователем ресурса".replace("  ", " "))
        if r.status_code == 404:
            raise RuntimeError(f"Search Console: ресурса {self.site_url} нет (проверьте написание: sc-domain:… или https://…/)")
        if r.status_code >= 400:
            raise RuntimeError(f"Search Console {r.status_code}: {r.text[:300]}")
        return r.json()

    def sites(self) -> list[dict]:
        """Ресурсы, к которым у сервисного аккаунта есть доступ: [{siteUrl, permissionLevel}]."""
        return self._check(self.http.get(f"{API}/sites", headers=self._headers())).get("siteEntry") or []

    def query(self, d1: date, d2: date, dimensions: list[str]) -> list[dict]:
        url = f"{API}/sites/{quote(self.site_url, safe='')}/searchAnalytics/query"
        rows, start = [], 0
        while True:
            body = {"startDate": d1.isoformat(), "endDate": d2.isoformat(), "dimensions": dimensions, "type": "web",
                    "rowLimit": PAGE, "startRow": start, "dataState": "all"}
            page = self._check(self.http.post(url, headers=self._headers(), json=body)).get("rows") or []
            rows += page
            if len(page) < PAGE:
                return rows
            start += PAGE


def parse_rows(rows: list[dict], dimensions: list[str], kind: str) -> list[dict]:
    out = []
    for r in rows:
        keys = dict(zip(dimensions, r.get("keys") or []))
        try:
            d = date.fromisoformat(keys.get("date", ""))
        except ValueError:
            continue
        out.append({"date": d, "kind": kind, "query": (keys.get("query") or "")[:500], "page": (keys.get("page") or "")[:1000],
                    "country": (keys.get("country") or "")[:8], "device": (keys.get("device") or "")[:16],
                    "clicks": int(r.get("clicks") or 0), "impressions": int(r.get("impressions") or 0),
                    "position": float(r["position"]) if r.get("position") is not None else None})
    return out


PAGE_DIMS = ["date", "page", "country", "device"]
QUERY_DIMS = ["date", "query", "page", "country", "device"]


class GscCollector(Collector):
    name = "gsc"

    def __init__(self, client: GscClient | None = None):
        self._client = client

    def configured(self) -> bool:
        s = get_settings()
        return bool(self._client or (s.gsc_site_url and google_auth.has_service_account()))

    @property
    def client(self) -> GscClient:
        if self._client is None:
            self._client = GscClient(get_settings().gsc_site_url)
        return self._client

    def collect(self, session: Session, date_from: date, date_to: date) -> int:
        rows = parse_rows(self.client.query(date_from, date_to, PAGE_DIMS), PAGE_DIMS, "p")
        rows += parse_rows(self.client.query(date_from, date_to, QUERY_DIMS), QUERY_DIMS, "q")
        session.execute(delete(GscStat).where(GscStat.date.between(date_from, date_to)))
        for r in rows:
            session.add(GscStat(**r))
        return len(rows)
