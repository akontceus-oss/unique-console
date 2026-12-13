"""Google Search Console и упоминания бренда — для вкладки SEO (Андрей 13.12.2026, Дараванд).

Что показываем:
- итоги периода против прошлого такого же периода: показы, клики, CTR, средняя позиция;
- бренд: сколько раз сайт показывали по запросам со словами бренда — это и есть «как часто ищут Дараванд» в Google;
- языки: по алфавиту запроса (армянский, кириллица, латиница) и по языку страницы (/hy/, /ru/, /en/ в адресе);
- страны, запросы, страницы;
- упоминания в сети из лент Google Оповещений.
"""
from __future__ import annotations

import re
from collections import defaultdict
from datetime import date, timedelta
from urllib.parse import urlparse

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..models import GscStat, Mention

QUERY_LANGS = {"hy": "Армянский", "ru": "Русский (кириллица)", "en": "Латиница (англ. и транслит)", "other": "Другое"}
PAGE_LANGS = {"hy": "Армянская версия", "am": "Армянская версия", "ru": "Русская версия", "en": "Английская версия"}
COUNTRIES = {"arm": "Армения", "rus": "Россия", "usa": "США", "geo": "Грузия", "irn": "Иран", "fra": "Франция", "deu": "Германия",
             "gbr": "Великобритания", "ukr": "Украина", "blr": "Беларусь", "kaz": "Казахстан", "can": "Канада", "ita": "Италия",
             "esp": "Испания", "nld": "Нидерланды", "pol": "Польша", "isr": "Израиль", "are": "ОАЭ", "tur": "Турция",
             "chn": "Китай", "ind": "Индия", "lbn": "Ливан", "syr": "Сирия", "grc": "Греция", "che": "Швейцария",
             "aut": "Австрия", "bel": "Бельгия", "swe": "Швеция", "aus": "Австралия", "arg": "Аргентина", "bra": "Бразилия"}
DEVICES = {"MOBILE": "Телефон", "DESKTOP": "Компьютер", "TABLET": "Планшет"}
TOP_QUERIES = 300


def brand_terms() -> list[str]:
    s = get_settings()
    raw = s.brand_terms or ""
    terms = [t.strip().casefold() for t in re.split(r"[,;\n]+", raw) if t.strip()]
    return terms


def is_brand(query: str, terms: list[str]) -> bool:
    q = (query or "").casefold()
    return any(t in q for t in terms)


def query_lang(query: str) -> str:
    q = query or ""
    arm = sum(1 for c in q if "԰" <= c <= "֏")
    cyr = sum(1 for c in q if "Ѐ" <= c <= "ӿ")
    lat = sum(1 for c in q if c.isascii() and c.isalpha())
    best = max(arm, cyr, lat)
    if not best:
        return "other"
    return "hy" if best == arm else "ru" if best == cyr else "en"


def page_lang(url: str) -> str:
    seg = urlparse(url or "").path.strip("/").split("/")[0].lower()
    seg = seg.split("-")[0]
    return seg if seg in PAGE_LANGS else ""


def _acc() -> dict:
    return {"clicks": 0, "impressions": 0, "pos_w": 0.0}


def _add(a: dict, r: GscStat) -> None:
    a["clicks"] += r.clicks or 0
    a["impressions"] += r.impressions or 0
    if r.position is not None:
        a["pos_w"] += r.position * (r.impressions or 0)


def _out(a: dict) -> dict:
    imp = a["impressions"]
    return {"clicks": a["clicks"], "impressions": imp, "ctr": round(a["clicks"] / imp, 4) if imp else None,
            "position": round(a["pos_w"] / imp, 1) if imp else None}


def _rows(session: Session, d1: date, d2: date) -> list[GscStat]:
    return list(session.scalars(select(GscStat).where(GscStat.date.between(d1, d2))))


def gsc(session: Session, d1: date, d2: date) -> dict:
    days = (d2 - d1).days + 1
    p2 = d1 - timedelta(days=1)
    p1 = p2 - timedelta(days=days - 1)
    cur, prev = _rows(session, d1, d2), _rows(session, p1, p2)
    has_data = bool(cur or prev) or session.scalar(select(GscStat.id).limit(1)) is not None
    terms = brand_terms()
    empty = {"has_data": has_data, "summary": [], "daily": [], "queries": [], "countries": [], "langs": [], "pages": [],
             "devices": []}
    if not has_data:
        return empty
    last = session.scalar(select(GscStat.date).order_by(GscStat.date.desc()).limit(1))

    def totals(rows):
        t, b, nb = _acc(), _acc(), _acc()
        for r in rows:
            if r.kind == "p":
                _add(t, r)
            elif r.kind == "q":
                _add(b if is_brand(r.query, terms) else nb, r)
        return _out(t), _out(b), _out(nb)

    (t, b, nb), (pt, pb, pnb) = totals(cur), totals(prev)
    summary = {"from": d1.isoformat(), "to": d2.isoformat(), "last_date": last.isoformat() if last else None,
               "brand_terms": ", ".join(terms), "site": get_settings().gsc_site_url}
    for k, v in t.items():
        summary[k], summary[f"prev_{k}"] = v, pt[k]
    for k in ("clicks", "impressions", "position"):
        summary[f"brand_{k}"], summary[f"prev_brand_{k}"] = b[k], pb[k]
        summary[f"nonbrand_{k}"], summary[f"prev_nonbrand_{k}"] = nb[k], pnb[k]

    by_day: dict[date, dict] = defaultdict(_acc)
    brand_day: dict[date, dict] = defaultdict(_acc)
    for r in cur:
        if r.kind == "p":
            _add(by_day[r.date], r)
        elif is_brand(r.query, terms):
            _add(brand_day[r.date], r)
    daily = []
    d = d1
    while d <= min(d2, last or d2):
        o, bo = _out(by_day.get(d, _acc())), _out(brand_day.get(d, _acc()))
        daily.append({"date": d.isoformat(), **o, "brand_impressions": bo["impressions"], "brand_clicks": bo["clicks"]})
        d += timedelta(days=1)

    def group(rows, key, kind):
        acc: dict[str, dict] = defaultdict(_acc)
        for r in rows:
            if r.kind == kind:
                _add(acc[key(r)], r)
        return acc

    q_cur, q_prev = group(cur, lambda r: r.query, "q"), group(prev, lambda r: r.query, "q")
    top_page: dict[str, tuple[int, str]] = {}
    for r in cur:
        if r.kind == "q" and (r.query not in top_page or r.impressions > top_page[r.query][0]):
            top_page[r.query] = (r.impressions, r.page)
    queries = []
    for q, a in sorted(q_cur.items(), key=lambda x: -x[1]["impressions"])[:TOP_QUERIES]:
        o, po = _out(a), _out(q_prev.get(q, _acc()))
        queries.append({"query": q, "lang": QUERY_LANGS[query_lang(q)], "brand": "Бренд" if is_brand(q, terms) else "",
                        **o, "prev_impressions": po["impressions"], "prev_position": po["position"],
                        "change": round(po["position"] - o["position"], 1) if (o["position"] and po["position"]) else None,
                        "page": top_page.get(q, (0, ""))[1]})

    def table(cur_acc, prev_acc, name, label):
        out = []
        for k, a in sorted(cur_acc.items(), key=lambda x: -x[1]["impressions"]):
            o, po = _out(a), _out(prev_acc.get(k, _acc()))
            out.append({name: label(k), **o, "prev_impressions": po["impressions"], "prev_clicks": po["clicks"],
                        "prev_position": po["position"]})
        return out

    countries = table(group(cur, lambda r: r.country, "p"), group(prev, lambda r: r.country, "p"), "country",
                      lambda c: COUNTRIES.get(c, c.upper() or "Не указана"))
    devices = table(group(cur, lambda r: r.device, "p"), group(prev, lambda r: r.device, "p"), "device",
                    lambda c: DEVICES.get(c, c or "—"))
    pages = table(group(cur, lambda r: r.page, "p"), group(prev, lambda r: r.page, "p"), "page", lambda p: p)[:100]
    langs = [{"kind": "Язык запроса", **row} for row in
             table(group(cur, lambda r: query_lang(r.query), "q"), group(prev, lambda r: query_lang(r.query), "q"), "lang",
                   lambda k: QUERY_LANGS[k])]
    pl_cur, pl_prev = group(cur, lambda r: page_lang(r.page), "p"), group(prev, lambda r: page_lang(r.page), "p")
    if any(pl_cur) or any(pl_prev):  # у сайта есть языковые версии в адресе
        langs += [{"kind": "Версия сайта", **row} for row in
                  table(pl_cur, pl_prev, "lang", lambda k: PAGE_LANGS.get(k, "Без языка в адресе"))]
    return {"has_data": True, "summary": [summary], "daily": daily, "queries": queries, "countries": countries,
            "langs": langs, "pages": pages, "devices": devices}


def mentions(session: Session, d1: date, d2: date) -> dict:
    rows = list(session.scalars(select(Mention).order_by(Mention.published.desc().nulls_last(), Mention.id.desc())))
    if not rows:
        return {"mentions": [], "mentions_meta": [{"total": 0, "period": 0, "prev_period": 0, "sources": 0,
                                                   "feeds": bool(get_settings().mentions_feeds)}], "mentions_sources": []}
    days = (d2 - d1).days + 1
    p2 = d1 - timedelta(days=1)
    p1 = p2 - timedelta(days=days - 1)

    def when(m: Mention) -> date:
        return (m.published or m.found_at).date() if (m.published or m.found_at) else d2

    in_period = [m for m in rows if d1 <= when(m) <= d2]
    prev = [m for m in rows if p1 <= when(m) <= p2]
    src: dict[str, int] = defaultdict(int)
    for m in rows:
        src[m.source] += 1
    out = [{"date": (m.published or m.found_at).isoformat() if (m.published or m.found_at) else "", "title": m.title,
            "source": m.source, "url": m.url, "snippet": m.snippet[:300], "feed": m.feed} for m in rows[:500]]
    return {"mentions": out,
            "mentions_meta": [{"total": len(rows), "period": len(in_period), "prev_period": len(prev), "sources": len(src),
                               "feeds": True, "first": min((when(m) for m in rows)).isoformat()}],
            "mentions_sources": [{"source": k, "mentions": v} for k, v in sorted(src.items(), key=lambda x: -x[1])]}
