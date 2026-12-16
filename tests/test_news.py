"""«Главное по дням» (Андрей 16.12.2026): лента новостей каждый день, новое сверху."""
from datetime import date, datetime, timedelta

from partyhub.models import AdStat, Lead, SeoPosition


def test_daily_news_has_bookings_direct_and_seo(session):
    from partyhub.pipeline.news import daily_news

    today = date(2026, 12, 16)
    for i in range(30):
        d = today - timedelta(days=i)
        session.add(AdStat(date=d, platform="direct", campaign_id=1, campaign_name="c", network="SEARCH", placement="p",
                           impressions=100, clicks=10, cost=3000 if d != date(2026, 12, 15) else 9000))
        at = datetime(d.year, d.month, d.day, 12)
        for k in range(2):
            session.add(Lead(first_touch_at=at + timedelta(minutes=k), last_touch_at=at, channel="form", source_label="x",
                             status="new", source_detail="direct"))
    for d, positions in ((date(2026, 12, 11), [3, 8, 15]), (date(2026, 12, 14), [3, 8, 9])):
        for kw, p in zip("abc", positions):
            session.add(SeoPosition(date=d, keyword=kw, region="1:213", region_name="Москва · Яндекс", position=p))
    session.flush()
    feed = daily_news(session, today, days=5)
    assert [x["date"] for x in feed][:2] == ["2026-12-16", "2026-12-15"] and feed[0]["today"]
    d15 = {i["title"].split(":")[0]: i for i in feed[1]["items"]}
    assert d15["Директ"]["tone"] == "bad" and d15["Директ"]["pill"].startswith("▲ +")  # заявка втрое дороже
    assert "Брони" in d15
    d14 = [i for i in feed[2]["items"] if i["title"].startswith("Топ-10")]
    assert d14 and d14[0]["title"] == "Топ-10 · Москва · Яндекс: 3 из 3" and d14[0]["pill"] == "▲ +1"
