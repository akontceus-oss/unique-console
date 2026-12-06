"""Путь клиента: визиты Logs API + звонки + тег → первое, второе, третье касание."""
from datetime import date, datetime, timedelta

import httpx

from partyhub.collectors.metrika_logs import FIELDS, LogsClient, MetrikaLogsCollector, parse_tsv
from partyhub.collectors.zayavki import parse_leads
from partyhub.db import session_scope
from partyhub.models import CrmRecord, MetrikaVisit, SyncCursor, Touch
from partyhub.pipeline.journey import build_paths, report, visit_key
from partyhub.pipeline.merge import rebuild_leads

D = datetime(2026, 11, 20, 15, 0)


def visit(cid, at, source, **kw):
    return MetrikaVisit(counter_id="1", visit_id=f"{cid}-{at:%m%d%H%M}", client_id=cid, started_at=at, traffic_source=source, **kw)


def panel_touch(ext, phone, at, cids=(), tag="", merges=None):
    extra = {"tag": tag} if tag else {}
    if cids:
        extra["ym_client_ids"] = list(cids)
    if merges:
        extra["merges"] = merges
    return Touch(source="panel", system="zayavki", external_id=f"lead:{ext}", created_at=at, phone=phone,
                 ym_client_id=(cids[-1] if cids else None), extra=extra or None)


def test_visit_key_sources():
    v = lambda **kw: MetrikaVisit(**{"traffic_source": "", "search_engine": "", "adv_engine": "", "referal_source": "",  # noqa: E731
                                     "social_network": "", "utm_source": "", "utm_medium": "", "referer": "", **kw})
    assert visit_key(v(traffic_source="ad", adv_engine="ya_direct")) == "direct"
    assert visit_key(v(traffic_source="organic", search_engine="yandex")) == "search_yandex"
    assert visit_key(v(traffic_source="organic", search_engine="google")) == "search_google"
    assert visit_key(v(traffic_source="referral", referal_source="2gis.ru")) == "gis"
    assert visit_key(v(traffic_source="referral", referer="https://yandex.ru/maps/org/crazydrift/123")) == "maps"
    assert visit_key(v(traffic_source="referral", referal_source="kp.ru")) == "kp"
    assert visit_key(v(traffic_source="social", social_network="instagram")) == "instagram"
    assert visit_key(v(traffic_source="direct")) == "direct_entry"
    assert visit_key(v(traffic_source="internal")) is None
    assert visit_key(v(traffic_source="direct", utm_source="yandex", utm_medium="cpc")) == "direct"


def test_path_first_second_third_touch():
    with session_scope() as s:
        # клиент 1: поиск → через неделю Директ (2 визита подряд = одно касание) → прямой заход с заявкой; бронь
        s.add_all([visit("111", D - timedelta(days=8), "organic", search_engine="yandex"),
                   visit("111", D - timedelta(days=1), "ad", adv_engine="ya_direct"),
                   visit("111", D - timedelta(hours=20), "ad", adv_engine="ya_direct"),
                   visit("111", D - timedelta(minutes=5), "direct"),
                   visit("111", D - timedelta(days=200), "organic", search_engine="google"),   # старше 90 дней — не считается
                   visit("111", D + timedelta(days=2), "direct")])                           # после заявки — не считается
        s.add(panel_touch(1, "+37491000001", D, cids=["111"]))
        s.add(CrmRecord(entity="panel", external_id="1", phone="+37491000001", status="prepaid", amount=5000, created_at=D))
        # клиент 2: со слов — были у друзей, затем звонок со статичного номера 2ГИС; визитов нет
        s.add(panel_touch(2, "+37491000002", D + timedelta(hours=1), tag="Были на празднике у друзей"))
        s.add(Touch(source="call", system="callibri", external_id="calls:9", created_at=D + timedelta(hours=1),
                    phone="+37491000002", extra={"callibri_channel": "2ГИС"}))
        # клиент 3: ClientID нет, источник — метка
        s.add(Touch(source="panel", system="zayavki", external_id="lead:3", created_at=D + timedelta(hours=2),
                    phone="+37491000003", utm_source="instagram"))
        # клиент 4: ClientID пришёл только с прошлой заявкой с этого телефона (другой браузер)
        s.add(panel_touch(40, "+37491000004", D - timedelta(days=60), cids=["444"]))
        s.add(panel_touch(41, "+37491000004", D + timedelta(hours=3)))
        s.add(visit("444", D + timedelta(hours=2), "referral", referal_source="2gis.ru"))
        s.flush()
        rebuild_leads(s)
        paths = {p.lead.phone: p for p in build_paths(s, date(2026, 11, 20), date(2026, 11, 20))}
        assert [x.key for x in paths["+37491000001"].steps] == ["search_yandex", "direct", "direct_entry"]
        assert paths["+37491000001"].steps[1].visits == 2 and paths["+37491000001"].visits == 4
        assert [x.key for x in paths["+37491000002"].steps] == ["friends", "gis"]
        assert paths["+37491000002"].steps[0].name == "Были у друзей (со слов)"
        assert paths["+37491000002"].steps[1].name == "2ГИС (звонок)"
        assert [x.key for x in paths["+37491000003"].steps] == ["instagram"] and not paths["+37491000003"].from_metrika
        assert [x.key for x in paths["+37491000004"].steps] == ["gis"]

        data = report(s, date(2026, 11, 20), date(2026, 11, 20))
        sm = data["journey_summary"][0]
        assert sm["leads"] == 4 and sm["bookings"] == 1 and sm["with_visits"] == 2 and sm["multi_touch"] == 2
        src = {r["key"]: r for r in data["journey_sources"]}
        assert src["search_yandex"]["t1_leads"] == 1 and src["search_yandex"]["t1_bookings"] == 1
        assert src["direct"]["t2_leads"] == 1 and src["direct"]["any_bookings"] == 1 and src["direct"]["last_leads"] == 0
        assert src["gis"]["t2_leads"] == 1 and src["gis"]["t1_leads"] == 1 and src["gis"]["only_leads"] == 1
        row = next(r for r in data["journey_leads"] if r["touch1"] == "Яндекс Поиск")
        assert row["touch2"] == "Яндекс Директ" and row["touch3"] == "Прямой заход" and row["days"] == 8
        assert data["journey_paths"][0]["leads"] == 1


def test_zayavki_collector_keeps_client_ids_and_merges():
    items = [{"id": 5, "created_at": "2026-11-02T10:00:00", "phone_norm": "37491000005", "utm": {},
              "ym_client_ids": ["1733000000123456789", "1699999999000111222"],
              "merges": [{"at": "2026-11-02T18:30:00", "channel": "tilda-vnukovo", "ym_client_id": "1699999999000111222"}]}]
    touches, _ = parse_leads(items, date(2026, 11, 1), date(2026, 11, 3))
    t = touches[0]
    assert t.ym_client_id == "1699999999000111222"
    assert t.extra["ym_client_ids"] == ["1733000000123456789", "1699999999000111222"] and t.extra["merges"][0]["channel"] == "tilda-vnukovo"


TSV = "\t".join(FIELDS) + "\n" + "\t".join([
    "9001", "1733000000123456789", "2026-11-20 14:55:01", "ad", "", "ya_direct", "", "", "yandex", "cpc", "dr_poisk", "день рождения",
    "123", "https://yandex.ru/", "https://happy-birthday-msk.ru/?utm_source=yandex", "1", "[333,444]"]) + "\n" + "\t".join(
    ["9002", "0", "2026-11-20 15:00:00"] + [""] * (len(FIELDS) - 3)) + "\n"


def test_parse_tsv():
    rows = parse_tsv(TSV, "113813336", "happy-birthday-msk.ru")
    assert len(rows) == 1   # визит без ClientID пропущен
    v = rows[0]
    assert v.client_id == "1733000000123456789" and v.started_at == datetime(2026, 11, 20, 14, 55, 1)
    assert v.adv_engine == "ya_direct" and v.utm_term == "день рождения" and v.goals == [333, 444] and v.is_new
    assert v.direct_campaign_id == "123" and visit_key(v) == "direct"


def _logs_transport(state):
    def handler(req: httpx.Request) -> httpx.Response:
        p = req.url.path
        if p.endswith("/logrequests/evaluate"):
            return httpx.Response(200, json={"log_request_evaluation": {"possible": True, "max_possible_day_quantity": 400}})
        if p.endswith("/logrequests") and req.method == "POST":
            state["created"].append((req.url.params["date1"], req.url.params["date2"]))
            return httpx.Response(200, json={"log_request": {"request_id": 77, "status": "created"}})
        if p.endswith("/clean"):
            state["cleaned"] += 1
            return httpx.Response(200, json={})
        if "/part/" in p:
            return httpx.Response(200, text=TSV)
        if "/logrequest/77" in p:
            state["polls"] += 1
            st = "processed" if state["polls"] >= state["ready_after"] else "created"
            return httpx.Response(200, json={"log_request": {"request_id": 77, "status": st, "parts": [{"part_number": 0}]}})
        return httpx.Response(404)
    return httpx.MockTransport(handler)


def test_logs_collector_backfill_and_pending(monkeypatch):
    monkeypatch.setenv("METRIKA_TOKEN", "t")
    monkeypatch.setenv("METRIKA_COUNTER_ID", "113813336")
    from partyhub import config

    config.get_settings.cache_clear()
    import partyhub.collectors.metrika_logs as ml

    monkeypatch.setattr(ml, "today_local", lambda: date(2026, 11, 22))
    state = {"created": [], "polls": 0, "ready_after": 1, "cleaned": 0}
    client = LogsClient("t", http=httpx.Client(transport=_logs_transport(state)), sleep=lambda s: None)
    with session_scope() as s:
        n = MetrikaLogsCollector(client).collect(s, date(2026, 11, 19), date(2026, 11, 22))
        # первый сбор — полгода кусками по 31 дню, сегодняшний день не просим
        assert state["created"][-1][1] == "2026-11-21" and len(state["created"]) == 6
        assert n >= 1 and s.query(MetrikaVisit).count() == 1 and state["cleaned"] == 6
        assert s.get(SyncCursor, "metrika_logs:backfill:113813336") is not None
    # выгрузка не успела — номер сохраняется, следующий запуск её забирает
    state.update(created=[], polls=0, ready_after=10**6)
    with session_scope() as s:
        col = MetrikaLogsCollector(client, wait_seconds=0)
        col.collect(s, date(2026, 11, 19), date(2026, 11, 21))
        assert "ещё готовится" in col.warning
        assert s.get(SyncCursor, "metrika_logs:pending:113813336") is not None
    state.update(created=[], polls=0, ready_after=1)
    with session_scope() as s:
        MetrikaLogsCollector(client).collect(s, date(2026, 11, 21), date(2026, 11, 21))
        assert s.get(SyncCursor, "metrika_logs:pending:113813336") is None
        assert s.query(MetrikaVisit).count() == 1
