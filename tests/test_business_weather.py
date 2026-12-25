"""«Погода в бизнесе»: шкалы, итог и прогноз броней на 30 дней."""
from datetime import date, datetime, timedelta

from partyhub.models import Lead
from partyhub.pipeline.business_weather import _score, business_weather, kind_of


def _lead(session, created, status="new", party=None):
    session.add(Lead(first_touch_at=created, last_touch_at=created, channel="form", source_label="SEO", status=status,
                     party_date=party))


def test_score_scale():
    assert _score(1.0) == 60 and _score(1.4) == 100 and _score(0.4) == 0 and _score(0.75) == 35 and _score(None) is None
    assert kind_of(80)[0] == "sun" and kind_of(60)[0] == "part" and kind_of(40)[0] == "cloud" and kind_of(10)[0] == "rain"


def test_business_weather_gauges_and_forecast(session):
    today = date(2026, 12, 1)
    # 20 праздников прошло за прошлые 30 дней, 15 впереди (из них 6 в субботу 5.12)
    for i in range(20):
        _lead(session, datetime(2026, 10, 20, 12), "prepaid", today - timedelta(days=1 + i))
    for i in range(9):
        _lead(session, datetime(2026, 11, 20, 12), "booked", today + timedelta(days=10 + i))
    for _ in range(6):
        _lead(session, datetime(2026, 11, 21, 12), "booked", date(2026, 12, 5))
    _lead(session, datetime(2026, 11, 21, 12), "lost", date(2026, 12, 5))  # отказ — не бронь
    # заявки: 14 за последнюю неделю, по 7 в каждой из 4 недель до неё
    for i in range(14):
        _lead(session, datetime(2026, 11, 24 + i % 7, 12))
    for i in range(28):
        _lead(session, datetime(2026, 10, 27) + timedelta(days=i, hours=12))
    session.flush()
    regions = [{"top10": 30, "prev_top10": 20, "total": 50}, {"top10": 10, "prev_top10": 20, "total": 50}]
    b = business_weather(session, today, {"leads_all": 100, "bookings_all": 30, "cpl": None, "cpb": None}, regions)
    g = {x["key"]: x for x in b["gauges"]}
    assert g["bookings_ahead"]["value"] == 15 and 30 <= g["bookings_ahead"]["score"] <= 50  # 15 против нормы ~17–20
    assert g["bookings_ahead"]["scale"] >= 15 and g["bookings_ahead"]["mark"] > 0
    # конверсия как в «Сводке» панели: новые не целевые — 15 броней из 16 целевых (15 броней + 1 отказ)
    # Андрей 20.12.2026: общая конверсия — брони из всех заявок; из целевых — в подписи
    assert g["conversion"]["note"].startswith("15 броней из 16 целевых") and "из всех заявок" in g["conversion"]["note"]
    assert g["seo"]["value"] == 40 and g["seo"]["text"] == "40 из 100" and g["seo"]["tone"] == "mid"
    assert g["cpl"]["score"] is None and g["cpb"]["score"] is None  # нет Директа — шкала не считается
    s = b["summary"]
    assert s["bookings_ahead"] == 15 and s["bookings_held"] == 20 and s["score"] is not None
    assert sum(w["bookings"] for w in b["weeks"]) == 15 and b["weeks"][0]["bookings"] == 6
    assert {d["day"]: d["bookings"] for d in b["weekdays"]}["Сб"] >= 6


def test_far_weeks_are_judged_by_lead_time(session):
    """Записываются за 5–15 дней: на третью неделю мало броней — это норма, а не провал."""
    today = date(2026, 12, 1)
    for i in range(60):  # история: 60 праздников за 90 дней, запись за 5–15 дней
        party = today - timedelta(days=1 + i)
        _lead(session, datetime.combine(party - timedelta(days=5 + i % 11), datetime.min.time()), "done", party)
    for i in range(6):  # впереди: ближайшая неделя забита, дальние почти пусты
        _lead(session, datetime(2026, 11, 28, 12), "booked", today + timedelta(days=i))
    _lead(session, datetime(2026, 11, 28, 12), "booked", today + timedelta(days=16))
    session.flush()
    b = business_weather(session, today, {"leads_all": 0, "bookings_all": 0}, [])
    w = b["weeks"]
    assert w[0]["expected"] > w[2]["expected"] > 0  # дальше — меньше ожидаемых броней
    assert w[3]["expected"] < 3 and w[3]["kind"] == "na"  # слишком мало, чтобы судить
    assert b["summary"]["bookings_expected"] < 20  # без поправки было бы 20 (60 праздников / 90 дней × 30)


def test_conversion_like_panel_summary(session):
    """26 броней из 61 целевой = 43%, как в «Сводке» панели: «просто покататься», «ждём ответа» и т. п. не в делителе."""
    from partyhub.models import CrmRecord, Touch
    from partyhub.pipeline.business_weather import qualified_conversion
    from partyhub.pipeline.merge import rebuild_leads

    statuses = (["бронь оплачена"] * 26 + ["отказ"] * 20 + ["информация отправлена"] * 10 + ["обсуждаем"] * 5
                + ["просто покататься"] * 9 + ["написали, ждём ответа"] * 6 + ["Перестал отвечать"] * 2 + ["нецелевой лид"] * 2
                + ["новая"] * 1)
    for i, st in enumerate(statuses):
        at = datetime(2026, 12, 1 + i % 7, 12, i % 60)
        ph = f"+7901{i:07d}"
        session.add(Touch(source="panel", system="zayavki", external_id=f"lead:{i}", created_at=at, phone=ph, extra={}))
        session.add(CrmRecord(entity="panel", external_id=str(i), phone=ph, status_raw=st, created_at=at,
                              status={"бронь оплачена": "prepaid", "отказ": "lost", "просто покататься": "lost",
                                      "нецелевой лид": "spam", "новая": "new"}.get(st, "in_progress")))
    session.flush()
    rebuild_leads(session)
    qual, booked = qualified_conversion(session, date(2026, 12, 1), date(2026, 12, 7))
    assert (qual, booked) == (61, 26) and round(booked / qual * 100) == 43


def test_gauges_have_real_scales(session):
    """Андрей 13.12: риска нормы — не посередине; конверсия 44% — средне, 60% — отлично, ниже 35% — плохо;
    праздники месяца — полоска до максимума (135), цены Директа — риска на цели."""
    from partyhub.pipeline.business_weather import _band, tone_of

    assert tone_of(_band(0.44, 0.35, 0.5, 0.6)) == "mid" and tone_of(_band(0.6, 0.35, 0.5, 0.6)) == "good"
    assert tone_of(_band(0.3, 0.35, 0.5, 0.6)) == "bad"
    b = business_weather(session, date(2026, 12, 14), {"cpl": 5000, "cpb": 30000}, [])
    g = {x["key"]: x for x in b["gauges"]}
    assert g["parties_month"]["scale"] == 135
    assert g["cpb"]["mark"] == 18000 and g["cpb"]["scale"] == 36000 and g["cpb"]["tone"] == "bad"
    assert g["cpl"]["tone"] == "good" and g["conversion"]["mark"] is None


def test_seo_project_keeps_only_top10(session, monkeypatch):
    """Андрей 17.12.2026: у SEO-проекта (Дрозд) в погоде только «Запросы в топ-10», без броней по неделям."""
    from partyhub import config

    monkeypatch.setenv("BUSINESS_KIND", "seo")
    config.get_settings.cache_clear()
    today = date(2026, 12, 1)
    _lead(session, datetime(2026, 11, 20, 12), "booked", today + timedelta(days=3))
    session.flush()
    regions = [{"top10": 7, "prev_top10": 5, "total": 12}]
    b = business_weather(session, today, {"cpl": 500, "cpb": 2000}, regions)
    assert [g["key"] for g in b["gauges"]] == ["seo"]
    assert b["gauges"][0]["text"] == "7 из 12" and b["summary"]["score"] == b["gauges"][0]["score"]
    assert b["weeks"] == [] and all(d["bookings"] == 0 for d in b["weekdays"])
    config.get_settings.cache_clear()


def test_conversion_overall_from_panel_like_summary(session):
    """Андрей 21.12.2026: конверсия — из целевых, как «Сводка» панели; общая (из всех заявок) — мелко в подписи."""
    from datetime import datetime

    from partyhub.models import CrmRecord
    from partyhub.pipeline.business_weather import lead_funnel

    for i, raw in enumerate(["бронь оплачена"] * 3 + ["обсуждаем"] * 2 + ["новая", "нецелевой лид", "удалена"]):
        session.add(CrmRecord(entity="panel", external_id=str(i), phone=f"+7926000{i:04d}", status_raw=raw, status="new",
                              created_at=datetime(2026, 12, 5, 12)))
    # заявка ноября, оплачена в декабре — бронь декабря (как в панели); оплачена в ноябре — не декабря
    session.add(CrmRecord(entity="panel", external_id="n1", phone="+79260009001", status_raw="бронь оплачена", status="prepaid",
                          created_at=datetime(2026, 11, 20, 12), booked_at=date(2026, 12, 3)))
    session.add(CrmRecord(entity="panel", external_id="n2", phone="+79260009002", status_raw="бронь оплачена", status="prepaid",
                          created_at=datetime(2026, 11, 20, 12), booked_at=date(2026, 11, 25)))
    session.flush()
    assert lead_funnel(session, date(2026, 12, 1), date(2026, 12, 19)) == (7, 5, 4)  # удалённая не считается
    b = business_weather(session, date(2026, 12, 20), {}, [], period=(date(2026, 12, 1), date(2026, 12, 19)))
    g = {x["key"]: x for x in b["gauges"]}["conversion"]
    assert {x["key"] for x in b["gauges"] if x["by_period"]} <= {"conversion", "cpb", "cpl"} and g["by_period"]
    assert round(g["value"], 3) == round(4 / 5, 3) and g["note"].startswith("4 брони из 5 целевых · из всех заявок 57%")
    assert g["label"] == "Целевая заявка → бронь"
