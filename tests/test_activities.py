"""Календарь активностей (Андрей 13.12.2026): что дала разовая реклама."""
from datetime import date, datetime, timedelta

from partyhub.models import Lead, MarketingActivity, TrafficStat, YbizStat


def _lead(session, at, src, status="new"):
    session.add(Lead(first_touch_at=at, last_touch_at=at, channel="panel", source_label="x", status=status, source_detail=src))


def test_story_in_instagram_counts_channel_and_spikes(session):
    """История в Instagram (живёт сутки): окно — день выхода и следующий; заявки и брони — только из Instagram;
    переходы из Instagram и всплеск маршрутов на Картах видны, общий рост заявок из Директа — нет."""
    from partyhub.pipeline.activities import activities, save

    d0 = date(2026, 11, 1)
    for i in range(40):
        d = d0 + timedelta(days=i)
        story = d in (date(2026, 12, 6), date(2026, 12, 7))
        session.add(TrafficStat(date=d, source="social", network="Instagram", visits=90 if story else 10))
        session.add(TrafficStat(date=d, source="organic", engine="Yandex", visits=25))
        session.add(YbizStat(date=d, metric="route", service="", value=15 if d == date(2026, 12, 6) else 3 + i % 2))
    for _ in range(20):  # Директ в эти дни дал много заявок — к блогерам это не относится
        _lead(session, datetime(2026, 12, 6, 12), "direct")
    _lead(session, datetime(2026, 12, 6, 13), "instagram")
    _lead(session, datetime(2026, 12, 6, 17), "instagram", "prepaid")
    _lead(session, datetime(2026, 12, 7, 18), "instagram")
    _lead(session, datetime(2026, 12, 9, 18), "instagram")  # уже после окна истории
    session.flush()
    save(session, {"date_from": "2026-12-06", "kind": "blogger", "title": "Милена и Павлик", "channel": "instagram",
                   "format": "story", "link_site": "on", "followers": "40"})
    r = activities(session, date(2026, 12, 13))[0]
    assert r["window"] == ["2026-12-06", "2026-12-07"] and r["format_name"] == "История" and r["link_site"]
    assert (r["channel_leads"], r["channel_bookings"]) == (3, 1) and r["channel_visits"] == 180
    assert r["verdict"].startswith("3 заявки, 1 бронь") and "Instagram" not in r["verdict"] and r["verdict"].endswith("+40 подп.")
    assert not any(sp["key"] == "leads" for sp in r["spikes"])
    assert any(s["key"] == "ybiz_route" and s["date"] == "2026-12-06" for s in r["spikes"])
    assert "ybiz_route" in r["effect_keys"] and "search_yandex" not in r["effect_keys"]


def test_activity_validation(session):
    import pytest

    from partyhub.pipeline.activities import activities, save

    with pytest.raises(ValueError):
        save(session, {"date_from": "2026-12-15", "title": ""})
    with pytest.raises(ValueError):
        save(session, {"date_from": "2026-12-15", "date_to": "2026-12-10", "title": "x"})
    with pytest.raises(ValueError):
        save(session, {"date_from": "2026-12-15", "title": "x", "followers": "много"})
    assert session.query(MarketingActivity).count() == 0
    save(session, {"date_from": "2026-12-15", "title": "Розыгрыш"})
    assert activities(session, date(2026, 12, 14))[0]["verdict"] == "ещё впереди"
