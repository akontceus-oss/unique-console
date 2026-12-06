"""Путь клиента: первое, второе, третье касание до заявки (сквозная аналитика по касаниям).

Как собирается путь заявки (Андрей, 06.12.2026: «исходная картина — первое, второе, третье касание»):
1. ClientID Метрики клиента — из обращений заявки (форма сайта через панель, звонок Callibri) и из всех
   других обращений с тем же телефоном: клиент мог оставлять заявки с разных браузеров.
2. Визиты этих ClientID из Logs API (MetrikaVisit) за LOOKBACK_DAYS до заявки — каждый со своим источником:
   Директ, Яндекс Поиск, Карты, 2ГИС, прямой заход…
3. Звонки и формы Callibri в момент заявки — касание со своим каналом (статичный номер в 2ГИС виден,
   даже когда визита на сайт не было).
4. Что клиент сказал менеджеру («Как узнали»), если это то, чего Метрика не видит: друзья, уже знают нас,
   Комсомольская правда, Time Out — ставится первым касанием с пометкой «со слов».
Подряд идущие касания одного канала считаются одним (три визита из Директа подряд — одно касание
«Яндекс Директ», в нём видно число визитов). Внутренние переходы не считаются.
Если ни визитов, ни звонков нет — путь из одного касания: источник заявки (UTM, колтрекинг или тег).
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import load_rules
from ..models import Lead, MetrikaVisit, Touch
from . import channels as C
from .normalize import mask_phone

LOOKBACK_DAYS = 90             # сколько дней до заявки смотрим визиты
AFTER_LEAD = timedelta(minutes=10)   # визит, в котором отправили форму, может начаться чуть позже отметки заявки
MAX_STEPS = 12                 # длиннее пути не храним: хвост сворачивается в «ещё N»

# Каналы касаний: ключ → название. Порядок — порядок строк в таблице.
STEPS = [
    ("direct", "Яндекс Директ"), ("search_yandex", "Яндекс Поиск"), ("search_google", "Google Поиск"),
    ("search", "Поиск, другой"), ("maps", "Яндекс Карты"), ("gis", "2ГИС"), ("instagram", "Instagram"),
    ("vk", "ВКонтакте"), ("ozon", "Ozon"), ("kp", "Комсомольская правда"), ("timeout", "Time Out"),
    ("other_ads", "Другая реклама"), ("social", "Соцсети и мессенджеры"), ("referral", "Переход с другого сайта"),
    ("recommend", "Рекомендации Яндекса"), ("email", "Рассылка"), ("friends", "Были у друзей"),
    ("returning", "Уже знают нас"), ("direct_entry", "Прямой заход"), ("other", "Другое"), ("none", "Без источника"),
]
STEP_NAMES = dict(STEPS)
# Чего Метрика не видит — берём со слов клиента и ставим первым касанием
OFFLINE = {"friends", "returning", "kp", "timeout"}
_FROM_CHANNEL = {C.DIRECT: "direct", C.MAPS: "maps", C.GIS: "gis", C.INSTAGRAM: "instagram", C.VK: "vk", C.OZON: "ozon",
                 C.FRIENDS: "friends", C.RETURNING: "returning", C.SITE: "direct_entry", C.OTHER_ADS: "other_ads",
                 C.OTHER: "other", C.NONE: "none", C.SEARCH: "search"}


def _refine(key: str, texts: list[str]) -> str:
    """«Поиск» → Яндекс или Google, «Другая реклама» → КП или Time Out — по словам в метке, канале, теге."""
    if key not in ("search", "other_ads", "other"):
        return key
    found = [k for k in (C.tile_from_text(t) for t in texts if t) if k]
    if key == "search":
        return next((k for k in found if k.startswith("search_")), "search")
    return next((k for k in found if k in ("kp", "timeout")), key)


def channel_key(channel: str, texts: list[str] | None = None) -> str:
    """Источник консоли (channels.CHANNELS) → ключ касания."""
    return _refine(_FROM_CHANNEL.get(channel, "other"), texts or [])


def visit_key(v) -> str | None:
    """Визит Метрики → ключ касания; None — внутренний переход (не касание)."""
    src = (v.traffic_source or "").lower()
    if src == "internal":
        return None
    ref = (v.referer or "").lower()
    low = " ".join([v.referal_source or "", v.social_network or "", v.adv_engine or "", ref]).lower()
    by_utm = C.from_utm(v.utm_source, v.utm_medium)
    if by_utm and by_utm != C.OTHER:
        return channel_key(by_utm, [v.utm_source, v.search_engine, v.referal_source])
    if "maps" in low or "/maps" in ref or "карты" in low:
        return "maps"
    tile = C.traffic_tile(src, v.search_engine or "", v.social_network or "", " ".join([v.referal_source or "", v.adv_engine or ""]),
                          v.utm_source or "")
    if tile:
        return tile
    if src == "ad":
        return "direct" if ("direct" in low or "ya_" in low) else "other_ads"
    if src == "organic":
        return "search"
    if src in ("social", "messenger"):
        return "social"
    if src == "referral":
        return "referral"
    if src == "recommend":
        return "recommend"
    if src == "email":
        return "email"
    if by_utm == C.OTHER:
        return "other"
    return "direct_entry"   # direct, saved, undefined, пусто


@dataclass
class Step:
    key: str
    at: datetime
    kind: str            # visit | call | form | chat | tag | lead
    visits: int = 0
    note: str = ""

    @property
    def name(self) -> str:
        n = STEP_NAMES.get(self.key, self.key)
        return n + (" (со слов)" if self.kind == "tag" else " (звонок)" if self.kind == "call" and not self.visits else "")


@dataclass
class Path:
    lead: Lead
    steps: list[Step] = field(default_factory=list)
    client_ids: set[str] = field(default_factory=set)
    visits: int = 0
    from_metrika: bool = False   # путь построен по визитам, а не только по источнику заявки


def _collapse(steps: list[Step]) -> list[Step]:
    out: list[Step] = []
    for s in sorted(steps, key=lambda x: x.at):
        if out and out[-1].key == s.key:   # звонок по номеру Директа после визита из Директа — то же касание
            out[-1].visits += s.visits
            continue
        out.append(s)
    return out


def _panel_tag(touches: list[Touch]) -> str | None:
    for t in touches:
        if t.system == "zayavki":
            ex = t.extra or {}
            for v in (ex.get("tag"), ex.get("tag_group")):
                ch = C.from_words(v)
                if ch:
                    return channel_key(ch, [v])
    return None


def _ids_of(touches) -> set[str]:
    out = set()
    for t in touches:
        if t.ym_client_id:
            out.add(str(t.ym_client_id))
        ex = t.extra or {}
        out.update(str(c) for c in ex.get("ym_client_ids") or [])
        out.update(str(m.get("ym_client_id")) for m in ex.get("merges") or [] if m.get("ym_client_id"))
    return {c for c in out if c and c != "None"}


def build_paths(session: Session, d1: date, d2: date) -> list[Path]:
    """Пути заявок, пришедших в d1…d2 (как в остальных отчётах: по первому обращению)."""
    start, end = datetime.combine(d1, datetime.min.time()), datetime.combine(d2 + timedelta(days=1), datetime.min.time())
    leads = session.scalars(select(Lead).where(Lead.first_touch_at >= start, Lead.first_touch_at < end)
                            .order_by(Lead.first_touch_at)).all()
    if not leads:
        return []
    ids = [l.id for l in leads]
    by_lead: dict[int, list[Touch]] = defaultdict(list)
    for i in range(0, len(ids), 500):
        for t in session.scalars(select(Touch).where(Touch.lead_id.in_(ids[i:i + 500])).order_by(Touch.created_at)):
            by_lead[t.lead_id].append(t)
    # ClientID всех обращений с теми же телефонами — клиент мог писать с другого браузера раньше
    phones = list({l.phone for l in leads if l.phone})
    by_phone: dict[str, set[str]] = defaultdict(set)
    for i in range(0, len(phones), 500):
        rows = session.scalars(select(Touch).where(Touch.phone.in_(phones[i:i + 500]))).all()
        for t in rows:
            by_phone[t.phone] |= _ids_of([t])

    paths = [Path(lead=l, client_ids=_ids_of(by_lead.get(l.id, [])) | by_phone.get(l.phone or "", set())) for l in leads]
    all_ids = sorted({c for p in paths for c in p.client_ids})
    visits: dict[str, list[MetrikaVisit]] = defaultdict(list)
    if all_ids:
        since = start - timedelta(days=LOOKBACK_DAYS)
        for i in range(0, len(all_ids), 500):
            for v in session.scalars(select(MetrikaVisit).where(MetrikaVisit.client_id.in_(all_ids[i:i + 500]),
                                                                MetrikaVisit.started_at >= since,
                                                                MetrikaVisit.started_at < end + AFTER_LEAD)):
                visits[v.client_id].append(v)

    for p in paths:
        lead, touches = p.lead, by_lead.get(p.lead.id, [])
        moment = lead.first_touch_at
        steps: list[Step] = []
        seen_visits = set()
        for cid in p.client_ids:
            for v in visits.get(cid, []):
                if not (moment - timedelta(days=LOOKBACK_DAYS) <= v.started_at <= moment + AFTER_LEAD):
                    continue
                if (v.counter_id, v.visit_id) in seen_visits:
                    continue
                seen_visits.add((v.counter_id, v.visit_id))
                key = visit_key(v)
                if key:
                    steps.append(Step(key=key, at=v.started_at, kind="visit", visits=1, note=v.site or ""))
        p.visits = len(seen_visits)
        p.from_metrika = bool(steps)
        # звонки и формы колтрекинга в момент заявки: канал номера (статичный номер 2ГИС виден и без визита)
        for t in touches:
            if t.system != "callibri" or t.created_at > moment + AFTER_LEAD:
                continue
            ch, _ = C.classify([t])
            if ch in (C.NONE, C.OTHER):
                continue
            steps.append(Step(key=channel_key(ch, [C.callibri_channel(t.extra), t.utm_source]), at=t.created_at,
                              kind=t.source if t.source in ("call", "form", "chat") else "call"))
        tag = _panel_tag(touches)
        steps = _collapse(steps)
        if tag in OFFLINE and all(s.key != tag for s in steps):
            first_at = steps[0].at if steps else moment
            steps.insert(0, Step(key=tag, at=first_at - timedelta(seconds=1), kind="tag"))
        if not steps:   # ни визитов, ни колтрекинга: путь из одного касания — источник заявки
            key = channel_key(lead.source_channel or C.NONE, [lead.utm_source or ""] + ([lead.source_detail] if lead.source_detail else []))
            if lead.source_detail and lead.source_detail.startswith("search_"):
                key = lead.source_detail
            steps = [Step(key=key, at=moment, kind="tag" if lead.source_method == C.METHOD_TAG else "lead")]
        p.steps = steps[:MAX_STEPS] if len(steps) <= MAX_STEPS else steps[:MAX_STEPS - 1] + [steps[-1]]
    return paths


# ------------------------------------------------------------ отчёты ---
def _booked_statuses() -> set[str]:
    return set(load_rules()["leads"]["booked_statuses"])


STATUS_RU = {"new": "Новая", "in_progress": "В работе", "booked": "Бронь", "prepaid": "Предоплата", "done": "Праздник прошёл",
             "lost": "Отказ", "spam": "Спам"}


def report(session: Session, d1: date, d2: date, limit: int = 500) -> dict[str, list[dict]]:
    """Наборы для вкладки «Путь клиента»: сводка, каналы по номеру касания, частые пути, заявки."""
    booked = _booked_statuses()
    paths = [p for p in build_paths(session, d1, d2) if p.lead.status != "spam"]
    n = len(paths)
    nb = sum(p.lead.status in booked for p in paths)
    with_id = sum(bool(p.client_ids) for p in paths)
    with_visits = sum(p.from_metrika for p in paths)
    multi = sum(len(p.steps) > 1 for p in paths)
    summary = [{
        "leads": n, "bookings": nb,
        "with_client_id": with_id, "with_visits": with_visits, "multi_touch": multi,
        "visits_share": round(with_visits / n, 4) if n else None,
        "multi_share": round(multi / n, 4) if n else None,
        "avg_steps": round(sum(len(p.steps) for p in paths) / n, 2) if n else None,
        "avg_days": _avg_days(paths),
        "bookings_multi": sum(len(p.steps) > 1 and p.lead.status in booked for p in paths),
    }]

    # каналы × номер касания: в скольких заявках (бронях) канал был первым, вторым, третьим, последним, вообще в пути
    rows: dict[str, dict] = {}
    def row(key: str) -> dict:
        return rows.setdefault(key, {"key": key, "source": STEP_NAMES.get(key, key), **{f"{p}_{m}": 0 for p in
                               ("t1", "t2", "t3", "last", "any", "only") for m in ("leads", "bookings")}})
    for p in paths:
        b = int(p.lead.status in booked)
        keys = [s.key for s in p.steps]
        for pos, k in enumerate(keys[:3], start=1):
            r = row(k)
            r[f"t{pos}_leads"] += 1
            r[f"t{pos}_bookings"] += b
        r = row(keys[-1])
        r["last_leads"] += 1
        r["last_bookings"] += b
        for k in set(keys):
            r = row(k)
            r["any_leads"] += 1
            r["any_bookings"] += b
        if len(set(keys)) == 1:
            r = row(keys[0])
            r["only_leads"] += 1
            r["only_bookings"] += b
    order = {k: i for i, (k, _) in enumerate(STEPS)}
    sources = sorted(rows.values(), key=lambda r: (-r["any_leads"], -r["t1_leads"], order.get(r["key"], 99)))
    for r in sources:
        r["any_conversion"] = round(r["any_bookings"] / r["any_leads"], 4) if r["any_leads"] else None

    # частые пути: «Яндекс Поиск → Яндекс Директ»
    combos: Counter = Counter()
    combo_b: Counter = Counter()
    for p in paths:
        label = " → ".join(STEP_NAMES.get(s.key, s.key) for s in p.steps[:4]) + (" → …" if len(p.steps) > 4 else "")
        combos[label] += 1
        combo_b[label] += int(p.lead.status in booked)
    top = [{"path": k, "leads": v, "bookings": combo_b[k], "steps": k.count("→") + 1} for k, v in combos.most_common(20)]

    leads = []
    for p in sorted(paths, key=lambda x: x.lead.first_touch_at, reverse=True)[:limit]:
        names = [s.name for s in p.steps]
        leads.append({
            "id": p.lead.id,
            "created_at": p.lead.first_touch_at.strftime("%Y-%m-%d %H:%M"),
            "phone": mask_phone(p.lead.phone),
            "touch1": names[0] if names else "",
            "touch2": names[1] if len(names) > 1 else "",
            "touch3": names[2] if len(names) > 2 else "",
            "last": names[-1] if len(names) > 3 else "",
            "steps": len(names),
            "path": " → ".join(names),
            "visits": p.visits,
            "days": (p.lead.first_touch_at - p.steps[0].at).days if p.steps else 0,
            "status": STATUS_RU.get(p.lead.status, p.lead.status),
            "status_code": p.lead.status,
            "amount": float(p.lead.amount or 0),
            "basis": "визиты Метрики" if p.from_metrika else ("со слов клиента" if p.steps and p.steps[0].kind == "tag" else "источник заявки"),
        })
    return {"journey_summary": summary, "journey_sources": sources, "journey_paths": top, "journey_leads": leads}


def _avg_days(paths: list[Path]) -> float | None:
    """Сколько дней в среднем от первого касания до заявки — только у путей больше чем из одного касания."""
    days = [(p.lead.first_touch_at - p.steps[0].at).total_seconds() / 86400 for p in paths if len(p.steps) > 1]
    return round(sum(days) / len(days), 1) if days else None
