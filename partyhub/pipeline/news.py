"""«Главное по дням» (Андрей 16.12.2026): лента новостей, которая пополняется каждый день — новое сверху.

На каждый день — только то, что в этот день есть или заметно изменилось:
- брони и заявки за день (против среднего за 7 дней до него);
- Директ: расход, заявки и цена заявки за день (против среднего за 7 дней);
- заходы из Яндекс и Google Поиска и переходы с Яндекс Карт — если день отличается от обычного для этого дня
  недели (медиана того же дня недели за 4 недели) на 20% и больше;
- позиции в поиске — в дни проверок Топвизора: запросы в топ-10 против прошлой проверки;
- активности (блогеры, розыгрыши) — в день начала, с итогом;
- погода — если в этот день она заметно сдвинула заявки или поиск.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from statistics import median

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..models import AdStat, Lead, SeoPosition

NOTICE = 0.20
WEEKDAYS = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]


def _pct(cur: float, base: float) -> float | None:
    return (cur - base) / base if base else None


def _pill(ch: float | None) -> str | None:
    if ch is None:
        return None
    return f"{'▲ +' if ch > 0 else '▼ −'}{abs(ch) * 100:.0f}%" if abs(ch) >= 0.005 else "→ 0%"


def _tone(ch: float | None, lower_better: bool = False) -> str:
    if ch is None or abs(ch) < 0.05:
        return "neutral"
    return "good" if (ch > 0) != lower_better else "bad"


def _money(v: float) -> str:
    return f"{v:,.0f} ₽".replace(",", " ")


def _leads_by_day(session: Session, d1: date, d2: date) -> dict[date, tuple[int, int, int]]:
    """(все без спама, целевые, из Директа) по дню заявки."""
    is_q = or_(Lead.qualified.is_(True), and_(Lead.qualified.is_(None), Lead.status.notin_(("new", "spam"))))
    rows = session.execute(select(func.date(Lead.first_touch_at), func.count(), func.sum(case((is_q, 1), else_=0)),
                                  func.sum(case((Lead.source_detail == "direct", 1), else_=0)))
                           .where(Lead.first_touch_at >= d1, Lead.first_touch_at < d2 + timedelta(days=1), Lead.status != "spam")
                           .group_by(func.date(Lead.first_touch_at))).all()
    return {(d if isinstance(d, date) else date.fromisoformat(str(d)[:10])): (int(n), int(q or 0), int(dr or 0)) for d, n, q, dr in rows}


def _seo_checks(session: Session, d1: date, d2: date) -> dict[date, list[dict]]:
    """По дням проверок Топвизора: регион → в топ-10 из всех, против прошлой проверки этого региона."""
    rows = session.execute(select(SeoPosition.date, SeoPosition.region, SeoPosition.region_name, SeoPosition.position)
                           .where(SeoPosition.date <= d2)).all()
    by: dict[tuple[str, date], list] = defaultdict(list)
    names: dict[str, str] = {}
    for d, reg, name, pos in rows:
        by[(reg, d)].append(pos)
        names[reg] = name or reg
    out: dict[date, list[dict]] = defaultdict(list)
    for reg in names:
        dates = sorted(d for r, d in by if r == reg)
        for i, d in enumerate(dates):
            if d < d1 or i == 0:
                continue
            cur, prev = by[(reg, d)], by[(reg, dates[i - 1])]
            top, ptop = sum(1 for p in cur if p and p <= 10), sum(1 for p in prev if p and p <= 10)
            out[d].append({"region": names[reg], "top10": top, "total": len(cur), "prev": ptop})
    return out


def daily_news(session: Session, today: date, days: int = 7) -> list[dict]:  # Андрей 18.12.2026: лента за 7 дней
    from .bookings_by_day import _per_day
    from .metrics import _maps_by_day, _traffic_by_day

    d1 = today - timedelta(days=days - 1)
    h1 = d1 - timedelta(days=28)
    per, _ = _per_day(session, today)
    leads = _leads_by_day(session, h1, today)
    cost = {d: float(c or 0) for d, c in session.execute(
        select(AdStat.date, func.sum(AdStat.cost)).where(AdStat.date.between(h1, today), AdStat.platform == "direct")
        .group_by(AdStat.date)).all()}
    traffic = _traffic_by_day(session, h1, today)
    maps = _maps_by_day(session, h1, today)
    seo = _seo_checks(session, d1, today)
    from .activities import activities
    acts = [a for a in activities(session, today) if d1.isoformat() <= a["date_from"] <= today.isoformat()]
    try:
        from .weather import weather_notes
        wnotes = weather_notes(session, d1, today)
    except Exception:  # погода — дополнение
        wnotes = []

    def avg7(fn, d: date) -> float:
        vals = [fn(d - timedelta(days=i)) for i in range(1, 8)]
        return sum(vals) / 7

    def same_weekday(series: dict, d: date) -> float | None:
        vals = [series.get(d - timedelta(days=7 * k)) for k in range(1, 5)]
        vals = [v for v in vals if v is not None]
        return float(median(vals)) if len(vals) >= 2 else None

    seo_only = get_settings().business_kind == "seo"
    out = []
    for i in range(days):
        d = today - timedelta(days=i)
        items = []
        partial = d == today
        # 1. брони и заявки
        b = per.get(d, 0)
        n, q, dr = leads.get(d, (0, 0, 0))
        b_avg = avg7(lambda x: per.get(x, 0), d)
        ch = None if partial else _pct(b, b_avg)
        if not seo_only:  # Андрей 17.12.2026: у SEO-проекта броней нет — строку «Брони» не пишем
            items.append({"title": f"Брони: {b}", "text": f"заявок {n}, целевых {q}" + (f" · обычно ~{b_avg:.1f} брони в день".replace(".", ",") if b_avg else ""),
                          "pill": _pill(ch), "tone": _tone(ch)})
        # 2. Директ
        c = cost.get(d)
        if c:
            c_avg = avg7(lambda x: cost.get(x, 0.0), d)
            l_avg = avg7(lambda x: leads.get(x, (0, 0, 0))[2], d)
            cpl, cpl_avg = (c / dr if dr else None), (c_avg / l_avg if l_avg else None)
            chc = None if partial or cpl is None or cpl_avg is None else _pct(cpl, cpl_avg)
            items.append({"title": f"Директ: {_money(c)}", "text": f"{dr} {_pl(dr, 'заявка', 'заявки', 'заявок')}"
                          + (f", заявка по {_money(cpl)}" if cpl else ", заявок нет")
                          + (f" · обычно {_money(cpl_avg)}" if cpl_avg else ""), "pill": _pill(chc), "tone": _tone(chc, lower_better=True)})
        # 3. заходы — только заметные отличия
        if not partial:
            for key, name, ser in (("search_yandex", "Заходы из Яндекс Поиска", {x: g.get("search_yandex", 0) for x, g in traffic.items()}),
                                   ("search_google", "Заходы из Google Поиска", {x: g.get("search_google", 0) for x, g in traffic.items()}),
                                   ("maps", "Переходы с Яндекс Карт", maps)):
                v, usual = ser.get(d), same_weekday(ser, d)
                if v is None or not usual or usual < 5:
                    continue
                chv = _pct(v, usual)
                if chv is not None and abs(chv) >= NOTICE:
                    items.append({"title": f"{name}: {v}", "text": f"обычно для этого дня недели ~{usual:.0f}", "pill": _pill(chv), "tone": _tone(chv)})
        # 4. SEO
        for r in seo.get(d, []):
            dd = r["top10"] - r["prev"]
            items.append({"title": f"Топ-10 · {r['region']}: {r['top10']} из {r['total']}",
                          "text": "как на прошлой проверке" if dd == 0 else f"на прошлой проверке {r['prev']}",
                          "pill": "→ 0" if dd == 0 else f"{'▲ +' if dd > 0 else '▼ −'}{abs(dd)}", "tone": "neutral" if dd == 0 else "good" if dd > 0 else "bad"})
        # 5. активности
        for a in acts:
            if a["date_from"] == d.isoformat():
                where = ", ".join(x for x in (a.get("channel_name"), (a.get("format_name") or "").lower()) if x)
                items.append({"title": a["title"], "text": (where + " — " if where else "") + (a.get("verdict") or ""), "kind": "act"})
        # 6. погода
        for w in wnotes:
            if w["date"] == d.isoformat():
                items.append({"title": w["weather"].capitalize(), "text": f"{w['name']} {w['value']} при обычных ~{w['usual']:.0f}",
                              "pill": _pill(w["change"]), "tone": "neutral", "kind": "weather"})
        out.append({"date": d.isoformat(), "weekday": WEEKDAYS[d.weekday()], "today": partial, "items": items})
    return out


def _pl(n: int, one: str, few: str, many: str) -> str:
    n = abs(int(n))
    return one if n % 10 == 1 and n % 100 != 11 else few if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14 else many

