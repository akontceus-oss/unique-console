"""Календарь активностей (Андрей 13.12.2026): блогеры, статьи, телеграм-каналы, розыгрыши — и что они дали.

Окно активности — по формату: история в Instagram живёт сутки (день выхода и следующий), Reels, пост и статья —
неделя, остальное — 3 дня; если указана дата окончания — по неё и ещё день. Сравниваем с 14 днями до начала.

Итоги:
- из канала активности (например, Instagram): заявки и брони, у которых источник — этот канал, и переходы
  на сайт из него по Метрике — против того же числа дней до активности;
- подписчики и охват — из статистики площадки, вносятся руками;
- всплески: заходы из поиска, переходы с Яндекс Карт, карточка Яндекс Бизнеса (просмотры, маршруты, звонки,
  переходы на сайт), все заявки — день, который выше обычного (среднее + 2 отклонения за 28 дней до активности).
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from statistics import mean, pstdev

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..models import Lead, MarketingActivity, TrafficStat, YbizStat

KINDS = {"blogger": "Блогер", "article": "Статья", "telegram": "Телеграм-канал", "giveaway": "Розыгрыш",
         "site": "Сайт / каталог", "offline": "Офлайн", "other": "Другое"}
CHANNELS = {"instagram": "Instagram", "telegram": "Telegram", "vk": "ВКонтакте", "youtube": "YouTube",
            "site": "Сайт / СМИ", "offline": "Офлайн", "other": "Другое"}
FORMATS = {"story": "История", "reels": "Reels", "story_reels": "История + Reels", "post": "Пост",
           "article": "Статья", "video": "Видео", "other": "Другое"}
WINDOW = {"story": 2, "reels": 7, "story_reels": 7, "post": 7, "article": 7, "video": 7}
DEFAULT_WINDOW = 3
BASE_DAYS = 14
SPIKE_BASE = 28
NOTICE = 0.15
# канал активности → плитка источника заявки (Lead.source_detail) и переходов Метрики (channels.traffic_tile)
CHANNEL_TILE = {"instagram": "instagram", "vk": "vk"}
WATCH = [("search_yandex", "заходы из Яндекс Поиска"), ("search_google", "заходы из Google Поиска"),
         ("maps", "переходы с Яндекс Карт"), ("ybiz", "просмотры карточки в Яндекс Бизнесе"),
         ("ybiz_route", "маршруты в Яндекс Картах"), ("ybiz_call", "звонки с карточки"),
         ("ybiz_site", "переходы на сайт с карточки"), ("leads", "все заявки")]


def window(a: MarketingActivity) -> tuple[date, date]:
    if a.date_to and a.date_to > a.date_from:
        return a.date_from, a.date_to + timedelta(days=1)
    return a.date_from, a.date_from + timedelta(days=WINDOW.get(a.format or "", DEFAULT_WINDOW) - 1)


def _series(session: Session, d1: date, d2: date) -> dict[str, dict[date, int]]:
    from .channels import traffic_tile
    from .metrics import _maps_by_day, _traffic_by_day, traffic_group

    out: dict[str, dict[date, int]] = {k: {} for k, _ in WATCH}
    for k in CHANNEL_TILE.values():
        out["visits_" + k] = {}
    for d, groups in _traffic_by_day(session, d1, d2).items():
        out["search_yandex"][d] = groups.get("search_yandex", 0)
        out["search_google"][d] = groups.get("search_google", 0)
    for d, src, eng, net, det, utm, v in session.execute(
            select(TrafficStat.date, TrafficStat.source, TrafficStat.engine, TrafficStat.network, TrafficStat.detail,
                   TrafficStat.utm_source, TrafficStat.visits).where(TrafficStat.date.between(d1, d2))).all():
        for k in CHANNEL_TILE.values():
            out["visits_" + k].setdefault(d, 0)  # день с данными Метрики — ноль, а не «нет данных»
        # соцсеть — по полю «соцсеть» Метрики (есть за все дни), а не только по детальному источнику (с 04.12.2026),
        # иначе «обычно» до 4 декабря выходило нулём
        key = traffic_group(src, eng, net)
        if key not in CHANNEL_TILE.values():
            key = traffic_tile(src, eng, net, det, utm)
        if key in CHANNEL_TILE.values():
            out["visits_" + key][d] += int(v or 0)
    out["maps"] = {d: v for d, v in _maps_by_day(session, d1, d2).items() if d1 <= d <= d2}
    for d, metric, v in session.execute(select(YbizStat.date, YbizStat.metric, YbizStat.value)
                                        .where(YbizStat.date.between(d1, d2), YbizStat.service == "")).all():
        key = {"audience": "ybiz", "views": "ybiz", "route": "ybiz_route", "call": "ybiz_call", "site": "ybiz_site"}.get(metric)
        if key:
            out[key][d] = out[key].get(d, 0) + int(v or 0)
    for day, n in session.execute(select(func.date(Lead.first_touch_at), func.count())
                                  .where(Lead.first_touch_at >= d1, Lead.first_touch_at < d2 + timedelta(days=1),
                                         Lead.status != "spam").group_by(func.date(Lead.first_touch_at))).all():
        out["leads"][day if isinstance(day, date) else date.fromisoformat(str(day)[:10])] = int(n)
    return out


def _channel_leads(session: Session, tile: str, d1: date, d2: date) -> tuple[int, int]:
    from ..config import load_rules

    booked = set(load_rules()["leads"]["booked_statuses"])
    rows = session.execute(select(Lead.status).where(Lead.source_detail == tile, Lead.status != "spam",
                                                     Lead.first_touch_at >= d1, Lead.first_touch_at < d2 + timedelta(days=1))).all()
    return len(rows), sum(1 for (st,) in rows if st in booked)


def _pl(n: int, one: str, few: str, many: str) -> str:
    n = abs(int(n))
    return one if n % 10 == 1 and n % 100 != 11 else few if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14 else many


def _days(d1: date, d2: date) -> list[date]:
    return [d1 + timedelta(days=i) for i in range((d2 - d1).days + 1)]


def effect(session: Session, a: MarketingActivity, today: date) -> dict:
    w1, w2 = window(a)
    if w1 >= today:
        return {"status": "ahead", "verdict": "ещё впереди", "window": [w1.isoformat(), w2.isoformat()]}
    last = min(w2, today - timedelta(days=1))
    n = (last - w1).days + 1
    b1, b2 = w1 - timedelta(days=BASE_DAYS), w1 - timedelta(days=1)
    s1 = w1 - timedelta(days=SPIKE_BASE)
    data = _series(session, s1, last)
    parts: list[str] = []
    res: dict = {"status": "running" if w2 >= today else "done", "window": [w1.isoformat(), w2.isoformat()], "days": n}

    # 1. из канала активности: заявки, брони, переходы на сайт
    tile = CHANNEL_TILE.get(a.channel or "")
    if tile:
        cl, cb = _channel_leads(session, tile, w1, last)
        bl, _ = _channel_leads(session, tile, b1, b2)
        usual = bl / BASE_DAYS * n
        res.update(channel_leads=cl, channel_bookings=cb, channel_leads_usual=round(usual, 1))
        vis = data["visits_" + tile]
        cur = [vis.get(d, 0) for d in _days(w1, last)]
        base = [vis[d] for d in _days(b1, b2) if d in vis]
        # канал уже в заголовке строки («Instagram, история») — здесь без «из Instagram» (Андрей 13.12.2026)
        parts.append(f"{cl} {_pl(cl, 'заявка', 'заявки', 'заявок')}, {cb} {_pl(cb, 'бронь', 'брони', 'броней')}"
                     + (f" (обычно ~{usual:.0f} заявок)" if bl else ""))
        if any(d in vis for d in _days(w1, last)):
            v_now, v_usual = sum(cur), (mean(base) * n if base else None)
            res.update(channel_visits=v_now, channel_visits_usual=round(v_usual, 1) if v_usual is not None else None)
            parts.append(f"{v_now} {_pl(v_now, 'переход', 'перехода', 'переходов')} на сайт" + (f" (обычно ~{v_usual:.0f})" if v_usual is not None else ""))
    else:
        parts.append("канал не выбран — заявки из него не посчитать")

    # 2. изменения и всплески по остальным метрикам
    changes, spikes = [], []
    for key, nm in WATCH:
        ser = data[key]
        if not any(d in ser for d in _days(w1, last)):
            continue
        base = [ser.get(d, 0) for d in _days(b1, b2) if d in ser]
        cur = [ser.get(d, 0) for d in _days(w1, last)]
        if not base:
            continue
        bavg, cavg = mean(base), mean(cur)
        ch = (cavg - bavg) / bavg if bavg else None
        changes.append({"key": key, "name": nm, "during": round(cavg, 1), "before": round(bavg, 1),
                        "change": round(ch, 3) if ch is not None else None})
        hist = [ser.get(d, 0) for d in _days(s1, b2) if d in ser]
        # всплеск всех заявок не показываем: их двигает и Директ (Андрей 13.12.2026)
        if len(hist) >= 10 and key != "leads":
            mu, sd = mean(hist), pstdev(hist)
            top = max(_days(w1, last), key=lambda d: ser.get(d, 0))
            peak = ser.get(top, 0)
            if peak > mu + 2 * sd and peak >= mu + 3:
                spikes.append({"key": key, "name": nm, "date": top.isoformat(), "value": peak, "usual": round(mu, 1)})
    res["metrics"], res["spikes"] = changes, spikes
    # что активность сдвинула: рост от 15% (кроме всех заявок — их двигает и Директ), всплески, переходы из её канала
    keys = {c["key"] for c in changes if c["key"] != "leads" and c["change"] is not None and c["change"] >= NOTICE and c["during"] >= 2}
    keys |= {s["key"] for s in spikes}
    if tile and res.get("channel_visits_usual") is not None and res["channel_visits"] >= max(3, res["channel_visits_usual"] * (1 + NOTICE)):
        keys.add("visits_" + tile)
    res["keys"] = sorted(keys)
    if spikes:
        parts.append("всплески: " + "; ".join(f"{s['name']} {s['date'][8:10]}.{s['date'][5:7]} — {s['value']} при обычных ~{s['usual']:.0f}"
                                               for s in spikes))
    else:
        parts.append("всплесков в поиске и на Картах нет")
    if a.followers:
        parts.append(f"+{a.followers} подп.")
    res["verdict"] = ("идёт, пока: " if res["status"] == "running" else "") + "; ".join(p for p in parts if p)
    return res


def activities(session: Session, today: date) -> list[dict]:
    out = []
    for a in session.scalars(select(MarketingActivity).order_by(MarketingActivity.date_from.desc())).all():
        e = effect(session, a, today)
        out.append({"id": a.id, "date_from": a.date_from.isoformat(), "date_to": (a.date_to or a.date_from).isoformat(),
                    "kind": a.kind, "kind_name": KINDS.get(a.kind, a.kind), "title": a.title, "link": a.link, "note": a.note,
                    "channel": a.channel or "", "channel_name": CHANNELS.get(a.channel or "", ""),
                    "format": a.format or "", "format_name": FORMATS.get(a.format or "", ""),
                    "link_site": bool(a.link_site), "link_profile": bool(a.link_profile),
                    "followers": a.followers, "reach": a.reach, "cost": a.cost,
                    "status": e["status"], "verdict": e["verdict"], "window": e.get("window"), "days": e.get("days"),
                    "effect": e.get("metrics", []), "spikes": e.get("spikes", []), "effect_keys": e.get("keys", []),
                    "channel_leads": e.get("channel_leads"), "channel_bookings": e.get("channel_bookings"),
                    "channel_leads_usual": e.get("channel_leads_usual"), "channel_visits": e.get("channel_visits"),
                    "channel_visits_usual": e.get("channel_visits_usual")})
    return out


def _int_or_none(v) -> int | None:
    if v in (None, ""):
        return None
    try:
        return max(0, int(float(str(v).replace(" ", "").replace(",", "."))))
    except ValueError:
        raise ValueError(f"«{v}» — не число") from None


def save(session: Session, body: dict) -> MarketingActivity:
    try:
        d1 = date.fromisoformat(str(body.get("date_from") or "")[:10])
    except ValueError:
        raise ValueError("Укажите дату начала") from None
    d2 = None
    if body.get("date_to"):
        try:
            d2 = date.fromisoformat(str(body["date_to"])[:10])
        except ValueError:
            raise ValueError("Дата окончания — в формате ГГГГ-ММ-ДД") from None
        if d2 < d1:
            raise ValueError("Окончание раньше начала")
    title = str(body.get("title") or "").strip()[:200]
    if not title:
        raise ValueError("Напишите, что за активность: блогер, статья, розыгрыш…")
    nums = [_int_or_none(body.get(k)) for k in ("followers", "reach", "cost")]  # до записи: ошибка — ничего не сохраняем
    a = session.get(MarketingActivity, int(body["id"])) if body.get("id") else None
    if body.get("id") and a is None:
        raise ValueError("Такой активности нет")
    if a is None:
        a = MarketingActivity(created_at=datetime.now())
        session.add(a)
    a.date_from, a.date_to, a.title = d1, (d2 if d2 and d2 != d1 else None), title
    a.kind = body.get("kind") if body.get("kind") in KINDS else "other"
    a.channel = body.get("channel") if body.get("channel") in CHANNELS else None
    a.format = body.get("format") if body.get("format") in FORMATS else None
    flag = lambda v: str(v).lower() in ("1", "true", "on", "yes")  # noqa: E731
    a.link_site, a.link_profile = flag(body.get("link_site")), flag(body.get("link_profile"))
    a.followers, a.reach, a.cost = nums
    a.link = str(body.get("link") or "").strip()[:500]
    a.note = str(body.get("note") or "").strip()[:500]
    session.flush()
    return a
