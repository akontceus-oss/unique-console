"""«Погода в бизнесе»: одна оценка 0–100 из нескольких шкал и прогноз броней на 30 дней вперёд.

Каждая шкала — оценка 0–100: норма — 60 (зелёный от 55), ниже 35 — плохо. Итог — среднее шкал с весами.
Солнце — от 75, переменная облачность — 55–74, облачно — 35–54, дождь — ниже 35.

Шкалы:
1. Брони на ближайшие 30 дней (по дате праздника) против нормы: сколько броней на эти дни обычно уже есть
   к сегодняшнему дню. Норма — праздники за прошлые 30 дней, умноженные на долю броней, которые делают
   не позже чем за столько-то дней до праздника (по истории за 90 дней). Без этой поправки дальние недели
   всегда выглядели бы пустыми: на них просто ещё не успели записаться.
2. Заявки за 7 дней против средней недели за 4 недели до этого.
3. Конверсия «заявка → бронь» за выбранный период против цели (economics.target_conversion) — как в «Сводке»
   панели: брони из целевых заявок периода, делённые на целевые заявки (без новых, «ждём ответа», «перестал
   отвечать», «не дозвонились», «просто покататься» и нецелевых).
4. Позиции: заявок на первой странице поиска (топ-10) против прошлой проверки Топвизора.
5–6. Цена заявки и цена брони из Директа против целей — только когда есть расход Директа.
"""
from __future__ import annotations

from datetime import date, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..config import SITE_ONLY_KINDS, get_settings, load_rules
from ..models import Lead

KINDS = [(75, "sun", "Солнечно"), (55, "part", "Переменная облачность"), (35, "cloud", "Облачно"), (0, "rain", "Дождь")]


def _score(ratio: float | None) -> int | None:
    """Отношение к норме → 0–100. Андрей 13.12.2026: норма — это хорошо, а не середина шкалы.
    1 (норма) — 60, зелёный; 0,95 — 55; 0,75 — 35, граница «плохо»; 1,4 и больше — 100; 0,4 и меньше — 0."""
    if ratio is None:
        return None
    return int(round(max(0.0, min(100.0, 60 + (ratio - 1) * 100))))


def _band(x: float | None, bad: float, good: float, top: float) -> int | None:
    """Значение с порогами «плохо» и «хорошо» → 0–100: bad — 35, good — 55 (граница зелёного), top — 85."""
    if x is None:
        return None
    if x <= bad:
        v = 35 * x / bad if bad else 0
    elif x <= good:
        v = 35 + (x - bad) / (good - bad) * 20
    else:
        v = 55 + (x - good) / (top - good) * 30 if top > good else 85
    return int(round(max(0.0, min(100.0, v))))


def tone_of(score: int | None) -> str | None:
    """Цвет шкалы: хорошо — от 55, средне — 35–54, плохо — ниже 35 (как у самой погоды)."""
    if score is None:
        return None
    return "good" if score >= 55 else "mid" if score >= 35 else "bad"


def _booked_count(session: Session, d1: date, d2: date) -> int:
    """Праздники с d1 по d2 — из того же источника, что «Праздники по месяцам» и прогноз (журнал панели,
    до него — история YCLIENTS и заявки), чтобы числа в погоде, неделях и графиках совпадали."""
    from .bookings_by_day import party_pairs

    return sum(n for p, _, n in party_pairs(session) if d1 <= p <= d2)


def _leads_count(session: Session, d1: date, d2: date) -> int:
    return int(session.scalar(select(func.count()).select_from(Lead)
                              .where(Lead.first_touch_at >= d1, Lead.first_touch_at < d2 + timedelta(days=1),
                                     Lead.status != "spam")) or 0)


MIN_LEAD_SAMPLES = 20  # меньше прошедших броней с датой — без поправки на срок записи


def _lead_times(session: Session, today: date) -> list[int]:
    """За сколько дней до праздника записывались: по броням с праздником за прошлые 90 дней."""
    booked = list(load_rules()["leads"]["booked_statuses"])
    rows = session.execute(select(Lead.first_touch_at, Lead.party_date).where(
        Lead.status.in_(booked), Lead.party_date.between(today - timedelta(days=90), today - timedelta(days=1)))).all()
    out = []
    for created, party in rows:
        if created is None or party is None:
            continue
        d = (party - created.date()).days
        if d >= 0:
            out.append(d)
    return out


def _on_books_share(lead_times: list[int]):
    """Функция: доля броней, которые к сегодняшнему дню уже есть у праздника через k дней."""
    if len(lead_times) < MIN_LEAD_SAMPLES:
        return lambda k: 1.0
    n = len(lead_times)
    return lambda k: max(0.05, sum(1 for t in lead_times if t >= k) / n)


# Вес шкал в итоговой «погоде» (Андрей 13.12.2026), сумма 100. Брони вперёд и праздники месяца — главное;
# заявки в работе и конверсия — что будет дальше; позиции важны, но медленные; Директ скачет от пары заявок.
# Андрей 17.12.2026: у гостиниц — брони на 30 дней, заявка → бронь, запросы в топ-10
KIND_HIDE_GAUGES = {"hotel": {"parties_month", "in_work", "cpb", "cpl"}}
WEIGHTS = {"bookings_ahead": 30, "parties_month": 20, "in_work": 15, "conversion": 15, "seo": 8, "cpb": 7, "cpl": 5}

# шкалы «Погоды в бизнесе» у типа «SEO-проект» (Андрей 17.12.2026)
SEO_GAUGES = {"seo"}

# статусы панели «целевая заявка в работе»: с клиентом говорили, решения ещё нет
IN_WORK_RAW = {"обсуждаем", "информация отправлена", "думает", "назначена экскурсия", "экскурсия"}


def qualified_in_work(session: Session, today: date) -> int:
    """Целевые заявки, которые сейчас в работе (обсуждаем, информация отправлена, думает, экскурсия) за 60 дней."""
    since = today - timedelta(days=60)
    rows = session.execute(select(Lead.status_raw).where(Lead.first_touch_at >= since, Lead.status_raw.is_not(None))).all()
    return sum(1 for (raw,) in rows if (raw or "").strip().lower() in IN_WORK_RAW)


def kind_of(score: int | None) -> tuple[str, str]:
    if score is None:
        return "cloud", "Мало данных"
    for floor, kind, name in KINDS:
        if score >= floor:
            return kind, name
    return "rain", "Дождь"


def lead_funnel(session: Session, d1: date, d2: date) -> tuple[int, int, int]:
    """(все заявки, целевые — пришедшие в d1…d2; брони — оформленные в d1…d2) — ровно как «Сводка» панели (Андрей 20.12.2026:
    в панели 64 брони из 127 целевых, а консоль считала 58 — свои склеенные заявки и свои статусы).
    Есть заявки панели — считаем по ним (без удалённых): бронь — «бронь оплачена», целевые — не «новая»,
    не «нецелевой лид» и т. п. Панели нет — по заявкам консоли."""
    from sqlalchemy import and_, case, or_

    from ..models import CrmRecord
    from .merge import PANEL_UNQUALIFIED

    end = d2 + timedelta(days=1)
    rows = session.execute(select(CrmRecord.status_raw).where(
        CrmRecord.entity == "panel", CrmRecord.created_at >= d1, CrmRecord.created_at < end)).all()
    raws = [(r or "").strip().lower() for (r,) in rows]
    raws = [r for r in raws if r not in ("удалена", "бесплатная бронь")]   # бесплатные (свои, бартер) — не заявки
    if raws:
        return len(raws), sum(1 for r in raws if r not in PANEL_UNQUALIFIED), _panel_sold(session, d1, d2)
    booked = list(load_rules()["leads"]["booked_statuses"])
    is_q = or_(Lead.qualified.is_(True), and_(Lead.qualified.is_(None), Lead.status.notin_(("new", "spam"))))
    row = session.execute(select(func.sum(case((Lead.status != "spam", 1), else_=0)), func.sum(case((is_q, 1), else_=0)),
                                 func.sum(case((Lead.status.in_(booked), 1), else_=0)))
                          .where(Lead.first_touch_at >= d1, Lead.first_touch_at < end)).one()
    return int(row[0] or 0), int(row[1] or 0), int(row[2] or 0)


def _plural(n: int, one: str, few: str, many: str) -> str:
    n = abs(int(n))
    return one if n % 10 == 1 and n % 100 != 11 else few if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14 else many


def _panel_sold(session: Session, d1: date, d2: date) -> int:
    """Брони, оформленные в d1…d2, — как «брони» в «Сводке» панели (Андрей 21.12.2026: в панели 51%, в консоли 46,6%):
    бронь засчитывается в день предоплаты, хоть заявка пришла и раньше (заявка в ноябре, оплата в декабре — бронь
    декабря); без даты предоплаты — по дню заявки; отмена без возврата — бронь дня отмены."""
    from ..models import CrmRecord

    n = 0
    for raw, paid, created, cancelled in session.execute(
            select(CrmRecord.status_raw, CrmRecord.booked_at, CrmRecord.created_at, CrmRecord.cancelled_at)
            .where(CrmRecord.entity == "panel", CrmRecord.status_raw.in_(("бронь оплачена", "отмена без возврата")))):
        day = cancelled if raw == "отмена без возврата" else (paid or (created.date() if created else None))
        n += bool(day and d1 <= day <= d2)
    return n


def qualified_conversion(session: Session, d1: date, d2: date) -> tuple[int, int]:
    """(целевых заявок, из них брони) — как «Конверсия» в «Сводке» панели."""
    _, q, b = lead_funnel(session, d1, d2)
    return q, b


MONTHS_IN = ["январе", "феврале", "марте", "апреле", "мае", "июне", "июле", "августе", "сентябре", "октябре", "ноябре", "декабре"]
MONTHS_RU = ["январь", "февраль", "март", "апрель", "май", "июнь", "июль", "август", "сентябрь", "октябрь", "ноябрь", "декабрь"]


def _month_gauge(session: Session, today: date) -> tuple:
    """Заявки с 1-го числа по вчера против того же отрезка (1-е … то же число) трёх прошлых месяцев."""
    import calendar

    last = today - timedelta(days=1)
    label = f"Заявки за {MONTHS_RU[today.month - 1]}"
    if today.day == 1:
        return label, None, "месяц только начался", None
    n = _leads_count(session, today.replace(day=1), last)
    past = []
    y, m = today.year, today.month
    for _ in range(3):
        y, m = (y, m - 1) if m > 1 else (y - 1, 12)
        end = date(y, m, min(last.day, calendar.monthrange(y, m)[1]))
        past.append(_leads_count(session, date(y, m, 1), end))
    norm = sum(past) / len(past)
    note = f"обычно к {last.day}-му — {norm:.0f}".replace(".", ",") if norm else "не с чем сравнить"
    return label, n, note, _score(n / norm) if norm else None


# Андрей 25.12.2026: эти шкалы считаются за выбранный период, остальные — всегда на сегодня; на дашборде они отдельно
PERIOD_GAUGES = {"conversion", "cpb", "cpl"}


def business_weather(session: Session, today: date, totals: dict, regions: list[dict],
                     period: tuple[date, date] | None = None) -> dict:
    """today — первый день прогноза; totals — итоги сводки за 30 дней; regions — регионы Топвизора."""
    rules = load_rules()
    econ = rules["economics"]
    gauges = []

    def add(key, label, value, note, score, lower_better=False, scale=None, mark=None, mark_label=None, text=None):
        """scale — правый край полоски (в единицах значения), mark — риска нормы (None — без риски)."""
        gauges.append({"key": key, "label": label, "value": value, "note": note, "score": score, "lower_better": lower_better,
                       "scale": scale, "mark": mark, "mark_label": mark_label, "text": text})

    def r0(x: float) -> str:
        return f"{x:.0f}"

    # Андрей 13.12.2026: у каждой шкалы своя понятная мерка — полоска от 0 до осмысленного максимума,
    # риска — где норма (не всегда посередине), цвет — хорошо / средне / плохо.
    from .seasonality import Season

    season = Season(session, today)
    unit = {"hotel": "Заезды", "seo": "Заявки", "personal": "Заявки", "dental": "Приёмы"}.get(get_settings().business_kind, "Пакеты")  # Андрей 19.12.2026: считаем пакеты
    # 1. брони на 30 дней вперёд — от прогноза: сколько праздников ждём на эти дни и сколько из них обычно
    #    уже записано к сегодняшнему дню (остальные запишутся позже — это нормально)
    end30 = today + timedelta(days=29)
    ahead = _booked_count(session, today, end30)
    held = _booked_count(session, today - timedelta(days=30), today - timedelta(days=1))
    expected = season.expected_on_books(today, end30)
    fc30 = ahead + sum(season.norm(today + timedelta(days=i)) * (1 - season.share(i)) for i in range(30))
    add("bookings_ahead", "Пакеты на 30 дней вперёд", ahead,
        (f"прогноз на 30 дней ~{r0(fc30)}, обычно к этому дню записано ~{r0(expected)}") if expected else "не с чем сравнить",
        _score(ahead / expected) if expected else None,
        scale=max(fc30, ahead) or None, mark=expected or None, mark_label="обычно к этому дню")
    # 2. праздники текущего месяца: прошедшие и брони; полоска — до максимума, который можем принять за месяц
    import calendar

    m1 = today.replace(day=1)
    m2 = today.replace(day=calendar.monthrange(today.year, today.month)[1])
    parties = _booked_count(session, m1, m2)
    exp_m = season.expected_on_books(m1, m2)
    from .seasonality import month_forecast

    fc_m = float(month_forecast(session, today - timedelta(days=1), n_months=1)[0]["forecast"])  # как в блоке «Прогноз»
    cap = float(econ.get("month_capacity") or 135)
    add("parties_month", f"{unit} в {MONTHS_IN[today.month - 1]}", parties,
        (f"прогноз ~{r0(max(fc_m, parties))}, максимум {r0(cap)}" + (f", обычно к этому дню {r0(exp_m)}" if exp_m else "")),
        _score(parties / exp_m) if exp_m else None,
        scale=max(cap, parties), mark=max(fc_m, parties) or None, mark_label="прогноз на месяц")
    # 3. целевые заявки в работе: хватит ли их, чтобы добрать брони на 2 недели вперёд
    # Андрей 21.12.2026: конверсия из целевых, как в «Сводке» панели: ниже 40% — плохо, от 50% — хорошо, шкала до 60%
    conv_bad = float(econ.get("conversion_bad") or 0.40)
    conv_good = float(econ.get("conversion_good") or 0.50)
    conv_top = float(econ.get("conversion_top") or 0.60)
    in_work = qualified_in_work(session, today)
    end14 = today + timedelta(days=13)
    need14 = max(0.0, season.norm_sum(today, end14) - _booked_count(session, today, end14))
    q30, b30 = qualified_conversion(session, today - timedelta(days=30), today - timedelta(days=1))
    conv_use = min(0.8, max(0.2, b30 / q30)) if q30 >= 20 else 0.5  # наша конверсия из целевых, не цель
    need_lw = need14 / conv_use if need14 else 0
    add("in_work", "Целевые в работе", in_work,
        (f"нужно ~{r0(need_lw)}: добрать ~{r0(need14)} броней на 2 недели при конверсии {conv_use * 100:.0f}%") if need14
        else "на 2 недели уже записано по норме",
        _score(in_work / need_lw) if need_lw else (85 if in_work else None),
        scale=max(need_lw * 1.5, in_work) if need_lw else (in_work or None), mark=need_lw or None, mark_label="сколько нужно")
    # 4. конверсия — как в «Сводке» панели. Андрей 13.12: 60% — отлично, ниже 35% — плохо, между — средне
    # Андрей 21.12.2026: как в «Сводке» панели — брони из целевых заявок (общая — мелко, для сравнения)
    n_all, qual, booked_n = lead_funnel(session, *(period or (today - timedelta(days=30), today - timedelta(days=1))))
    conv = booked_n / qual if qual else None
    add("conversion", "Целевая заявка → бронь", conv,
        f"{booked_n} {_plural(booked_n, 'бронь', 'брони', 'броней')} из {qual} целевых" + (f" · из всех заявок {booked_n / n_all * 100:.0f}%" if n_all else ""),
        _band(conv, conv_bad, conv_good, conv_top), scale=conv_top)
    # 5. позиции: сколько запросов на первой странице (топ-10), оба сайта вместе
    cur = sum(r.get("top10") or 0 for r in regions)
    total = sum(r.get("total") or 0 for r in regions)
    prev = sum(r.get("prev_top10") or 0 for r in regions if r.get("prev_top10") is not None)
    has_prev = any(r.get("prev_top10") is not None for r in regions)
    sh = cur / total if total else None
    add("seo", "Запросы в топ-10", cur if total else None,
        (f"из {total} запросов" + (f", на прошлой проверке {prev}" if has_prev else "")) if total else "нет проверок Топвизора",
        _band(sh, 0.35, 0.6, 1.0), scale=total or None, text=f"{cur} из {total}" if total else None)
    # 6–7. Директ — скачет от пары заявок, поэтому вес меньше. Меньше — лучше: полоска до двух целей, риска — цель
    cpl, cpb = totals.get("cpl"), totals.get("cpb")
    cur_sym = get_settings().currency_symbol or "₽"
    for key, label, v, tgt in (("cpb", "Цена пакета Директ", cpb, econ["target_cpb"]), ("cpl", "Цена заявки Директ", cpl, econ["target_cpl"])):
        add(key, label, v, f"цель {tgt:,.0f} {cur_sym} — меньше лучше".replace(",", " "),
            _score(tgt / v) if v else None, True, scale=max(tgt * 2, v or 0), mark=tgt, mark_label="цель")
    for g in gauges:
        g["weight"] = WEIGHTS.get(g["key"], 0)
        g["tone"] = tone_of(g["score"])
        g["by_period"] = g["key"] in PERIOD_GAUGES
    # шкалы выключенных блоков не показываем и не считаем в итог (Андрей 13.12.2026)
    st = get_settings()
    hide = ({"cpl", "cpb"} if not st.module_on("direct") else set()) | \
           ({"seo"} if not st.module_on("topvisor") else set())
    # Андрей 17.12.2026: у SEO-проекта нет броней, праздников и заявок в работе — пока только «Запросы в топ-10»
    seo_only = st.business_kind in SITE_ONLY_KINDS
    if seo_only:
        hide |= {g["key"] for g in gauges if g["key"] not in SEO_GAUGES}
    hide |= KIND_HIDE_GAUGES.get(st.business_kind, set())
    gauges[:] = [g for g in gauges if g["key"] not in hide]

    scored = [(g["score"], g["weight"]) for g in gauges if g["score"] is not None and g["weight"]]
    wsum = sum(w for _, w in scored)
    score = int(round(sum(sc * w for sc, w in scored) / wsum)) if wsum else None
    kind, name = kind_of(score)

    # прогноз броней по неделям и по дням недели
    per_day = {d: int(n) for d, n in season.actual.items() if today <= d <= end30}
    if not per_day:  # нет журнала и истории — по заявкам
        booked = list(rules["leads"]["booked_statuses"])
        rows = session.execute(select(Lead.party_date, func.count()).where(
            Lead.status.in_(booked), Lead.party_date.between(today, end30)).group_by(Lead.party_date)).all()
        per_day = {d: int(n) for d, n in rows}
    weeks = []
    for i in range(0, 30, 7):
        a, b = today + timedelta(days=i), today + timedelta(days=min(i + 6, 29))
        n = sum(v for d, v in per_day.items() if a <= d <= b)
        days = (b - a).days + 1
        norm_w = season.expected_on_books(a, b)
        # меньше трёх ожидаемых броней — слишком мало, чтобы судить о погоде недели
        wk_kind = kind_of(_score(n / norm_w))[0] if norm_w >= 3 else "na"
        weeks.append({"from": a.isoformat(), "to": b.isoformat(), "days": days, "bookings": n,
                      "expected": round(norm_w, 1), "kind": wk_kind})
    if seo_only:  # брони по неделям и дням недели SEO-проекту не нужны
        weeks, per_day = [], {}
    weekdays = [0] * 7
    for d, v in per_day.items():
        weekdays[d.weekday()] += v
    names = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
    return {
        "summary": {"score": score, "kind": kind, "name": name, "bookings_ahead": ahead, "bookings_held": held,
                    "bookings_expected": round(expected, 1),
                    "from": today.isoformat(), "to": (today + timedelta(days=29)).isoformat()},
        "gauges": gauges,
        "weeks": weeks,
        "weekdays": [{"day": names[i], "bookings": weekdays[i]} for i in range(7)],
    }
