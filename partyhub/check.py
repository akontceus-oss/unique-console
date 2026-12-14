"""Проверка ключей: `python -m partyhub check`. Каждый источник делает один лёгкий запрос и ничего не пишет в базу."""
from __future__ import annotations

from datetime import timedelta

from .config import get_settings
from .pipeline.normalize import today_local, yesterday


def _metrika() -> str:
    from .collectors.metrika import MetrikaClient

    s = get_settings()
    if not (s.metrika_token and s.metrika_counter_id):
        return "skip:нет METRIKA_TOKEN или METRIKA_COUNTER_ID"
    rows = MetrikaClient(s.metrika_token, s.metrika_counter_id).stat(yesterday(), yesterday(), ["ym:s:UTMSource"], ["ym:s:visits"])
    goal = "" if s.metrika_goal_id else "; METRIKA_GOAL_ID не задан — брони не уйдут в Метрику"
    goals = f"; целей в консоли: {len(s.site_goal_ids)}"
    return f"ok:вчера {sum(int(float(r['metrics'][0] or 0)) for r in rows)} визитов{goals}{goal}"


def _metrika_crm() -> str:
    from .collectors import metrika_crm

    s = get_settings()
    if not (s.metrika_token and s.metrika_counter_id):
        return "skip:нет METRIKA_TOKEN или METRIKA_COUNTER_ID"
    res = metrika_crm.check()
    if not res["qualified_goal"]:
        return "error:нет цели qualified_lead (создать: python -m partyhub metrika-crm setup-goals)"
    crm = f"цели CRM: {', '.join(res['crm_goals'])}" if res["crm_goals"] else "целей CRM ещё нет — появятся после первой загрузки"
    return f"ok:цель «Квалифицированная заявка» есть; {crm}"


def _callibri() -> str:
    from .collectors.callibri import CallibriClient, parse_statistics

    s = get_settings()
    if not (s.callibri_email and s.callibri_token and s.callibri_site_id):
        return "skip:нет CALLIBRI_EMAIL, CALLIBRI_TOKEN или CALLIBRI_SITE_ID"
    d = yesterday()
    payloads = CallibriClient(s.callibri_email, s.callibri_token).statistics(s.callibri_site_id, d - timedelta(days=6), d)
    touches = [t for p in payloads for t in parse_statistics(p)]
    with_utm = sum(1 for t in touches if t.utm_source)
    return f"ok:за 7 дней {len(touches)} обращений, с UTM-метками {with_utm}"


def _bitrix() -> str:
    from .collectors.bitrix import BitrixClient

    s = get_settings()
    if not s.bitrix_webhook_url:
        return "skip:нет BITRIX_WEBHOOK_URL"
    c = BitrixClient(s.bitrix_webhook_url)
    who = c.call("profile", {}).get("result") or {}
    total = c.call("crm.lead.list", {"select": ["ID"], "order": {"ID": "DESC"}}).get("total")
    return f"ok:вебхук от {who.get('NAME', '')} {who.get('LAST_NAME', '')}".rstrip() + f", лидов в CRM {total}"


def _bitrix_chat() -> str:
    from .collectors.bitrix import BitrixClient
    from .collectors.bitrix_chat import dialog_id

    s = get_settings()
    if not s.bitrix_chat_id:
        return "skip:нет BITRIX_CHAT_ID (список чатов: python -m partyhub bitrix-chats)"
    res = BitrixClient(s.bitrix_webhook_url).call("im.dialog.messages.get", {"DIALOG_ID": dialog_id(s.bitrix_chat_id), "LIMIT": 5})
    n = len((res.get("result") or {}).get("messages") or [])
    return f"ok:чат читается, последних сообщений получено {n}"


def _telegram() -> str:
    from .reports.telegram import Telegram

    s = get_settings()
    if not s.telegram_bot_token:
        return "skip:нет TELEGRAM_BOT_TOKEN"
    tg = Telegram()
    me = tg.call("getMe", {})
    parts = [f"бот @{me.get('username')}"]
    if not me.get("can_read_all_group_messages"):
        parts.append("режим приватности включён — в группе бот увидит только команды и ответы ему (@BotFather → /setprivacy → Disable)")
    if s.telegram_leads_chat_id:
        chat = tg.call("getChat", {"chat_id": s.telegram_leads_chat_id})
        parts.append(f"чат заявок «{chat.get('title') or chat.get('username')}»")
    else:
        parts.append("TELEGRAM_LEADS_CHAT_ID не задан (узнать: python -m partyhub telegram-chats)")
    hook = tg.call("getWebhookInfo", {}).get("url")
    parts.append(f"вебхук {hook}" if hook else "вебхука нет — запустите telegram-poll")
    return "ok:" + "; ".join(parts)


def _sheets() -> str:
    from . import sheets

    s = get_settings()
    if not sheets.configured():
        return "skip:нет GOOGLE_SHEET_ID или GOOGLE_SERVICE_ACCOUNT_FILE"
    tabs = sheets.client_from_settings().tabs()
    note = "" if s.google_sheet_tab in tabs else f"; листа «{s.google_sheet_tab}» нет — создам при первой выгрузке"
    return f"ok:таблица открывается, листов {len(tabs)}{note}"


def _topvisor() -> str:
    from .collectors.topvisor import TopvisorClient, region_names, split_ids

    s = get_settings()
    if not (s.topvisor_user_id and s.topvisor_api_key):
        return "skip:нет TOPVISOR_USER_ID или TOPVISOR_API_KEY"
    projects = TopvisorClient(s.topvisor_user_id, s.topvisor_api_key).projects()
    ids = {str(p.get("id")) for p in projects}
    wanted = split_ids(s.topvisor_project_id)
    if not wanted:
        return f"ok:ключ работает, проектов {len(projects)}; TOPVISOR_PROJECT_ID не задан (список: python -m partyhub topvisor-projects)"
    missing = [p for p in wanted if p not in ids]
    if missing:
        return f"error:проектов {', '.join(missing)} нет в Топвизоре (список: python -m partyhub topvisor-projects)"
    names = region_names(projects)
    regions = split_ids(s.topvisor_region_index)
    bad = [i for i in regions if not any((p, i) in names for p in wanted)]
    if bad:
        return f"error:регионов {', '.join(bad)} нет в выбранных проектах"
    n = len(regions) if regions else sum(1 for (p, _) in names if p in wanted)
    return f"ok:проектов {len(wanted)}, регионов {n}" + ("" if regions else " (все регионы проектов)")


def _yclients() -> str:
    from .collectors.yclients import YclientsClient

    s = get_settings()
    if not (s.yclients_partner_token and s.yclients_user_token and s.yclients_company_id):
        return "skip:нет токенов YCLIENTS или ID филиала"
    c = YclientsClient(s.yclients_partner_token, s.yclients_user_token)
    company = c.company(s.yclients_company_id)
    d = yesterday()
    n = len(c.records(s.yclients_company_id, d - timedelta(days=6), d))
    return f"ok:филиал «{company.get('title', s.yclients_company_id)}», записей за 7 дней {n}"


def _zayavki() -> str:
    from .collectors.zayavki import ZayavkiClient

    s = get_settings()
    if not (s.zayavki_url and s.zayavki_export_token):
        return "skip:нет адреса панели заявок или токена выгрузки"
    d = yesterday()
    leads = ZayavkiClient(s.zayavki_url, s.zayavki_export_token).leads(d - timedelta(days=6), d + timedelta(days=1))
    tagged = sum(1 for x in leads if x.get("source") or x.get("source_name"))
    return f"ok:заявок за 7 дней {len(leads)}, с тегом «Как узнали» {tagged}"


def megafon_sync() -> dict:
    """Передаёт ключи ВАТС МегаФон из «Подключений» в панель заявок и возвращает её ответ: состояние
    подключения и статистику звонков за 7 дней. Звонки и записи принимает панель — там заявки и менеджеры."""
    import httpx

    s = get_settings()
    if not (s.zayavki_url and s.zayavki_export_token):
        raise LookupError("сначала подключите «Панель заявок»: ключи АТС консоль передаёт в неё")
    if not (s.megafon_ats_url or s.megafon_ats_key or s.megafon_crm_key):
        raise LookupError("впишите адрес АТС и два ключа из кабинета ВАТС")
    r = httpx.post(s.zayavki_url.rstrip("/") + "/api/telephony/settings",
                   json={"ats_url": s.megafon_ats_url, "ats_key": s.megafon_ats_key, "crm_token": s.megafon_crm_key},
                   headers={"X-Export-Token": s.zayavki_export_token}, timeout=40)
    if r.status_code in (404, 405):
        raise RuntimeError("панель заявок ещё не обновлена: в ней нет приёма ключей АТС — выкатите панель")
    if r.status_code == 403:
        raise RuntimeError("панель заявок не приняла токен выгрузки")
    if r.status_code == 422:
        raise RuntimeError(str(r.json().get("detail") or "панель не приняла ключи"))
    r.raise_for_status()
    return r.json()


def _megafon() -> str:
    s = get_settings()
    try:
        st = megafon_sync()
    except LookupError as e:
        return f"skip:{e}"
    except RuntimeError as e:
        return f"error:{e}"
    crm_url = s.zayavki_url.rstrip("/") + "/api/telephony/megafon"
    problems, parts = [], ["ключи переданы в панель заявок"]
    if not st.get("webhook"):
        problems.append("не задан «Ключ для авторизации в вашей CRM» — панель не примет звонки")
    if not st.get("ats"):
        problems.append("нет адреса АТС или ключа АТС — не получится догружать прошлые звонки")
    elif st.get("ats_check") == "ok":
        parts.append(f"АТС {st.get('ats_domain', '')} отвечает")
    elif st.get("ats_check"):
        problems.append(str(st["ats_check"]))
    stats = st.get("stats") or {}
    if st.get("last_call_at"):
        parts.append(f"звонков за 7 дней {stats.get('total', 0)} (пропущенных {stats.get('missed', 0)}, с записью {stats.get('with_record', 0)}), "
                     f"последний {str(st['last_call_at'])[:16].replace('T', ' ')}")
    else:
        parts.append(f"звонков от АТС ещё не было — в кабинете ВАТС «Адрес вашей CRM» должен быть {crm_url}")
    if not st.get("managers_with_login"):
        parts.append("в панели ни у кого не вписан «Логин в АТС» (вкладка «Менеджеры»)")
    elif st.get("unlinked_users"):
        parts.append("логины АТС без менеджера: " + ", ".join(st["unlinked_users"][:8]))
    if problems:
        return "error:" + "; ".join(problems + parts[1:])
    return "ok:" + "; ".join(parts)


def _direct() -> str:
    from .collectors.direct import client_from_settings

    s = get_settings()
    if not s.direct_token:
        return "skip:нет токена Директа"
    where = "песочница" if s.direct_mode == "sandbox" else "боевой кабинет (только чтение)"
    campaigns = client_from_settings("sandbox" if s.direct_mode == "sandbox" else "live").get_campaigns()
    return f"ok:{where}: кампаний {len(campaigns)}; режим правок {s.direct_mode}"


def _gsc() -> str:
    from . import google_auth
    from .collectors.gsc import GscClient

    s = get_settings()
    if not google_auth.has_service_account():
        return "skip:нет ключа сервисного аккаунта Google"
    email = google_auth.service_account_email()
    if not s.gsc_site_url:
        return f"skip:не задан ресурс Search Console; почта аккаунта для доступа — {email}"
    c = GscClient(s.gsc_site_url)
    sites = {x.get("siteUrl"): x.get("permissionLevel") for x in c.sites()}
    if s.gsc_site_url.strip() not in sites:
        have = ", ".join(sites) or "ни одного"
        return f"error:у {email} нет доступа к {s.gsc_site_url} (доступны: {have}). Добавьте почту в «Пользователи и разрешения»"
    d = yesterday() - timedelta(days=2)  # Google отдаёт данные с задержкой 2–3 дня
    rows = c.query(d - timedelta(days=6), d, ["date"])
    return f"ok:доступ есть; за 7 дней до {d:%d.%m} показов {sum(int(r.get('impressions') or 0) for r in rows)}, кликов {sum(int(r.get('clicks') or 0) for r in rows)}"


def _ybiz() -> str:
    from .collectors.metrika import MetrikaClient
    from .collectors.ybiz import GOALS, counter_ids

    s = get_settings()
    ids = counter_ids()
    if not ids:
        return "skip:не задан счётчик карточки"
    if not s.metrika_token:
        return "skip:нет токена Метрики (блок «Яндекс Метрика»)"
    c = MetrikaClient.for_token(s.metrika_token)
    names = {x["id"]: x["name"] for x in c.counters()}
    out = []
    for cid in ids:
        if cid not in names:
            return f"error:нет доступа к счётчику {cid} с этим токеном"
        goals = [g["identifier"] for g in c.goals(cid) if g.get("identifier") in GOALS]
        d = yesterday()
        rows = c.stat(d - timedelta(days=29), d, ["ym:s:date"], ["ym:s:visits"], ids=cid)
        out.append(f"«{names[cid]}»: просмотров за 30 дней {sum(int(float(r['metrics'][0] or 0)) for r in rows)}, целей {len(goals)}")
    return "ok:" + "; ".join(out)


def _mentions() -> str:
    import httpx

    from .collectors.mentions import domain, feed_urls, parse_feed

    urls = feed_urls()
    if not urls:
        return "skip:нет ни одной ленты"
    ok, bad = [], []
    with httpx.Client(timeout=20, follow_redirects=True, headers={"User-Agent": "Mozilla/5.0 (UniqueConsole)"}) as http:
        for u in urls:
            try:
                r = http.get(u)
                r.raise_for_status()
                title, items = parse_feed(r.text)
                ok.append(f"«{title or domain(u)}» — {len(items)}")
            except Exception as e:
                bad.append(f"{domain(u)}: {type(e).__name__}")
    if not ok:
        return "error:ленты не открылись: " + "; ".join(bad)
    return "ok:" + "; ".join(ok) + (f"; не открылись: {'; '.join(bad)}" if bad else "")


CHECKS = {"Метрика": _metrika, "Метрика · статусы заявок": _metrika_crm, "Callibri": _callibri, "Битрикс24": _bitrix, "Чат Битрикс24": _bitrix_chat,
          "Telegram": _telegram, "Google-таблица": _sheets, "Топвизор": _topvisor,
          "YCLIENTS": _yclients, "Панель заявок": _zayavki, "Search Console": _gsc, "Упоминания": _mentions}
# для кнопок «Проверить» на экране «Подключения»
CHECK_BY_ID = {"direct": _direct, "metrika": _metrika, "callibri": _callibri, "bitrix": _bitrix, "telegram": _telegram,
               "sheets": _sheets, "topvisor": _topvisor, "yclients": _yclients,
               "zayavki": _zayavki, "megafon": _megafon, "gsc": _gsc, "mentions": _mentions, "ybiz": _ybiz}


def run_checks() -> list[tuple[str, str, str]]:
    out = []
    for name, fn in CHECKS.items():
        try:
            status, _, msg = fn().partition(":")
        except Exception as e:
            status, msg = "error", f"{type(e).__name__}: {e}"
        out.append((name, status, msg))
    return out


def print_checks() -> None:
    marks = {"ok": "✓", "skip": "·", "error": "✗"}
    print(f"Проверка источников ({today_local():%d.%m.%Y})")
    for name, status, msg in run_checks():
        print(f"{marks.get(status, '?')} {name}: {msg}")
