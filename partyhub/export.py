"""Выгрузка показателей в JSON-файлы (по одному набору строк на файл).

Нужна для внешних дашбордов (DataLens, прототип) и для резервной копии отчётов.
"""
from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

from sqlalchemy.orm import Session

from .pipeline import metrics as M
from .pipeline.direct_tree import direct_tree

KPI_LABELS = {
    "cost": "Расход",
    "leads_direct": "Заявки из Директа",
    "bookings_direct": "Брони из Директа",
    "cpl": "Цена заявки",
    "cpb": "Цена брони",
    "lead_to_booking": "Заявка → бронь",
    "revenue_direct": "Выручка с Директа",
    "romi": "ROMI",
    "leads_all": "Все заявки",
    "bookings_all": "Все брони",
    "clicks": "Клики",
    "cpc": "Цена клика",
}


def _change(cur, prev):
    if not isinstance(cur, (int, float)) or not isinstance(prev, (int, float)) or not prev:
        return None
    return round((cur - prev) / prev, 4)


def dashboard_kpi(session: Session, d1: date, d2: date, sm: dict, tr: dict, sources: list[dict]) -> list[dict]:
    """Главные цифры вкладки «Дашборд»: значение, прошлый период, изменение и какое направление — хорошее."""
    from .pipeline.channels import INSTAGRAM, SEARCH

    days = (d2 - d1).days + 1
    p2 = d1 - timedelta(days=1)
    prev_sources = {r["source"]: r for r in M.channels(session, p2 - timedelta(days=days - 1), p2)}
    cur_sources = {r["source"]: r for r in sources}
    g, pg = tr["groups"], tr["previous_groups"]
    out = []

    def add(metric, label, value, previous, good="up"):
        out.append({"metric": metric, "label": label, "value": value, "previous": previous,
                    "change": _change(value, previous), "good": good})

    def visits(*keys):
        return sum(g.get(k, 0) for k in keys), (sum(pg.get(k, 0) for k in keys) if pg is not None else None)

    if tr["has_data"]:
        add("visits_total", "Заходы на сайт", tr["total"], tr["previous_total"])
        add("visits_search_yandex", "Из Яндекс Поиска", *visits("search_yandex"))
        add("visits_search_google", "Из Google Поиска", *visits("search_google"))
        add("visits_search", "Из всех поисковиков", *visits("search_yandex", "search_google", "search_other"))
        add("visits_instagram", "Из Instagram", *visits("instagram"))
        add("visits_maps", "С Яндекс Карт", tr["maps"], tr["previous_maps"])
    t, pt = sm["totals"], sm["previous_totals"]
    # Андрей 12.12.2026: заявки, брони и Директ собираются полностью только с 1 декабря 2026 — с более ранним
    # периодом не сравниваем (в январе будет сравнение с декабрём). Заходы Метрики сравниваем как раньше.
    from .config import load_rules

    compare_from = date.fromisoformat(str((load_rules().get("dashboard") or {}).get("compare_from") or "2026-12-01"))
    if p2 - timedelta(days=days - 1) < compare_from:
        _add = add

        def add(metric, label, value, previous, good="up"):  # noqa: F811
            _add(metric, label, value, None, good)
    add("leads_all", "Заявки", t["leads_all"], pt["leads_all"])
    # целевые заявки — как в «Сводке» панели (Андрей 11.12.2026): число, доля от всех заявок, прошлый период
    from .pipeline.business_weather import qualified_conversion
    q_cur = qualified_conversion(session, d1, d2)[0]
    q_prev = qualified_conversion(session, p2 - timedelta(days=days - 1), p2)[0]
    add("leads_qualified", "Целевые заявки", q_cur, q_prev)
    out[-1]["share"] = round(q_cur / t["leads_all"], 4) if t["leads_all"] else None
    out[-1]["previous_share"] = (round(q_prev / pt["leads_all"], 4) if pt["leads_all"] else None) if out[-1]["previous"] is not None else None
    add("bookings_all", "Брони", t["bookings_all"], pt["bookings_all"])
    add("cost", "Расход на Директ", t["cost"], pt["cost"], good="none")
    add("cpb", "Цена брони из Директа", t["cpb"], pt["cpb"], good="down")
    for ch, key in ((SEARCH, "search"), (INSTAGRAM, "instagram")):
        c, p = cur_sources.get(ch, {}), prev_sources.get(ch, {})
        add(f"leads_{key}", f"Заявки: {ch}", c.get("leads", 0), p.get("leads", 0))
        add(f"bookings_{key}", f"Брони: {ch}", c.get("bookings", 0), p.get("bookings", 0))
    return out


def _weather_sets(session: Session, d2: date) -> dict[str, list[dict]]:
    """Погода и заявки: связь по факторам, по событиям (снегопад, мороз…), график и прогноз на неделю."""
    from .pipeline.weather import weather

    w = weather(session, d2)
    rows, events, meta = [], [], []
    for target, name in (("leads", "Заявки"), ("visits", "Заходы из поиска")):
        a = w[target]
        if not a:
            continue
        meta.append({"target": target, "name": name, "days": a["n"], "from": a.get("from"),
                     "threshold": a.get("threshold"), "preliminary": a.get("preliminary", True)})
        rows += [{"target": target, **f} for f in a["factors"]]
        events += [{"target": target, **e} for e in a["events"]]
    return {"weather_meta": [{"city": w["city"], "has_weather": w["has_weather"]}], "weather_targets": meta,
            "weather_factors": rows, "weather_events": events, "weather_daily": w["daily"], "weather_forecast": w["forecast"]}


def _site_breakdown(session: Session, d1: date, d2: date) -> list[dict]:
    """Заявки «Сайт» по сайтам и по тому, как человек пришёл (поиск Яндекса / Google, прямой заход…)."""
    from .pipeline.site_breakdown import site_breakdown

    return site_breakdown(session, d1, d2)


def _season_sets(session) -> dict:
    """Календарь сезона (Андрей 13.12.2026): прогноз праздников по неделям, месяцы, каникулы и праздники."""
    from .pipeline.normalize import today_local
    from .pipeline.seasonality import forecast

    f = forecast(session, today_local())
    return {"season_weeks": f["weeks"], "season_months": f["months"], "season_special": f["special"],
            "season_meta": [{"trend": f["trend"], "avg_week": f["avg_week"], "history_from": f["history_from"]}]}


def _direct_balance(session) -> list[dict]:
    from .pipeline.news import direct_balance
    from .pipeline.normalize import today_local

    b = direct_balance(session, today_local())
    return [b] if b else []


def _news_days(session) -> list[dict]:
    """«Главное по дням»: лента за 3 недели, новое сверху; дни — строки таблицы, записи дня — в items."""
    from .pipeline.news import daily_news
    from .pipeline.normalize import today_local

    try:
        return daily_news(session, today_local())
    except Exception:  # лента — дополнение: без неё дашборд работает
        import logging

        logging.getLogger(__name__).exception("Главное: лента не собралась")
        return []


def _weather_notes(session, d1, d2) -> list[dict]:
    """Погода и заявки в «Главном за период»: дни с заметной погодой, когда заявки или поиск заметно отличались."""
    from .pipeline.weather import weather_notes

    try:
        return weather_notes(session, d1, d2)
    except Exception:  # погода — дополнение, без неё дашборд работает
        return []


def _activities(session) -> list[dict]:
    """Календарь активностей: блогеры, статьи, розыгрыши — полосы на графиках и жёлтое в «Главном за период»."""
    from .pipeline.activities import activities
    from .pipeline.normalize import today_local

    return activities(session, today_local())


def _bookings_by_day_sets(session, d2) -> dict:
    from .pipeline.bookings_by_day import bookings_by_day

    res = bookings_by_day(session, d2)
    from .pipeline.bookings_by_day import bookings_by_month, parties_by_month

    return {"bookings_by_month": bookings_by_month(session, min(d2, date.today())),
            "parties_by_month": parties_by_month(session, min(d2, date.today())),
            "bookings_by_day": res["rows"],
            "bookings_by_day_meta": [{"target": res["target"], "month": res["month"], "year": res["year"],
                                      "history_until": res["history_until"]}]}


def _lead_quality(session: Session, d1: date, d2: date) -> list[dict]:
    """Качество заявок по площадкам: целевые, не целевые по причинам, брони и конверсия из целевых."""
    from .pipeline.lead_quality import lead_quality

    return lead_quality(session, d1, d2)


def _search_breakdown(session: Session, d1: date, d2: date) -> list[dict]:
    """Заявки «Поиск» по поисковикам (Яндекс, Google, не указан)."""
    from .pipeline.site_breakdown import search_breakdown

    return search_breakdown(session, d1, d2)


def _business_weather_sets(session: Session, d2: date, sm: dict, sq: dict) -> dict[str, list[dict]]:
    """«Погода в бизнесе»: оценка, шкалы, брони на 30 дней по неделям и по дням недели."""
    from .pipeline.business_weather import business_weather

    # «Погода» — всегда на сегодня (заявки за неделю — 7 дней по сегодня, брони — 30 дней с завтра), какой бы
    # период ни выбрали: иначе при периоде «по вчера» неделя сдвигалась на день и расходилась с заявками за месяц.
    # Если период целиком в прошлом (смотрим историю), погода — на его последний день, как раньше.
    from .pipeline.normalize import today_local

    today = today_local()
    period = (date.fromisoformat(sm["period"]["from"]), date.fromisoformat(sm["period"]["to"]))  # конверсия — за выбранный период
    b = business_weather(session, (today if d2 >= today - timedelta(days=1) else d2) + timedelta(days=1), sm["totals"], sq["regions"],
                         period)
    return {"biz_summary": [b["summary"]], "biz_gauges": b["gauges"], "biz_weeks": b["weeks"], "biz_weekdays": b["weekdays"]}


def _ybiz_sets(session: Session, d1: date, d2: date) -> dict[str, list[dict]]:
    """Карточка в Яндекс Бизнесе: переходы в профиль, маршруты, звонки, сайт."""
    from .pipeline.ybiz import report

    return report(session, d1, d2)


def _search_console_sets(session: Session, d1: date, d2: date) -> dict[str, list[dict]]:
    """Google Search Console (итоги, бренд, языки, страны, запросы) и упоминания бренда в сети."""
    from .pipeline.search_console import gsc, mentions

    g = gsc(session, d1, d2)
    return {"gsc_summary": g["summary"], "gsc_daily": g["daily"], "gsc_queries": g["queries"], "gsc_countries": g["countries"],
            "gsc_langs": g["langs"], "gsc_pages": g["pages"], "gsc_devices": g["devices"], **mentions(session, d1, d2)}


def datasets(session: Session, d1: date, d2: date) -> dict[str, list[dict]]:
    from .pipeline.journey import report as journey_report

    sm = M.summary(session, d1, d2)
    tr = M.traffic(session, d1, d2)
    sources = M.channels(session, d1, d2)
    kpi = [
        {
            "group": "direct",
            "metric": k,
            "label": label,
            "value": sm["totals"].get(k),
            "previous": sm["previous_totals"].get(k),
            "change": sm["change"].get(k),
        }
        for k, label in KPI_LABELS.items()
    ]
    target_labels = {"target_cpl": "Цель: цена заявки", "target_cpb": "Цель: цена брони", "average_check": "Средний чек"}
    kpi += [{"group": "target", "metric": k, "label": target_labels.get(k, k), "value": v, "previous": None, "change": None}
            for k, v in sm["targets"].items()]
    proc = M.processing(session, d1, d2)
    for metric, label in [
        ("calls", "Звонков"),
        ("missed_calls", "Пропущено звонков"),
        ("missed_share", "Доля пропущенных"),
        ("lost_after_missed", "Не дозвонились совсем"),
        ("chats", "Чатов"),
        ("chat_response_median_sec", "Медиана ответа в чате, с"),
        ("chat_response_p90_sec", "90% ответов быстрее, с"),
    ]:
        kpi.append({"group": "processing", "metric": metric, "label": label, "value": proc[metric], "previous": None, "change": None})
    sq = M.seo(session, d1, d2)
    for metric, label in [("avg_position", "Средняя позиция"), ("top3", "Запросов в топ-3"), ("top10", "Запросов в топ-10"),
                          ("visibility", "Видимость в поиске"), ("organic_leads", "Заявок из поиска")]:
        kpi.append({"group": "seo", "metric": metric, "label": label, "value": sq[metric], "previous": None, "change": None})
    kpi.append({"group": "period", "metric": "period_days", "label": f"{sm['period']['from']} — {sm['period']['to']}",
                "value": sm["period"]["days"], "previous": None, "change": None})
    mc = M.metrika_check(session, d1, d2)
    from .collectors.metrika import offline_summary

    oc = offline_summary(session, d1, d2)
    oc_uploads = oc.pop("uploads")
    journal = M.journal(session, d1, d2)
    for j in journal:
        eff = j.pop("effect", None)
        j["effect"] = {"better": "Лучше", "worse": "Хуже", "neutral": "Без изменений"}.get((eff or {}).get("verdict"), "")
        j["id"] = str(j["id"])
    placements = M.placements(session, d1, d2)
    for p in placements:
        p["campaigns"] = ", ".join(p["campaigns"])
    return {
        "kpi": kpi,
        "daily": sm["daily"],
        "sources": sources,
        "dash_kpi": dashboard_kpi(session, d1, d2, sm, tr, sources),
        "source_tiles": M.source_tiles(session, d1, d2),
        **journey_report(session, d1, d2),
        "traffic_sources": tr["sources"],
        "traffic_daily": tr["daily"],
        "traffic_weekly": tr["weekly"],
        "traffic_sites": tr["sites"],
        "traffic_site_groups": tr["site_groups"],
        **_weather_sets(session, d2),
        **_business_weather_sets(session, d2, sm, sq),
        "site_breakdown": _site_breakdown(session, d1, d2),
        "lead_quality": _lead_quality(session, d1, d2),
        **_bookings_by_day_sets(session, d2),
        **_season_sets(session),
        "activities": _activities(session),
        "weather_notes": _weather_notes(session, d1, d2),
        "news_days": _news_days(session),
        "direct_balance": _direct_balance(session),
        "cancelled": [M.cancelled_bookings(session, d1, d2)],
        "search_breakdown": _search_breakdown(session, d1, d2),
        "placements": placements,
        "campaigns": M.campaigns(session, d1, d2),
        "direct_tree": direct_tree(session, d1, d2),
        "leads": M.leads_list(session, d1, d2),
        "funnel": proc["funnel"],
        "managers": proc["managers"],
        "seo_keywords": sq["keywords"],
        "seo_history": sq["history"],
        "seo_regions": sq["regions"],
        "seo_growth": sq["growth"],
        "seo_groups": sq["groups"],
        "seo_dates": [{"date": d} for d in sq["dates"]],
        "seo_meta": [{"date": sq["date"], "has_volume": sq["has_volume"], "visibility": sq["visibility"]}],
        **_search_console_sets(session, d1, d2),
        **_ybiz_sets(session, d1, d2),
        "journal": journal,
        "booking_sources": M.booking_reconciliation(session, d1, d2),
        "metrika_check": mc["rows"],
        "metrika_check_meta": [mc["summary"]],
        "offline_conversions": oc_uploads,
        "offline_conversions_meta": [oc],
    }


def export_json(session: Session, d1: date, d2: date, out_dir: str | Path) -> list[Path]:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    paths = []
    for name, rows in datasets(session, d1, d2).items():
        p = out / f"{name}.json"
        p.write_text(json.dumps(rows, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
        paths.append(p)
    return paths
