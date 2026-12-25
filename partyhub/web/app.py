"""Веб-интерфейс и API платформы.

/                      — дашборд (вход по логину и паролю из .env)
/api/datasets          — все показатели для дашборда за период
/api/actions/{id}/...  — одобрить, отклонить или откатить правку (только из самого дашборда)
/api/webhooks/form     — приём заявок с сайта (токен в адресе)
/api/telegram          — нажатия кнопок и сообщения из чата заявок в Telegram (секрет в заголовке)
/api/direct/...        — вкладка «Директ»: инструменты, предложения в журнал, вопросы к ИИ

Пустые или стандартные секреты не принимаются: соответствующая часть просто не работает,
пока их не заполнят в .env.
"""
from __future__ import annotations

import secrets
import asyncio
import hmac
import hashlib
import threading
import time
import uuid
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from datetime import date, timedelta
from pathlib import Path

from fastapi import Depends, FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select

from ..config import get_settings, load_rules
from .. import projects as P
from ..projects import current_slug, get_project, reset_current, set_current
from ..db import create_all, init_engine, session_scope
from ..export import datasets
from ..models import Action, CollectorRun, ReportLog, Touch
from ..pipeline.merge import rebuild_leads
from ..pipeline.metrics import period
from ..pipeline.normalize import normalize_phone, now_local, parse_dt, today_local, yesterday
from ..reports.daily import build_report
from ..reports.telegram import Telegram
from ..rules.actions import ActionApplier, ActionError

STATIC = Path(__file__).parent / "static"
security = HTTPBasic(auto_error=False)  # без логина — своя страница входа, а не окно браузера
PLACEHOLDERS = {"", "change-me", "change-me-too", "change-me-secret"}


def secret_ok(value: str | None) -> bool:
    return bool(value) and value not in PLACEHOLDERS and len(value) >= 6


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_engine()
    create_all()
    yield


app = FastAPI(title="Unique console", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)


class ProjectPrefix:
    """/p/<slug>/... — кабинет проекта: всё API ниже работает с настройками и базой этого проекта."""

    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "") if scope["type"] in ("http", "websocket") else ""
        if not path.startswith("/p/"):
            return await self.inner(scope, receive, send)
        slug, _, rest = path[3:].partition("/")
        if not rest and not path.endswith("/"):  # /p/slug → /p/slug/, чтобы относительные адреса страницы работали
            await send({"type": "http.response.start", "status": 307, "headers": [(b"location", f"/p/{slug}/".encode())]})
            return await send({"type": "http.response.body", "body": b""})
        if await run_in_threadpool(get_project, slug) is None:
            await send({"type": "http.response.start", "status": 404, "headers": [(b"content-type", b"application/json")]})
            return await send({"type": "http.response.body", "body": '{"detail":"Нет такого проекта"}'.encode()})
        token = set_current(slug)
        try:
            await run_in_threadpool(create_all)
            scope = {**scope, "path": "/" + rest, "raw_path": ("/" + rest).encode(), "partyhub_project": slug}
            return await self.inner(scope, receive, send)
        finally:
            reset_current(token)


app.add_middleware(ProjectPrefix)


DIRECTOR = "director"
# директор только смотрит: страница проекта и данные для неё, всё GET
DIRECTOR_PATHS = {"/", "/api/datasets", "/api/live", "/api/worklog", "/logout"}


# ---- вход (Андрей 11.12.2026): своя страница входа и кука на год — приложение на экране iPhone
# не помнит пароль из окна браузера и спрашивает его при каждом запуске
COOKIE = "ph_auth"
COOKIE_DAYS = 365


def _role_key(role: str) -> bytes | None:
    """Ключ подписи куки зависит от пароля роли: сменили пароль — все входы с этой ролью сброшены."""
    s = get_settings()
    pw = s.dashboard_password if role == "admin" else s.director_password if role == DIRECTOR else ""
    if not secret_ok(pw):
        return None
    return hashlib.sha256(f"partyhub-login|{role}|{pw}".encode()).digest()


def make_cookie(role: str) -> str:
    exp = int(time.time()) + COOKIE_DAYS * 86400
    sig = hmac.new(_role_key(role), f"{role}.{exp}".encode(), hashlib.sha256).hexdigest()
    return f"{role}.{exp}.{sig}"


def cookie_role(value: str | None) -> str | None:
    try:
        role, exp, sig = (value or "").split(".")
        key = _role_key(role)
        if not key or int(exp) < time.time():
            return None
        good = hmac.new(key, f"{role}.{exp}".encode(), hashlib.sha256).hexdigest()
        return role if hmac.compare_digest(good, sig) else None
    except ValueError:
        return None


def check_password(user: str, password: str) -> str | None:
    """Роль по логину и паролю: "admin", DIRECTOR или None."""
    s = get_settings()
    u, pw = user.encode(), password.encode()
    if secrets.compare_digest(u, s.dashboard_user.encode()) & secrets.compare_digest(pw, s.dashboard_password.encode()):
        return "admin"
    if secret_ok(s.director_password) and \
            secrets.compare_digest(u, s.director_user.encode()) & secrets.compare_digest(pw, s.director_password.encode()):
        return DIRECTOR
    return None


class LoginNeeded(Exception):
    pass


def auth(request: Request, credentials: HTTPBasicCredentials | None = Depends(security)) -> str:
    """Логин консоли — "admin" (всё можно) или DIRECTOR (только смотреть свою страницу).
    Вход — кукой со страницы входа или, как раньше, логином и паролем в заголовке (скрипты, старые вкладки)."""
    s = get_settings()
    if not secret_ok(s.dashboard_password):
        raise HTTPException(503, "Задайте DASHBOARD_PASSWORD в .env (не короче 6 символов)")
    role = None
    if credentials is not None:
        role = check_password(credentials.username, credentials.password)
        if role is None:
            raise HTTPException(status_code=401, detail="Неверный логин или пароль", headers={"WWW-Authenticate": "Basic"})
        if cookie_role(request.cookies.get(COOKIE)) != role:
            request.state.ph_login = role  # вошли паролем — выдаём куку, дальше приложение помнит вход
    else:
        role = cookie_role(request.cookies.get(COOKIE))
    if role is None:
        if request.method == "GET" and request.url.path == "/":
            raise LoginNeeded()
        raise HTTPException(status_code=401, detail="Войдите заново: откройте страницу консоли")
    if role == DIRECTOR:
        if request.method != "GET" or request.url.path not in DIRECTOR_PATHS:
            raise HTTPException(403, "Директору доступна только страница проекта")
        return DIRECTOR
    return s.dashboard_user


def _set_login_cookie(response, request: Request, role: str) -> None:
    secure = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
    response.set_cookie(COOKIE, make_cookie(role), max_age=COOKIE_DAYS * 86400, httponly=True, secure=secure, samesite="lax", path="/")


@app.middleware("http")
async def issue_login_cookie(request: Request, call_next):
    response = await call_next(request)
    role = getattr(request.state, "ph_login", None)
    if role:
        _set_login_cookie(response, request, role)
    return response


LOGIN_HTML = """<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="apple-mobile-web-app-capable" content="yes"><meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="Unique"><meta name="theme-color" content="#f3f3ee">
<title>Вход — Unique console</title><link rel="icon" href="data:,">
<style>
*{box-sizing:border-box}body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:#f3f3ee;
font:16px -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;color:#111114;padding:20px}
form{background:#fff;border-radius:24px;padding:28px;width:100%;max-width:360px;display:flex;flex-direction:column;gap:14px}
h1{margin:0 0 4px;font-size:24px}label{display:flex;flex-direction:column;gap:6px;font-size:14px;color:#6a6a72}
input{font:inherit;padding:12px 14px;border:1px solid #e4e2da;border-radius:14px;background:#f7f6f1;color:#111114}
button{font:inherit;font-weight:600;padding:13px;border:0;border-radius:999px;background:#5b4be8;color:#fff;margin-top:6px}
.err{color:#b02a35;font-size:14px;margin:0}
</style></head><body>
<form method="post" action="__ACTION__">
<h1>Unique console</h1>
__ERR__
<label>Логин<input name="username" autocomplete="username" autocapitalize="none" required value="__USER__"></label>
<label>Пароль<input name="password" type="password" autocomplete="current-password" required></label>
<input type="hidden" name="next" value="__NEXT__">
<button type="submit">Войти</button>
</form></body></html>"""


def _safe_next(value: str | None) -> str:
    v = value or "/"
    return v if v.startswith("/") and not v.startswith("//") and "\\" not in v else "/"


def login_page(next_url: str, error: str = "", user: str = "", slug: str | None = None) -> HTMLResponse:
    """Вход внутри проекта (/p/<slug>/login) проверяет и вход директора этого проекта (Андрей 25.12.2026)."""
    from html import escape

    html = (LOGIN_HTML.replace("__ACTION__", f"/p/{slug}/login" if slug else "/login").replace("__ERR__", f'<p class="err">{escape(error)}</p>' if error else "")
            .replace("__USER__", escape(user)).replace("__NEXT__", escape(_safe_next(next_url))))
    return HTMLResponse(html, status_code=401 if error else 200, headers={"Cache-Control": "no-store"})


@app.exception_handler(LoginNeeded)
async def _login_needed(request: Request, _exc: LoginNeeded):
    slug = request.scope.get("partyhub_project")
    return login_page(f"/p/{slug}/" if slug else "/", slug=slug)


@app.get("/login")
def login_form(request: Request, next: str = "/"):
    return login_page(next, slug=request.scope.get("partyhub_project"))


@app.post("/login")
async def login_submit(request: Request):
    form = await request.form()
    user, pw, nxt = str(form.get("username") or "").strip(), str(form.get("password") or ""), _safe_next(str(form.get("next") or "/"))
    role = await run_in_threadpool(check_password, user, pw) if secret_ok(get_settings().dashboard_password) else None
    if role is None:
        await asyncio.sleep(1)  # перебор паролей — медленнее
        return login_page(nxt, "Неверный логин или пароль", user, slug=request.scope.get("partyhub_project"))
    resp = RedirectResponse(nxt, status_code=303)
    _set_login_cookie(resp, request, role)
    return resp


@app.get("/logout")
def logout(request: Request):
    slug = request.scope.get("partyhub_project")
    resp = RedirectResponse(f"/p/{slug}/" if slug else "/login", status_code=303)
    resp.delete_cookie(COOKIE, path="/")
    return resp


def same_origin(request: Request) -> None:
    """Защита от чужих страниц: браузер сам подставляет логин, поэтому изменения принимаем
    только с заголовком X-Requested-With (чужая страница не может его отправить без нашего согласия)."""
    if request.headers.get("x-requested-with") != "partyhub":
        raise HTTPException(403, "Запрос не из дашборда")
    if request.headers.get("sec-fetch-site", "same-origin") not in ("same-origin", "none"):
        raise HTTPException(403, "Запрос с другого сайта")


app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.get("/", response_class=HTMLResponse)
def index(user: str = Depends(auth)):
    """Вне проекта — список проектов, внутри /p/<slug>/ — дашборд проекта. Директору — его страница проекта."""
    if user == DIRECTOR:
        if not current_slug():
            projects = P.list_projects()
            if not projects:
                raise HTTPException(404, "Проектов пока нет")
            return RedirectResponse(f"/p/{projects[0].slug}/", status_code=307)
        html = (STATIC / "index.html").read_text(encoding="utf-8").replace('<html lang="ru">', '<html lang="ru" data-role="director">', 1)
        return HTMLResponse(html, headers={"Cache-Control": "no-store"})
    page = "index.html" if current_slug() else "projects.html"
    return FileResponse(STATIC / page, media_type="text/html; charset=utf-8")


# ------------------------------------------------------------ проекты ---
@app.get("/api/projects")
def api_projects(status: str = "active", user: str = Depends(auth)) -> dict:
    """status: active (по умолчанию) или archived."""
    if status not in ("active", "archived"):
        raise HTTPException(422, "status: active или archived")
    out = []
    for p in P.list_projects(archived=status == "archived"):
        view = P.public_view(p)
        out.append({"slug": p.slug, "name": p.name, "url": f"/p/{p.slug}/",
                    "kind": view["business_kind"], "kind_title": P.kind_title(view["business_kind"], view["business_subkind"]),
                    "connected": [b["title"] for b in view["blocks"] if b["connected"]],
                    "archived_at": view["archived_at"], "purge_at": view["purge_at"]})
    return {"projects": out, "archive_days": P.ARCHIVE_DAYS, "kinds": P.BUSINESS_KINDS}


@app.post("/api/projects/{slug}/{action}")
def api_project_archive(slug: str, action: str, user: str = Depends(auth), _: None = Depends(same_origin)) -> dict:
    """archive — в архив (удалится через ARCHIVE_DAYS дней), restore — вернуть из архива."""
    if current_slug():
        raise HTTPException(400, "Архивом управляют из списка проектов")
    if action not in ("archive", "restore"):
        raise HTTPException(404, "Нет такого действия")
    try:
        p = (P.archive_project if action == "archive" else P.restore_project)(slug)
    except KeyError:
        raise HTTPException(404, "Нет такого проекта")
    view = P.public_view(p)
    return {"slug": p.slug, "archived_at": view["archived_at"], "purge_at": view["purge_at"]}


@app.post("/api/projects")
async def api_project_create(request: Request, user: str = Depends(auth), _: None = Depends(same_origin)) -> dict:
    if current_slug():
        raise HTTPException(400, "Проект создаётся из списка проектов")
    body = await request.json()
    try:
        body = body or {}
        p = await run_in_threadpool(P.create_project, str(body.get("name") or ""), body.get("slug") or None,
                                    None, str(body.get("business_kind") or ""))
    except ValueError as e:
        raise HTTPException(422, str(e))
    return {"slug": p.slug, "url": f"/p/{p.slug}/"}


def _need_project() -> str:
    slug = current_slug()
    if not slug:
        raise HTTPException(404, "Откройте проект: /p/<проект>/")
    return slug


@app.get("/api/project")
def api_project(request: Request, user: str = Depends(auth)) -> dict:
    view = P.public_view(get_project(_need_project()))
    st = get_settings()
    for b in view["blocks"]:  # что действует сейчас, если поле пустое: общее значение из .env
        for f in b["fields"]:
            if not f["secret"]:
                f["default"] = str(getattr(st, f["key"], "") or "")
    base = str(request.base_url).rstrip("/")
    hook = f"{base}/p/{view['slug']}/api/webhooks"
    view["webhooks"] = {"form": f"{hook}/form?token={view['webhook_token']}", "tilda": f"{hook}/tilda?token={view['webhook_token']}"}
    view["economics"] = {"daily_bookings_target": 4, **load_rules()["economics"]}  # действующие цели: проекта или общие из config/rules.yaml
    cur = st.currency_symbol or ""
    view["goal_fields"] = {k: {"label": lab.format(cur=cur, unit=_unit(view["business_kind"])), "mul": 100 if k == "target_conversion" else 1}
                           for k, lab in GOAL_LABELS.items()}
    return view


GOAL_LABELS = {"target_cpl": "Цена заявки из Директа, {cur}", "target_cpb": "Цена брони из Директа, {cur}",
               "target_conversion": "Конверсия из целевых заявок, %", "average_check": "Средний чек {unit}, {cur}",
               "daily_bookings_target": "Броней в день (черта на «Бронях по дням»)"}


def _unit(kind: str) -> str:
    return {"hotel": "брони", "seo": "заявки", "personal": "заявки", "dental": "приёма"}.get(kind, "праздника")


@app.post("/api/project/modules")
async def api_project_modules(request: Request, user: str = Depends(auth), _: None = Depends(same_origin)) -> dict:
    """{block, on}: включить или выключить блок «Подключений». Ключи выключенного блока не стираются."""
    slug = _need_project()
    body = await request.json()
    block = str((body or {}).get("block") or "")
    if block not in P.MODULES:
        raise HTTPException(422, "Этот блок не выключается")
    off = P.project_modules_off(get_project(slug))
    off.discard(block) if (body or {}).get("on") else off.add(block)
    await run_in_threadpool(P.update_settings, slug, {"modules_off": ",".join(m for m in P.MODULES if m in off)})
    return {"ok": True, "modules_off": sorted(off)}


TARGET_KEYS = {"target_cpl": (1, 10_000_000), "target_cpb": (1, 10_000_000), "average_check": (1, 100_000_000),
               "target_conversion": (0.01, 1), "daily_bookings_target": (1, 100)}


@app.post("/api/project/targets")
async def api_project_targets(request: Request, user: str = Depends(auth), _: None = Depends(same_origin)) -> dict:
    """Цели проекта (Андрей 09.12.2026): цена заявки и брони Директа, конверсия из целевых, средний чек.
    Число — своя цель проекта, null или пусто — вернуть общую из config/rules.yaml. Остальные правила проекта не трогаем."""
    slug = _need_project()
    body = await request.json()
    if not isinstance(body, dict) or not body or set(body) - set(TARGET_KEYS):
        raise HTTPException(422, "Поля: " + ", ".join(TARGET_KEYS))
    rules = dict(P.project_rules(get_project(slug)))
    econ = dict(rules.get("economics") or {})
    for k, v in body.items():
        if v in (None, ""):
            econ.pop(k, None)
            continue
        try:
            x = float(str(v).replace(",", ".").replace(" ", "").replace("\u00a0", ""))
        except ValueError:
            raise HTTPException(422, f"«{v}» — не число") from None
        lo, hi = TARGET_KEYS[k]
        if not lo <= x <= hi:
            raise HTTPException(422, "Конверсия — от 1 до 100%" if k == "target_conversion" else f"Цель должна быть от {lo:g} до {hi:,.0f}".replace(",", " "))
        econ[k] = round(x, 4) if k == "target_conversion" else round(x)
    if econ:
        rules["economics"] = econ
    else:
        rules.pop("economics", None)
    await run_in_threadpool(P.update_settings, slug, {"rules": rules})
    return {"ok": True, "economics": load_rules()["economics"]}


@app.get("/api/project/activities")
def api_activities(user: str = Depends(auth)) -> dict:
    """Календарь активностей (Андрей 13.12.2026): блогеры, статьи, розыгрыши — и что они дали."""
    from ..pipeline.activities import CHANNELS, FORMATS, KINDS, activities

    with session_scope() as s:
        return {"kinds": KINDS, "channels": CHANNELS, "formats": FORMATS, "rows": activities(s, today_local())}


@app.post("/api/project/activities")
async def api_activity_save(request: Request, user: str = Depends(auth), _: None = Depends(same_origin)) -> dict:
    from ..pipeline.activities import save

    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(422, "Ожидается объект")
    with session_scope() as s:
        try:
            a = save(s, body)
        except ValueError as e:
            raise HTTPException(422, str(e)) from None
        return {"ok": True, "id": a.id}


@app.post("/api/project/activities/{act_id}/delete")
def api_activity_delete(act_id: int, user: str = Depends(auth), _: None = Depends(same_origin)) -> dict:
    from ..models import MarketingActivity

    with session_scope() as s:
        a = s.get(MarketingActivity, act_id)
        if a is None:
            raise HTTPException(404, "Такой активности нет")
        s.delete(a)
    return {"ok": True}


@app.post("/api/project/settings")
async def api_project_settings(request: Request, user: str = Depends(auth), _: None = Depends(same_origin)) -> dict:
    slug = _need_project()
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(422, "Ожидается объект с полями")
    if body.get("direct_mode") == "live" and get_settings().direct_mode != "live" and body.get("confirm_live") is not True:
        raise HTTPException(409, "Боевой режим включается только с подтверждением")
    body.pop("confirm_live", None)
    try:
        await run_in_threadpool(P.update_settings, slug, body)
    except ValueError as e:
        raise HTTPException(422, str(e))
    if any(k.startswith("megafon_") for k in body):
        # ключи ВАТС сразу передаём в панель заявок; не получилось — причину покажет кнопка «Проверить»
        from ..check import megafon_sync

        try:
            get_settings.cache_clear()
            await run_in_threadpool(megafon_sync)
        except Exception:
            pass
    return {"ok": True}


@app.get("/api/project/metrika/counters")
def api_metrika_counters(user: str = Depends(auth)) -> dict:
    """Счётчики, доступные токену проекта — чтобы выбрать их галочками, а не искать номера."""
    from ..collectors.metrika import MetrikaClient

    _need_project()
    token = get_settings().metrika_token
    if not token:
        raise HTTPException(409, "Сначала сохраните токен Метрики")
    try:
        client = MetrikaClient.for_token(token)
        counters = client.counters()
    except Exception as e:
        raise HTTPException(502, f"Метрика: {type(e).__name__}: {e}")
    return {"counters": counters}


@app.get("/api/project/metrika/goals")
def api_metrika_goals(counter: str = Query(..., pattern=r"^\d+$"), user: str = Depends(auth)) -> dict:
    from ..collectors.metrika import MetrikaClient

    _need_project()
    token = get_settings().metrika_token
    if not token:
        raise HTTPException(409, "Сначала сохраните токен Метрики")
    try:
        return {"goals": MetrikaClient.for_token(token).goals(counter)}
    except Exception as e:
        raise HTTPException(502, f"Метрика: {type(e).__name__}: {e}")


@app.get("/api/project/topvisor/projects")
def api_topvisor_projects(user: str = Depends(auth)) -> dict:
    from ..collectors.topvisor import TopvisorClient

    _need_project()
    s = get_settings()
    if not (s.topvisor_user_id and s.topvisor_api_key):
        raise HTTPException(409, "Сначала сохраните User ID и ключ Топвизора")
    try:
        projects = TopvisorClient(s.topvisor_user_id, s.topvisor_api_key).projects()
    except Exception as e:
        raise HTTPException(502, f"Топвизор: {type(e).__name__}: {e}")
    return {"projects": [{"id": str(p.get("id")), "name": p.get("name") or "", "site": p.get("site") or "",
                          "regions": [{"index": str(r.get("index")), "name": " · ".join(x for x in (r.get("name"), se.get("name")) if x)}
                                      for se in p.get("searchers") or [] for r in se.get("regions") or []]}
                         for p in projects]}


def _topvisor_client():
    from ..collectors.topvisor import TopvisorClient

    s = get_settings()
    if not (s.topvisor_user_id and s.topvisor_api_key):
        raise HTTPException(409, "Сначала сохраните User ID и ключ Топвизора")
    return TopvisorClient(s.topvisor_user_id, s.topvisor_api_key)


@app.get("/api/project/topvisor/schedule")
def api_topvisor_schedule(user: str = Depends(auth)) -> dict:
    """Расписание автопроверки позиций в Топвизоре по выбранным проектам (проверку запускает сам Топвизор)."""
    from ..collectors.topvisor import schedule_of, split_ids

    _need_project()
    client = _topvisor_client()
    wanted = split_ids(get_settings().topvisor_project_id)
    if not wanted:
        raise HTTPException(409, "Сначала выберите проекты Топвизора и нажмите «Сохранить»")
    try:
        names = {str(p.get("id")): p for p in client.projects()}
        out = [{"id": pid, "name": (names.get(pid) or {}).get("name") or "", "site": (names.get(pid) or {}).get("site") or "",
                "schedule": schedule_of(client, pid)} for pid in wanted]
    except Exception as e:
        raise HTTPException(502, f"Топвизор: {type(e).__name__}: {e}")
    return {"projects": out, "collect_time": get_settings().collect_time}


@app.post("/api/project/topvisor/schedule")
async def api_topvisor_schedule_set(request: Request, user: str = Depends(auth), _: None = Depends(same_origin)) -> dict:
    """{project_id, days: ["MONDAY", ...], hour, minute}; пустые days — выключить автопроверку проекта."""
    from ..collectors.topvisor import WEEKDAYS, set_schedule, split_ids

    _need_project()
    body = await request.json()
    pid = str((body or {}).get("project_id") or "")
    if pid not in split_ids(get_settings().topvisor_project_id):
        raise HTTPException(422, "Этот проект Топвизора не выбран в подключении")
    days = (body or {}).get("days") or []
    if not isinstance(days, list) or any(d not in WEEKDAYS for d in days):
        raise HTTPException(422, "Дни недели: MONDAY … SUNDAY")
    try:
        hour, minute = int(body.get("hour", 0)), int(body.get("minute", 0))
    except (TypeError, ValueError):
        raise HTTPException(422, "Время: часы 0–23, минуты 0–59")
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise HTTPException(422, "Время: часы 0–23, минуты 0–59")
    client = _topvisor_client()
    try:
        rule = await run_in_threadpool(set_schedule, client, pid, days, hour, minute)
    except Exception as e:
        raise HTTPException(502, f"Топвизор: {type(e).__name__}: {e}")
    return {"project_id": pid, "schedule": rule}


# блок «Подключений» → сборщики (jobs.COLLECTORS) и за сколько дней собирать по кнопке
COLLECT_BY_BLOCK = {"direct": (["direct"], 31), "metrika": (["metrika", "metrika_logs"], 30), "topvisor": (["topvisor"], 30),
                    "callibri": (["callibri"], 30), "bitrix": (["bitrix24", "bitrix_chat"], 30),
                    "yclients": (["yclients", "yclients_file"], 60), "zayavki": (["zayavki"], 400),
                    "gsc": (["gsc"], 480), "mentions": (["mentions"], 1), "ybiz": (["ybiz"], 365)}  # 480: Search Console хранит 16 месяцев  # 400: даты праздников в журнале меняются и у старых заявок


@app.get("/api/project/collect")
def api_project_collect_status(user: str = Depends(auth)) -> dict:
    """Последний сбор каждого источника — для строки «Последний сбор» на карточках «Подключений»."""
    _need_project()
    with session_scope() as s:
        runs = s.scalars(select(CollectorRun).order_by(CollectorRun.started_at.desc(), CollectorRun.id.desc()).limit(300)).all()
        latest: dict[str, dict] = {}
        for r in runs:
            latest.setdefault(r.collector, {"status": r.status, "rows": r.rows, "at": r.started_at.isoformat(timespec="minutes"),
                                            "message": (r.message or "").splitlines()[0][:300] if r.message else ""})
    blocks = {}
    for b, (names, _) in COLLECT_BY_BLOCK.items():
        runs = [dict(latest[c], collector=c) for c in names if c in latest]
        if any(r["status"] != "skipped" for r in runs):  # YCLIENTS файлом: «API не настроено» не прячет загрузку
            runs = [r for r in runs if r["status"] != "skipped"]
        blocks[b] = runs
    return {"blocks": blocks,
            "schedule": {"daily": get_settings().collect_time, "leads_minutes": get_settings().leads_sync_minutes}}


@app.post("/api/project/collect/{block}")
def api_project_collect(block: str, user: str = Depends(auth), _: None = Depends(same_origin)) -> dict:
    """Кнопка «Собрать сейчас»: тот же сбор, что утром, но сразу и за больший период."""
    from ..jobs import collect

    _need_project()
    if block not in COLLECT_BY_BLOCK:
        raise HTTPException(404, "Этот блок ничего не собирает")
    if not get_settings().module_on(block):
        raise HTTPException(409, "Блок выключен — сначала включите его")
    names, days = COLLECT_BY_BLOCK[block]
    today = now_local().date()
    res = collect(date_from=today - timedelta(days=days), date_to=today if block != "direct" else yesterday(), only=names)
    if any(c["status"] == "ok" for c in res) and block in ("callibri", "bitrix", "yclients", "zayavki"):
        rebuilder.run_now()  # новые обращения и брони сразу склеиваются в заявки
    return {"results": res, "days": days}


def _history_summary(session) -> dict:
    from ..models import BookingHistory
    from sqlalchemy import func

    n, total, d1, d2 = session.execute(select(func.count(), func.sum(BookingHistory.bookings), func.min(BookingHistory.date),
                                              func.max(BookingHistory.date))).one()
    return {"days": n or 0, "bookings": int(total or 0), "from": d1.isoformat() if d1 else None, "to": d2.isoformat() if d2 else None}


# ------------------------------------------------------------ отчёт о работе ---
@app.get("/api/worklog")
def api_worklog(user: str = Depends(auth)) -> dict:
    """Отчёт о работе по неделям — разработчику и директору."""
    from ..pipeline import worklog

    _need_project()
    with session_scope() as s:
        rep = worklog.report(s)
    p = P.get_project(current_slug())
    return {**rep, "can_edit": user != DIRECTOR, "project": get_settings().business_name or (p.name if p else "")}


@app.post("/api/worklog")
async def api_worklog_save(request: Request, user: str = Depends(auth), _: None = Depends(same_origin)) -> dict:
    """Одна запись или {"items": [...]}; с id — правка. Поля: done_on, area, title, details, result, link, status, author."""
    from ..pipeline import worklog

    _need_project()
    body = await request.json()
    items = body.get("items") if isinstance(body, dict) and "items" in body else body
    items = items if isinstance(items, list) else [items]
    if not items or len(items) > 200 or not all(isinstance(x, dict) for x in items):
        raise HTTPException(422, "Ожидается запись или список до 200 записей")
    try:
        with session_scope() as s:
            ids = worklog.save_items(s, items)
    except ValueError as e:
        raise HTTPException(422, str(e))
    except KeyError as e:
        raise HTTPException(404, f"Нет записи {e}")
    return {"ids": ids}


@app.delete("/api/worklog/{item_id}")
def api_worklog_delete(item_id: int, user: str = Depends(auth), _: None = Depends(same_origin)) -> dict:
    from ..pipeline import worklog

    _need_project()
    with session_scope() as s:
        if not worklog.delete_item(s, item_id):
            raise HTTPException(404, "Нет такой записи")
    return {"ok": True}


@app.post("/api/worklog/week")
async def api_worklog_week(request: Request, user: str = Depends(auth), _: None = Depends(same_origin)) -> dict:
    """Резюме недели: {"week": "2026-12-22", "summary": "…"}."""
    from datetime import date as _date

    from ..pipeline import worklog

    _need_project()
    body = await request.json()
    try:
        week = _date.fromisoformat(str(body.get("week") or "")[:10])
    except ValueError:
        raise HTTPException(422, "week — дата недели, например 2026-12-22")
    with session_scope() as s:
        worklog.save_week(s, week, str(body.get("summary") or ""))
    return {"ok": True}


@app.post("/api/project/ybiz/import")
async def api_ybiz_import(request: Request, user: str = Depends(auth), _: None = Depends(same_origin)) -> dict:
    """Статистика карточки Яндекс Бизнеса: ответ кабинета get-vacuum-statistic (group=Day) как есть."""
    from ..pipeline import ybiz

    _need_project()
    raw = await request.body()
    if len(raw) > 5_000_000:
        raise HTTPException(413, "Больше 5 МБ")
    try:
        import json as _json

        payload = _json.loads(raw)
    except ValueError:
        raise HTTPException(422, "Ожидается JSON из кабинета Яндекс Бизнеса")
    rows = ybiz.parse_vacuum(payload)
    if not rows:
        raise HTTPException(422, "В ответе нет статистики по дням (нужен group=Day)")
    with session_scope() as s:
        return ybiz.save(s, rows)


@app.get("/api/project/bookings-history")
def api_bookings_history(user: str = Depends(auth)) -> dict:
    _need_project()
    with session_scope() as s:
        return _history_summary(s)


@app.post("/api/project/bookings-history")
async def api_bookings_history_upload(file: UploadFile = File(...), user: str = Depends(auth), _: None = Depends(same_origin)) -> dict:
    """История броней до перехода на панель. Файл CSV, заменяет прежнюю историю целиком:
    «дата;брони» — брони по дню продажи (Google-таблица «Брони»);
    «праздник;продано;кол-во» — праздники YCLIENTS (дата праздника × день продажи): из них же считаются брони по дням."""
    from ..models import BookingHistory, PartyHistory
    from sqlalchemy import delete

    _need_project()
    raw = (await file.read(2_000_001))
    if len(raw) > 2_000_000:
        raise HTTPException(413, "Файл больше 2 МБ")
    text = raw.decode("utf-8-sig", errors="replace")
    rows: dict[date, int] = {}
    parties: dict[tuple[date, date], int] = {}
    for i, line in enumerate(text.splitlines(), 1):
        parts = [p.strip() for p in line.replace(";", ",").replace("\t", ",").split(",")]
        if len(parts) < 2 or not parts[0] or not any(ch.isdigit() for ch in parts[0]):
            continue
        d = parse_dt(parts[0])
        sold = parse_dt(parts[1]) if len(parts) >= 3 and any(ch in parts[1] for ch in ".-") else None
        try:
            n = int(float(parts[2 if sold else 1].replace(" ", "")))
        except (ValueError, IndexError):
            n = None
        if d is None or n is None or n < 0 or n > 1000:
            raise HTTPException(422, f"Строка {i}: «{line[:60]}» — нужна дата и число")
        if sold:
            key = (d.date(), sold.date())
            parties[key] = parties.get(key, 0) + n
            rows[sold.date()] = rows.get(sold.date(), 0) + n
        else:
            rows[d.date()] = rows.get(d.date(), 0) + n
    if not rows:
        raise HTTPException(422, "В файле нет строк «дата, брони»")

    def save():
        with session_scope() as s:
            s.execute(delete(BookingHistory))
            s.add_all(BookingHistory(date=d, bookings=n) for d, n in sorted(rows.items()))
            s.execute(delete(PartyHistory))
            s.add_all(PartyHistory(party_date=p, sold_date=so, parties=n) for (p, so), n in sorted(parties.items()))
            s.flush()
            return {**_history_summary(s), "parties": sum(parties.values())}

    res = await run_in_threadpool(save)
    return {"ok": True, **res}


@app.post("/api/project/yclients/import")
async def api_yclients_import(file: UploadFile = File(...), user: str = Depends(auth), _: None = Depends(same_origin)) -> dict:
    """Кнопка «Загрузить выгрузку» на карточке YCLIENTS: файл Excel/CSV из раздела «Записи»."""
    from ..collectors.yclients import FILE_LIMIT, import_export

    _need_project()
    data = await file.read(FILE_LIMIT + 1)

    def run() -> dict:
        with session_scope() as s:
            return import_export(s, data, file.filename or "")

    try:
        res = await run_in_threadpool(run)
    except ValueError as e:
        raise HTTPException(422, str(e))
    except Exception as e:
        raise HTTPException(422, f"Не удалось прочитать файл: {type(e).__name__}: {e}")
    await run_in_threadpool(rebuilder.run_now)  # брони сразу склеиваются с обращениями
    return res


@app.post("/api/project/check/{check_id}")
def api_project_check(check_id: str, user: str = Depends(auth), _: None = Depends(same_origin)) -> dict:
    from ..check import CHECK_BY_ID

    _need_project()
    fn = CHECK_BY_ID.get(check_id)
    if not fn:
        raise HTTPException(404, "Нет такой проверки")
    try:
        status, _, msg = fn().partition(":")
    except Exception as e:
        status, msg = "error", f"{type(e).__name__}: {e}"
    return {"status": status, "message": msg}


@app.get("/api/datasets")
def api_datasets(days: int = Query(30, ge=1, le=365), end: date | None = None, user: str = Depends(auth)) -> JSONResponse:
    d1, d2 = period(days, end=end or yesterday())
    with session_scope() as s:
        data = datasets(s, d1, d2)
    st = get_settings()
    data["meta"] = [{"currency": st.currency_symbol, "business": st.business_name, "mode": st.direct_mode,
                     "kind": st.business_kind or "party", "subkind": st.business_subkind or "", "off": [m for m in st.modules_off.split(",") if m],
                     "from": d1.isoformat(), "to": d2.isoformat()}]
    return JSONResponse(data)


@app.get("/api/live")
def api_live(user: str = Depends(auth)) -> JSONResponse:
    """Режим «Сегодня» на дашборде: плитки источников за сегодня (сравнение — со вчера) и время последнего сбора."""
    from ..pipeline.metrics import source_tiles

    today = today_local()
    with session_scope() as s:
        tiles = source_tiles(s, today, today)
        runs = {}
        for name in ("metrika", "direct", "zayavki", "callibri"):
            r = s.scalar(select(CollectorRun).where(CollectorRun.collector == name, CollectorRun.status == "ok",
                                                    CollectorRun.date_to >= today)
                         .order_by(CollectorRun.started_at.desc()).limit(1))
            runs[name] = r.finished_at.isoformat(timespec="minutes") if r and r.finished_at else None
    return JSONResponse({"date": today.isoformat(), "source_tiles": tiles, "updated": runs})


@app.get("/api/health")
def api_health(user: str = Depends(auth)) -> dict:
    with session_scope() as s:
        runs = s.scalars(select(CollectorRun).order_by(CollectorRun.started_at.desc()).limit(200)).all()
        latest: dict[str, dict] = {}
        for r in runs:
            latest.setdefault(r.collector, {"collector": r.collector, "status": r.status, "rows": r.rows,
                                            "at": r.started_at.isoformat(timespec="minutes"),
                                            "message": (r.message or "").splitlines()[0] if r.message else ""})
        rep = s.scalars(select(ReportLog).order_by(ReportLog.sent_at.desc()).limit(1)).first()
        return {
            "collectors": list(latest.values()),
            "last_report": {"at": rep.sent_at.isoformat(timespec="minutes"), "delivered": rep.delivered, "error": rep.error} if rep else None,
            "direct_mode": get_settings().direct_mode,
        }


@app.get("/api/report/preview")
def api_report_preview(day: date | None = None, user: str = Depends(auth)) -> dict:
    with session_scope() as s:
        text, ids = build_report(s, day, with_ai=False)
    return {"text": text, "pending_action_ids": ids}


def _decide(action_id: int, verb: str, by: str) -> dict:
    with session_scope() as s:
        # Блокировка строки: двойной клик или кнопка в Telegram одновременно с дашбордом не применят правку дважды.
        a = s.get(Action, action_id, with_for_update=True)
        if not a:
            raise HTTPException(404, "Правка не найдена")
        applier = ActionApplier(s)
        try:
            if verb == "approve":
                applier.approve(a, by=by)
            elif verb == "reject":
                applier.reject(a, by=by)
            elif verb == "rollback":
                applier.rollback(a, by=by)
            else:
                raise HTTPException(400, "Неизвестное действие")
        except ActionError as e:
            s.commit()  # сохраняем записи о частично сделанном
            raise HTTPException(409, str(e)) from e
        return {"id": a.id, "status": a.status, "result": a.result}


@app.post("/api/actions/{action_id}/{verb}")
def api_action(action_id: int, verb: str, user: str = Depends(auth), _: None = Depends(same_origin)) -> dict:
    return _decide(action_id, verb, by=f"{user} (дашборд)")


# ------------------------------------------------------------ заявки с сайта ---
FORM_FIELDS = ("utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term")
_hits: dict[str, deque] = defaultdict(deque)
_hits_lock = threading.Lock()
RATE_LIMIT = (20, 600)  # не больше 20 заявок за 10 минут с одного адреса


def _rate_limited(ip: str) -> bool:
    now = time.monotonic()
    with _hits_lock:
        q = _hits[ip]
        while q and now - q[0] > RATE_LIMIT[1]:
            q.popleft()
        if len(q) >= RATE_LIMIT[0]:
            return True
        q.append(now)
        return False


class _DebouncedRebuild:
    """Пересборка заявок не чаще раза в delay секунд, сколько бы форм ни пришло. У каждого проекта — своя."""

    def __init__(self, delay: float = 20.0):
        self.delay = delay
        self._timers: dict[str | None, threading.Timer] = {}
        self._lock = threading.Lock()

    def schedule(self) -> None:
        slug = current_slug()  # таймер работает в другом потоке: проект передаём явно
        with self._lock:
            timer = self._timers.get(slug)
            if timer and timer.is_alive():
                return
            timer = threading.Timer(self.delay, self._run, args=(slug,))
            timer.daemon = True
            self._timers[slug] = timer
            timer.start()

    def _run(self, slug: str | None = None) -> None:
        token = set_current(slug)
        try:
            with session_scope() as s:
                rebuild_leads(s)
        except Exception as e:  # заявка уже сохранена; пересборку сделает утренний цикл
            print(f"Пересборка заявок не удалась ({slug or '—'}): {type(e).__name__}: {e}", flush=True)
        finally:
            reset_current(token)

    def run_now(self) -> None:
        self._run(current_slug())


rebuilder = _DebouncedRebuild()


def _clip(value, size: int) -> str:
    return str(value or "")[:size]


def _save_form(data: dict, system: str = "site") -> dict:
    phone = normalize_phone(_clip(data.get("phone") or data.get("tel"), 64))
    if not phone:
        raise HTTPException(422, "Нет телефона")
    created = parse_dt(_clip(data.get("created_at"), 40)) or now_local()
    extra = {
        _clip(k, 50): (_clip(v, 500) if isinstance(v, str) else v)
        for k, v in list(data.items())[:30]
        if k not in FORM_FIELDS and k not in ("phone", "tel", "name", "token") and isinstance(v, (str, int, float))
    }
    with session_scope() as s:
        ext = _clip(data.get("id") or uuid.uuid4(), 100)
        if s.scalar(select(Touch.id).where(Touch.source == "form", Touch.external_id == ext)):
            return {"ok": True, "duplicate": True}
        s.add(
            Touch(
                source="form",
                system=system,
                external_id=ext,
                created_at=created,
                phone=phone,
                name=_clip(data.get("name"), 255) or None,
                ym_client_id=_clip(data.get("ym_client_id") or data.get("_ym_uid"), 64) or None,
                yclid=_clip(data.get("yclid"), 64) or None,
                extra=extra or None,
                **{f: _clip(data.get(f), 255 if f in ("utm_source", "utm_medium", "utm_campaign") else 500) for f in FORM_FIELDS},
            )
        )
    rebuilder.schedule()
    return {"ok": True}


def _check_hook_token(token: str) -> None:
    if not get_settings().module_on("forms"):
        raise HTTPException(404, "Приём заявок с сайта выключен в «Подключениях» проекта")
    if not secret_ok(get_settings().webhook_token):
        raise HTTPException(503, "Задайте WEBHOOK_TOKEN в .env")
    if not secrets.compare_digest(token, get_settings().webhook_token):
        raise HTTPException(403, "Неверный токен")


@app.post("/api/webhooks/form")
async def webhook_form(request: Request, token: str = Query(...)) -> dict:
    _check_hook_token(token)
    if _rate_limited(request.client.host if request.client else "?"):
        raise HTTPException(429, "Слишком много заявок с одного адреса")
    if request.headers.get("content-type", "").startswith("application/json"):
        data = await request.json()
    else:
        data = dict(await request.form())
    if not isinstance(data, dict):
        raise HTTPException(422, "Ожидается объект с полями заявки")
    return await run_in_threadpool(_save_form, data)


def tilda_fields(form: dict) -> dict | None:
    """Заявка Tilda → поля формы платформы. Имена полей в Tilda задаёт автор формы, поэтому ищем по смыслу.

    None — проверочный запрос Tilda при подключении вебхука (test=test).
    """
    if form.get("test") == "test" and len(form) <= 2:
        return None
    low = {str(k).strip().lower(): v for k, v in form.items() if isinstance(v, str)}
    phone = next((v for k, v in low.items() if "phone" in k or "tel" in k or "телефон" in k), "")
    name = next((v for k, v in low.items() if k in ("name", "имя", "fio", "фио") or k.startswith("name")), "")
    out = {k: v for k, v in low.items() if k not in ("cookies",)}
    for part in str(low.get("cookies") or "").split(";"):  # «Передавать Cookies»: utm-метки и _ym_uid
        k, _, v = part.strip().partition("=")
        if k in FORM_FIELDS or k == "_ym_uid":
            out.setdefault(k, v)
    out.update({"phone": phone, "name": name, "id": "tilda-" + str(low.get("tranid") or uuid.uuid4())})
    return out


@app.post("/api/webhooks/tilda", response_class=HTMLResponse)
async def webhook_tilda(request: Request, token: str = Query(...)) -> HTMLResponse:
    """Вебхук Tilda: Настройки сайта → Формы → Webhook, адрес из экрана «Подключения». Tilda ждёт ответ «ok»."""
    _check_hook_token(token)
    data = tilda_fields(dict(await request.form()))
    if data is not None:
        try:
            await run_in_threadpool(_save_form, data, "tilda")
        except HTTPException as e:
            if e.status_code != 422:  # заявку без телефона Tilda повторять не нужно
                raise
    return HTMLResponse("ok")


# ------------------------------------------------------------ Telegram ---
from ..chats.telegram_in import handle_lead_message, message_of  # noqa: E402

def _handle_callback(cb: dict) -> None:
    s = get_settings()
    tg = Telegram()
    chat_id = str(((cb.get("message") or {}).get("chat") or {}).get("id", ""))
    if not s.telegram_chat_id or chat_id != str(s.telegram_chat_id):
        tg.answer_callback(cb["id"], "Этот чат не может управлять правками")
        return
    data = cb.get("data") or ""
    verb = {"ap": "approve", "rj": "reject"}.get(data.split(":")[0])
    try:
        action_id = int(data.split(":")[1])
    except (IndexError, ValueError):
        action_id = None
    if not verb or not action_id:
        tg.answer_callback(cb["id"], "Непонятная кнопка")
        return
    who = _clip((cb.get("from") or {}).get("first_name") or "Telegram", 60)
    try:
        res = _decide(action_id, verb, by=f"{who} (Telegram)")
        msg = {"applied": "Применено", "rejected": "Отклонено", "partial": "Применено частично", "failed": "Не удалось применить"}.get(
            res["status"], res["status"])
    except HTTPException as e:
        msg = str(e.detail)
    tg.answer_callback(cb["id"], msg)


@app.post("/api/telegram")
async def telegram_webhook(request: Request) -> dict:
    s = get_settings()
    if not secret_ok(s.telegram_webhook_secret) or not s.telegram_chat_id:
        raise HTTPException(503, "Telegram не настроен: задайте TELEGRAM_WEBHOOK_SECRET и TELEGRAM_CHAT_ID")
    if not secrets.compare_digest(request.headers.get("X-Telegram-Bot-Api-Secret-Token", ""), s.telegram_webhook_secret):
        raise HTTPException(403, "bad secret")
    update = await request.json()
    if not isinstance(update, dict):
        return {"ok": True}
    cb = update.get("callback_query")
    if cb and cb.get("id"):
        await run_in_threadpool(_handle_callback, cb)
    elif (msg := message_of(update)) is not None:
        if await run_in_threadpool(handle_lead_message, msg):
            rebuilder.schedule()
    return {"ok": True}


# ------------------------------------------------------------ вкладка «Директ» ---
from ..ai.providers import LLMError  # noqa: E402
from ..direct import service as direct_service  # noqa: E402


def _period(days: int, end: date | None):
    return period(days, end=end or yesterday())


@app.get("/api/direct/manifest")
def api_direct_manifest(user: str = Depends(auth)) -> dict:
    return direct_service.manifest()


@app.get("/api/direct/tools/{tool_id}")
def api_direct_tool(tool_id: str, days: int = Query(30, ge=1, le=365), end: date | None = None, provider: str = "",
                    user: str = Depends(auth)) -> JSONResponse:
    d1, d2 = _period(days, end)
    with session_scope() as s:
        try:
            res = direct_service.run_tool(s, tool_id, d1, d2, {"provider": provider})
        except KeyError:
            raise HTTPException(404, "Нет такого инструмента")
        except LLMError as e:
            raise HTTPException(502, str(e))
    return JSONResponse(res)


@app.post("/api/direct/tools/{tool_id}/propose")
def api_direct_propose(tool_id: str, days: int = Query(30, ge=1, le=365), end: date | None = None, provider: str = "",
                       user: str = Depends(auth), _: None = Depends(same_origin)) -> dict:
    d1, d2 = _period(days, end)
    with session_scope() as s:
        try:
            return direct_service.propose(s, tool_id, d1, d2, {"provider": provider})
        except KeyError:
            raise HTTPException(404, "Нет такого инструмента")
        except ValueError as e:
            raise HTTPException(409, str(e))


@app.post("/api/direct/ask")
async def api_direct_ask(request: Request, user: str = Depends(auth), _: None = Depends(same_origin)) -> dict:
    body = await request.json()
    if not isinstance(body, dict) or not str(body.get("question") or "").strip():
        raise HTTPException(422, "Пустой вопрос")
    days = max(1, min(365, int(body.get("days") or 30)))
    d1, d2 = _period(days, None)

    def run():
        with session_scope() as s:
            return direct_service.ask(s, str(body["question"]), d1, d2, str(body.get("provider") or "") or None)

    try:
        return await run_in_threadpool(run)
    except LLMError as e:
        raise HTTPException(502, str(e))


# ------------------------------------------------------------ ИИ-агент Директа ---
from ..direct import agent as direct_agent  # noqa: E402
from ..models import DirectAgentRun  # noqa: E402


@app.post("/api/direct/agent")
async def api_agent_start(request: Request, user: str = Depends(auth), _: None = Depends(same_origin)) -> dict:
    body = await request.json()
    task = str((body or {}).get("task") or "").strip()
    if not task:
        raise HTTPException(422, "Пустое задание")
    try:
        run_id = await run_in_threadpool(direct_agent.start, task, str(body.get("provider") or ""), user)
    except LLMError as e:
        raise HTTPException(502, str(e))
    return {"id": run_id}


@app.post("/api/direct/agent/{run_id}/reply")
async def api_agent_reply(run_id: int, request: Request, user: str = Depends(auth), _: None = Depends(same_origin)) -> dict:
    body = await request.json()
    text = str((body or {}).get("text") or "").strip()
    if not text:
        raise HTTPException(422, "Пустое сообщение")
    try:
        await run_in_threadpool(direct_agent.reply, run_id, text)
    except KeyError:
        raise HTTPException(404, "Задание не найдено")
    except ValueError as e:
        raise HTTPException(409, str(e))
    return {"id": run_id}


@app.get("/api/direct/agent")
def api_agent_list(user: str = Depends(auth)) -> dict:
    with session_scope() as s:
        return {"runs": direct_agent.recent_runs(s)}


@app.get("/api/direct/agent/{run_id}")
def api_agent_get(run_id: int, user: str = Depends(auth)) -> JSONResponse:
    with session_scope() as s:
        run = s.get(DirectAgentRun, run_id)
        if not run:
            raise HTTPException(404, "Задание не найдено")
        return JSONResponse(direct_agent.run_view(s, run))


@app.post("/api/direct/changesets/{cs_id}/{verb}")
def api_changeset(cs_id: int, verb: str, user: str = Depends(auth), _: None = Depends(same_origin)) -> JSONResponse:
    fn = {"apply": direct_agent.apply_changeset, "reject": direct_agent.reject_changeset,
          "rollback": direct_agent.rollback_changeset}.get(verb)
    if not fn:
        raise HTTPException(400, "Неизвестное действие")
    with session_scope() as s:
        try:
            cs = fn(s, cs_id, f"{user} (дашборд)")
        except KeyError:
            raise HTTPException(404, "План не найден")
        except direct_agent.PlanError as e:
            raise HTTPException(409, str(e))
        return JSONResponse(direct_agent.changeset_view(cs))


@app.get("/api/rules")
def api_rules(user: str = Depends(auth)) -> dict:
    return load_rules()


@app.get("/healthz")
def healthz() -> dict:
    return {"ok": True, "time": now_local().isoformat(timespec="seconds"), "yesterday": (now_local().date() - timedelta(days=1)).isoformat()}
