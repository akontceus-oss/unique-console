"""«Главное» (Андрей 16.12.2026): события за 7 дней, новое сверху; пороги; брони из редких источников; позиции."""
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
    at = datetime(2026, 12, 8, 13)  # бронь через Ozon 8-го — старше 7 дней, не показываем
    session.add(Lead(first_touch_at=at, last_touch_at=at, channel="panel", source_label="x", status="prepaid", source_detail="ozon",
                     booked_at=date(2026, 12, 8), party_date=date(2027, 1, 5)))
    for d, positions in ((date(2026, 12, 11), [3, 8, 15]), (date(2026, 12, 14), [3, 8, 9])):
        for kw, p in zip("abc", positions):
            session.add(SeoPosition(date=d, keyword=kw, region="1:213", region_name="Москва · Яндекс", position=p))
    session.flush()
    feed = daily_news(session, today)
    titles = [n["title"] for n in feed]
    assert all(n["date"] >= "2026-12-10" for n in feed)  # 7 дней: 10–16-е
    assert any(t.startswith("Заявка из Директа дорогая") for t in titles)
    oz = [n for n in feed if n["title"] == "Бронь через Ozon"]
    assert len(oz) == 1 and oz[0]["text"] == "праздник 23.01" and oz[0]["tone"] == "good"
    seo = [n for n in feed if n["title"] == "Позиции · Москва · Яндекс"]
    assert seo and seo[0]["pill"] == "▲ +1"
    assert feed == sorted(feed, key=lambda n: n["date"], reverse=True)
    assert not any(t.startswith("Брони:") for t in titles)  # «Брони: 0» больше не пишем
    assert daily_news(session, date(2026, 12, 22)) and not any(n["title"].startswith("Позиции") for n in daily_news(session, date(2026, 12, 22)))


def test_news_seo_project_no_booking_thresholds(session, monkeypatch):
    """Андрей 17.12.2026: у SEO-проекта нет броней и заявок — «Мало целевых», «Броней вперёд» не пишем."""
    from partyhub import config
    from partyhub.pipeline.news import daily_news

    monkeypatch.setenv("BUSINESS_KIND", "seo")
    config.get_settings.cache_clear()
    try:
        titles = [n["title"] for n in daily_news(session, date(2026, 12, 16))]
        assert not any(t.startswith(("Мало целевых", "Много целевых", "Броней на 30", "Заявка → бронь")) for t in titles)
    finally:
        config.get_settings.cache_clear()


def test_direct_balance_client_tile_and_news(session):
    """Андрей 19.12.2026: остаток на счёте Директа (API Live 4, AccountManagement) и новость «Пополнить Директ»."""
    import json

    import httpx

    from partyhub.collectors.direct import DirectClient
    from partyhub.models import DirectBalance
    from partyhub.pipeline.news import daily_news, direct_balance

    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["url"], seen["body"] = str(req.url), json.loads(req.content)
        return httpx.Response(200, json={"data": {"Accounts": [{"Amount": "8200.50", "Currency": "RUB"}]}})

    c = DirectClient("T", "crazydrift", sandbox=False, http=httpx.Client(transport=httpx.MockTransport(handler)))
    assert c.balance() == (8200.5, "RUB")
    assert seen["url"].endswith("/live/v4/json/") and seen["body"]["method"] == "AccountManagement"
    assert seen["body"]["param"]["SelectionCriteria"] == {"Logins": ["crazydrift"]}

    today = date(2026, 12, 19)
    for i in range(1, 8):  # 7 полных дней по 3 660 ₽ с НДС = 3 000 ₽ без НДС
        session.add(AdStat(date=today - timedelta(days=i), platform="direct", campaign_id=1, campaign_name="c",
                           network="SEARCH", placement="p", impressions=1, clicks=1, cost=3660))
    session.add(DirectBalance(at=datetime(2026, 12, 19, 20, 55), amount=8200.5, currency="RUB"))
    session.flush()
    b = direct_balance(session, today)
    assert b["per_day"] == 3000 and b["days_left"] == 2.7
    top = daily_news(session, today)[0]
    assert top["title"].startswith("Пополнить Директ") and top["tone"] == "bad"
