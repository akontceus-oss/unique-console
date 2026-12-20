"""Задания по расписанию: утренний сбор и правила, отчёт, офлайн-конверсии, частый сбор заявок."""
from __future__ import annotations

import time
from datetime import date, datetime, timedelta

from sqlalchemy.orm import Session

from .collectors.base import run_collector
from .collectors.bitrix import BitrixCollector
from .collectors.bitrix_chat import BitrixChatCollector
from .collectors.callibri import CallibriCollector
from .collectors.direct import DirectCollector
from .collectors.metrika import MetrikaCollector, check_offline_goal, refresh_upload_statuses, upload_conversions
from .collectors.metrika_logs import MetrikaLogsCollector
from .collectors.topvisor import TopvisorCollector
from .collectors.gsc import GscCollector
from .collectors.mentions import MentionsCollector
from .collectors.ybiz import YbizCollector
from .collectors.weather import WeatherCollector
from .collectors.yclients import YclientsCollector
from .collectors.zayavki import ZayavkiCollector
from .config import get_settings
from .db import session_scope
from .pipeline.merge import rebuild_leads
from .pipeline.normalize import now_local, today_local, yesterday
from .reports.daily import send_report
from .rules.actions import ActionApplier, evaluate_due
from .rules.engine import run_rules

COLLECTORS = {
    "direct": DirectCollector,
    "metrika": MetrikaCollector,
    "metrika_logs": MetrikaLogsCollector,  # визиты по одному — для пути клиента
    "callibri": CallibriCollector,
    "bitrix24": BitrixCollector,
    "bitrix_chat": BitrixChatCollector,
    "topvisor": TopvisorCollector,
    "yclients": YclientsCollector,
    "zayavki": ZayavkiCollector,
    "weather": WeatherCollector,
    "gsc": GscCollector,  # Google Search Console
    "mentions": MentionsCollector,  # упоминания бренда (Google Оповещения)
    "ybiz": YbizCollector,  # карточка в Яндекс Бизнесе (её счётчик Метрики)
}

# Сколько дней назад пересобирать: поздние правки источников (статусы, конверсии) подтягиваются.
# Топвизор проверяет позиции ночью по своему расписанию: утренний сбор берёт и сегодняшнюю проверку,
# иначе она попала бы в пульт только через сутки.
# сборщик → блок «Подключений»: выключенный блок не собирается и не пишет «не настроено» в журнал сборов
COLLECTOR_BLOCK = {"direct": "direct", "metrika": "metrika", "metrika_logs": "metrika", "callibri": "callibri",
                   "bitrix24": "bitrix", "bitrix_chat": "bitrix", "topvisor": "topvisor", "yclients": "yclients",
                   "zayavki": "zayavki", "weather": "weather", "gsc": "gsc", "mentions": "mentions", "ybiz": "ybiz"}
# ночной сбор панели — 200 дней: бронь, сделанную летом на зиму, могут отменить спустя месяцы (Андрей 20.12.2026)
PANEL_FAST_DAYS = 45  # быстрый сбор панели — заявки за 45 дней (статусы и предоплаты меняются у старых заявок)
UP_TO_TODAY = {"topvisor", "weather", "mentions"}
LOOKBACK = {"direct": 3, "metrika": 3, "metrika_logs": 3, "callibri": 3, "bitrix24": 45, "bitrix_chat": 3, "topvisor": 3, "yclients": 60,
            "zayavki": 200, "weather": 10, "gsc": 7, "mentions": 1, "ybiz": 3}


def collect(session: Session | None = None, date_from: date | None = None, date_to: date | None = None,
            only: list[str] | None = None) -> list[dict]:
    """Каждый источник — в своей транзакции: сбой одного не откатывает остальные."""
    date_to = date_to or yesterday()
    out = []
    st = get_settings()
    for name, cls in COLLECTORS.items():
        if only and name not in only:
            continue
        if not st.module_on(COLLECTOR_BLOCK.get(name, name)):
            continue
        d1 = date_from or (date_to - timedelta(days=LOOKBACK[name] - 1))
        d2 = max(date_to, today_local()) if name in UP_TO_TODAY else date_to
        if session is not None:
            run = run_collector(session, cls(), d1, d2)
            session.commit()
        else:
            with session_scope() as s:
                run = run_collector(s, cls(), d1, d2)
        out.append({"collector": name, "status": run.status, "rows": run.rows,
                    "message": (run.message or "").splitlines()[0] if run.message else ""})
    return out


LEAD_SOURCES = ("callibri", "bitrix24", "yclients", "zayavki")
# Частый сбор: только источники заявок, за вчера и сегодня (вчера — чтобы не потерять заявки около полуночи).
FAST_SOURCES = ("callibri", "bitrix24", "bitrix_chat", "yclients", "zayavki")


def sync_sheet() -> dict | None:
    from . import sheets

    if not sheets.configured():
        return None
    try:
        with session_scope() as s:
            return sheets.sync(s)
    except Exception as e:  # таблица — витрина: её сбой не должен ронять сбор
        return {"error": f"{type(e).__name__}: {e}"}


def refresh_offline_status() -> dict:
    """Статусы загрузок офлайн-конверсий и проверка цели. Сбой Метрики не роняет цикл."""
    out = {}
    try:
        with session_scope() as s:
            out["uploads"] = refresh_upload_statuses(s)
    except Exception as e:
        out["uploads"] = {"error": f"{type(e).__name__}: {e}"}
    try:
        with session_scope() as s:
            out["goal"] = check_offline_goal(s)
    except Exception as e:
        out["goal"] = {"error": f"{type(e).__name__}: {e}"}
    return out


def crm_orders(force: bool = False) -> dict:
    """Статусы заявок → Метрика как заказы CRM (раз в час). Сбой Метрики не роняет цикл."""
    st = get_settings()
    if not (st.metrika_token and st.metrika_counter_id):
        return {"skipped": "нет METRIKA_TOKEN или METRIKA_COUNTER_ID"}
    from .collectors.metrika_crm import upload as upload_orders

    try:
        with session_scope() as s:
            return upload_orders(s, force=force)
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}


def leads_sync() -> dict:
    """Каждые LEADS_SYNC_MINUTES минут: свежие обращения → склейка → Google-таблица."""
    today = today_local()
    fast = [n for n in FAST_SOURCES if n != "zayavki"]
    result = {"collect": collect(date_from=today - timedelta(days=1), date_to=today, only=fast)}
    if "zayavki" in FAST_SOURCES:
        # Андрей 15.12.2026: бронь по заявке от 13-го, оплаченная 15-го, не попадала в дашборд до ночного сбора —
        # быстрый сбор брал только заявки за вчера и сегодня. Панель отдаёт заявки по дате создания, поэтому
        # берём заявки за PANEL_FAST_DAYS дней: так видны новые статусы и предоплаты по старым заявкам.
        result["collect"] += collect(date_from=today - timedelta(days=PANEL_FAST_DAYS - 1), date_to=today, only=["zayavki"])
    with session_scope() as s:
        result["leads"] = rebuild_leads(s)
    result["sheet"] = sync_sheet()
    st = get_settings()
    if st.metrika_token and st.metrika_counter_id:
        try:  # только загрузки, по которым Метрика ещё не ответила окончательно, — обычно ни одной
            with session_scope() as s:
                result["conversions_status"] = refresh_upload_statuses(s)
        except Exception as e:
            result["conversions_status"] = {"error": f"{type(e).__name__}: {e}"}
    result["crm_orders"] = crm_orders()
    return result


# Сбор «за сегодня» в течение дня: Метрика и Директ отдают сегодняшние данные с задержкой в минуты.
LIVE_SOURCES = ("metrika", "direct")


def live_sync(name: str) -> dict:
    """Сегодняшние визиты Метрики или статистика Директа — для режима «Сегодня» на дашборде.

    Не подключённый источник пропускается без записи в журнал сборщиков (иначе запись каждые 10 минут).
    Вчерашний день добирает утренний сбор: он пересобирает последние 3 дня.
    """
    cls = COLLECTORS[name]
    if not get_settings().module_on(COLLECTOR_BLOCK.get(name, name)) or not cls().configured():
        return {"collector": name, "status": "off"}
    today = today_local()
    return collect(date_from=today, date_to=today, only=[name])[0]


def daily(day: date | None = None) -> dict:
    """Утренний цикл: сбор → склейка заявок → оценка правок → правила → инструменты Директа → офлайн-конверсии.

    Каждый этап фиксируется отдельно. Если источник заявок (Callibri, Битрикс24) не обновился,
    автоправки не выполняются: без свежих заявок хорошая площадка выглядит как «без заявок».
    """
    day = day or yesterday()
    result = {"collect": collect(date_to=day)}
    failed_leads = [c["collector"] for c in result["collect"] if c["collector"] in LEAD_SOURCES and c["status"] == "error"]
    with session_scope() as s:
        result["leads"] = rebuild_leads(s)
    with session_scope() as s:
        result["evaluated"] = len(evaluate_due(s, today=day + timedelta(days=1)))
    with session_scope() as s:
        hold = f"Не обновились заявки из: {', '.join(failed_leads)}" if failed_leads else ""
        result["rules"] = run_rules(s, ActionApplier(s), day=day, allow_auto=not failed_leads, hold_reason=hold)
    with session_scope() as s:
        from .direct.service import daily_tools

        result["direct_tools"] = daily_tools(s, day)
    st = get_settings()
    if st.metrika_token and st.metrika_counter_id:
        try:
            with session_scope() as s:
                result["conversions"] = upload_conversions(s)
        except Exception as e:
            result["conversions"] = {"error": f"{type(e).__name__}: {e}"}
        # Что Метрика ответила по вчерашним загрузкам и есть ли в счётчике цель для броней — для карточки на дашборде.
        result["conversions_status"] = refresh_offline_status()
    result["crm_orders"] = crm_orders()
    result["sheet"] = sync_sheet()
    return result


def report(day: date | None = None) -> dict:
    with session_scope() as s:
        log = send_report(s, day)
        return {"delivered": log.delivered, "error": log.error, "chars": len(log.text)}


# ------------------------------------------------------------ планировщик ---
def _next_run(hhmm: str, now: datetime) -> datetime:
    h, m = (int(x) for x in hhmm.split(":"))
    run = now.replace(hour=h, minute=m, second=0, microsecond=0)
    return run if run > now else run + timedelta(days=1)


def _ran_today(name: str) -> bool:
    """Было ли задание сегодня: сбор — по журналу сборщиков, отчёт — по журналу отчётов."""
    from sqlalchemy import select

    from .models import CollectorRun, ReportLog

    start = datetime.combine(today_local(), datetime.min.time())
    with session_scope() as s:
        if name == "daily":  # утренний цикл узнаём по сбору Директа до вчера (при пустом токене — «skipped»);
            # сбор «за сегодня» в течение дня (date_to = сегодня) утренним не считается
            return s.scalar(select(CollectorRun.id).where(CollectorRun.started_at >= start,
                                                         CollectorRun.collector == "direct",
                                                         CollectorRun.date_to < today_local()).limit(1)) is not None
        return s.scalar(select(ReportLog.id).where(ReportLog.sent_at >= start).limit(1)) is not None


def _stamp() -> str:
    """Время для журнала. Не через now_local(): с неверным часовым поясом проекта она сама падает."""
    try:
        return f"{now_local():%Y-%m-%d %H:%M}"
    except Exception:
        return f"{datetime.now():%Y-%m-%d %H:%M} (UTC?)"


def _run(name: str) -> None:
    from .projects import current_slug

    who = current_slug() or "—"
    try:
        jobs = {"daily": daily, "report": report, "leads": leads_sync}
        jobs.update({f"live:{n}": (lambda n=n: live_sync(n)) for n in LIVE_SOURCES})
        res = jobs[name]()
        print(f"{_stamp()} [{who}] {name}: {res}", flush=True)
    except Exception as e:  # планировщик не должен падать из-за одной ошибки
        print(f"{_stamp()} [{who}] {name} упал: {type(e).__name__}: {e}", flush=True)


def _project_slugs() -> list[str | None]:
    """Активные проекты (архивные не собираются и не шлют отчёты); если проектов нет совсем —
    общая база из .env (как до появления проектов)."""
    from .projects import list_projects

    active = [p.slug for p in list_projects()]
    return active if active or list_projects(archived=None) else [None]


def _purge_archive() -> None:
    from .projects import ARCHIVE_DAYS, purge_expired

    try:
        for slug in purge_expired():
            print(f"{_stamp()} проект {slug} удалён: {ARCHIVE_DAYS} дней в архиве", flush=True)
    except Exception as e:
        print(f"{_stamp()} удаление архивных проектов упало: {type(e).__name__}: {e}", flush=True)


def _tick(slug: str | None, last_leads: dict) -> None:  # last_leads: и время сбора заявок, и попытки за день
    """Один проход планировщика по проекту: что пора и ещё не сделано сегодня — делаем."""
    s = get_settings()
    now = now_local()
    for name, hhmm in (("daily", s.collect_time), ("report", s.report_time)):
        h, m = (int(x) for x in hhmm.split(":"))
        key = (slug, name)
        if last_leads.get(key) == now.date():  # уже пробовали сегодня: при ошибке не повторяем каждые 30 секунд
            continue
        if now >= now.replace(hour=h, minute=m, second=0, microsecond=0) and not _ran_today(name):
            last_leads[key] = now.date()
            _run(name)
    every = timedelta(minutes=s.leads_sync_minutes) if s.leads_sync_minutes > 0 else None
    if every and (slug not in last_leads or now - last_leads[slug] >= every):
        last_leads[slug] = now
        _run("leads")
    for src, minutes in (("metrika", s.live_metrika_minutes), ("direct", s.live_direct_minutes)):
        key = (slug, "live:" + src)
        if minutes > 0 and (key not in last_leads or now - last_leads[key] >= timedelta(minutes=minutes)):
            last_leads[key] = now
            _run("live:" + src)


def scheduler_loop(poll_seconds: int = 30) -> None:
    """Планировщик для docker-compose: по каждому проекту сбор в COLLECT_TIME и отчёт в REPORT_TIME
    (время проекта), свежие заявки и Google-таблица — каждые LEADS_SYNC_MINUTES минут.

    Пропущенное за сегодня (сервер был выключен) выполняется при первом проходе. Новые проекты
    из кабинета подхватываются без перезапуска.
    """
    from .projects import reset_current, set_current

    print(f"Планировщик запущен, проверка каждые {poll_seconds} с", flush=True)
    last_leads: dict = {}
    last_purge = 0.0
    while True:
        if time.monotonic() - last_purge >= 3600:  # архив проверяем раз в час
            last_purge = time.monotonic()
            _purge_archive()
        for slug in _project_slugs():
            token = set_current(slug)
            try:
                from .db import create_all

                create_all()
                _tick(slug, last_leads)
            except Exception as e:  # один проект не должен останавливать остальные
                print(f"{_stamp()} проект {slug}: {type(e).__name__}: {e}", flush=True)
            finally:
                reset_current(token)
        time.sleep(poll_seconds)


def is_today(d: date) -> bool:
    return d == today_local()
