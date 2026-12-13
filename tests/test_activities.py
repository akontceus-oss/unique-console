"""Календарь активностей (Андрей 13.12.2026): что дала разовая реклама."""
from datetime import date, timedelta

from partyhub.models import MarketingActivity, TrafficStat


def test_activity_effect_and_api(session):
    from partyhub.pipeline.activities import activities, save

    d0 = date(2026, 12, 1)
    for i in range(20):  # до активности — 10 заходов в день из Яндекса, с 15.12 — 20
        d = d0 + timedelta(days=i)
        session.add(TrafficStat(date=d, source="organic", engine="Yandex", visits=20 if d >= date(2026, 12, 15) else 10))
    session.flush()
    a = save(session, {"date_from": "2026-12-15", "kind": "blogger", "title": "Блогер Маша"})
    assert a.date_to is None
    rows = activities(session, date(2026, 12, 20))
    r = rows[0]
    assert r["kind_name"] == "Блогер" and r["date_to"] == "2026-12-15" and r["status"] == "done"
    assert "заходы из Яндекс Поиска +100%" in r["verdict"] and "search_yandex" in r["effect_keys"]
    assert activities(session, date(2026, 12, 14))[0]["verdict"] == "ещё впереди"


def test_activity_validation(session):
    import pytest

    from partyhub.pipeline.activities import save

    with pytest.raises(ValueError):
        save(session, {"date_from": "2026-12-15", "title": ""})
    with pytest.raises(ValueError):
        save(session, {"date_from": "2026-12-15", "date_to": "2026-12-10", "title": "x"})
    assert session.query(MarketingActivity).count() == 0
