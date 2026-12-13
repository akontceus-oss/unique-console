"""Погода и заявки: есть ли связь, насколько сильная, и прогноз на неделю.

Заявки зависят от дня недели и от общего хода (реклама, сезон), поэтому погоду сравниваем не с самими
заявками, а с отклонением дня от «обычного» — от среднего для этого дня недели и скользящего среднего за 2 недели.
Связь считаем коэффициентом корреляции r: |r| < 0,15 — не видно, до 0,3 — слабая, выше — заметная.
Короткая история даёт случайные совпадения, поэтому рядом всегда пишем, сколько дней в расчёте.
"""
from __future__ import annotations

from datetime import date, timedelta

import numpy as np
import pandas as pd
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..models import Lead, TrafficStat, WeatherDay

WINDOW_DAYS = 365
MIN_DAYS = 28  # меньше — не считаем вовсе
ENOUGH_DAYS = 90  # меньше — пишем «предварительно»
EVENT_MIN_DAYS = 5  # снегопадов, морозов… меньше — эффект не считаем
EVENT_SURE_DAYS = 10  # меньше — эффект с пометкой «предварительно»
EVENT_P = 0.05  # эффект события показываем как закономерность, только если случайно он выходит реже чем в 5% случаев
FACTORS = [  # поле, подпись, единица
    ("temp_mean", "Температура", "°C"),
    ("precipitation", "Осадки", "мм"),
    ("snowfall", "Снег", "см"),
    ("pressure", "Давление", "гПа"),
    ("sunshine_h", "Солнце", "ч"),
]
EVENTS = [  # подпись, условие
    ("Снегопад (от 2 см)", lambda w: w["snowfall"] >= 2),
    ("Дождь (от 3 мм)", lambda w: w["rain"] >= 3),
    ("Мороз (ниже −10 °C)", lambda w: w["temp_mean"] <= -10),
    ("Жара (выше +25 °C)", lambda w: w["temp_mean"] >= 25),
    ("Низкое давление (ниже 1005 гПа)", lambda w: w["pressure"] < 1005),
    ("Солнечный день (от 6 ч солнца)", lambda w: w["sunshine_h"] >= 6),
]


def _strength(r: float | None) -> str:
    if r is None or np.isnan(r):
        return "нет данных"
    a = abs(r)
    return "не видно" if a < 0.15 else "слабая" if a < 0.3 else "заметная"


def _residual(s: pd.Series) -> pd.Series:
    """Отклонение дня от обычного: минус среднее дня недели и скользящее среднее за 14 дней (центр)."""
    s = s.astype(float)
    trend = s.rolling(14, center=True, min_periods=7).mean()
    r = s - trend
    wd = r.groupby(r.index.day_of_week).transform("mean")
    return r - wd


def _series(session: Session, d1: date, d2: date) -> pd.DataFrame:
    idx = pd.date_range(d1, d2, freq="D")
    leads = session.execute(
        select(func.date(Lead.first_touch_at), func.count())
        .where(Lead.first_touch_at >= pd.Timestamp(d1), Lead.first_touch_at < pd.Timestamp(d2 + timedelta(days=1)),
               Lead.status != "spam")
        .group_by(func.date(Lead.first_touch_at))).all()
    # Заходы из поиска, а не все: объём рекламы зависит от бюджета, а поиск — это спрос, который люди создают сами.
    # Год Метрики CrazyDrift (01.12.2025–30.11.2026) показал: в дождь и снегопад поиск растёт, всё остальное шумит.
    visits = session.execute(
        select(TrafficStat.date, func.sum(TrafficStat.visits))
        .where(TrafficStat.date.between(d1, d2), TrafficStat.source.in_(("organic", "Переходы из поисковых систем")))
        .group_by(TrafficStat.date)).all()
    df = pd.DataFrame(index=idx)
    df["leads"] = pd.Series({pd.Timestamp(str(d)): int(n) for d, n in leads}, dtype=float)
    df["visits"] = pd.Series({pd.Timestamp(d): int(n or 0) for d, n in visits}, dtype=float)
    w = session.scalars(select(WeatherDay).where(WeatherDay.date.between(d1, d2))).all()
    for f, _, _ in FACTORS + [("rain", "", "")]:
        df[f] = pd.Series({pd.Timestamp(x.date): getattr(x, f) for x in w}, dtype=float)
    return df


def _event_p(res: pd.Series, m: pd.Series, sims: int = 2000) -> float:
    """Насколько часто такая же (или большая) разница получается в случайно выбранных днях того же ряда."""
    pool = res.dropna().to_numpy()
    sel = res[m].dropna().to_numpy()
    n = len(sel)
    if n == 0 or len(pool) <= n:
        return 1.0
    eff = abs(sel.mean())
    rng = np.random.default_rng(12345)  # одинаковый ответ при каждом открытии дашборда
    draws = np.array([rng.choice(pool, n, replace=False).mean() for _ in range(sims)])
    return float((np.sum(np.abs(draws) >= eff) + 1) / (sims + 1))


def _first_active(s: pd.Series) -> pd.Timestamp | None:
    """Первый день, начиная с которого заявки идут каждую неделю (раньше — пусто или переносы)."""
    weekly = s.fillna(0).rolling(7, min_periods=7).sum()
    ok = weekly[weekly > 0]
    return ok.index[0] - pd.Timedelta(days=6) if len(ok) else None


def _analyse(df: pd.DataFrame, target: str) -> dict | None:
    s = df[target]
    start = _first_active(s) if target == "leads" else (s.dropna().index.min() if s.notna().any() else None)
    if start is None:
        return None
    d = df.loc[start:].copy()
    d[target] = d[target].fillna(0) if target == "leads" else d[target]
    d = d[d[target].notna() & d["temp_mean"].notna()]
    if len(d) < MIN_DAYS:
        return {"n": int(len(d)), "factors": [], "events": []}
    res = _residual(d[target])
    mean = float(d[target].mean()) or 1.0
    factors = []
    for f, label, unit in FACTORS:
        x = d[f]
        ok = x.notna() & res.notna()
        r = float(np.corrcoef(x[ok], res[ok])[0, 1]) if ok.sum() >= MIN_DAYS and x[ok].std() > 0 else None
        x1 = x.shift(1)
        ok1 = x1.notna() & res.notna()
        r1 = float(np.corrcoef(x1[ok1], res[ok1])[0, 1]) if ok1.sum() >= MIN_DAYS and x1[ok1].std() > 0 else None
        factors.append({"factor": f, "label": label, "unit": unit, "r": None if r is None else round(r, 2),
                        "r_next_day": None if r1 is None else round(r1, 2), "strength": _strength(r),
                        "strength_next_day": _strength(r1)})
    events = []
    for label, cond in EVENTS:
        try:
            m = cond(d).fillna(False)
        except KeyError:
            continue
        n = int(m.sum())
        if n < EVENT_MIN_DAYS:
            events.append({"event": label, "days": n, "effect": None, "text": "мало таких дней, чтобы судить"})
            continue
        eff = float(res[m].mean()) / mean
        p = _event_p(res, m)
        what = "заявок" if target == "leads" else "заходов"
        if abs(eff) < 0.07:
            txt, shown = "заметной разницы нет", None
        elif p >= EVENT_P:
            # разница есть, но такая же получается и в случайно выбранных днях — не закономерность
            txt, shown = (f"{what} {'больше' if eff > 0 else 'меньше'} обычного на {abs(eff) * 100:.0f}%, "
                          f"но это может быть случайностью"), None
        else:
            txt, shown = f"{what} {'больше' if eff > 0 else 'меньше'} обычного на {abs(eff) * 100:.0f}%", round(eff, 3)
            if n < EVENT_SURE_DAYS:
                txt += " (предварительно: дней пока мало)"
        events.append({"event": label, "days": n, "effect": shown, "raw_effect": round(eff, 3), "p": round(p, 3), "text": txt})
    return {"n": int(len(d)), "from": d.index[0].date().isoformat(), "threshold": round(2 / np.sqrt(len(d)), 2),
            "preliminary": len(d) < ENOUGH_DAYS, "factors": factors, "events": events}


def _kind(w: WeatherDay) -> str:
    """Значок погоды: snow | rain | cloud | part | sun."""
    if (w.snowfall or 0) >= 1:
        return "snow"
    if (w.rain or 0) >= 1:
        return "rain"
    sun = w.sunshine_h or 0
    return "sun" if sun >= 5 else "part" if sun >= 2 else "cloud"


def _flags(w: WeatherDay) -> list[str]:
    out = []
    if (w.snowfall or 0) >= 5:
        out.append("сильный снег")
    elif (w.snowfall or 0) >= 2:
        out.append("снег")
    if (w.rain or 0) >= 5:
        out.append("ливень")
    if w.temp_mean is not None and w.temp_mean <= -15:
        out.append("сильный мороз")
    if w.pressure is not None and w.pressure < 1000:
        out.append("очень низкое давление")
    return out


def weather(session: Session, d2: date, today: date | None = None) -> dict:
    """Связь погоды с заявками и заходами из поиска за год до d2, график за 60 дней и прогноз на 7 дней."""
    from ..pipeline.normalize import today_local

    today = today or today_local()
    d1 = d2 - timedelta(days=WINDOW_DAYS - 1)
    df = _series(session, d1, d2)
    has_weather = bool(df["temp_mean"].notna().any())
    daily = []
    for ts, r in df.iloc[-60:].iterrows():
        daily.append({"date": ts.date().isoformat(), "leads": None if pd.isna(r["leads"]) else int(r["leads"]),
                      "visits": None if pd.isna(r["visits"]) else int(r["visits"]),
                      **{f: (None if pd.isna(r[f]) else round(float(r[f]), 1)) for f in ("temp_mean", "precipitation", "snowfall", "pressure")}})
    fc = session.scalars(select(WeatherDay).where(WeatherDay.date.between(today, today + timedelta(days=6))).order_by(WeatherDay.date)).all()
    forecast = [{"date": w.date.isoformat(), "kind": _kind(w), "temp_min": w.temp_min, "temp_max": w.temp_max,
                 "temp_mean": w.temp_mean, "snowfall": w.snowfall, "rain": w.rain, "pressure": w.pressure,
                 "flags": ", ".join(_flags(w))} for w in fc]
    return {"city": get_settings().weather_city, "has_weather": has_weather,
            "leads": _analyse(df, "leads") if has_weather else None,
            "visits": _analyse(df, "visits") if has_weather else None,
            "daily": daily, "forecast": forecast}


def weather_notes(session: Session, d1: date, d2: date) -> list[dict]:
    """Для «Главного за период» (Андрей 13.12.2026): дни периода с заметной погодой (снег, дождь от 3 мм, мороз,
    жара), когда заявки или заходы из поиска заметно (от 25%) отличались от обычного для этого дня недели —
    медианы того же дня недели за 4 недели до него."""
    df = _series(session, d1 - timedelta(days=28), d2)
    if not df["temp_mean"].notna().any():
        return []
    out = []
    for ts in pd.date_range(d1, d2, freq="D"):
        r = df.loc[ts]
        what = []
        if (r.get("snowfall") or 0) >= 2:
            what.append(f"снег {r['snowfall']:.0f} см".replace(".", ","))
        elif (r.get("precipitation") or 0) >= 3:
            what.append(f"дождь {r['precipitation']:.0f} мм")
        if pd.notna(r.get("temp_mean")) and r["temp_mean"] <= -15:
            what.append(f"мороз {r['temp_mean']:.0f}°")
        if pd.notna(r.get("temp_mean")) and r["temp_mean"] >= 27:
            what.append(f"жара {r['temp_mean']:.0f}°")
        if not what:
            continue
        for target, name in (("leads", "заявок"), ("visits", "заходов из поиска")):
            v = r.get(target)
            if pd.isna(v):
                continue
            same = [df.loc[ts - pd.Timedelta(days=7 * k), target] for k in range(1, 5)
                    if ts - pd.Timedelta(days=7 * k) in df.index]
            same = [x for x in same if pd.notna(x)]
            if len(same) < 2:
                continue
            usual = float(np.median(same))
            if usual < 3:
                continue
            ch = (float(v) - usual) / usual
            if abs(ch) >= 0.25:
                out.append({"date": ts.date().isoformat(), "weather": ", ".join(what), "target": target, "name": name,
                            "value": int(v), "usual": round(usual, 1), "change": round(ch, 3)})
    return out
