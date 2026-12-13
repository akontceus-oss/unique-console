"""Упоминания бренда в сети: ленты Google Оповещений (google.com/alerts) и любые RSS/Atom-ленты.

Как подключить: google.com/alerts → запрос (например, «Daravand», «Դարավանդ», «Дараванд») → «Показать параметры» →
«Доставлять: Лента RSS» → «Создать оповещение» → значок RSS → скопировать адрес ленты во вкладку «Подключения».
Ленты отдают только последние записи, поэтому сборщик ничего не стирает: упоминания копятся с первого сбора.
"""
from __future__ import annotations

import html
import re
import xml.etree.ElementTree as ET
from datetime import date
from urllib.parse import parse_qs, urlparse

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..models import Mention
from ..pipeline.normalize import now_local, parse_dt, to_local_naive
from .base import Collector

ATOM = "{http://www.w3.org/2005/Atom}"
TAG_RE = re.compile(r"<[^>]+>")


def feed_urls(value: str | None = None) -> list[str]:
    raw = get_settings().mentions_feeds if value is None else value
    return [u.strip() for u in re.split(r"[\s,;]+", raw or "") if u.strip().startswith(("http://", "https://"))]


def _plain(text: str | None) -> str:
    return re.sub(r"\s+", " ", html.unescape(TAG_RE.sub("", html.unescape(text or "")))).strip()


def real_url(link: str) -> str:
    """Google Оповещения отдают ссылку через google.com/url?…&url=<настоящая>."""
    u = urlparse(link)
    if u.netloc.endswith("google.com") and u.path == "/url":
        target = (parse_qs(u.query).get("url") or parse_qs(u.query).get("q") or [""])[0]
        if target:
            return target
    return link


def domain(url: str) -> str:
    host = urlparse(url).netloc.lower()
    return host[4:] if host.startswith("www.") else host


def parse_feed(text: str) -> tuple[str, list[dict]]:
    """(название ленты, [{url, title, snippet, published}]) для Atom (Google Оповещения) и RSS 2.0."""
    root = ET.fromstring(text)
    items = []
    if root.tag == f"{ATOM}feed":
        title = _plain(root.findtext(f"{ATOM}title"))
        for e in root.findall(f"{ATOM}entry"):
            link = next((lk.get("href") for lk in e.findall(f"{ATOM}link") if lk.get("href")), "")
            items.append({"url": real_url(link), "title": _plain(e.findtext(f"{ATOM}title")),
                          "snippet": _plain(e.findtext(f"{ATOM}content") or e.findtext(f"{ATOM}summary")),
                          "published": e.findtext(f"{ATOM}published") or e.findtext(f"{ATOM}updated")})
    else:
        ch = root.find("channel")
        if ch is None:
            raise ValueError("Это не RSS и не Atom")
        title = _plain(ch.findtext("title"))
        for it in ch.findall("item"):
            items.append({"url": real_url((it.findtext("link") or "").strip()), "title": _plain(it.findtext("title")),
                          "snippet": _plain(it.findtext("description")), "published": it.findtext("pubDate")})
    title = re.sub(r"^Google (Alert|Оповещение)\s*[-–—]\s*", "", title, flags=re.I)
    return title, [i for i in items if i["url"]]


def _published(value: str | None):
    if not value:
        return None
    dt = parse_dt(value)
    if dt is None:
        from email.utils import parsedate_to_datetime

        try:
            dt = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
    return to_local_naive(dt) if dt.tzinfo else dt


class MentionsCollector(Collector):
    name = "mentions"

    def __init__(self, http: httpx.Client | None = None):
        self.http = http
        self.warning = ""

    def configured(self) -> bool:
        return bool(feed_urls())

    def collect(self, session: Session, date_from: date, date_to: date) -> int:
        http = self.http or httpx.Client(timeout=30, follow_redirects=True, headers={"User-Agent": "Mozilla/5.0 (UniqueConsole)"})
        have = set(session.scalars(select(Mention.url)))
        new, errors = 0, []
        for url in feed_urls():
            try:
                r = http.get(url)
                r.raise_for_status()
                title, items = parse_feed(r.text)
            except Exception as e:  # одна битая лента не мешает остальным
                errors.append(f"{domain(url)}: {type(e).__name__}")
                continue
            for it in items:
                if it["url"] in have:
                    continue
                have.add(it["url"])
                session.add(Mention(url=it["url"][:1000], title=it["title"][:500], snippet=it["snippet"][:2000],
                                    source=domain(it["url"])[:200], feed=title[:200], published=_published(it["published"]),
                                    found_at=now_local()))
                new += 1
        if errors and len(errors) == len(feed_urls()):
            raise RuntimeError("Ни одна лента не открылась: " + "; ".join(errors))
        self.warning = ("Не открылись ленты: " + "; ".join(errors)) if errors else ""
        return new
