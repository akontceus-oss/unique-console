"""Заявки «Сайт»: какой сайт и как пришли (поиск Яндекса / Google, прямой заход)."""
from datetime import date, datetime, timedelta

from partyhub.models import Lead, MetrikaVisit, Touch
from partyhub.pipeline.site_breakdown import site_breakdown


def _site_lead(session, n, at, panel_channel=None, cid=None, status="new"):
    lead = Lead(first_touch_at=at, last_touch_at=at, channel="form", source_label="Сайт", source_channel="Сайт",
                source_method="tag", status=status, phone=f"+7900000000{n}")
    session.add(lead)
    session.flush()
    session.add(Touch(source="panel", system="zayavki", external_id=f"z{n}", created_at=at, phone=lead.phone,
                      ym_client_id=cid, extra={"panel_channel": panel_channel} if panel_channel else {}, lead_id=lead.id))
    return lead


def test_site_leads_split_by_site_and_how_they_came(session):
    at = datetime(2026, 12, 3, 12)
    _site_lead(session, 1, at, "site", "111", "prepaid")       # Happy Birthday, из поиска Яндекса, бронь
    _site_lead(session, 2, at, "tilda-vnukovo", "222")         # Внуково, прямой заход
    _site_lead(session, 3, at, "tilda-vnukovo", "333")         # Внуково, из Google
    _site_lead(session, 4, at, None, None)                     # тег «Сайт» без формы и без визитов
    session.add_all([
        MetrikaVisit(counter_id="1", site="happy-birthday-msk.ru", visit_id="v1", client_id="111", started_at=at - timedelta(hours=1),
                     traffic_source="organic", search_engine="yandex"),
        MetrikaVisit(counter_id="2", site="vnukovo-crazydrift.ru", visit_id="v2", client_id="222", started_at=at - timedelta(minutes=5),
                     traffic_source="direct"),
        MetrikaVisit(counter_id="2", site="vnukovo-crazydrift.ru", visit_id="v3", client_id="333", started_at=at - timedelta(minutes=9),
                     traffic_source="organic", search_engine="google"),
    ])
    session.flush()
    rows = site_breakdown(session, date(2026, 12, 1), date(2026, 12, 7))
    got = {(r["site"], r["how"]): (r["leads"], r["bookings"]) for r in rows}
    assert got == {("hbmsk", "search_yandex"): (1, 1), ("vnukovo", "search_google"): (1, 0),
                   ("vnukovo", "direct_entry"): (1, 0), ("", "no_id"): (1, 0)}
    assert [r["site"] for r in rows] == ["hbmsk", "vnukovo", "vnukovo", ""]  # Happy Birthday первым, Яндекс раньше прямых
    assert rows[0]["how_name"] == "Яндекс Поиск" and rows[0]["site_name"] == "happy-birthday-msk.ru"
    assert rows[-1]["site_name"] == "Сайт не известен" and rows[-1]["how_name"] == "Нет номера посетителя Метрики"


def test_two_panel_leads_same_phone_stay_two(session):
    """№447 вчера и №451 сегодня с одного телефона: в панели две заявки — в консоли тоже две, у каждой свой статус."""
    from partyhub.models import CrmRecord, Lead as L
    from partyhub.pipeline.merge import rebuild_leads

    ph = "+79001112233"
    for ext, at, st in (("447", datetime(2026, 12, 6, 22, 50), "lost"), ("451", datetime(2026, 12, 7, 11, 8), "prepaid")):
        session.add(Touch(source="panel", system="zayavki", external_id=f"lead:{ext}", created_at=at, phone=ph, extra={}))
        session.add(CrmRecord(entity="panel", external_id=ext, phone=ph, status=st, status_raw=st, created_at=at))
    session.add(Touch(source="call", system="callibri", external_id="c1", created_at=datetime(2026, 12, 7, 11, 0), phone=ph))
    session.flush()
    rebuild_leads(session)
    leads = session.query(L).order_by(L.first_touch_at).all()
    assert [(l.first_touch_at.day, l.status) for l in leads] == [(6, "lost"), (7, "prepaid")]


def test_bookings_counted_by_payment_day(session):
    """Заявка 3.12, предоплата 7.12: бронь — в 7 декабря (как в панели), заявка — в 3 декабря."""
    from partyhub.pipeline import metrics as M

    session.add(Lead(first_touch_at=datetime(2026, 12, 3, 12), last_touch_at=datetime(2026, 12, 3, 12), channel="panel",
                     source_label="Директ · РСЯ", source_channel="Яндекс Директ", source_detail="direct", status="prepaid",
                     booked_at=date(2026, 12, 7)))
    session.add(Lead(first_touch_at=datetime(2026, 12, 7, 10), last_touch_at=datetime(2026, 12, 7, 10), channel="panel",
                     source_label="SEO", source_channel="Сайт", status="new"))
    session.flush()
    today = M.summary(session, date(2026, 12, 7), date(2026, 12, 7))["totals"]
    assert today["leads_all"] == 1 and today["bookings_all"] == 1 and today["bookings_direct"] == 1
    dec3 = M.summary(session, date(2026, 12, 3), date(2026, 12, 3))["totals"]
    assert dec3["leads_all"] == 1 and dec3["bookings_all"] == 0
    tiles = {t["key"]: t for t in M.source_tiles(session, date(2026, 12, 7), date(2026, 12, 7))}
    assert tiles["direct"]["bookings"] == 1 and tiles["direct"]["leads"] == 0
