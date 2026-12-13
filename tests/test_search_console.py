"""Дараванд (13.12.2026): Топвизор на трёх языках, Google Search Console, упоминания бренда."""
from datetime import date, datetime

from partyhub import config
from partyhub.collectors.gsc import QUERY_DIMS, PAGE_DIMS, GscCollector, parse_rows
from partyhub.collectors.mentions import MentionsCollector, parse_feed, real_url
from partyhub.collectors.topvisor import region_names
from partyhub.db import session_scope
from partyhub.models import GscStat, Mention
from partyhub.pipeline.search_console import gsc, is_brand, mentions, page_lang, query_lang



def _set(monkeypatch, **kw):
    for k, v in kw.items():
        monkeypatch.setenv(k.upper(), v)
    config.get_settings.cache_clear()


# ------------------------------------------------------------ Топвизор ---
def test_region_names_add_language_only_when_project_has_several():
    projects = [
        {"id": 1, "name": "Daravand", "searchers": [
            {"key": 0, "name": "Яндекс", "regions": [{"index": 1, "name": "Ереван", "lang": "ru", "device": 2}]},
            {"key": 1, "name": "Google", "regions": [{"index": 2, "name": "Ереван", "lang": "hy", "device": 2},
                                                      {"index": 3, "name": "Ереван", "lang": "en", "device": 2},
                                                      {"index": 4, "name": "Ереван", "lang": "ru", "device": 2}]}]},
        {"id": 2, "name": "Crazy Drift", "searchers": [
            {"key": 0, "name": "Яндекс", "regions": [{"index": 5, "name": "Москва", "lang": "ru", "device": 2}]},
            {"key": 1, "name": "Google", "regions": [{"index": 6, "name": "Москва", "lang": "ru"}]}]},
    ]
    names = region_names(projects)
    assert names[("1", "2")][1] == "Ереван · Google · арм. · моб."
    assert names[("1", "3")][1] == "Ереван · Google · англ. · моб."
    assert names[("1", "1")][1] == "Ереван · Яндекс · рус. · моб."
    # у Crazy Drift один язык — подписи как раньше, история не делится на две линии
    assert names[("2", "5")][1] == "Москва · Яндекс · моб."
    assert names[("2", "6")][1] == "Москва · Google"


# ------------------------------------------------------------ языки и бренд ---
def test_query_lang_and_brand():
    assert query_lang("դարավանդ դիլիջան") == "hy"
    assert query_lang("гостевой дом дилижан") == "ru"
    assert query_lang("dilijan guest house") == "en"
    assert query_lang("123") == "other"
    terms = ["daravand", "դարավանդ", "даравaнд".replace("a", "а")]
    assert is_brand("Daravand Dilijan", terms)
    assert is_brand("Դարավանդ հյուրատուն", terms)
    assert is_brand("даравaнд дилижан".replace("a", "а"), terms)
    assert not is_brand("dilijan hotel", terms)
    assert page_lang("https://daravand.am/hy/rooms/") == "hy"
    assert page_lang("https://daravand.am/en") == "en"
    assert page_lang("https://daravand.am/") == ""


# ------------------------------------------------------------ Search Console ---
class FakeGsc:
    def __init__(self, data):
        self.data = data
        self.calls = []

    def query(self, d1, d2, dims):
        self.calls.append((d1, d2, tuple(dims)))
        return self.data[tuple(dims)]


def _row(keys, clicks, impressions, position):
    return {"keys": keys, "clicks": clicks, "impressions": impressions, "ctr": 0, "position": position}


def test_gsc_collector_and_report(monkeypatch):
    _set(monkeypatch, gsc_site_url="sc-domain:daravand.am", brand_terms="daravand, դարավանդ")
    data = {
        tuple(PAGE_DIMS): [
            _row(["2026-12-10", "https://daravand.am/hy/", "arm", "MOBILE"], 5, 100, 4.0),
            _row(["2026-12-10", "https://daravand.am/en/", "usa", "DESKTOP"], 1, 50, 10.0),
            _row(["2026-12-03", "https://daravand.am/hy/", "arm", "MOBILE"], 2, 60, 6.0),
        ],
        tuple(QUERY_DIMS): [
            _row(["2026-12-10", "daravand", "https://daravand.am/en/", "usa", "DESKTOP"], 1, 20, 1.0),
            _row(["2026-12-10", "դարավանդ", "https://daravand.am/hy/", "arm", "MOBILE"], 3, 30, 1.5),
            _row(["2026-12-10", "dilijan guest house", "https://daravand.am/en/", "usa", "DESKTOP"], 0, 25, 18.0),
            _row(["2026-12-03", "dilijan guest house", "https://daravand.am/en/", "usa", "DESKTOP"], 0, 10, 25.0),
        ],
    }
    fake = FakeGsc(data)
    with session_scope() as s:
        n = GscCollector(client=fake).collect(s, date(2026, 12, 1), date(2026, 12, 12))
    assert n == 7 and len(fake.calls) == 2
    with session_scope() as s:  # повторный сбор за тот же период не дублирует строки
        GscCollector(client=fake).collect(s, date(2026, 12, 1), date(2026, 12, 12))
        assert s.query(GscStat).count() == 7
        r = gsc(s, date(2026, 12, 7), date(2026, 12, 13))
    sm = r["summary"][0]
    assert sm["impressions"] == 150 and sm["clicks"] == 6 and sm["prev_impressions"] == 60
    assert sm["position"] == round((4 * 100 + 10 * 50) / 150, 1)
    assert sm["brand_impressions"] == 50 and sm["nonbrand_impressions"] == 25
    q = {x["query"]: x for x in r["queries"]}
    assert q["dilijan guest house"]["change"] == 7.0  # 25 → 18: поднялись на 7
    assert q["դարավանդ"]["lang"] == "Армянский" and q["daravand"]["brand"] == "Бренд"
    assert {c["country"] for c in r["countries"]} == {"Армения", "США"}
    kinds = {(x["kind"], x["lang"]) for x in r["langs"]}
    assert ("Версия сайта", "Армянская версия") in kinds and ("Язык запроса", "Латиница (англ. и транслит)") in kinds
    day = next(d for d in r["daily"] if d["date"] == "2026-12-10")
    assert day["impressions"] == 150 and day["brand_impressions"] == 50


def test_gsc_empty_and_not_configured():
    with session_scope() as s:
        assert gsc(s, date(2026, 12, 1), date(2026, 12, 7))["summary"] == []
    assert not GscCollector().configured()


def test_parse_rows_skips_bad_dates():
    rows = parse_rows([_row(["", "x"], 1, 1, 1.0), _row(["2026-12-01", "x"], 1, 2, 3.0)], ["date", "query"], "q")
    assert len(rows) == 1 and rows[0]["impressions"] == 2


# ------------------------------------------------------------ упоминания ---
ALERT = """<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:idx="urn:atom-extension:indexing">
<id>tag:google.com,2005:reader/user/1/state/com.google/alerts/2</id>
<title>Google Alert - Daravand</title>
<entry>
<id>tag:google.com,2013:googlealerts/feed:1</id>
<title type="html">&lt;b&gt;Daravand&lt;/b&gt; Guest House &amp;amp; Restaurant</title>
<link href="https://www.google.com/url?rct=j&amp;sa=t&amp;url=https://www.booking.com/hotel/am/daravand.html&amp;ct=ga&amp;cd=1"/>
<published>2026-12-10T08:00:00Z</published>
<content type="html">Отдых в &lt;b&gt;Дилижане&lt;/b&gt;</content>
</entry>
</feed>"""

RSS = """<rss version="2.0"><channel><title>Новости</title>
<item><title>Дилижан: куда поехать</title><link>https://www.example.am/news/1</link>
<pubDate>Wed, 09 Dec 2026 10:00:00 +0400</pubDate><description>&lt;p&gt;Даравand&lt;/p&gt;</description></item>
</channel></rss>"""


def test_parse_google_alert_and_rss():
    title, items = parse_feed(ALERT)
    assert title == "Daravand"
    assert items[0]["url"] == "https://www.booking.com/hotel/am/daravand.html"
    assert items[0]["title"] == "Daravand Guest House & Restaurant"
    assert items[0]["snippet"] == "Отдых в Дилижане"
    title, items = parse_feed(RSS)
    assert title == "Новости" and items[0]["url"] == "https://www.example.am/news/1"
    assert real_url("https://example.com/a") == "https://example.com/a"


class FakeHttp:
    def __init__(self, pages):
        self.pages = pages

    def get(self, url):
        import httpx

        if url not in self.pages:
            return httpx.Response(404, request=httpx.Request("GET", url))
        return httpx.Response(200, text=self.pages[url], request=httpx.Request("GET", url))


def test_mentions_collector_accumulates(monkeypatch):
    _set(monkeypatch, mentions_feeds="https://www.google.com/alerts/feeds/1/2, https://news.example.am/rss, https://bad.example/rss")
    http = FakeHttp({"https://www.google.com/alerts/feeds/1/2": ALERT, "https://news.example.am/rss": RSS})
    c = MentionsCollector(http=http)
    assert c.configured()
    with session_scope() as s:
        assert c.collect(s, date(2026, 12, 13), date(2026, 12, 13)) == 2
        assert "bad.example" in c.warning
    with session_scope() as s:  # повторный сбор: старое не стирается и не дублируется
        assert MentionsCollector(http=http).collect(s, date(2026, 12, 13), date(2026, 12, 13)) == 0
        assert s.query(Mention).count() == 2
        m = s.query(Mention).filter_by(source="booking.com").one()
        assert m.published == datetime(2026, 12, 10, 12, 0)  # UTC → Ереван (+4)
        rep = mentions(s, date(2026, 12, 7), date(2026, 12, 13))
    assert rep["mentions_meta"][0]["period"] == 2 and rep["mentions_meta"][0]["sources"] == 2
    assert rep["mentions"][0]["source"] == "booking.com"


def test_datasets_have_search_console_sets():
    from partyhub.export import datasets

    with session_scope() as s:
        d = datasets(s, date(2026, 12, 1), date(2026, 12, 7))
    for k in ("gsc_summary", "gsc_daily", "gsc_queries", "gsc_countries", "gsc_langs", "mentions", "mentions_meta"):
        assert k in d
