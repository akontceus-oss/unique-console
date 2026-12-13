"""Карточка организации в Яндекс Бизнесе: переходы в профиль, маршруты, звонки, переходы на сайт (Андрей 13.12.2026).

Открытого API у статистики Яндекс Бизнеса нет: кабинет берёт её из внутреннего запроса get-vacuum-statistic
(нужна сессия браузера). Ответ этого запроса (group=Day) присылается в консоль как есть — `parse_vacuum` разбирает его.
"""
from __future__ import annotations

from datetime import date, timedelta

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from ..models import YbizStat

METRICS = {"audience-all": "audience", "route": "route", "extended-call": "call", "call": "call", "site": "site"}
METRIC_NAMES = {"views": "Просмотры карточки", "audience": "Переходы в профиль", "route": "Маршруты",
                "call": "Нажатия «Позвонить»", "site": "Переходы на сайт", "messenger": "Мессенджеры", "booking": "Бронирование",
                "form": "Заявки из формы"}
SERVICES = {"webmaps": "maps", "maps": "maps", "mobmaps": "maps", "websearch": "search", "search": "search",
            "navi": "navi", "navigator": "navi"}
SERVICE_NAMES = {"maps": "Яндекс Карты", "search": "Яндекс Поиск", "navi": "Навигатор", "other": "Другие сервисы"}
# источники просмотров карточки (счётчик карточки в Метрике, ym:s:lastTrafficSource)
SOURCE_NAMES = {"direct": "Прямые заходы", "referral": "Переходы с сайтов", "ad": "Реклама", "organic": "Поисковые системы",
                "internal": "Внутренние переходы", "social": "Соцсети", "messenger": "Мессенджеры", "recommend": "Рекомендации",
                "email": "Почта", "other": "Другое"}


def _day(s) -> date | None:
    try:
        return date.fromisoformat(str(s)[:10])
    except ValueError:
        return None


def parse_vacuum(payload: dict) -> list[dict]:
    """Ответ get-vacuum-statistic → [{date, metric, service, value}]; service "" — итог метрики."""
    data = payload.get("data", payload) if isinstance(payload, dict) else {}
    out: dict[tuple, int] = {}
    for raw, series in (data.get("values") or {}).items():
        m = METRICS.get(raw)
        if not m or not isinstance(series, dict):
            continue
        for d, v in series.items():
            day = _day(d)
            if day:
                out[(day, m, "")] = out.get((day, m, ""), 0) + int(float(v or 0))
    for raw, block in (data.get("mappedEventsToServices") or {}).items():
        m = METRICS.get(raw)
        chart = (block or {}).get("chartData") if isinstance(block, dict) else None
        if not m or not isinstance(chart, dict):
            continue
        for svc, series in chart.items():
            s = SERVICES.get(str(svc).lower(), "other")
            for d, v in (series or {}).items():
                day = _day(d)
                if day:
                    out[(day, m, s)] = out.get((day, m, s), 0) + int(float(v or 0))
    return [{"date": d, "metric": m, "service": s, "value": v} for (d, m, s), v in sorted(out.items())]


def save(session: Session, rows: list[dict], metrics: list[str] | None = None, days: tuple | None = None) -> dict:
    """Перезаписывает присланные метрики за дни из строк (или за период days): кабинет и Метрика не мешают друг другу."""
    metrics = metrics or sorted({r["metric"] for r in rows})
    if days:
        cond = YbizStat.date.between(*days)
    else:
        cond = YbizStat.date.in_(sorted({r["date"] for r in rows}))
    if not rows:
        return {"days": 0, "rows": 0}
    session.execute(delete(YbizStat).where(cond, YbizStat.metric.in_(metrics)))
    days = sorted({r["date"] for r in rows})
    for r in rows:
        session.add(YbizStat(**r))
    return {"days": len(days), "rows": len(rows), "from": days[0].isoformat(), "to": days[-1].isoformat()}


def report(session: Session, d1: date, d2: date) -> dict:
    """Итоги периода против прошлого, по дням (итоги и переходы в профиль по сервисам), по сервисам."""
    days = (d2 - d1).days + 1
    p2 = d1 - timedelta(days=1)
    p1 = p2 - timedelta(days=days - 1)
    rows = list(session.scalars(select(YbizStat).where(YbizStat.date.between(p1, d2))))
    if not rows and session.scalar(select(YbizStat.id).limit(1)) is None:
        return {"ybiz_summary": [], "ybiz_daily": [], "ybiz_services": []}
    last = session.scalar(select(YbizStat.date).order_by(YbizStat.date.desc()).limit(1))
    tot = {k: 0 for k in METRIC_NAMES}
    prev = {k: 0 for k in METRIC_NAMES}
    has_prev = any(r.date <= p2 for r in rows)
    by_day: dict[date, dict] = {}
    svc_cur: dict[str, int] = {}
    svc_prev: dict[str, int] = {}
    for r in rows:
        cur = r.date >= d1
        if r.service == "":
            (tot if cur else prev)[r.metric] = (tot if cur else prev).get(r.metric, 0) + r.value
            if cur:
                by_day.setdefault(r.date, {})[r.metric] = r.value
        elif r.metric in ("audience", "views"):
            box = svc_cur if cur else svc_prev
            key = f"{r.metric}_{r.service}"
            box[key] = box.get(key, 0) + r.value
            if cur:
                by_day.setdefault(r.date, {})[key] = r.value
    daily = []
    d = d1
    while d <= min(d2, last or d2):
        row = {"date": d.isoformat()}
        for k in METRIC_NAMES:
            row[k] = by_day.get(d, {}).get(k, 0)
        for s in SERVICE_NAMES:
            row[f"audience_{s}"] = by_day.get(d, {}).get(f"audience_{s}", 0)
        for s in SOURCE_NAMES:
            row[f"views_{s}"] = by_day.get(d, {}).get(f"views_{s}", 0)
        daily.append(row)
        d += timedelta(days=1)
    has_views = any(r.metric == "views" and r.value for r in rows)
    summary = {"last_date": last.isoformat() if last else None, "main": "views" if has_views else "audience"}
    for k in METRIC_NAMES:
        summary[k] = tot.get(k, 0)
        summary[f"prev_{k}"] = prev.get(k, 0) if has_prev else None
    main = summary["main"]
    names = SOURCE_NAMES if main == "views" else SERVICE_NAMES
    services = [{"service": names[s], "key": f"{main}_{s}", "value": svc_cur.get(f"{main}_{s}", 0),
                 "prev_value": svc_prev.get(f"{main}_{s}", 0) if has_prev else None}
                for s in names if svc_cur.get(f"{main}_{s}") or svc_prev.get(f"{main}_{s}")]
    services.sort(key=lambda x: -x["value"])
    return {"ybiz_summary": [summary], "ybiz_daily": daily, "ybiz_services": services}
