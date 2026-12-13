"""Андрей 13.12.2026: заходы с Яндекс Карт на сайт и статистика карточки в Яндекс Бизнесе."""
from datetime import date

from partyhub.db import session_scope
from partyhub.models import TrafficStat
from partyhub.pipeline import ybiz
from partyhub.pipeline.metrics import traffic

VACUUM = {"data": {
    "values": {"audience-all": {"2026-12-12": 2, "2026-12-13": 7}, "route": {"2026-12-13": 1},
               "extended-call": {"2026-12-13": 2}, "site": {"2026-12-13": 0}, "org-show": {"2026-12-13": 7}},
    "mappedEventsToServices": {"audience-all": {"chartData": {
        "webmaps": {"2026-12-12": 2, "2026-12-13": 6}, "websearch": {"2026-12-13": 1}}}},
}}


def test_parse_and_report():
    rows = ybiz.parse_vacuum(VACUUM)
    tot = {(r["date"].isoformat(), r["metric"], r["service"]): r["value"] for r in rows}
    assert tot[("2026-12-13", "audience", "")] == 7 and tot[("2026-12-13", "call", "")] == 2
    assert tot[("2026-12-13", "audience", "maps")] == 6 and tot[("2026-12-13", "audience", "search")] == 1
    with session_scope() as s:
        assert ybiz.save(s, rows)["days"] == 2
        ybiz.save(s, ybiz.parse_vacuum(VACUUM))  # повторная загрузка не дублирует
        r = ybiz.report(s, date(2026, 12, 13), date(2026, 12, 13))
    sm = r["ybiz_summary"][0]
    assert sm["audience"] == 7 and sm["prev_audience"] == 2 and sm["route"] == 1 and sm["call"] == 2
    assert r["ybiz_daily"][0]["audience_maps"] == 6
    assert {x["key"] for x in r["ybiz_services"]} == {"audience_maps", "audience_search"} and sm["main"] == "audience"


def test_ybiz_empty():
    with session_scope() as s:
        assert ybiz.report(s, date(2026, 12, 1), date(2026, 12, 7))["ybiz_summary"] == []


def test_import_endpoint(monkeypatch):
    from fastapi.testclient import TestClient

    from partyhub.projects import create_project
    from partyhub.web.app import app

    create_project("Daravand")
    c = TestClient(app)
    h = {"X-Requested-With": "partyhub"}
    r = c.post("/p/daravand/api/project/ybiz/import", json=VACUUM, headers=h, auth=("admin", "secret"))
    assert r.status_code == 200 and r.json()["days"] == 2
    assert c.post("/p/daravand/api/project/ybiz/import", json={"data": {}}, headers=h, auth=("admin", "secret")).status_code == 422


def test_traffic_daily_has_maps():
    with session_scope() as s:
        s.add(TrafficStat(date=date(2026, 12, 10), source="referral", engine="", network="", detail="Яндекс Карты", visits=4))
        s.add(TrafficStat(date=date(2026, 12, 3), source="referral", engine="", network="", detail="yandex.ru/maps", visits=1))
        s.add(TrafficStat(date=date(2026, 12, 10), source="organic", engine="Яндекс", network="", detail="", visits=9))
        s.flush()
        t = traffic(s, date(2026, 12, 7), date(2026, 12, 13))
    assert t["maps"] == 4 and t["previous_maps"] == 1
    assert next(r for r in t["daily"] if r["date"] == "2026-12-10")["maps"] == 4


class FakeMetrika:
    def goals(self, cid):
        return [{"id": "1", "identifier": "make-call"}, {"id": "2", "identifier": "make-route"}, {"id": "3", "identifier": "like"},
                {"id": "4", "identifier": "whatsapp"}, {"id": "5", "identifier": "telegram"}]

    def stat(self, d1, d2, dims, metrics, ids=""):
        assert metrics == ["ym:s:visits", "ym:s:goal1reaches", "ym:s:goal2reaches", "ym:s:goal4reaches", "ym:s:goal5reaches"]
        return [{"keys": ["2026-12-12", "direct"], "metrics": [10, 1, 2, 1, 0]},
                {"keys": ["2026-12-12", "ad"], "metrics": [5, 0, 1, 0, 1]}]


def test_ybiz_collector_from_metrika(monkeypatch):
    from partyhub import config
    from partyhub.collectors.ybiz import YbizCollector

    monkeypatch.setenv("YBIZ_COUNTER_ID", "115040789")
    config.get_settings.cache_clear()
    with session_scope() as s:
        ybiz.save(s, ybiz.parse_vacuum(VACUUM))  # переходы из кабинета не стираются сбором Метрики
        YbizCollector(client=FakeMetrika()).collect(s, date(2026, 12, 11), date(2026, 12, 12))
        r = ybiz.report(s, date(2026, 12, 12), date(2026, 12, 12))
    sm = r["ybiz_summary"][0]
    assert sm["main"] == "views" and sm["views"] == 15 and sm["call"] == 1 and sm["route"] == 3 and sm["messenger"] == 2
    assert sm["audience"] == 2  # из кабинета за 12.12
    assert [x["key"] for x in r["ybiz_services"]] == ["views_direct", "views_ad"]
