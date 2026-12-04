"""Заявки и брони по источникам: UTM → колтрекинг → тег панели заявок."""
from datetime import date, datetime

import httpx

from partyhub.collectors.callibri import parse_statistics
from partyhub.collectors.zayavki import ZayavkiClient, ZayavkiCollector, panel_status, parse_leads
from partyhub.db import session_scope
from partyhub.models import CrmRecord, Lead, Touch
from partyhub.pipeline import channels as C
from partyhub.pipeline import metrics as M
from partyhub.pipeline.merge import rebuild_leads


def test_words_and_utm():
    assert C.from_words("Реклама · Яндекс Директ") == C.DIRECT
    assert C.from_words("реклама яндекса") == C.DIRECT
    assert C.from_words("Были на чужом празднике") == C.FRIENDS
    assert C.from_words("Друзья, подруга") == C.FRIENDS
    assert C.from_words("2ГИС") == C.GIS and C.from_words("2gis статичный") == C.GIS
    assert C.from_words("Реклама на Ozon") == C.OZON
    assert C.from_words("Instagram") == C.INSTAGRAM
    assert C.from_words("Поиск Яндекса") == C.SEARCH
    assert C.from_words("Яндекс Карты") == C.MAPS
    assert C.from_words("Прямые заходы") is None
    assert C.from_utm("yandex", "cpc") == C.DIRECT
    assert C.from_utm("yandex", "organic") == C.SEARCH
    assert C.from_utm("instagram", "social") == C.INSTAGRAM
    assert C.from_utm("2gis", "referral") == C.GIS
    assert C.from_utm("ozon", "cpc") == C.OZON
    assert C.from_utm("", "") is None
    assert C.split_tag("Знакомые · Друзья, подруга") == ("Друзья, подруга", "Знакомые")


class T:
    def __init__(self, utm_source="", utm_medium="", system="site", extra=None):
        self.utm_source, self.utm_medium, self.system, self.extra = utm_source, utm_medium, system, extra


def test_classify_priority():
    tag = T(system="zayavki", extra={"tag": "Были на чужом празднике", "tag_group": "Знакомые"})
    call = T(system="callibri", extra={"callibri_channel": "2ГИС"})
    assert C.classify([T("yandex", "cpc"), call, tag]) == (C.GIS, C.METHOD_CALL)
    assert C.classify([T("yandex", "cpc"), tag]) == (C.DIRECT, C.METHOD_UTM)
    assert C.classify([call, tag]) == (C.GIS, C.METHOD_CALL)
    assert C.classify([tag]) == (C.FRIENDS, C.METHOD_TAG)
    # тег по группе, если название канала ничего не говорит
    assert C.classify([T(system="zayavki", extra={"tag": "Вывеска у ТЦ", "tag_group": "Уже знают нас"})]) == (C.RETURNING, C.METHOD_TAG)
    # непонятная метка уступает тегу
    assert C.classify([T("partner_x", ""), tag]) == (C.FRIENDS, C.METHOD_TAG)
    assert C.classify([T("partner_x", "")]) == (C.OTHER, C.METHOD_UTM)
    assert C.classify([T()]) == (C.NONE, "")


def test_callibri_channel_from_block():
    payload = {"channels_statistics": [
        {"name_channel": "2ГИС", "calls": [{"date": "2026-11-02 12:00:00", "phone": "+37491000001", "name": "Анна", "duration": 60}]},
        {"name_channel": "Яндекс.Директ", "calls": [{"date": "2026-11-02 13:00:00", "phone": "+37491000002", "duration": 0}]},
    ]}
    touches = parse_statistics(payload)
    assert [t.extra.get("callibri_channel") for t in touches] == ["2ГИС", "Яндекс.Директ"]
    assert touches[0].name == "Анна"


def panel_item(i, phone, created, status="думает", source="Знакомые · Были на чужом празднике", utm=None, **kw):
    return {"id": i, "created_at": created, "updated_at": created, "channel": "manual", "phone_norm": phone, "name": f"Клиент {i}",
            "source": source, "utm": utm or {"source": "", "medium": "", "campaign": "", "content": "", "term": ""},
            "manager": "Ольга", "status": status, "refusal_reason": "", "package": "", "booking_date": kw.get("booking_date"),
            "prepaid_at": kw.get("prepaid_at"), "prepaid_amount": kw.get("prepaid_amount"), "holiday_date": None}


def test_panel_status():
    assert panel_status({"status": "бронь оплачена"}) == "prepaid"
    assert panel_status({"status": "думает", "booking_date": "2026-11-20"}) == "booked"
    assert panel_status({"status": "Далеко"}) == "lost"
    assert panel_status({"status": "нецелевой лид"}) == "spam"
    assert panel_status({"status": "новая"}) == "new"


def test_parse_leads_filters_period_and_skips_crm_without_phone():
    items = [panel_item(1, "79161234567", "2026-11-02T12:00:00"), panel_item(2, "", "2026-11-02T13:00:00"),
             panel_item(3, "79161230000", "2026-10-01T10:00:00")]
    touches, records = parse_leads(items, date(2026, 11, 1), date(2026, 11, 3))
    assert [t.external_id for t in touches] == ["lead:1", "lead:2"]
    assert touches[0].phone == "+79161234567"
    assert touches[0].extra["tag"] == "Были на чужом празднике" and touches[0].extra["tag_group"] == "Знакомые"
    assert [r.external_id for r in records] == ["1"]


def test_collector_end_to_end_dashboard_rows():
    items = [
        panel_item(1, "79160000001", "2026-11-02T12:00:00", status="бронь оплачена", prepaid_amount=5000),
        panel_item(2, "79160000002", "2026-11-02T13:00:00", source="Поиск и карты · 2ГИС"),
        panel_item(3, "79160000003", "2026-11-02T14:00:00", status="бронь оплачена", source="Реклама · Яндекс Директ"),
        panel_item(4, "79160000004", "2026-11-02T15:00:00", source="Реклама · Реклама на Ozon",
                   utm={"source": "yandex", "medium": "cpc", "campaign": "1", "content": "search|none", "term": ""}),
    ]
    seen = {}

    def handler(request: httpx.Request):
        seen["token"] = request.headers["X-Export-Token"]
        seen["params"] = dict(request.url.params)
        return httpx.Response(200, json={"now": "2026-11-03T10:00:00", "leads": items})

    client = ZayavkiClient("https://zayavki.example", "tok", http=httpx.Client(transport=httpx.MockTransport(handler)))
    with session_scope() as s:
        # звонок с 2ГИС-номера того же клиента — колтрекинг важнее тега
        s.add(Touch(source="call", system="callibri", external_id="calls:1", created_at=datetime(2026, 11, 2, 12, 55),
                    phone="+79160000002", extra={"callibri_channel": "2ГИС"}))
        assert ZayavkiCollector(client).collect(s, date(2026, 11, 1), date(2026, 11, 3)) == 4
        assert ZayavkiCollector(client).collect(s, date(2026, 11, 1), date(2026, 11, 3)) == 4  # повтор без дублей
        assert s.query(CrmRecord).filter_by(entity="panel").count() == 4
        rebuild_leads(s)
        leads = {l.phone: l for l in s.query(Lead)}
        assert len(leads) == 4
        assert (leads["+79160000001"].source_channel, leads["+79160000001"].source_method) == (C.FRIENDS, "tag")
        assert leads["+79160000001"].status == "prepaid"
        assert (leads["+79160000002"].source_channel, leads["+79160000002"].source_method) == (C.GIS, "call")
        assert (leads["+79160000004"].source_channel, leads["+79160000004"].source_method) == (C.DIRECT, "utm")
        rows = {r["source"]: r for r in M.channels(s, date(2026, 11, 1), date(2026, 11, 3))}
    assert seen == {"token": "tok", "params": {"created_from": "2026-11-01", "created_to": "2026-11-03"}}
    assert rows[C.DIRECT]["leads"] == 2 and rows[C.DIRECT]["bookings"] == 1
    assert rows[C.DIRECT]["by_utm"] == 1 and rows[C.DIRECT]["by_tag"] == 1 and rows[C.DIRECT]["bookings_by_tag"] == 1
    assert rows[C.FRIENDS]["bookings"] == 1 and rows[C.FRIENDS]["conversion"] == 1
    assert rows[C.GIS]["by_call"] == 1 and rows[C.GIS]["bookings"] == 0


def test_yclients_booking_without_touch_has_no_source():
    with session_scope() as s:
        s.add(CrmRecord(entity="booking", external_id="b1", phone="+79160000009", status="booked", created_at=datetime(2026, 11, 2, 10)))
        rebuild_leads(s)
        rows = M.channels(s, date(2026, 11, 1), date(2026, 11, 3))
    assert rows == [dict(rows[0], source=C.NONE, leads=1, bookings=1)]


def test_managers_table_uses_panel_manager_not_yclients_room():
    """«Сотрудник» брони YCLIENTS — комната (Монако), а в таблицу «Менеджеры» идёт менеджер из панели заявок."""
    with session_scope() as s:
        s.add(CrmRecord(entity="panel", external_id="p1", phone="+79160000011", status="in_progress", manager="Ольга",
                        created_at=datetime(2026, 11, 2, 10)))
        s.add(CrmRecord(entity="booking", external_id="b1", phone="+79160000011", status="booked", manager="Монако",
                        amount=50000, created_at=datetime(2026, 11, 2, 12)))
        s.add(CrmRecord(entity="panel", external_id="p2", phone="+79160000012", status="in_progress", manager="Ольга",
                        created_at=datetime(2026, 11, 2, 11)))
        s.add(CrmRecord(entity="booking", external_id="b2", phone="+79160000013", status="booked", manager="Сингапур",
                        created_at=datetime(2026, 11, 2, 13)))
        rebuild_leads(s)
        managers = M.processing(s, date(2026, 11, 1), date(2026, 11, 3))["managers"]
    assert managers == [{"manager": "Ольга", "leads": 2, "bookings": 1, "conversion": 0.5, "revenue": 50000.0}]


def test_from_metrika():
    assert C.from_metrika("Переходы по рекламе", "Яндекс: Директ", "", "") == C.DIRECT
    assert C.from_metrika("Переходы из поисковых систем", "Google", "", "") == C.SEARCH
    assert C.from_metrika("Переходы из социальных сетей", "Instagram", "", "") == C.INSTAGRAM
    assert C.from_metrika("Переходы по ссылкам на сайтах", "2gis.ru", "", "") == C.GIS
    assert C.from_metrika("Прямые заходы", "", "", "") == C.NONE
    assert C.from_metrika("Переходы по рекламе", "", "yandex", "cpc") == C.DIRECT


def test_metrika_collector_saves_sources(session, monkeypatch):
    from partyhub import config
    from partyhub.collectors.metrika import MetrikaClient, MetrikaCollector
    from partyhub.models import MetrikaSourceStat

    monkeypatch.setenv("METRIKA_GOAL_ID", "11")
    config.get_settings.cache_clear()

    def handler(request):
        if "lastsignSourceEngine" in request.url.params["dimensions"]:  # сверка источников, не «Дашборд»
            return httpx.Response(200, json={"total_rows": 1, "data": [{
                "dimensions": [{"name": "2026-11-02"}, {"name": "Переходы из социальных сетей"}, {"name": "Instagram"}, {"name": None}, {"name": None}],
                "metrics": [30, 4]}]})
        return httpx.Response(200, json={"total_rows": 0, "data": []})

    client = MetrikaClient("M", "123", http=httpx.Client(transport=httpx.MockTransport(handler)))
    MetrikaCollector(client).collect(session, date(2026, 11, 2), date(2026, 11, 2))
    row = session.query(MetrikaSourceStat).one()
    assert (row.source_engine, row.visits, row.goal_reaches) == ("Instagram", 30, 4)


def test_metrika_check(session, monkeypatch):
    from partyhub import config
    from partyhub.models import MetrikaSourceStat

    monkeypatch.setenv("METRIKA_GOAL_ID", "11")
    config.get_settings.cache_clear()
    for i in range(10):  # 10 заявок Директа с сайта, у половины есть ClientID
        session.add(Touch(source="form", system="site", external_id=f"f{i}", created_at=datetime(2026, 11, 2, 10, i),
                          phone=f"+7916000010{i}", utm_source="yandex", utm_medium="cpc", ym_client_id="123" if i % 2 else None))
    for i in range(3):  # 3 звонка на номер 2ГИС — Метрика их не видит
        session.add(Touch(source="call", system="callibri", external_id=f"c{i}", created_at=datetime(2026, 11, 2, 11, i),
                          phone=f"+7916000020{i}", extra={"callibri_channel": "2ГИС"}))
    session.add(Touch(source="panel", system="zayavki", external_id="lead:1", created_at=datetime(2026, 11, 2, 12),
                      phone="+79160000300", extra={"tag": "Были на чужом празднике"}))  # ручная — не сверяется
    session.add(MetrikaSourceStat(date=date(2026, 11, 2), traffic_source="Переходы по рекламе", source_engine="Яндекс: Директ",
                                  visits=100, goal_reaches=11))
    session.add(MetrikaSourceStat(date=date(2026, 11, 2), traffic_source="Переходы из социальных сетей", source_engine="Instagram",
                                  visits=50, goal_reaches=6))
    session.flush()
    rebuild_leads(session)
    res = M.metrika_check(session, date(2026, 11, 1), date(2026, 11, 3))
    rows = {r["source"]: r for r in res["rows"]}
    assert rows[C.DIRECT]["status"] == "ok" and rows[C.DIRECT]["diff"] == -1
    assert rows[C.INSTAGRAM]["status"] == "metrika_more" and rows[C.INSTAGRAM]["leads"] == 0
    assert rows[C.GIS]["status"] == "console_more" and rows[C.GIS]["metrika_goals"] == 0
    assert C.FRIENDS not in rows
    sm = res["summary"]
    assert sm["leads_online"] == 13 and sm["metrika_goals"] == 17 and sm["with_client_id"] == 5


def test_tile_detail_splits_search_and_other_ads():
    """Плитки дашборда: поиск — на Яндекс и Google, из «Другой рекламы» — Комсомольская правда и Time Out."""
    assert C.detail([T("yandex", "cpc")], C.DIRECT) == "direct"
    assert C.detail([], C.MAPS) == "maps" and C.detail([], C.OZON) == "ozon" and C.detail([], C.VK) == "vk"
    assert C.detail([T(system="callibri", extra={"callibri_channel": "Поиск Google"})], C.SEARCH) == "search_google"
    assert C.detail([T("yandex", "organic")], C.SEARCH) == "search_yandex"
    assert C.detail([T(system="zayavki", extra={"tag": "Гугл", "tag_group": "Интернет"})], C.SEARCH) == "search_google"
    assert C.detail([T(system="zayavki", extra={"tag": "Интернет"})], C.SEARCH) == C.SEARCH_UNKNOWN
    assert C.detail([T(system="zayavki", extra={"tag": "Комсомольская правда", "tag_group": "Реклама"})], C.OTHER_ADS) == "kp"
    assert C.detail([T("timeout", "")], C.OTHER_ADS) == "timeout"
    assert C.detail([T("biglion", "")], C.OTHER_ADS) == ""
    assert C.detail([], C.FRIENDS) == ""


def test_traffic_tile():
    assert C.traffic_tile("organic", "yandex", "", "Яндекс") == "search_yandex"
    assert C.traffic_tile("organic", "google") == "search_google"
    assert C.traffic_tile("organic", "yandex", "", "Яндекс: Картинки") == "search_yandex"
    assert C.traffic_tile("organic", "yandex", "", "Яндекс.Карты") == "maps"
    assert C.traffic_tile("ad", "", "", "Яндекс: Директ", "yandex") == "direct"
    assert C.traffic_tile("referral", "", "", "2gis.ru") == "gis"
    assert C.traffic_tile("referral", "", "", "www.kp.ru") == "kp"
    assert C.traffic_tile("referral", "", "", "timeout.ru") == "timeout"
    assert C.traffic_tile("referral", "", "", "ozon.ru") == "ozon"
    assert C.traffic_tile("social", "", "vkontakte", "ВКонтакте") == "vk"
    assert C.traffic_tile("social", "", "instagram") == "instagram"
    assert C.traffic_tile("ad", "", "", "", "kp") == "kp"
    assert C.traffic_tile("direct", "", "", "") is None


def test_source_tiles(session):
    from partyhub.models import AdStat, TrafficStat

    d = date(2026, 11, 10)
    for src, eng, net, det, utm, v in [("organic", "yandex", "", "Яндекс", "", 100), ("organic", "google", "", "Google", "", 40),
                                       ("referral", "", "", "2gis.ru", "", 7), ("ad", "", "", "Яндекс: Директ", "yandex", 55),
                                       ("internal", "", "", "", "", 999)]:
        session.add(TrafficStat(date=d, source=src, engine=eng, network=net, detail=det, utm_source=utm, visits=v, site="a.ru"))
    lead = dict(first_touch_at=datetime(2026, 11, 10, 12), last_touch_at=datetime(2026, 11, 10, 12), channel="call", source_label="SEO")
    session.add(Lead(phone="+7916", status="prepaid", source_channel=C.SEARCH, source_detail="search_google", **lead))
    session.add(Lead(phone="+7917", status="new", source_channel=C.SEARCH, source_detail="search_google", **lead))
    session.add(Lead(phone="+7918", status="prepaid", source_channel=C.SEARCH, source_detail=C.SEARCH_UNKNOWN, **lead))
    session.add(Lead(phone="+7919", status="prepaid", source_channel=C.OTHER_ADS, source_detail="kp", **lead))
    session.flush()
    t = {r["key"]: r for r in M.source_tiles(session, d, d)}
    assert [k for k, _ in C.TILES] == list(t)[:len(C.TILES)]
    assert t["search_yandex"]["visits"] == 100 and t["search_yandex"]["bookings"] == 0
    assert t["search_google"]["visits"] == 40 and t["search_google"]["leads"] == 2 and t["search_google"]["bookings"] == 1
    assert t["gis"]["visits"] == 7 and t["timeout"]["visits"] == 0
    assert t["direct"]["visits"] == 55 and t["direct"]["visits_from"] == "metrika"
    assert t["kp"]["bookings"] == 1 and t[C.SEARCH_UNKNOWN]["bookings"] == 1
    # Директ подключён — переходы берутся его кликами
    session.add(AdStat(date=d, campaign_id=1, campaign_name="c", network="SEARCH", placement="", clicks=61, cost=100))
    session.flush()
    t = {r["key"]: r for r in M.source_tiles(session, d, d)}
    assert t["direct"]["visits"] == 61 and t["direct"]["visits_from"] == "direct"
