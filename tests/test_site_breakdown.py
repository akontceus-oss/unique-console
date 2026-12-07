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
                   ("vnukovo", "direct_entry"): (1, 0), ("", "unknown"): (1, 0)}
    assert [r["site"] for r in rows] == ["hbmsk", "vnukovo", "vnukovo", ""]  # Happy Birthday первым, Яндекс раньше прямых
    assert rows[0]["how_name"] == "Яндекс Поиск" and rows[-1]["site_name"] == "Сайт не известен"
