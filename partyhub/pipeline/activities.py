"""Календарь активностей (Андрей 13.12.2026): блогеры, статьи, телеграм-каналы, розыгрыши — и что они дали.

Эффект активности: среднее в день за её дни (не меньше трёх, начиная с первого дня) против среднего в день
за 14 дней до неё. Метрики — на что разовая реклама влияет: заходы из Яндекс и Google Поиска, переходы на сайт
с Яндекс Карт, карточка в Яндекс Бизнесе, заявки. Заметно — изменение от 15% при хотя бы 2 в день.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

from sqlalchemy import Integer as Integer_
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..models import Lead, MarketingActivity, YbizStat

KINDS = {"blogger": "Блогер", "article": "Статья", "telegram": "Телеграм-канал", "giveaway": "Розыгрыш",
         "site": "Сайт / каталог", "offline": "Офлайн", "other": "Другое"}
METRICS = [("search_yandex", "заходы из Яндекс Поиска"), ("search_google", "заходы из Google Поиска"),
           ("maps", "переходы с Яндекс Карт"), ("ybiz", "карточка в Яндекс Бизнесе"), ("leads", "заявки")]
MIN_DAYS = 3
BASE_DAYS = 14
NOTICE = 0.15


def _daily(session: Session, d1: date, d2: date) -> dict[str, dict[date, int]]:
    from .metrics import _maps_by_day, _traffic_by_day

    out: dict[str, dict[date, int]] = {k: {} for k, _ in METRICS}
    for d, groups in _traffic_by_day(session, d1, d2).items():
        out["search_yandex"][d] = groups.get("search_yandex", 0)
        out["search_google"][d] = groups.get("search_google", 0)
    out["maps"] = {d: v for d, v in _maps_by_day(session, d1, d2).items() if d1 <= d <= d2}
    for d, metric, v in session.execute(select(YbizStat.date, YbizStat.metric, YbizStat.value)
                                        .where(YbizStat.date.between(d1, d2), YbizStat.service == "",
                                               YbizStat.metric.in_(("audience", "views")))).all():
        out["ybiz"][d] = out["ybiz"].get(d, 0) + int(v or 0)
    for (day, n) in session.execute(select(func.date(Lead.first_touch_at), func.count())
                                    .where(Lead.first_touch_at >= d1, Lead.first_touch_at < d2 + timedelta(days=1),
                                           Lead.status != "spam").group_by(func.date(Lead.first_touch_at))).all():
        dd = day if isinstance(day, date) else date.fromisoformat(str(day)[:10])
        out["leads"][dd] = int(n)
    return out


def effect(session: Session, a: MarketingActivity, today: date) -> dict:
    """Что дала активность: по каждой метрике — в день во время активности и до неё, изменение; и вывод одной строкой."""
    end = max(a.date_to or a.date_from, a.date_from + timedelta(days=MIN_DAYS - 1))
    if a.date_from >= today:
        return {"status": "ahead", "metrics": [], "verdict": "ещё впереди"}
    last = min(end, today - timedelta(days=1))
    b1, b2 = a.date_from - timedelta(days=BASE_DAYS), a.date_from - timedelta(days=1)
    data = _daily(session, b1, last)
    rows, notable = [], []
    for key, name in METRICS:
        ser = data[key]
        days_in = [a.date_from + timedelta(days=i) for i in range((last - a.date_from).days + 1)]
        base = [ser[d] for d in ser if b1 <= d <= b2]
        cur = [ser.get(d, 0) for d in days_in] if any(d in ser for d in days_in) else []
        if not base or not cur:
            continue
        bavg, cavg = sum(base) / BASE_DAYS if len(base) >= BASE_DAYS // 2 else sum(base) / len(base), sum(cur) / len(cur)
        ch = (cavg - bavg) / bavg if bavg else None
        rows.append({"key": key, "name": name, "during": round(cavg, 1), "before": round(bavg, 1),
                     "change": round(ch, 3) if ch is not None else None})
        if ch is not None and abs(ch) >= NOTICE and max(cavg, bavg) >= 2:
            notable.append((key, name, ch))
    # заявки и брони за дни активности (по дню заявки) — для плитки «Активности» в «Источниках»
    from ..config import load_rules

    booked = list(load_rules()["leads"]["booked_statuses"])
    lw = session.execute(select(func.count(), func.sum(Lead.status.in_(booked).cast(Integer_)))
                         .where(Lead.first_touch_at >= a.date_from, Lead.first_touch_at < last + timedelta(days=1),
                                Lead.status != "spam")).one()
    lb = data["leads"]
    usual = sum(lb.get(b1 + timedelta(days=i), 0) for i in range(BASE_DAYS)) / BASE_DAYS * ((last - a.date_from).days + 1)
    running = end >= today
    if notable:
        verdict = ", ".join(f"{n} {'+' if c > 0 else '−'}{abs(c) * 100:.0f}%" for _, n, c in notable)
        if all(c < 0 for *_, c in notable):
            verdict += " — роста нет"
    elif rows:
        verdict = "заметного эффекта нет"
    else:
        verdict = "нет данных для сравнения"
    if running and rows:
        verdict = "идёт, пока: " + verdict
    return {"status": "running" if running else "done", "metrics": rows, "verdict": verdict,
            "keys": [k for k, _, c in notable if c > 0], "leads": int(lw[0] or 0), "bookings": int(lw[1] or 0),
            "leads_usual": round(usual, 1), "days": (last - a.date_from).days + 1}


def activities(session: Session, today: date) -> list[dict]:
    out = []
    for a in session.scalars(select(MarketingActivity).order_by(MarketingActivity.date_from.desc())).all():
        e = effect(session, a, today)
        out.append({"id": a.id, "date_from": a.date_from.isoformat(), "date_to": (a.date_to or a.date_from).isoformat(),
                    "kind": a.kind, "kind_name": KINDS.get(a.kind, a.kind), "title": a.title, "link": a.link, "note": a.note,
                    "status": e["status"], "verdict": e["verdict"], "effect": e["metrics"], "effect_keys": e.get("keys", []),
                    "leads": e.get("leads"), "bookings": e.get("bookings"), "leads_usual": e.get("leads_usual"), "days": e.get("days")})
    return out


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
    kind = body.get("kind") if body.get("kind") in KINDS else "other"
    a = session.get(MarketingActivity, int(body["id"])) if body.get("id") else None
    if body.get("id") and a is None:
        raise ValueError("Такой активности нет")
    if a is None:
        a = MarketingActivity(created_at=datetime.now())
        session.add(a)
    a.date_from, a.date_to, a.kind, a.title = d1, (d2 if d2 and d2 != d1 else None), kind, title
    a.link = str(body.get("link") or "").strip()[:500]
    a.note = str(body.get("note") or "").strip()[:500]
    session.flush()
    return a
