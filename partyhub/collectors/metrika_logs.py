"""Яндекс Метрика, Logs API: каждый визит отдельно — ClientID, время и источник.

Нужен для пути клиента (pipeline/journey.py): по ClientID из заявки видно все визиты клиента до неё.
Отчёты Метрики (collectors/metrika.py) дают только суммы, по ним путь не собрать.

Как работает Logs API (https://yandex.ru/dev/metrika/ru/logs/):
1. evaluate — можно ли выгрузить период целиком (иначе — сколько дней за раз);
2. POST logrequests — Метрика готовит выгрузку (обычно минуты);
3. GET logrequest/<id> — статус, пока не processed; затем части GET …/part/<n>/download (TSV);
4. POST …/clean — освободить квоту.
Сегодняшний день выгрузить нельзя: только по вчера включительно.
Если выгрузка не успела за время ожидания, её номер сохраняется (SyncCursor) и следующий запуск забирает её.
"""
from __future__ import annotations

import csv
import io
import json
import time
from datetime import date, datetime, timedelta

import httpx
from sqlalchemy import delete
from sqlalchemy.orm import Session

from ..config import get_settings
from ..models import MetrikaVisit, SyncCursor
from ..pipeline.normalize import today_local
from .base import Collector

API_URL = "https://api-metrika.yandex.net/management/v1/counter/{counter}"

# Источник визита — модель «last»: откуда пришёл именно этот визит.
FIELDS = [
    "ym:s:visitID", "ym:s:clientID", "ym:s:dateTime",
    "ym:s:lastTrafficSource", "ym:s:lastSearchEngineRoot", "ym:s:lastAdvEngine", "ym:s:lastReferalSource",
    "ym:s:lastSocialNetwork", "ym:s:lastUTMSource", "ym:s:lastUTMMedium", "ym:s:lastUTMCampaign", "ym:s:lastUTMTerm",
    "ym:s:lastDirectClickOrder", "ym:s:referer", "ym:s:startURL", "ym:s:isNewUser", "ym:s:goalsID",
]
# Если Метрика не приняла полный набор — без них путь всё равно строится
FIELDS_BASIC = FIELDS[:4] + ["ym:s:lastSearchEngineRoot", "ym:s:lastReferalSource", "ym:s:lastUTMSource",
                             "ym:s:lastUTMMedium", "ym:s:referer"]
FIELDS_BASIC = list(dict.fromkeys(FIELDS_BASIC))

BACKFILL_DAYS = 180      # первый сбор: полгода истории, чтобы у старых заявок тоже был путь
CHUNK_DAYS = 31          # кусок выгрузки при первом сборе
WAIT_SECONDS = 300       # сколько ждать подготовки одной выгрузки
POLL_SECONDS = 10


class LogsClient:
    def __init__(self, token: str, http: httpx.Client | None = None, sleep=time.sleep):
        if not token:
            raise ValueError("Не задан METRIKA_TOKEN")
        self.headers = {"Authorization": f"OAuth {token}"}
        self.http = http or httpx.Client(timeout=120)
        self.sleep = sleep

    def _url(self, counter: str, path: str) -> str:
        return API_URL.format(counter=int(counter)) + path

    def evaluate(self, counter: str, d1: date, d2: date, fields: list[str]) -> dict:
        r = self.http.get(self._url(counter, "/logrequests/evaluate"), headers=self.headers,
                          params={"date1": d1.isoformat(), "date2": d2.isoformat(), "fields": ",".join(fields), "source": "visits"})
        r.raise_for_status()
        return r.json().get("log_request_evaluation") or {}

    def create(self, counter: str, d1: date, d2: date, fields: list[str]) -> str:
        r = self.http.post(self._url(counter, "/logrequests"), headers=self.headers,
                           params={"date1": d1.isoformat(), "date2": d2.isoformat(), "fields": ",".join(fields), "source": "visits"})
        r.raise_for_status()
        return str(r.json()["log_request"]["request_id"])

    def info(self, counter: str, request_id: str) -> dict:
        r = self.http.get(self._url(counter, f"/logrequest/{int(request_id)}"), headers=self.headers)
        r.raise_for_status()
        return r.json().get("log_request") or {}

    def download(self, counter: str, request_id: str, part: int) -> str:
        r = self.http.get(self._url(counter, f"/logrequest/{int(request_id)}/part/{int(part)}/download"), headers=self.headers)
        r.raise_for_status()
        return r.text

    def clean(self, counter: str, request_id: str) -> None:
        try:
            self.http.post(self._url(counter, f"/logrequest/{int(request_id)}/clean"), headers=self.headers)
        except httpx.HTTPError:
            pass  # не очистили — Метрика удалит сама; квота освободится позже

    def wait(self, counter: str, request_id: str, seconds: int = WAIT_SECONDS) -> dict | None:
        """Ждёт готовности выгрузки. None — не успела; исключение — Метрика её отменила."""
        deadline = time.monotonic() + seconds
        while True:
            info = self.info(counter, request_id)
            status = info.get("status")
            if status == "processed":
                return info
            if status in ("canceled", "processing_failed", "cleaned_by_user", "cleaned_automatically_as_too_old"):
                raise RuntimeError(f"выгрузка {request_id} Logs API: {status}")
            if time.monotonic() >= deadline:
                return None
            self.sleep(POLL_SECONDS)


def _goals(raw: str) -> list[int] | None:
    raw = (raw or "").strip()
    if not raw or raw == "[]":
        return None
    try:
        return [int(x) for x in json.loads(raw)] or None
    except (ValueError, TypeError):
        return None


def parse_tsv(text: str, counter: str, site: str = "") -> list[MetrikaVisit]:
    """TSV части выгрузки → визиты. Названия колонок — как в FIELDS (ym:s:…)."""
    reader = csv.DictReader(io.StringIO(text), delimiter="\t", quoting=csv.QUOTE_NONE)
    out = []
    for row in reader:
        g = lambda k, n=255: (row.get("ym:s:" + k) or "").strip()[:n]  # noqa: E731
        vid, cid = g("visitID", 32), g("clientID", 32)
        if not vid or not cid or cid == "0":
            continue
        try:
            at = datetime.fromisoformat(g("dateTime", 32))
        except ValueError:
            continue
        out.append(MetrikaVisit(
            counter_id=str(counter), site=site[:128], visit_id=vid, client_id=cid, started_at=at,
            traffic_source=g("lastTrafficSource", 32), search_engine=g("lastSearchEngineRoot", 64), adv_engine=g("lastAdvEngine", 64),
            referal_source=g("lastReferalSource"), social_network=g("lastSocialNetwork", 64),
            utm_source=g("lastUTMSource"), utm_medium=g("lastUTMMedium"), utm_campaign=g("lastUTMCampaign"),
            utm_term=g("lastUTMTerm", 500), direct_campaign_id="" if g("lastDirectClickOrder", 32) in ("", "0") else g("lastDirectClickOrder", 32),
            referer=g("referer", 500), start_url=g("startURL", 500), is_new=g("isNewUser", 4) == "1", goals=_goals(g("goalsID", 4000)),
        ))
    return out


class MetrikaLogsCollector(Collector):
    """Визиты по всем счётчикам проекта (METRIKA_COUNTER_ID, через запятую)."""

    name = "metrika_logs"

    def __init__(self, client: LogsClient | None = None, wait_seconds: int = WAIT_SECONDS):
        self._client = client
        self.wait_seconds = wait_seconds
        self.warning = ""

    def configured(self) -> bool:
        s = get_settings()
        return bool(self._client or s.metrika_token) and bool(s.metrika_counter_id)

    @property
    def client(self) -> LogsClient:
        if self._client is None:
            self._client = LogsClient(get_settings().metrika_token)
        return self._client

    def _sites(self) -> dict[str, str]:
        try:
            from .metrika import MetrikaClient

            return {c["id"]: (c["site"] or c["name"] or c["id"]) for c in MetrikaClient.for_token(get_settings().metrika_token).counters()}
        except Exception:
            return {}

    def collect(self, session: Session, date_from: date, date_to: date) -> int:
        date_to = min(date_to, today_local() - timedelta(days=1))   # сегодня Logs API не отдаёт
        counters = [c.strip() for c in get_settings().metrika_counter_id.split(",") if c.strip()]
        sites = self._sites() if self._client is None else {}
        total, problems = 0, []
        for i, counter in enumerate(counters):
            try:
                total += self._collect_counter(session, counter, sites.get(counter, ""), date_from, date_to)
            except Exception as e:
                if i == 0 and not total:
                    raise
                problems.append(f"счётчик {counter}: {type(e).__name__}: {e}")
        self.warning = "; ".join(filter(None, [self.warning] + problems))[:500]
        return total

    # --- один счётчик

    def _cursor(self, session: Session, key: str) -> SyncCursor | None:
        return session.get(SyncCursor, key[:100])

    def _collect_counter(self, session: Session, counter: str, site: str, date_from: date, date_to: date) -> int:
        n = 0
        pending_key = f"metrika_logs:pending:{counter}"
        pending = self._cursor(session, pending_key)
        if pending and pending.value:   # выгрузка, которую прошлый запуск не дождался
            info = json.loads(pending.value)
            session.delete(pending)
            session.flush()
            try:
                n += self._finish(session, counter, site, info["id"], date.fromisoformat(info["d1"]),
                                  date.fromisoformat(info["d2"]), info.get("fields") or FIELDS)
            except Exception as e:
                self.warning = f"прошлая выгрузка {counter} не забрана: {e}"[:300]

        backfill_key = f"metrika_logs:backfill:{counter}"
        if self._cursor(session, backfill_key) is None:
            date_from = min(date_from, date_to - timedelta(days=BACKFILL_DAYS - 1))
        if date_from > date_to:
            return n
        d = date_from
        while d <= date_to:
            end = min(d + timedelta(days=CHUNK_DAYS - 1), date_to)
            got = self._chunk(session, counter, site, d, end)
            if got is None:     # не дождались — остальное заберём в следующий раз
                return n
            n += got
            d = end + timedelta(days=1)
        if self._cursor(session, backfill_key) is None:
            session.add(SyncCursor(key=backfill_key[:100], value=date_from.isoformat()))
        return n

    def _chunk(self, session: Session, counter: str, site: str, d1: date, d2: date) -> int | None:
        fields = FIELDS
        try:
            ev = self.client.evaluate(counter, d1, d2, fields)
        except httpx.HTTPStatusError as e:
            if e.response.status_code != 400:
                raise
            fields = FIELDS_BASIC   # Метрика не знает какое-то поле — берём основные
            ev = self.client.evaluate(counter, d1, d2, fields)
        if ev and not ev.get("possible", True):
            days = int(ev.get("max_possible_day_quantity") or 0)
            if days < 1:
                raise RuntimeError("Logs API: квота выгрузок исчерпана, повторим завтра")
            if days < (d2 - d1).days + 1:   # период велик — делим
                n, d = 0, d1
                while d <= d2:
                    end = min(d + timedelta(days=days - 1), d2)
                    got = self._chunk(session, counter, site, d, end)
                    if got is None:
                        return None
                    n += got
                    d = end + timedelta(days=1)
                return n
        rid = self.client.create(counter, d1, d2, fields)
        return self._finish(session, counter, site, rid, d1, d2, fields, save_pending=True)

    def _finish(self, session: Session, counter: str, site: str, rid: str, d1: date, d2: date, fields: list[str],
                save_pending: bool = False) -> int | None:
        info = self.client.wait(counter, rid, self.wait_seconds)
        if info is None:
            if save_pending:
                session.add(SyncCursor(key=f"metrika_logs:pending:{counter}"[:100],
                                       value=json.dumps({"id": rid, "d1": d1.isoformat(), "d2": d2.isoformat(),
                                                         "fields": fields if fields != FIELDS else None})[:255]))
                self.warning = f"выгрузка Logs API за {d1}…{d2} ещё готовится — заберём при следующем сборе"
            return None
        visits: dict[str, MetrikaVisit] = {}
        for part in info.get("parts") or []:
            for v in parse_tsv(self.client.download(counter, rid, int(part.get("part_number", 0))), counter, site):
                visits[v.visit_id] = v
        self.client.clean(counter, rid)
        start, end = datetime.combine(d1, datetime.min.time()), datetime.combine(d2 + timedelta(days=1), datetime.min.time())
        session.execute(delete(MetrikaVisit).where(MetrikaVisit.counter_id == str(counter), MetrikaVisit.started_at >= start,
                                                   MetrikaVisit.started_at < end))
        keys = list(visits)
        for i in range(0, len(keys), 500):   # визит у края периода мог попасть и в прошлую выгрузку
            session.execute(delete(MetrikaVisit).where(MetrikaVisit.counter_id == str(counter),
                                                       MetrikaVisit.visit_id.in_(keys[i:i + 500])))
        session.add_all(visits.values())
        session.flush()
        return len(visits)
