"""Заявки с источником «Сайт»: с какого сайта и как человек на него пришёл.

Андрей 07.12.2026: «Сайт напрямую» непонятен — нужно видеть, какой сайт (Внуково или Happy Birthday MSK)
и пришёл ли человек из поиска Яндекса, Google или напрямую. Рекламу на сайт Внуково не включаем.

Сайт — по ключу формы в панели заявок (site=…), иначе по счётчику Метрики последнего визита.
Как пришёл — последний визит Метрики перед заявкой (ClientID из формы или с того же телефона, см. journey).
Нет визита — две причины: в заявке нет номера посетителя Метрики (форма его не передала, заявка внесена
вручную, звонок) или номер есть, а визит ещё не выгружен (Logs API отдаёт визиты со следующего дня).
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date

from ..config import load_rules
from . import channels as C
from .journey import STEP_NAMES, build_paths

SITE_KEYS = {  # ключ формы в панели → сайт (zayavki/app/models.py SITE_LABELS)
    "tilda-vnukovo": "vnukovo", "site": "hbmsk", "hbmsk": "hbmsk", "tilda-hbmsk": "hbmsk",
}
SITE_NAMES = {"vnukovo": "vnukovo-crazydrift.ru", "hbmsk": "happy-birthday-msk.ru", "": "Сайт не известен"}
DOMAINS = {"vnukovo-crazydrift.ru": "vnukovo", "happy-birthday-msk.ru": "hbmsk"}
HOW_ORDER = ["search_yandex", "search_google", "search", "direct_entry", "referral", "maps", "social", "no_visit", "no_id"]
HOW_NAMES = {**STEP_NAMES, "search_yandex": "Яндекс Поиск", "search_google": "Google Поиск", "search": "Поиск (система не известна)",
             "direct_entry": "Прямой заход", "referral": "Ссылка с другого сайта",
             "no_visit": "Визит ещё не выгружен из Метрики", "no_id": "Нет номера посетителя Метрики"}


def lead_sites(session, d1: date, d2: date) -> dict[int, str]:
    """Сайт каждой заявки «Сайт» за d1…d2: hbmsk / vnukovo / "" — по ключу формы в панели, иначе по последнему визиту Метрики."""
    from sqlalchemy import select

    from ..models import Touch

    paths = [p for p in build_paths(session, d1, d2) if p.lead.source_channel == C.SITE]
    ids = [p.lead.id for p in paths]
    site_of: dict[int, str] = {}
    for i in range(0, len(ids), 500):
        for t in session.scalars(select(Touch).where(Touch.lead_id.in_(ids[i:i + 500]), Touch.system == "zayavki")):
            key = SITE_KEYS.get(str((t.extra or {}).get("panel_channel") or "").strip().lower())
            if key:
                site_of.setdefault(t.lead_id, key)
    out = {}
    for p in paths:
        visits = [s for s in p.steps if s.kind == "visit"]
        last = visits[-1] if visits else None
        out[p.lead.id] = site_of.get(p.lead.id) or (DOMAINS.get((last.note or "").lower().removeprefix("www."), "") if last else "")
    return out


def site_breakdown(session, d1: date, d2: date) -> list[dict]:
    """Строки {site, site_name, how, how_name, leads, bookings} для заявок с источником «Сайт» за d1…d2."""
    booked = set(load_rules()["leads"]["booked_statuses"])
    from sqlalchemy import select

    from ..models import Touch

    from datetime import timedelta

    def bday(lead):
        return lead.booked_at or lead.first_touch_at.date()

    # заявки — пришедшие в периоде, брони — сделанные в периоде (по дню брони, как на дашборде),
    # поэтому берём и заявки за 4 месяца до периода: их могли оплатить сейчас
    # удалённые в панели (тесты, дубли) не считаем — как в «Качестве заявок» и в «Сводке» панели
    paths = [p for p in build_paths(session, d1 - timedelta(days=120), d2) if p.lead.source_channel == C.SITE
             and (p.lead.status_raw or "").strip().lower() != "удалена"
             and (d1 <= p.lead.first_touch_at.date() <= d2 or (p.lead.status in booked and d1 <= bday(p.lead) <= d2))]
    if not paths:
        return []
    ids = [p.lead.id for p in paths]
    site_of: dict[int, str] = {}
    for i in range(0, len(ids), 500):
        for t in session.scalars(select(Touch).where(Touch.lead_id.in_(ids[i:i + 500]), Touch.system == "zayavki")):
            key = SITE_KEYS.get(str((t.extra or {}).get("panel_channel") or "").strip().lower())
            if key:
                site_of.setdefault(t.lead_id, key)
    agg: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0])
    for p in paths:
        visits = [s for s in p.steps if s.kind == "visit"]
        last = visits[-1] if visits else None
        site = site_of.get(p.lead.id) or (DOMAINS.get((last.note or "").lower().removeprefix("www."), "") if last else "")
        how = last.key if last else ("no_visit" if p.client_ids else "no_id")
        if how not in HOW_NAMES:
            how = "no_visit"
        a = agg[(site, how)]
        a[0] += int(d1 <= p.lead.first_touch_at.date() <= d2)
        a[1] += int(p.lead.status in booked and d1 <= bday(p.lead) <= d2)
    order = {k: i for i, k in enumerate(HOW_ORDER)}
    site_order = {"hbmsk": 0, "vnukovo": 1, "": 2}
    rows = [{"site": s, "site_name": SITE_NAMES.get(s, s), "how": h, "how_name": HOW_NAMES.get(h, h), "leads": v[0], "bookings": v[1]}
            for (s, h), v in agg.items()]
    rows.sort(key=lambda r: (site_order.get(r["site"], 9), order.get(r["how"], 50), -r["leads"]))
    return rows


SEARCH_NAMES = {"search_yandex": "Яндекс Поиск", "search_google": "Google Поиск", "search": "Поисковик не указан"}


def search_breakdown(session, d1: date, d2: date) -> list[dict]:
    """Заявки с источником «Поиск» (со слов клиента в панели или по метке) — по поисковикам."""
    from datetime import datetime, timedelta

    from sqlalchemy import case, func, select

    from ..models import Lead

    booked = list(load_rules()["leads"]["booked_statuses"])
    start, end = datetime.combine(d1, datetime.min.time()), datetime.combine(d2 + timedelta(days=1), datetime.min.time())
    from sqlalchemy import and_, or_

    created = and_(Lead.first_touch_at >= start, Lead.first_touch_at < end)
    booked_now = and_(Lead.status.in_(booked), or_(Lead.booked_at.between(d1, d2), and_(Lead.booked_at.is_(None), created)))
    rows = session.execute(select(Lead.source_detail, func.sum(case((created, 1), else_=0)), func.sum(case((booked_now, 1), else_=0)))
                           .where(Lead.source_channel == C.SEARCH, or_(created, booked_now))
                           .group_by(Lead.source_detail)).all()
    agg: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for det, n, b in rows:
        key = det if det in SEARCH_NAMES else "search"
        agg[key][0] += int(n or 0)
        agg[key][1] += int(b or 0)
    order = list(SEARCH_NAMES)
    return [{"how": k, "how_name": SEARCH_NAMES[k], "leads": v[0], "bookings": v[1]}
            for k, v in sorted(agg.items(), key=lambda kv: order.index(kv[0]))]
