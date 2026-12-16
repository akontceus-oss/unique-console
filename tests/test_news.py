"""«Главное» (Андрей 16.12.2026): события за 3 дня, новое сверху; пороги; брони из редких источников; позиции."""
from datetime import date, datetime, timedelta

from partyhub.models import AdStat, Lead, SeoPosition


def test_news_events_and_three_days(session):
    from partyhub.pipeline.news import daily_news

    today = date(2026, 12, 16)
    for i in range(30):  # Директ: 7 дней по 6 000 ₽ и по 1 заявке — заявка 6 000 ₽ ≥ 3 000 → плохо
        d = today - timedelta(days=i)
        session.add(AdStat(date=d, platform="direct", campaign_id=1, campaign_name="c", network="SEARCH", placement="p",
                           impressions=100, clicks=10, cost=6000))
        at = datetime(d.year, d.month, d.day, 12)
        session.add(Lead(first_touch_at=at, last_touch_at=at, channel="form", source_label="x", status="new", source_detail="direct"))
    at = datetime(2026, 12, 15, 13)
    session.add(Lead(first_touch_at=at, last_touch_at=at, channel="panel", source_label="x", status="prepaid", source_detail="ozon",
                     booked_at=date(2026, 12, 15), party_date=date(2027, 1, 23)))
    at = datetime(2026, 12, 10, 13)  # бронь через Ozon 10-го — старше 3 дней, не показываем
    session.add(Lead(first_touch_at=at, last_touch_at=at, channel="panel", source_label="x", status="prepaid", source_detail="ozon",
                     booked_at=date(2026, 12, 10), party_date=date(2027, 1, 5)))
    for d, positions in ((date(2026, 12, 11), [3, 8, 15]), (date(2026, 12, 14), [3, 8, 9])):
        for kw, p in zip("abc", positions):
            session.add(SeoPosition(date=d, keyword=kw, region="1:213", region_name="Москва · Яндекс", position=p))
    session.flush()
    feed = daily_news(session, today)
    titles = [n["title"] for n in feed]
    assert all(n["date"] >= "2026-12-14" for n in feed)
    assert any(t.startswith("Заявка из Директа дорогая") for t in titles)
    oz = [n for n in feed if n["title"] == "Бронь через Ozon"]
    assert len(oz) == 1 and oz[0]["text"] == "праздник 23.01" and oz[0]["tone"] == "good"
    seo = [n for n in feed if n["title"] == "Позиции · Москва · Яндекс"]
    assert seo and seo[0]["pill"] == "▲ +1"
    assert feed == sorted(feed, key=lambda n: n["date"], reverse=True)
    assert not any(t.startswith("Брони:") for t in titles)  # «Брони: 0» больше не пишем
    assert daily_news(session, date(2026, 12, 18)) and not any(n["title"].startswith("Позиции") for n in daily_news(session, date(2026, 12, 18)))
