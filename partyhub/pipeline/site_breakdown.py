"""Заявки с источником «Сайт»: с какого сайта и как человек на него пришёл.

Андрей 07.12.2026: «Сайт напрямую» непонятен — нужно видеть, какой сайт (Внуково или Happy Birthday MSK)
и пришёл ли человек из поиска Яндекса, Google или напрямую. Рекламу на сайт Внуково не включаем.

Сайт — по ключу формы в панели заявок (site=…), иначе по счётчику Метрики последнего визита.
Как пришёл — последний визит Метрики перед заявкой (ClientID из формы или с того же телефона, см. journey).
Нет визитов — «Метрика не видела визит» (ClientID не передан или визит раньше 90 дней).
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
SITE_NAMES = {"vnukovo": "Внуково · vnukovo-crazydrift.ru", "hbmsk": "Happy Birthday MSK · happy-birthday-msk.ru",
              "": "Сайт не известен"}
DOMAINS = {"vnukovo-crazydrift.ru": "vnukovo", "happy-birthday-msk.ru": "hbmsk"}
HOW_ORDER = ["search_yandex", "search_google", "search", "direct_entry", "referral", "maps", "social", "unknown"]
HOW_NAMES = {**STEP_NAMES, "search_yandex": "Яндекс Поиск", "search_google": "Google Поиск", "search": "Поиск (система не известна)",
             "direct_entry": "Прямой заход", "referral": "Ссылка с другого сайта", "unknown": "Метрика не видела визит"}


def site_breakdown(session, d1: date, d2: date) -> list[dict]:
    """Строки {site, site_name, how, how_name, leads, bookings} для заявок с источником «Сайт» за d1…d2."""
    booked = set(load_rules()["leads"]["booked_statuses"])
    from sqlalchemy import select

    from ..models import Touch

    paths = [p for p in build_paths(session, d1, d2) if p.lead.source_channel == C.SITE]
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
        how = last.key if last else "unknown"
        if how not in HOW_NAMES:
            how = "unknown"
        a = agg[(site, how)]
        a[0] += 1
        a[1] += int(p.lead.status in booked)
    order = {k: i for i, k in enumerate(HOW_ORDER)}
    site_order = {"hbmsk": 0, "vnukovo": 1, "": 2}
    rows = [{"site": s, "site_name": SITE_NAMES.get(s, s), "how": h, "how_name": HOW_NAMES.get(h, h), "leads": v[0], "bookings": v[1]}
            for (s, h), v in agg.items()]
    rows.sort(key=lambda r: (site_order.get(r["site"], 9), order.get(r["how"], 50), -r["leads"]))
    return rows
