"""Яндекс Директ API: отчёты, настройки кампаний и правки.

Документация: https://yandex.ru/dev/direct/doc/ru/start
Кампании — через адрес v501 (он нужен для Единой перфоманс-кампании), отчёты — через v5.
Песочница:    https://yandex.ru/dev/direct/doc/ru/concepts/sandbox — тестовые кампании
              и условная статистика, реальные данные не затрагиваются.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import time
from datetime import date, timedelta

import httpx
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..models import AdStat, CampaignSnapshot, DirectAdStat, DirectObject, DirectSliceStat, SearchQuery, SettingsChange
from .base import Collector

log = logging.getLogger(__name__)

LIVE_HOST = "https://api.direct.yandex.com/json/"
# Остаток общего счёта есть только в API Live 4 (метод AccountManagement), в v5 его нет.
LIVE4_HOST = "https://api.direct.yandex.ru/live/v4/json/"
SANDBOX_LIVE4_HOST = "https://api-sandbox.direct.yandex.ru/live/v4/json/"
SANDBOX_HOST = "https://api-sandbox.direct.yandex.com/json/"
SERVICE_VERSION = {"campaigns": "v501", "reports": "v5", "bidmodifiers": "v5"}


class DirectError(RuntimeError):
    def __init__(self, code, message, detail=""):
        super().__init__(f"Direct API error {code}: {message}. {detail}".strip())
        self.code, self.message, self.detail = code, message, detail


class DirectClient:
    def __init__(
        self,
        token: str,
        client_login: str = "",
        sandbox: bool = True,
        http: httpx.Client | None = None,
        sleep=time.sleep,
    ):
        if not token:
            raise ValueError("Не задан DIRECT_TOKEN")
        self.host = SANDBOX_HOST if sandbox else LIVE_HOST
        self.live4 = SANDBOX_LIVE4_HOST if sandbox else LIVE4_HOST
        self.token, self.login = token, client_login
        self.base = self.host + "v5/"
        self.headers = {"Authorization": f"Bearer {token}", "Accept-Language": "ru"}
        if client_login:
            self.headers["Client-Login"] = client_login
        self.http = http or httpx.Client(timeout=120)
        self.sleep = sleep

    # ------------------------------------------------------- общий вызов ---
    def url(self, service: str) -> str:
        return self.host + SERVICE_VERSION.get(service, "v5") + "/" + service

    def call(self, service: str, method: str, params: dict) -> dict:
        r = self.http.post(self.url(service), headers=self.headers, json={"method": method, "params": params})
        r.raise_for_status()
        data = r.json()
        if "error" in data:
            e = data["error"]
            raise DirectError(e.get("error_code"), e.get("error_string"), e.get("error_detail", ""))
        return data.get("result", {})

    def balance(self) -> tuple[float, str] | None:
        """Остаток общего счёта (Андрей 19.12.2026): AccountManagement/Get в API Live 4.
        None — у аккаунта нет общего счёта или доступа к нему."""
        param: dict = {"Action": "Get"}
        if self.login:
            param["SelectionCriteria"] = {"Logins": [self.login]}
        r = self.http.post(self.live4, json={"method": "AccountManagement", "token": self.token, "locale": "ru", "param": param})
        r.raise_for_status()
        data = r.json()
        if "error_code" in data:
            raise DirectError(data.get("error_code"), data.get("error_str"), data.get("error_detail", ""))
        accounts = (data.get("data") or {}).get("Accounts") or []
        if not accounts:
            return None
        a = accounts[0]
        return float(a.get("Amount") or 0), a.get("Currency") or "RUB"

    # ------------------------------------------------------- отчёты ---
    def report(
        self,
        report_type: str,
        field_names: list[str],
        date_from: date,
        date_to: date,
        goals: list[int] | None = None,
        filters: list[dict] | None = None,
        max_wait_sec: int = 600,
    ) -> list[dict]:
        """Сервис Reports: офлайн-отчёт в TSV. Ждёт готовности по заголовку retryIn."""
        params = {
            "SelectionCriteria": {"DateFrom": date_from.isoformat(), "DateTo": date_to.isoformat()},
            "FieldNames": field_names,
            "ReportType": report_type,
            "DateRangeType": "CUSTOM_DATE",
            "Format": "TSV",
            "IncludeVAT": "YES",
            "IncludeDiscount": "NO",
        }
        if filters:
            params["SelectionCriteria"]["Filter"] = filters
        if goals:
            params["Goals"] = goals
            params["AttributionModels"] = ["AUTO"]
        # Директ кэширует отчёт по имени и параметрам: час в имени даёт свежие данные при повторном запуске.
        stamp = time.strftime("%Y%m%d%H")
        params["ReportName"] = report_type + "-" + hashlib.md5((json.dumps(params, sort_keys=True) + stamp).encode()).hexdigest()[:12]
        headers = dict(
            self.headers,
            processingMode="auto",
            returnMoneyInMicros="false",
            skipReportHeader="true",
            skipReportSummary="true",
        )
        waited = 0
        while True:
            r = self.http.post(self.url("reports"), headers=headers, json={"params": params})
            if r.status_code == 200:
                return parse_tsv(r.text)
            if r.status_code in (201, 202):
                delay = int(r.headers.get("retryIn", "10"))
                waited += delay
                if waited > max_wait_sec:
                    raise TimeoutError(f"Отчёт {params['ReportName']} не готов за {max_wait_sec} с")
                self.sleep(delay)
                continue
            try:
                e = r.json().get("error", {})
            except ValueError:
                e = {"error_string": r.text[:300]}
            raise DirectError(e.get("error_code", r.status_code), e.get("error_string", "HTTP error"), e.get("error_detail", ""))

    # ------------------------------------------------------- кампании ---
    def get_campaigns(self, ids: list[int] | None = None) -> list[dict]:
        criteria = {"Ids": ids} if ids else {"States": ["ON", "OFF", "SUSPENDED", "ENDED"]}
        res = self.call(
            "campaigns",
            "get",
            {
                "SelectionCriteria": criteria,
                "FieldNames": ["Id", "Name", "Type", "State", "Status", "DailyBudget", "ExcludedSites", "NegativeKeywords"],
                "TextCampaignFieldNames": ["BiddingStrategy"],
                "UnifiedCampaignFieldNames": ["BiddingStrategy"],
            },
        )
        return res.get("Campaigns", [])

    def get_campaign(self, campaign_id: int) -> dict:
        """Одна кампания со списками; ошибка, если Директ её не вернул или не прислал нужные поля."""
        found = [c for c in self.get_campaigns([campaign_id]) if int(c.get("Id", 0)) == int(campaign_id)]
        if not found:
            raise DirectError("not_found", f"кампания {campaign_id} не найдена или недоступна этому токену")
        c = found[0]
        for key in ("ExcludedSites", "NegativeKeywords"):
            if key not in c:
                raise DirectError("no_field", f"Директ не вернул поле {key} для кампании {campaign_id}")
        return c

    def _update(self, campaign_id: int, field: str, values: list[str]) -> dict:
        """Пишет список целиком. Пустой список — null (так Директ очищает поле)."""
        value = {"Items": sorted(set(values))} if values else None
        res = self.call("campaigns", "update", {"Campaigns": [{"Id": campaign_id, field: value}]})
        results = res.get("UpdateResults") or []
        if not results:
            raise DirectError("empty_result", f"Директ не подтвердил изменение кампании {campaign_id}")
        errors = results[0].get("Errors") or []
        if errors:
            e = errors[0]
            raise DirectError(e.get("Code"), e.get("Message"), e.get("Details", ""))
        return results[0]

    def set_excluded_sites(self, campaign_id: int, sites: list[str]) -> dict:
        return self._update(campaign_id, "ExcludedSites", sites)

    def set_negative_keywords(self, campaign_id: int, words: list[str]) -> dict:
        return self._update(campaign_id, "NegativeKeywords", words)

    def update_campaign(self, campaign: dict) -> dict:
        """Произвольное изменение одной кампании (например, стратегии). campaign — с полем Id."""
        res = self.call("campaigns", "update", {"Campaigns": [campaign]})
        return _first_result(res, "UpdateResults", campaign.get("Id"))

    # ------------------------------------------------ корректировки ставок ---
    def get_bid_modifiers(self, campaign_id: int) -> list[dict]:
        res = self.call(
            "bidmodifiers",
            "get",
            {
                "SelectionCriteria": {"CampaignIds": [campaign_id], "Levels": ["CAMPAIGN"]},
                "FieldNames": ["Id", "CampaignId", "Type", "Level"],
                "MobileAdjustmentFieldNames": ["BidModifier"],
                "DesktopAdjustmentFieldNames": ["BidModifier"],
                "TabletAdjustmentFieldNames": ["BidModifier"],
                "DemographicsAdjustmentFieldNames": ["Gender", "Age", "BidModifier"],
            },
        )
        return res.get("BidModifiers", [])

    def add_bid_modifier(self, campaign_id: int, adjustment: dict) -> dict:
        """adjustment — например {"MobileAdjustment": {"BidModifier": 80}}."""
        res = self.call("bidmodifiers", "add", {"BidModifiers": [{"CampaignId": campaign_id, **adjustment}]})
        return _first_result(res, "AddResults", campaign_id)

    def set_bid_modifier(self, modifier_id: int, value: int) -> dict:
        res = self.call("bidmodifiers", "set", {"BidModifiers": [{"Id": modifier_id, "BidModifier": value}]})
        return _first_result(res, "SetResults", modifier_id)

    def delete_bid_modifier(self, modifier_id: int) -> dict:
        res = self.call("bidmodifiers", "delete", {"SelectionCriteria": {"Ids": [modifier_id]}})
        return _first_result(res, "DeleteResults", modifier_id)


def _first_result(res: dict, key: str, what) -> dict:
    results = res.get(key) or []
    if not results:
        raise DirectError("empty_result", f"Директ не подтвердил изменение ({what})")
    errors = results[0].get("Errors") or []
    if errors:
        e = errors[0]
        raise DirectError(e.get("Code"), e.get("Message"), e.get("Details", ""))
    return results[0]


def parse_tsv(text: str) -> list[dict]:
    """TSV-отчёт → список словарей. '--' в Директе означает «нет значения»."""
    text = text.strip("\n")
    if not text:
        return []
    # Директ отдаёт TSV без кавычек: кавычка в названии не должна «склеивать» строки.
    reader = csv.DictReader(io.StringIO(text), delimiter="\t", quoting=csv.QUOTE_NONE)
    rows = []
    for row in reader:
        rows.append({k: (None if v in ("--", "") else v) for k, v in row.items()})
    return rows


def items(value) -> list[str]:
    """{'Items': [...]} | None → список строк."""
    if isinstance(value, dict):
        return list(value.get("Items") or [])
    return list(value or [])


def client_from_settings(mode: str | None = None) -> DirectClient:
    s = get_settings()
    mode = mode or s.direct_mode
    return DirectClient(s.direct_token, s.direct_client_login, sandbox=(mode != "live"))


# ============================================================== сборщик ===
AD_FIELDS = [
    "Date",
    "CampaignId",
    "CampaignName",
    "AdGroupId",
    "AdGroupName",
    "AdNetworkType",
    "Placement",
    "Impressions",
    "Clicks",
    "Cost",
]
QUERY_FIELDS = ["Date", "CampaignId", "CampaignName", "AdGroupId", "Query", "Impressions", "Clicks", "Cost"]
# Чем подобран запрос (ключ или автотаргетинг) и категория автотаргетинга. Если Директ не примет
# эти поля, отчёт перезапрашивается без них — статистика запросов важнее разметки.
QUERY_EXTRA_FIELDS = ["CriterionType", "Criterion", "TargetingCategory"]
# Срезы для корректировок ставок: (срез, поля отчёта).
SLICE_REPORTS = {"device": ["Device"], "demography": ["Gender", "Age"]}
SLICE_BASE_FIELDS = ["Date", "CampaignId", "CampaignName", "Impressions", "Clicks", "Cost"]
# Объявления: цена заявки и брони по кампаниям, группам и объявлениям (Андрей 25.12.2026)
AD_ID_FIELDS = ["Date", "CampaignId", "CampaignName", "AdGroupId", "AdGroupName", "AdId", "Impressions", "Clicks", "Cost"]
CRITERION_FIELDS = ["CampaignId", "AdGroupId", "CriterionId", "Impressions"]
SNAPSHOT_FIELDS = ["Name", "State", "Status", "DailyBudget", "ExcludedSites", "NegativeKeywords", "BiddingStrategy"]


def _num(v, cast=float):
    try:
        return cast(v) if v is not None else cast(0)
    except (TypeError, ValueError):
        return cast(0)


def _conversions(r: dict) -> int:
    """С целями Директ называет столбцы Conversions_<цель>_<модель атрибуции> — складываем все."""
    return sum(_num(v, int) for k, v in r.items() if k and k.startswith("Conversions"))


class DirectCollector(Collector):
    name = "direct"

    def __init__(self, client: DirectClient | None = None):
        self._client = client
        self.warning = ""

    @property
    def client(self) -> DirectClient:
        if self._client is None:
            s = get_settings()
            # Сбор статистики всегда идёт из боевого кабинета, кроме режима sandbox.
            self._client = DirectClient(s.direct_token, s.direct_client_login, sandbox=(s.direct_mode == "sandbox"))
        return self._client

    def _save_balance(self, session: Session) -> None:
        """Снимок остатка счёта. Ошибка здесь не мешает сбору статистики."""
        from datetime import datetime

        from ..models import DirectBalance

        try:
            b = self.client.balance()
        except Exception as e:  # noqa: BLE001 — остаток — дополнение к статистике
            log.warning("Директ: остаток счёта не получен: %s", e)
            return
        if b is not None:
            session.add(DirectBalance(at=datetime.now(), amount=b[0], currency=b[1]))

    def configured(self) -> bool:
        return bool(self._client or get_settings().direct_token)

    def collect(self, session: Session, date_from: date, date_to: date) -> int:
        self._save_balance(session)
        rows = self.client.report("CUSTOM_REPORT", AD_FIELDS, date_from, date_to)
        session.execute(delete(AdStat).where(AdStat.date.between(date_from, date_to), AdStat.platform == "direct"))
        # Строки с одинаковым ключом (площадки, различающиеся только регистром, «--» вместо группы
        # в ЕПК) складываем: иначе уникальный ключ uq_ad_stat роняет весь сбор (IntegrityError).
        merged: dict[tuple, AdStat] = {}
        for r in rows:
            network = r.get("AdNetworkType") or "SEARCH"
            key = (
                date.fromisoformat(r["Date"]),
                _num(r.get("CampaignId"), int),
                _num(r.get("AdGroupId"), int) or None,
                network,
                (r.get("Placement") or ("search" if network == "SEARCH" else "unknown")).lower()[:255],
            )
            stat = merged.get(key)
            if stat is None:
                stat = merged[key] = AdStat(
                    date=key[0],
                    platform="direct",
                    campaign_id=key[1],
                    campaign_name=r.get("CampaignName") or "",
                    ad_group_id=key[2],
                    ad_group_name=r.get("AdGroupName"),
                    network=network,
                    placement=key[4],
                    impressions=0,
                    clicks=0,
                    cost=0.0,
                )
                session.add(stat)
            stat.impressions += _num(r.get("Impressions"), int)
            stat.clicks += _num(r.get("Clicks"), int)
            stat.cost = float(stat.cost) + _num(r.get("Cost"))
        n = len(rows)

        goals = get_settings().goal_ids
        q_rows = self._query_report(date_from, date_to, goals)
        session.execute(delete(SearchQuery).where(SearchQuery.date.between(date_from, date_to)))
        for r in q_rows:
            session.add(
                SearchQuery(
                    date=date.fromisoformat(r["Date"]),
                    campaign_id=_num(r.get("CampaignId"), int),
                    campaign_name=r.get("CampaignName") or "",
                    ad_group_id=_num(r.get("AdGroupId"), int) or None,
                    query=r.get("Query") or "",
                    impressions=_num(r.get("Impressions"), int),
                    clicks=_num(r.get("Clicks"), int),
                    cost=_num(r.get("Cost")),
                    criterion_type=r.get("CriterionType"),
                    criterion=r.get("Criterion"),
                    targeting_category=r.get("TargetingCategory"),
                    conversions=_conversions(r) if goals else None,
                )
            )
        n += len(q_rows)
        # Срезы для корректировок — тоже отдельно: без них работают все остальные инструменты.
        try:
            with session.begin_nested():
                n += self.collect_slices(session, date_from, date_to, goals)
        except Exception as e:
            self.warning = f"срезы для корректировок не сохранены: {type(e).__name__}: {e}"
        # Объявления — тоже отдельно: без них работает всё остальное.
        try:
            with session.begin_nested():
                n += self.collect_ads(session, date_from, date_to)
        except Exception as e:
            self.warning = f"статистика объявлений не сохранена: {type(e).__name__}: {e}"
        # Снимок настроек — отдельной точкой сохранения: его сбой не должен откатить статистику.
        try:
            with session.begin_nested():
                n += self.snapshot(session, date_to)
        except Exception as e:
            self.warning = f"снимок настроек не сохранён: {type(e).__name__}: {e}"
        return n

    def _query_report(self, date_from: date, date_to: date, goals: list[int]) -> list[dict]:
        conv = ["Conversions"] if goals else []
        attempts = [(QUERY_FIELDS + QUERY_EXTRA_FIELDS + conv, goals), (QUERY_FIELDS + conv, goals)]
        if conv:
            attempts.append((QUERY_FIELDS, []))
        for i, (fields, g) in enumerate(attempts):
            try:
                return self.client.report("SEARCH_QUERY_PERFORMANCE_REPORT", fields, date_from, date_to, goals=g or None)
            except DirectError:
                if i == len(attempts) - 1:
                    raise
        return []

    def collect_slices(self, session: Session, date_from: date, date_to: date, goals: list[int]) -> int:
        session.execute(delete(DirectSliceStat).where(DirectSliceStat.date.between(date_from, date_to)))
        n = 0
        for slice_name, slice_fields in SLICE_REPORTS.items():
            fields = SLICE_BASE_FIELDS + slice_fields + (["Conversions"] if goals else [])
            rows = self.client.report("CUSTOM_REPORT", fields, date_from, date_to, goals=goals or None)
            for r in rows:
                value = "|".join(str(r.get(f) or "UNKNOWN") for f in slice_fields)
                session.add(
                    DirectSliceStat(
                        date=date.fromisoformat(r["Date"]),
                        campaign_id=_num(r.get("CampaignId"), int),
                        campaign_name=r.get("CampaignName") or "",
                        slice=slice_name,
                        value=value,
                        impressions=_num(r.get("Impressions"), int),
                        clicks=_num(r.get("Clicks"), int),
                        cost=_num(r.get("Cost")),
                        conversions=_conversions(r),
                    )
                )
            n += len(rows)
        return n

    def collect_ads(self, session: Session, date_from: date, date_to: date) -> int:
        """Статистика по объявлениям + справочник: заголовки объявлений и условия показа → группа.

        Если за последние два месяца есть дни со статистикой групп, но без объявлений, добираем их сразу —
        иначе расход объявления неполный, а заявки посчитаны все."""
        since = date_to - timedelta(days=62)
        have = set(session.scalars(select(DirectAdStat.date).where(DirectAdStat.date >= since).distinct()))
        gaps = sorted(set(session.scalars(select(AdStat.date).where(AdStat.date >= since, AdStat.date < date_from).distinct())) - have)
        if len(gaps) > 3:   # один-два дня без показов объявлений — не повод каждый раз качать историю
            date_from = gaps[0]
        rows = self.client.report("CUSTOM_REPORT", AD_ID_FIELDS, date_from, date_to)
        session.execute(delete(DirectAdStat).where(DirectAdStat.date.between(date_from, date_to)))
        merged: dict[tuple, DirectAdStat] = {}
        for r in rows:
            key = (date.fromisoformat(r["Date"]), _num(r.get("CampaignId"), int), _num(r.get("AdGroupId"), int) or None,
                   _num(r.get("AdId"), int) or None)
            st = merged.get(key)
            if st is None:
                st = merged[key] = DirectAdStat(date=key[0], campaign_id=key[1], campaign_name=r.get("CampaignName") or "",
                                                ad_group_id=key[2], ad_group_name=r.get("AdGroupName"), ad_id=key[3],
                                                impressions=0, clicks=0, cost=0.0)
                session.add(st)
            st.impressions += _num(r.get("Impressions"), int)
            st.clicks += _num(r.get("Clicks"), int)
            st.cost = float(st.cost) + _num(r.get("Cost"))
        objs = {(o.kind, o.obj_id): o for o in session.query(DirectObject)}

        def put(kind, oid, **kw):
            o = objs.get((kind, oid))
            if o is None:
                o = objs[(kind, oid)] = DirectObject(kind=kind, obj_id=oid)
                session.add(o)
            for k, v in kw.items():
                if v is not None:
                    setattr(o, k, v)

        ad_ids = sorted({k[3] for k in merged if k[3]})
        for i in range(0, len(ad_ids), 1000):
            try:
                ads = self.client.call("ads", "get", {"SelectionCriteria": {"Ids": ad_ids[i:i + 1000]},
                                                      "FieldNames": ["Id", "AdGroupId", "CampaignId", "State"],
                                                      "TextAdFieldNames": ["Title", "Title2", "Text"]}).get("Ads", [])
            except Exception as e:  # noqa: BLE001 — без заголовков покажем номер объявления
                log.warning("Директ: объявления не получены: %s", e)
                break
            for a in ads:
                t = a.get("TextAd") or {}
                title = " · ".join(x for x in (t.get("Title"), t.get("Title2")) if x)
                put("ad", int(a["Id"]), campaign_id=a.get("CampaignId"), ad_group_id=a.get("AdGroupId"),
                    title=title[:500] or None, text=(t.get("Text") or "")[:1000] or None, state=a.get("State"))
        for k in merged:
            if k[3]:
                put("ad", k[3], campaign_id=k[1], ad_group_id=k[2])
        try:  # условия показа (ключи, автотаргетинг): номер в метке заявки → группа
            for r in self.client.report("CUSTOM_REPORT", CRITERION_FIELDS, date_from, date_to):
                cid = _num(r.get("CriterionId"), int)
                if cid:
                    put("criterion", cid, campaign_id=_num(r.get("CampaignId"), int), ad_group_id=_num(r.get("AdGroupId"), int) or None)
        except Exception as e:  # noqa: BLE001
            log.warning("Директ: условия показа не получены: %s", e)
        return len(rows)

    # ------------------------------------------------- снимок и разница ---
    def snapshot(self, session: Session, day: date) -> int:
        campaigns = self.client.get_campaigns()
        session.execute(delete(CampaignSnapshot).where(CampaignSnapshot.date == day))
        for c in campaigns:
            data = snapshot_data(c)
            session.add(CampaignSnapshot(date=day, campaign_id=int(c["Id"]), campaign_name=c.get("Name", ""), data=data))
        session.flush()
        record_changes(session, day)
        return len(campaigns)


def snapshot_data(c: dict) -> dict:
    # Текстово-графические кампании и Единая перфоманс-кампания (ЕПК) хранят стратегию в разных полях.
    strategy = (c.get("TextCampaign") or c.get("UnifiedCampaign") or {}).get("BiddingStrategy")
    budget = c.get("DailyBudget") or {}
    return {
        "Name": c.get("Name"),
        "Type": c.get("Type"),
        "State": c.get("State"),
        "Status": c.get("Status"),
        "DailyBudget": budget.get("Amount") / 1_000_000 if budget.get("Amount") else None,
        "ExcludedSites": sorted(items(c.get("ExcludedSites"))),
        "NegativeKeywords": sorted(items(c.get("NegativeKeywords"))),
        "BiddingStrategy": strategy,
    }


def diff_snapshots(before: dict, after: dict) -> list[tuple[str, str, str]]:
    """Сравнивает два снимка кампании → [(поле, было, стало)]. Для списков — добавлено/убрано."""
    changes = []
    for key in SNAPSHOT_FIELDS:
        b, a = before.get(key), after.get(key)
        if b == a:
            continue
        if isinstance(b, list) or isinstance(a, list):
            added = sorted(set(a or []) - set(b or []))
            removed = sorted(set(b or []) - set(a or []))
            if added:
                changes.append((key, "", "добавлено: " + ", ".join(added)))
            if removed:
                changes.append((key, "убрано: " + ", ".join(removed), ""))
        else:
            changes.append((key, json.dumps(b, ensure_ascii=False), json.dumps(a, ensure_ascii=False)))
    return changes


def record_changes(session: Session, day: date) -> int:
    """Пишет в журнал изменения настроек относительно предыдущего снимка.

    Правки, которые сделала сама платформа, помечаются author=platform, остальные — external.
    """
    from ..rules.state import clean_word, platform_targets  # локальный импорт, чтобы избежать цикла

    prev_day = session.query(CampaignSnapshot.date).filter(CampaignSnapshot.date < day).order_by(CampaignSnapshot.date.desc()).first()
    if not prev_day:
        return 0
    prev = {s.campaign_id: s for s in session.query(CampaignSnapshot).filter(CampaignSnapshot.date == prev_day[0])}
    ours = platform_targets(session)
    session.execute(delete(SettingsChange).where(SettingsChange.date == day))
    n = 0
    for cur in session.query(CampaignSnapshot).filter(CampaignSnapshot.date == day):
        before = prev.get(cur.campaign_id)
        if not before:
            session.add(
                SettingsChange(date=day, campaign_id=cur.campaign_id, campaign_name=cur.campaign_name, field="Кампания", before=None, after="новая кампания")
            )
            n += 1
            continue
        for field, b, a in diff_snapshots(before.data or {}, cur.data or {}):
            words = [w.strip() for w in (a or b).split(":", 1)[-1].split(",")] if field in ("ExcludedSites", "NegativeKeywords") else []
            author = "platform" if words and all((int(cur.campaign_id), clean_word(w)) in ours for w in words) else "external"
            session.add(
                SettingsChange(
                    date=day, campaign_id=cur.campaign_id, campaign_name=cur.campaign_name, field=field, before=b, after=a, author=author
                )
            )
            n += 1
    return n
