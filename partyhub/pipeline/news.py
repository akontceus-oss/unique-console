"""«Главное» — лента событий (Андрей 16.12.2026): только то, что требует внимания или радует. Новое сверху.

Новость держится 7 дней (Андрей 18.12.2026; на дашборде сразу видны 3 последних дня, остальное — «Показать ещё»).
У SEO-проекта нет броней и заявок — пороги броней, целевых и конверсии ему не пишутся.
- проверка позиций Топвизора — запросы в топ-10 против прошлой проверки; в тот же день — что с заходами из
  Яндекс и Google Поиска и переходами с Яндекс Карт с прошлой проверки (против стольких же дней до неё);
- пороги (на сегодня, пока порог перейдён): цена заявки Директа за 7 дней (≥ 3 000 — плохо, ≤ 1 500 — хорошо),
  цена брони Директа за 30 дней (> 14 000 — плохо, < 10 000 — хорошо), целевые в работе (< 25 / > 45),
  заявка → бронь за 30 дней (< 40% / > 50%), брони на 30 дней вперёд (< 60 / > 90);
- публикации и активности; брони через 2ГИС, Ozon, Instagram, «Комсомольскую правду», Time Out;
  необычные дни в Яндекс и Google Поиске и на Яндекс Картах (на 30% и больше от обычного для этого дня недели);
  погода, если она заметно сдвинула заявки или поиск.
Пороги — в config/rules.yaml, раздел news.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from statistics import median

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..config import SITE_ONLY_KINDS, get_settings, load_rules
from ..models import AdStat, DirectBalance, Lead, SeoPosition

KEEP_DAYS = 7
ANOMALY = 0.30
DEFAULTS = {"cpl_bad": 3000, "cpl_good": 1500, "cpb_bad": 14000, "cpb_good": 10000, "in_work_bad": 25, "in_work_good": 45,
            "conversion_bad": 0.40, "conversion_good": 0.50, "ahead_bad": 60, "ahead_good": 90,
            "balance_days_bad": 5}
WATCH_SOURCES = {"gis": "2ГИС", "ozon": "Ozon", "instagram": "Instagram", "kp": "«Комсомольскую правду»", "timeout": "Time Out"}


def _money(v: float) -> str:
    return f"{v:,.0f} ₽".replace(",", " ")


def _pct(ch: float) -> str:
    return f"{'▲ +' if ch > 0 else '▼ −'}{abs(ch) * 100:.0f}%"


def _pl(n: int, one: str, few: str, many: str) -> str:
    n = abs(int(n))
    return one if n % 10 == 1 and n % 100 != 11 else few if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14 else many


def _cfg() -> dict:
    c = dict(DEFAULTS)
    c.update({k: v for k, v in (load_rules().get("news") or {}).items() if v is not None})
    return c


def _seo_checks(session: Session) -> list[dict]:
    """Каждая проверка каждого региона против предыдущей: в топ-10 из всех."""
    rows = session.execute(select(SeoPosition.date, SeoPosition.region, SeoPosition.region_name, SeoPosition.position)).all()
    by: dict[tuple[str, date], list] = defaultdict(list)
    names: dict[str, str] = {}
    for d, reg, name, pos in rows:
        by[(reg, d)].append(pos)
        names[reg] = name or reg
    out = []
    for reg, name in names.items():
        dates = sorted(d for r, d in by if r == reg)
        for i in range(1, len(dates)):
            d, pd_ = dates[i], dates[i - 1]
            cur, prev = by[(reg, d)], by[(reg, pd_)]
            out.append({"date": d, "prev_date": pd_, "region": name, "total": len(cur),
                        "top10": sum(1 for p in cur if p and p <= 10), "prev": sum(1 for p in prev if p and p <= 10)})
    return out


def direct_balance(session: Session, today: date) -> dict | None:
    """Остаток общего счёта Директа и на сколько дней хватит (Андрей 19.12.2026).
    Остаток в Директе — без НДС, расход в статистике — с НДС: дни считаем по расходу без НДС за 7 полных дней."""
    b = session.scalars(select(DirectBalance).order_by(DirectBalance.at.desc()).limit(1)).first()
    if b is None:
        return None
    d1, d2 = today - timedelta(days=7), today - timedelta(days=1)
    cost = float(session.scalar(select(func.sum(AdStat.cost)).where(AdStat.platform == "direct", AdStat.date.between(d1, d2))) or 0)
    per_day = cost / 7 / 1.22 if cost else None
    return {"amount": float(b.amount), "currency": b.currency, "at": b.at.isoformat(timespec="minutes"),
            "per_day": round(per_day) if per_day else None,
            "days_left": round(float(b.amount) / per_day, 1) if per_day else None}


def daily_news(session: Session, today: date, days: int = KEEP_DAYS) -> list[dict]:
    """События за последние `days` дней: {date, title, text, tone: good|bad|neutral, pill, kind}. Новое сверху."""
    from .business_weather import _booked_count, qualified_conversion, qualified_in_work
    from .metrics import _maps_by_day, _traffic_by_day

    cfg = _cfg()
    news: list[dict] = []
    since = today - timedelta(days=days - 1)

    def add(d: date, title: str, text: str, tone: str = "neutral", pill: str | None = None, kind: str = "", order: int = 5):
        if d >= since:
            news.append({"date": d.isoformat(), "title": title, "text": text, "tone": tone, "pill": pill, "kind": kind, "order": order})

    # 1. проверки позиций и, в тот же день, заходы с прошлой проверки
    h1 = today - timedelta(days=70)
    traffic = _traffic_by_day(session, h1, today)
    maps = _maps_by_day(session, h1, today)
    series = {"Заходы из Яндекс Поиска": {d: g.get("search_yandex", 0) for d, g in traffic.items()},
              "Заходы из Google Поиска": {d: g.get("search_google", 0) for d, g in traffic.items()},
              "Переходы с Яндекс Карт": maps}
    spans: dict[date, date] = {}
    for c in _seo_checks(session):
        dd = c["top10"] - c["prev"]
        add(c["date"], f"Позиции · {c['region']}", f"в топ-10 {c['top10']} из {c['total']} запросов, на прошлой проверке {c['prev']}",
            "neutral" if dd == 0 else "good" if dd > 0 else "bad", "→ 0" if dd == 0 else f"{'▲ +' if dd > 0 else '▼ −'}{abs(dd)}", "seo", 1)
        spans[c["date"]] = max(spans.get(c["date"], c["prev_date"]), c["prev_date"])
    for chk, prev in spans.items():
        span = (chk - prev).days
        if chk < since or span <= 0:
            continue
        a1, b1 = prev, prev - timedelta(days=span)
        for name, ser in series.items():
            cur = sum(ser.get(a1 + timedelta(days=i), 0) for i in range(span))
            base = sum(ser.get(b1 + timedelta(days=i), 0) for i in range(span))
            if base >= 20 and abs(cur - base) / base >= 0.10:
                ch = (cur - base) / base
                add(chk, name, f"{cur} за {span} {_pl(span, 'день', 'дня', 'дней')} с прошлой проверки, до этого {base}",
                    "good" if ch > 0 else "bad", _pct(ch), "seo", 2)

    # 2. пороги — на сегодня
    cost7 = float(session.scalar(select(func.sum(AdStat.cost)).where(
        AdStat.platform == "direct", AdStat.date.between(today - timedelta(days=6), today))) or 0)
    leads7 = session.scalar(select(func.count()).select_from(Lead).where(
        Lead.source_detail == "direct", Lead.status != "spam", Lead.first_touch_at >= today - timedelta(days=6))) or 0
    if cost7 and leads7:
        cpl = cost7 / leads7
        if cpl >= cfg["cpl_bad"]:
            add(today, f"Заявка из Директа дорогая: {_money(cpl)}", f"за 7 дней {leads7} {_pl(leads7, 'заявка', 'заявки', 'заявок')} на {_money(cost7)}; порог {_money(cfg['cpl_bad'])}", "bad", order=3)
        elif cpl <= cfg["cpl_good"]:
            add(today, f"Заявка из Директа дешёвая: {_money(cpl)}", f"за 7 дней {leads7} {_pl(leads7, 'заявка', 'заявки', 'заявок')} на {_money(cost7)}", "good", order=3)
    booked = list(load_rules()["leads"]["booked_statuses"])
    m30 = today - timedelta(days=29)
    seo_only = get_settings().business_kind in SITE_ONLY_KINDS  # Андрей 17.12.2026: у SEO-проекта броней и заявок нет
    cost30 = float(session.scalar(select(func.sum(AdStat.cost)).where(AdStat.platform == "direct", AdStat.date.between(m30, today))) or 0)
    book30 = session.scalar(select(func.coalesce(func.sum(func.coalesce(Lead.packages, 1)), 0)).select_from(Lead).where(
        Lead.source_detail == "direct", Lead.status.in_(booked), Lead.booked_at >= m30, Lead.booked_at <= today)) or 0
    if cost30 and book30:
        cpb = cost30 / book30
        if cpb > cfg["cpb_bad"]:
            add(today, f"Пакет из Директа дорогой: {_money(cpb)}", f"за 30 дней {book30} {_pl(book30, 'пакет', 'пакета', 'пакетов')} на {_money(cost30)}; порог {_money(cfg['cpb_bad'])}", "bad", order=3)
        elif cpb < cfg["cpb_good"]:
            add(today, f"Пакет из Директа дешёвый: {_money(cpb)}", f"за 30 дней {book30} {_pl(book30, 'пакет', 'пакета', 'пакетов')} на {_money(cost30)}", "good", order=3)
    iw = None if seo_only else qualified_in_work(session, today)
    if iw is None:
        pass
    elif iw < cfg["in_work_bad"]:
        add(today, f"Мало целевых в работе: {iw}", f"меньше {cfg['in_work_bad']}: брони на ближайшие недели добирать не из чего", "bad", order=3)
    elif iw > cfg["in_work_good"]:
        add(today, f"Много целевых в работе: {iw}", f"больше {cfg['in_work_good']}", "good", order=3)
    from .business_weather import lead_funnel

    # Андрей 21.12.2026: как в «Сводке» панели — брони из целевых заявок
    _, q, qb = (0, 0, 0) if seo_only else lead_funnel(session, m30, today)
    if q >= 20:
        conv = qb / q
        if conv < cfg["conversion_bad"]:
            add(today, f"Целевая → бронь: {conv * 100:.0f}%", f"за 30 дней {qb} броней из {q} целевых; ниже {cfg['conversion_bad'] * 100:.0f}%", "bad", order=3)
        elif conv > cfg["conversion_good"]:
            add(today, f"Целевая → бронь: {conv * 100:.0f}%", f"за 30 дней {qb} броней из {q} целевых", "good", order=3)
    ahead = None if seo_only else _booked_count(session, today, today + timedelta(days=29))
    if ahead is None:
        pass
    elif ahead < cfg["ahead_bad"]:
        add(today, f"Пакетов на 30 дней вперёд: {ahead}", f"меньше {cfg['ahead_bad']}", "bad", order=3)
    elif ahead > cfg["ahead_good"]:
        add(today, f"Пакетов на 30 дней вперёд: {ahead}", f"больше {cfg['ahead_good']}", "good", order=3)

    bal = direct_balance(session, today)
    if bal and bal["days_left"] is not None and bal["days_left"] < cfg.get("balance_days_bad", 5):
        add(today, f"Пополнить Директ: осталось {_money(bal['amount'])}",
            f"хватит примерно на {bal['days_left']:.0f} {_pl(round(bal['days_left']), 'день', 'дня', 'дней')} при расходе ~{_money(bal['per_day'])} в день без НДС",
            "bad", order=0)

    # 3. активности, брони из «редких» источников, необычные дни, погода
    from .activities import activities

    for a in activities(session, today):
        where = ", ".join(x for x in (a.get("channel_name"), (a.get("format_name") or "").lower()) if x)
        add(date.fromisoformat(a["date_from"]), a["title"], (where + " — " if where else "") + (a.get("verdict") or ""), kind="act", order=4)
    for src, bdate, party in session.execute(
            select(Lead.source_detail, Lead.booked_at, Lead.party_date)
            .where(Lead.source_detail.in_(list(WATCH_SOURCES)), Lead.status.in_(booked), Lead.booked_at >= since, Lead.booked_at <= today)).all():
        bd = bdate if isinstance(bdate, date) else date.fromisoformat(str(bdate)[:10])
        add(bd, f"Бронь через {WATCH_SOURCES[src]}", f"праздник {party.day:02d}.{party.month:02d}" if party else "дата праздника не указана", "good", order=4)
    for name, ser in series.items():
        for i in range(1, days + 1):
            d = today - timedelta(days=i)  # сегодняшний день ещё не закончился
            v = ser.get(d)
            same = [x for x in (ser.get(d - timedelta(days=7 * k)) for k in range(1, 5)) if x is not None]
            if v is None or len(same) < 2:
                continue
            usual = float(median(same))
            if usual >= 8 and abs(v - usual) / usual >= ANOMALY:
                ch = (v - usual) / usual
                add(d, f"{name}: {v}", f"обычно для этого дня недели ~{usual:.0f}", "good" if ch > 0 else "bad", _pct(ch), order=5)
    try:
        from .weather import weather_notes

        for w in weather_notes(session, since, today):
            add(date.fromisoformat(w["date"]), w["weather"].capitalize(), f"{w['name']} {w['value']} при обычных ~{w['usual']:.0f}",
                "neutral", _pct(w["change"]), "weather", 6)
    except Exception:  # погода — дополнение
        pass
    news.sort(key=lambda n: (n["date"], -n["order"]), reverse=True)
    return news
