"""Сезонность праздников (Андрей 13.12.2026): сколько праздников «нормально» для каждого дня.

Почему не просто «100 в месяц»: в новогодние и школьные каникулы одноклассники разъезжаются, собрать
день рождения трудно — праздников заметно меньше, и это не провал. Поэтому норма дня берётся из истории:

    норма(день) = праздники в окне ±3 дня вокруг того же дня год назад (сдвиг на 364 дня — тот же день недели)
                  × тренд; прошлый год — вес 0,7, позапрошлый — 0,3 (со своим трендом), старше не берём,

    тренд = праздники за последние 91 день / за те же 91 день год (два) назад (от 0,7 до 1,5).

Так каникулы, майские, 8 Марта, лето и выходные учитываются сами — они повторяются из года в год. Если года
назад данных нет, норма — средний день за последние 4 недели того же дня недели.

Срок записи: доля праздников, которые к сегодняшнему дню уже записаны у дня через k дней, — по истории YCLIENTS
(день праздника × день продажи) и журналу панели. С ней считается, сколько броней «должно быть» на будущие дни.

Каникулы и праздники (SPECIAL) — подписи для календаря и объяснения просадок; на норму они не влияют напрямую.
"""
from __future__ import annotations

import calendar
from collections import Counter
from datetime import date, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from .bookings_by_day import party_pairs

# Каникулы московских школ (модульная система ДОНМ — большинство школ Москвы) и праздники.
# 2026/27 сверено 13.12.2026: Минпросвещения — зимние 31.12.2026–10.01.2027 (модульные школы Москвы — с 30.12);
# модули: 5–11.10, 16–22.11, 15–21.02.2027, 5–11.04.2027, лето с 26.05. Школа вправе сдвинуть на 1–2 дня.
# К неделе каникул прибавлены выходные перед ней. 2024/25 и 2025/26 — ориентир.
SPECIAL: list[tuple[str, str, str, str]] = [
    # (с, по, название, вид) — вид: school (каникулы), new_year, holiday (праздники и длинные выходные), summer
    ("2024-05-27", "2024-08-31", "Летние каникулы", "summer"),
    ("2024-10-05", "2024-10-13", "Осенние каникулы (1)", "school"),
    ("2024-11-02", "2024-11-04", "День народного единства", "holiday"),
    ("2024-11-16", "2024-11-24", "Осенние каникулы (2)", "school"),
    ("2024-12-29", "2025-01-08", "Новогодние каникулы", "new_year"),
    ("2025-02-22", "2025-03-02", "Зимние каникулы", "school"),
    ("2025-03-08", "2025-03-09", "8 Марта", "holiday"),
    ("2025-04-05", "2025-04-13", "Весенние каникулы", "school"),
    ("2025-05-01", "2025-05-11", "Майские праздники", "holiday"),
    ("2025-05-27", "2025-08-31", "Летние каникулы", "summer"),
    ("2025-10-04", "2025-10-12", "Осенние каникулы (1)", "school"),
    ("2025-11-01", "2025-11-04", "День народного единства", "holiday"),
    ("2025-11-15", "2025-11-23", "Осенние каникулы (2)", "school"),
    ("2025-12-31", "2026-01-11", "Новогодние каникулы", "new_year"),
    ("2026-02-21", "2026-03-01", "Зимние каникулы", "school"),
    ("2026-03-07", "2026-03-09", "8 Марта", "holiday"),
    ("2026-04-04", "2026-04-12", "Весенние каникулы", "school"),
    ("2026-05-01", "2026-05-11", "Майские праздники", "holiday"),
    ("2026-05-27", "2026-08-31", "Летние каникулы", "summer"),
    ("2026-10-03", "2026-10-11", "Осенние каникулы (1)", "school"),
    ("2026-10-31", "2026-11-04", "День народного единства", "holiday"),
    ("2026-11-14", "2026-11-22", "Осенние каникулы (2)", "school"),
    ("2026-12-30", "2027-01-10", "Новогодние каникулы", "new_year"),
    ("2027-02-13", "2027-02-21", "Зимние каникулы", "school"),
    ("2027-02-21", "2027-02-23", "23 Февраля", "holiday"),
    ("2027-03-06", "2027-03-08", "8 Марта", "holiday"),
    ("2027-04-03", "2027-04-11", "Весенние каникулы", "school"),
    ("2027-05-01", "2027-05-09", "Майские праздники", "holiday"),
    ("2027-05-26", "2027-08-31", "Летние каникулы", "summer"),
]


def special_periods() -> list[dict]:
    return [{"from": a, "to": b, "name": n, "kind": k} for a, b, n, k in SPECIAL]


def special_of(d: date) -> dict | None:
    iso = d.isoformat()
    for a, b, n, k in SPECIAL:
        if a <= iso <= b:
            return {"from": a, "to": b, "name": n, "kind": k}
    return None


class Season:
    """Факт и норма праздников по дням + доля «уже записано» по сроку до праздника."""

    def __init__(self, session: Session, today: date):
        self.today = today
        self.actual: Counter = Counter()   # праздники по дню праздника (прошедшие и записанные) — как на графике
        leads: list[int] = []               # за сколько дней до праздника продали
        for p, s, n in party_pairs(session):
            if s > today:
                continue
            self.actual[p] += n
            if p < today and s <= p:
                leads += [(p - s).days] * n
        self.first = min(self.actual) if self.actual else None
        recent = [t for t in leads[-2000:]]
        self._lead = sorted(recent)
        self._n = len(recent)
        self._trends = {n: self._trend(n) for n in self.YEAR_WEIGHTS}
        self.trend = self._trends[1]

    # --- доля праздников, которые к сегодня уже записаны у дня через k дней
    def share(self, k: int) -> float:
        if k <= 0:
            return 1.0
        if self._n < 30:
            return 1.0
        import bisect
        return max(0.03, (self._n - bisect.bisect_left(self._lead, k)) / self._n)

    def _sum(self, d1: date, d2: date) -> int:
        return sum(v for d, v in self.actual.items() if d1 <= d <= d2)

    def _trend(self, years: int = 1) -> float:
        """Во сколько раз последние 91 день больше тех же дней `years` лет назад (наша тенденция)."""
        end = self.today - timedelta(days=1)
        start = end - timedelta(days=90)
        back = timedelta(days=364 * years)
        if not self.first or start - back < self.first:
            return 1.0
        cur, prev = self._sum(start, end), self._sum(start - back, end - back)
        return max(0.7, min(1.5, cur / prev)) if prev else 1.0

    def _covered(self, d: date) -> bool:
        return bool(self.first) and self.first <= d < self.today

    # Прошлый год важнее позапрошлого; третий год назад не берём (Андрей 13.12.2026: прогноз на лето выходил
    # заниженным — в среднее попадало лето 2024, когда парк только открылся и праздников почти не было).
    YEAR_WEIGHTS = {1: 0.7, 2: 0.3}

    def norm(self, d: date) -> float:
        """Сколько праздников ждём в этот день: сезон прошлых лет (те же дни, тот же день недели) × наша тенденция.
        Каждый год приводится к сегодняшнему уровню своим коэффициентом роста."""
        total = wsum = 0.0
        for years, w in self.YEAR_WEIGHTS.items():
            back = d - timedelta(days=364 * years)
            a, b = back - timedelta(days=3), back + timedelta(days=3)
            if self._covered(a) and self._covered(b):
                total += w * self._sum(a, b) / 7 * self._trends[years]
                wsum += w
        if wsum:
            return total / wsum
        # нет прошлого года — средний такой же день недели за последние 4 недели
        same = [self.today - timedelta(days=i) for i in range(1, 29) if (self.today - timedelta(days=i)).weekday() == d.weekday()]
        return sum(self.actual.get(x, 0) for x in same) / len(same) if same else 0.0

    def expected_on_books(self, d1: date, d2: date) -> float:
        """Сколько праздников с d1 по d2 обычно уже записано к сегодняшнему дню (прошедшие дни — полностью)."""
        out = 0.0
        d = d1
        while d <= d2:
            out += self.norm(d) * self.share((d - self.today).days)
            d += timedelta(days=1)
        return out

    def norm_sum(self, d1: date, d2: date) -> float:
        out, d = 0.0, d1
        while d <= d2:
            out += self.norm(d)
            d += timedelta(days=1)
        return out


def forecast(session: Session, today: date, weeks: int = 26) -> dict:
    """Прогноз праздников по неделям на полгода: норма (сезон × тренд), уже записано, год назад.
    Пики и просадки — недели заметно выше или ниже средней недели прогноза."""
    s = Season(session, today)
    start = today - timedelta(days=today.weekday())  # понедельник текущей недели
    rows = []
    for i in range(weeks):
        a = start + timedelta(days=7 * i)
        b = a + timedelta(days=6)
        rows.append({"from": a.isoformat(), "to": b.isoformat(),
                     "forecast": round(s.norm_sum(a, b), 1),
                     "booked": s._sum(a, b),
                     "year_ago": s._sum(a - timedelta(days=364), b - timedelta(days=364)) if s._covered(a - timedelta(days=364)) else None,
                     "special": [p["name"] for p in special_periods() if p["from"] <= b.isoformat() and p["to"] >= a.isoformat()]})
    vals = [r["forecast"] for r in rows if r["forecast"]]
    avg = sum(vals) / len(vals) if vals else 0
    for r in rows:
        r["mark"] = "peak" if avg and r["forecast"] >= avg * 1.2 else "dip" if avg and r["forecast"] <= avg * 0.75 else ""
    # месяцы (Андрей 13.12.2026: прогноз нужен по месяцам): текущий и 11 следующих.
    # прогноз = что уже прошло + по каждому будущему дню: уже записано + ещё допишут (норма дня × доля, которая
    # обычно записывается позже, чем за столько дней). Поэтому прогноз не бывает меньше записанного.
    months = []
    for k in range(12):
        y, m = today.year + (today.month - 1 + k) // 12, (today.month - 1 + k) % 12 + 1
        m1, m2 = date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])
        f, d = 0.0, m1
        while d <= m2:
            f += s.actual.get(d, 0)
            if d >= today:
                f += s.norm(d) * (1 - s.share((d - today).days))
            d += timedelta(days=1)
        ya1, ya2 = date(y - 1, m, 1), date(y - 1, m, calendar.monthrange(y - 1, m)[1])
        months.append({"year": y, "month": m, "current": k == 0,
                       "forecast": round(f), "booked": s._sum(m1, m2), "norm": round(s.norm_sum(m1, m2)),
                       "year_ago": s._sum(ya1, ya2) if s.first and s.first <= ya1 else None,
                       "special": [p["name"] for p in special_periods() if p["from"] <= m2.isoformat() and p["to"] >= m1.isoformat()]})
    return {"weeks": rows, "months": months, "trend": round(s.trend, 2), "avg_week": round(avg, 1),
            "special": special_periods(), "history_from": s.first.isoformat() if s.first else None}
