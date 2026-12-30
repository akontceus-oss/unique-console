import json
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from partyhub import projects as P
from partyhub.config import get_settings, load_rules
from partyhub.db import session_scope
from partyhub.models import Touch

AUTH = ("admin", "secret")
H = {"X-Requested-With": "partyhub"}


@pytest.fixture
def client(fixed_now):
    from partyhub.web.app import app

    with TestClient(app) as c:
        yield c


def test_project_settings_overlay_and_encrypted_secrets():
    P.create_project("Crazy Drift")
    P.update_settings("crazy-drift", {"direct_token": "tok-123", "direct_client_login": "unique-marketing",
                                      "direct_mode": "sandbox", "topvisor_project_id": "111,222",
                                      "rules": {"economics": {"target_cpl": 1500}}})
    raw = P.get_project("crazy-drift")
    assert "tok-123" not in raw.secrets_enc and "tok-123" not in raw.settings_json  # ключ зашифрован
    assert get_settings().direct_token == ""  # вне проекта — общие настройки
    with P.use_project("crazy-drift"):
        s = get_settings()
        assert (s.direct_token, s.direct_client_login, s.direct_mode) == ("tok-123", "unique-marketing", "sandbox")
        assert s.business_name == "Crazy Drift" and s.dashboard_password == "secret"  # общее — из .env
        assert load_rules()["economics"]["target_cpl"] == 1500
        assert load_rules()["economics"]["target_cpb"]  # остальное — из rules.yaml
    # пустое поле ключа — «не менять», None — стереть
    P.update_settings("crazy-drift", {"direct_token": ""})
    with P.use_project("crazy-drift"):
        assert get_settings().direct_token == "tok-123"
    P.update_settings("crazy-drift", {"direct_token": None})
    with P.use_project("crazy-drift"):
        assert get_settings().direct_token == ""


def test_project_currency_code_sets_its_own_sign(client):
    """В .env знак драма; проект указал только код RUB — везде должен быть рубль, а не ֏."""
    P.create_project("Crazy Drift")
    P.update_settings("crazy-drift", {"currency": "RUB"})
    with P.use_project("crazy-drift"):
        assert get_settings().currency_symbol == "₽"
    r = client.get("/p/crazy-drift/api/datasets?days=7", auth=AUTH)
    assert r.status_code == 200 and r.json()["meta"][0]["currency"] == "₽"
    P.update_settings("crazy-drift", {"currency_symbol": "руб."})  # свой знак, если задан, важнее
    with P.use_project("crazy-drift"):
        assert get_settings().currency_symbol == "руб."
    P.create_project("Unique")  # проект без валюты — общий знак из .env
    with P.use_project("unique"):
        assert get_settings().currency_symbol == "֏"


def test_project_validation():
    P.create_project("Картинг Москва")
    assert P.get_project("karting-moskva")
    with pytest.raises(ValueError, match="уже есть"):
        P.create_project("Другой", "karting-moskva")
    with pytest.raises(ValueError):
        P.create_project("x", "Bad Slug!")
    with pytest.raises(ValueError, match="Неизвестные"):
        P.update_settings("karting-moskva", {"database_url": "sqlite:///hack.db"})
    with pytest.raises(ValueError, match="Режим"):
        P.update_settings("karting-moskva", {"direct_mode": "prod"})


def test_projects_have_separate_databases():
    P.create_project("A", "proj-a")
    P.create_project("B", "proj-b")
    for slug in ("proj-a", "proj-b"):
        with P.use_project(slug), session_scope() as s:
            s.add(Touch(source="form", system="site", external_id=slug, created_at=datetime(2026, 10, 20), phone="+37491000001"))
    with P.use_project("proj-a"), session_scope() as s:
        assert [t.external_id for t in s.query(Touch)] == ["proj-a"]
    with session_scope() as s:  # общая база не тронута
        assert s.query(Touch).count() == 0


def test_web_projects_list_create_and_cabinet(client):
    assert client.get("/", auth=AUTH).text.count("Новый проект") == 1  # список проектов
    assert client.post("/api/projects", auth=AUTH, json={"name": "Crazy Drift"}).status_code == 403  # без заголовка
    r = client.post("/api/projects", auth=AUTH, headers=H, json={"name": "Crazy Drift"})
    assert r.json() == {"slug": "crazy-drift", "url": "/p/crazy-drift/"}
    assert client.get("/api/projects", auth=AUTH).json()["projects"][0]["slug"] == "crazy-drift"
    assert client.get("/p/crazy-drift", auth=AUTH, follow_redirects=False).status_code == 307
    html = client.get("/p/crazy-drift/", auth=AUTH).text
    assert 'data-tab="connections"' in html and 'id="cx-blocks"' in html
    assert client.get("/p/nope/", auth=AUTH).status_code == 404
    assert client.get("/p/crazy-drift/api/datasets?days=7", auth=AUTH).status_code == 200


def test_web_settings_never_return_secrets_and_live_needs_confirm(client):
    client.post("/api/projects", auth=AUTH, headers=H, json={"name": "Crazy Drift"})
    r = client.post("/p/crazy-drift/api/project/settings", auth=AUTH, headers=H,
                    json={"direct_token": "tok-xyz", "direct_mode": "sandbox"})
    assert r.json() == {"ok": True}
    view = client.get("/p/crazy-drift/api/project", auth=AUTH).json()
    assert "tok-xyz" not in json.dumps(view)
    direct = next(b for b in view["blocks"] if b["id"] == "direct")
    tok = next(f for f in direct["fields"] if f["key"] == "direct_token")
    assert tok["set"] is True and tok["value"] == "" and direct["connected"] is True
    assert view["webhooks"]["tilda"].endswith(f"/p/crazy-drift/api/webhooks/tilda?token={view['webhook_token']}")
    assert client.post("/p/crazy-drift/api/project/settings", auth=AUTH, headers=H, json={"direct_mode": "live"}).status_code == 409
    assert client.post("/p/crazy-drift/api/project/settings", auth=AUTH, headers=H,
                       json={"direct_mode": "live", "confirm_live": True}).status_code == 200
    assert client.post("/api/project/settings", auth=AUTH, headers=H, json={}).status_code == 404  # вне проекта
    chk = client.post("/p/crazy-drift/api/project/check/topvisor", auth=AUTH, headers=H).json()
    assert chk["status"] == "skip"


def test_tilda_and_site_forms_go_to_their_project(client):
    client.post("/api/projects", auth=AUTH, headers=H, json={"name": "Crazy Drift"})
    token = client.get("/p/crazy-drift/api/project", auth=AUTH).json()["webhook_token"]
    base = "/p/crazy-drift/api/webhooks"
    assert client.post(f"{base}/tilda?token=bad", data={"Phone": "1"}).status_code == 403
    assert client.post(f"{base}/tilda?token={token}", data={"test": "test"}).text == "ok"  # проверка Tilda
    r = client.post(f"{base}/tilda?token={token}", data={
        "Name": "Анна", "Phone": "+374 91 23-45-67", "tranid": "9001:42", "formid": "form1",
        "COOKIES": "utm_source=yandex; utm_campaign=777; _ym_uid=123"})
    assert r.text == "ok"
    assert client.post(f"{base}/form?token={token}", json={"id": "s1", "phone": "091000002"}).json() == {"ok": True}
    with P.use_project("crazy-drift"), session_scope() as s:
        touches = {t.system: t for t in s.query(Touch)}
    t = touches["tilda"]
    assert (t.phone, t.name, t.utm_source, t.utm_campaign, t.external_id) == ("+37491234567", "Анна", "yandex", "777", "tilda-9001:42")
    assert "site" in touches
    with session_scope() as s:
        assert s.query(Touch).count() == 0


def test_scheduler_tick_runs_each_project_once_per_day(monkeypatch, fixed_now):
    from partyhub import jobs
    from partyhub.projects import reset_current, set_current

    P.create_project("A", "proj-a")
    P.create_project("B", "proj-b")
    ran = []
    monkeypatch.setattr(jobs, "_run", lambda name: ran.append((P.current_slug(), name)))
    monkeypatch.setattr(jobs, "_ran_today", lambda name: False)
    state = {}
    for _ in range(2):
        for slug in jobs._project_slugs():
            token = set_current(slug)
            try:
                jobs._tick(slug, state)
            finally:
                reset_current(token)
    # 07:00: утренний сбор (06:00) пора, отчёт (09:00) ещё нет; заявки — раз в 10 минут
    # плюс сбор «за сегодня»: Метрика раз в 10 минут, Директ раз в 30 — тоже по разу на проект
    assert sorted(ran) == sorted([(p, n) for p in ("proj-a", "proj-b")
                                  for n in ("daily", "leads", "live:metrika", "live:direct")])


def test_metrika_and_topvisor_pickers(client, monkeypatch):
    from partyhub.collectors import metrika, topvisor

    client.post("/api/projects", auth=AUTH, headers=H, json={"name": "Crazy Drift"})
    client.post("/p/crazy-drift/api/project/modules", auth=AUTH, headers=H, json={"block": "topvisor", "on": True})  # новый проект — без Топвизора
    assert client.get("/p/crazy-drift/api/project/metrika/counters", auth=AUTH).status_code == 409  # нет токена
    client.post("/p/crazy-drift/api/project/settings", auth=AUTH, headers=H,
                json={"metrika_token": "m", "topvisor_user_id": "1", "topvisor_api_key": "k"})
    monkeypatch.setattr(metrika.MetrikaClient, "counters", lambda self: [{"id": "555", "name": "Сайт", "site": "crazy.example"}])
    monkeypatch.setattr(metrika.MetrikaClient, "goals", lambda self, c: [{"id": "9", "name": f"Заявка {c}", "type": "action"}])
    monkeypatch.setattr(topvisor.TopvisorClient, "projects", lambda self: [
        {"id": 7, "name": "Crazy", "searchers": [{"name": "Яндекс", "regions": [{"index": 213, "name": "Москва"}]}]}])
    assert client.get("/p/crazy-drift/api/project/metrika/counters", auth=AUTH).json()["counters"][0]["id"] == "555"
    assert client.get("/p/crazy-drift/api/project/metrika/goals?counter=555", auth=AUTH).json()["goals"][0]["name"] == "Заявка 555"
    assert client.get("/p/crazy-drift/api/project/metrika/goals?counter=x", auth=AUTH).status_code == 422
    tv = client.get("/p/crazy-drift/api/project/topvisor/projects", auth=AUTH).json()["projects"][0]
    assert tv["regions"] == [{"index": "213", "name": "Москва · Яндекс"}]


def test_metrika_several_counters_upload_to_first():
    from partyhub.collectors.metrika import MetrikaClient

    c = MetrikaClient("t", "111, 222")
    assert c.counter_id == "111,222" and c.counter_ids[0] == "111"


def test_archive_restore_and_purge_after_30_days(client):
    from datetime import timedelta

    from partyhub.jobs import _project_slugs

    P.create_project("Crazy Drift")
    P.create_project("Картинг")
    with P.use_project("karting"):
        with session_scope() as s:
            s.add(Touch(phone="+37400000000", source="form", external_id="t1", created_at=datetime(2026, 1, 1)))
    assert {p["slug"] for p in client.get("/api/projects", auth=AUTH).json()["projects"]} == {"crazy-drift", "karting"}
    assert client.post("/api/projects/karting/archive", auth=AUTH).status_code == 403  # без заголовка дашборда
    r = client.post("/api/projects/karting/archive", auth=AUTH, headers=H)
    assert r.status_code == 200 and r.json()["purge_at"]
    assert [p["slug"] for p in client.get("/api/projects", auth=AUTH).json()["projects"]] == ["crazy-drift"]
    arch = client.get("/api/projects?status=archived", auth=AUTH).json()["projects"]
    assert [p["slug"] for p in arch] == ["karting"] and arch[0]["purge_at"]
    assert _project_slugs() == ["crazy-drift"]  # архивный не собирается и не шлёт отчёты
    assert client.get("/p/karting/api/project", auth=AUTH).status_code == 200  # открыть по-прежнему можно

    archived_at = P.get_project("karting").archived_at
    assert P.purge_expired(archived_at + timedelta(days=29)) == []  # ещё рано
    client.post("/api/projects/karting/restore", auth=AUTH, headers=H)
    assert P.get_project("karting").archived_at is None
    assert P.purge_expired(archived_at + timedelta(days=31)) == []  # восстановленный не удаляется

    P.archive_project("karting")
    assert P.purge_expired(P.get_project("karting").archived_at + timedelta(days=30)) == ["karting"]
    assert P.get_project("karting") is None
    P.create_project("Картинг")  # данные ушли вместе с проектом
    with P.use_project("karting"):
        with session_scope() as s:
            assert s.query(Touch).count() == 0
    assert client.post("/api/projects/nope/archive", auth=AUTH, headers=H).status_code == 404


def test_all_projects_archived_does_not_fall_back_to_env_database():
    from partyhub.jobs import _project_slugs

    assert _project_slugs() == [None]  # проектов нет — общая база, как раньше
    P.create_project("Crazy Drift")
    P.archive_project("crazy-drift")
    assert _project_slugs() == []


def test_platform_table_gets_archived_at_column(tmp_path, monkeypatch):
    import sqlite3

    db = tmp_path / "old-platform.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE platform_projects (id INTEGER PRIMARY KEY, slug VARCHAR(40) UNIQUE, name VARCHAR(200), "
                "created_at DATETIME, settings_json TEXT, secrets_enc TEXT, rules_json TEXT, version INTEGER)")
    con.execute("INSERT INTO platform_projects (slug, name, settings_json, secrets_enc, rules_json, version) "
                "VALUES ('old', 'Старый', '{}', '', '{}', 1)")
    con.commit()
    con.close()
    monkeypatch.setenv("PLATFORM_DATABASE_URL", f"sqlite:///{db}")
    get_settings.cache_clear()
    from partyhub.config import base_settings

    getattr(base_settings, "cache_clear", lambda: None)()
    P.reset_platform()
    assert [p.slug for p in P.list_projects()] == ["old"]
    P.archive_project("old")
    assert P.list_projects() == [] and P.get_project("old").archived_at


def test_collect_now_button(client, monkeypatch):
    from partyhub import jobs
    from partyhub.collectors import topvisor

    client.post("/api/projects", auth=AUTH, headers=H, json={"name": "Crazy Drift"})
    client.post("/p/crazy-drift/api/project/modules", auth=AUTH, headers=H, json={"block": "topvisor", "on": True})  # новый проект — без Топвизора
    st = client.get("/p/crazy-drift/api/project/collect", auth=AUTH).json()
    assert st["blocks"]["topvisor"] == [] and st["schedule"]["daily"]
    # без ключей сбор честно говорит «не настроено»
    r = client.post("/p/crazy-drift/api/project/collect/topvisor", auth=AUTH, headers=H).json()
    assert r["results"][0]["status"] == "skipped" and "Подключения" in r["results"][0]["message"]
    client.post("/p/crazy-drift/api/project/settings", auth=AUTH, headers=H,
                json={"topvisor_user_id": "1", "topvisor_api_key": "k", "topvisor_project_id": "7"})
    monkeypatch.setattr(topvisor.TopvisorCollector, "collect", lambda self, s, d1, d2: 42)
    r = client.post("/p/crazy-drift/api/project/collect/topvisor", auth=AUTH, headers=H).json()
    assert r["results"][0]["status"] == "ok" and r["results"][0]["rows"] == 42 and r["days"] == 30
    last = client.get("/p/crazy-drift/api/project/collect", auth=AUTH).json()["blocks"]["topvisor"][0]
    assert last["status"] == "ok" and last["rows"] == 42
    assert client.post("/p/crazy-drift/api/project/collect/general", auth=AUTH, headers=H).status_code == 404
    assert client.post("/p/crazy-drift/api/project/collect/topvisor", auth=AUTH).status_code == 403


def test_bad_timezone_is_rejected_and_scheduler_survives(monkeypatch, capsys):
    from partyhub import jobs

    P.create_project("TZ", "proj-tz")
    with pytest.raises(ValueError, match="часовой пояс"):
        P.update_settings("proj-tz", {"timezone": "Moskoy"})
    with pytest.raises(ValueError, match="две латинские"):
        P.update_settings("proj-tz", {"phone_region": "Россия"})
    P.update_settings("proj-tz", {"timezone": "Europe/Moscow"})
    # даже если неверный пояс уже лежит в базе, журнал планировщика не падает
    monkeypatch.setattr(jobs, "now_local", lambda: (_ for _ in ()).throw(KeyError("Moskoy")))
    assert "UTC" in jobs._stamp()


def test_topvisor_schedule_read_and_edit(client, monkeypatch):
    from partyhub.collectors import topvisor

    client.post("/api/projects", auth=AUTH, headers=H, json={"name": "Crazy Drift"})
    client.post("/p/crazy-drift/api/project/modules", auth=AUTH, headers=H, json={"block": "topvisor", "on": True})  # новый проект — без Топвизора
    assert client.get("/p/crazy-drift/api/project/topvisor/schedule", auth=AUTH).status_code == 409  # нет ключа
    client.post("/p/crazy-drift/api/project/settings", auth=AUTH, headers=H,
                json={"topvisor_user_id": "1", "topvisor_api_key": "k", "topvisor_project_id": "7"})
    calls = []
    stored = {"7": [{"days": ["MONDAY"], "times": [{"hour": 0, "minute": 0}]}]}

    def call(self, method, body):
        calls.append((method, body))
        if method == "get/projects_2/projects":
            return [{"id": 7, "name": "Crazy", "site": "crazy.example"}]
        if method == "get/schedule_2":
            return {"schedule": stored.get(str(body["target_id"]), []), "settings": []}
        if method == "edit/schedule_2":
            stored[str(body["target_id"])] = body["schedule"]
        if method == "del/schedule_2":
            stored.pop(str(body["target_id"]), None)
        return {}

    monkeypatch.setattr(topvisor.TopvisorClient, "call", call)
    got = client.get("/p/crazy-drift/api/project/topvisor/schedule", auth=AUTH).json()
    assert got["projects"] == [{"id": "7", "name": "Crazy", "site": "crazy.example", "schedule": stored["7"]}]

    url = "/p/crazy-drift/api/project/topvisor/schedule"
    r = client.post(url, auth=AUTH, headers=H, json={"project_id": "7", "days": ["THURSDAY", "MONDAY"], "hour": 3, "minute": 30})
    assert r.status_code == 200
    assert calls[-1] == ("edit/schedule_2", {"type": "positions_go", "target_id": 7,
                                             "schedule": [{"days": ["MONDAY", "THURSDAY"], "times": [{"hour": "3", "minute": "30"}]}]})
    every = list(topvisor.WEEKDAYS)
    client.post(url, auth=AUTH, headers=H, json={"project_id": "7", "days": every, "hour": 1, "minute": 0})
    assert calls[-1][1]["schedule"][0]["days"] == ["ALL"]
    client.post(url, auth=AUTH, headers=H, json={"project_id": "7", "days": [], "hour": 0, "minute": 0})
    assert calls[-1] == ("del/schedule_2", {"type": "positions_go", "target_id": 7}) and "7" not in stored
    # чужой проект, кривые дни и время, запрос без заголовка дашборда — отказ, в Топвизор ничего не уходит
    n = len(calls)
    assert client.post(url, auth=AUTH, headers=H, json={"project_id": "8", "days": ["MONDAY"]}).status_code == 422
    assert client.post(url, auth=AUTH, headers=H, json={"project_id": "7", "days": ["FUNDAY"]}).status_code == 422
    assert client.post(url, auth=AUTH, headers=H, json={"project_id": "7", "days": ["MONDAY"], "hour": 24}).status_code == 422
    assert client.post(url, auth=AUTH, json={"project_id": "7", "days": ["MONDAY"]}).status_code == 403
    assert len(calls) == n


def test_project_targets_override_and_reset(client):
    """Андрей 09.12: цели цены заявки / брони / конверсии меняются в «Подключениях», пустое — общая цель."""
    client.post("/api/projects", auth=AUTH, headers=H, json={"name": "Crazy Drift"})
    base = client.get("/p/crazy-drift/api/project", auth=AUTH).json()["economics"]
    assert base["target_cpl"] == 6000 and base["target_cpb"] == 18000
    r = client.post("/p/crazy-drift/api/project/targets", auth=AUTH, headers=H,
                    json={"target_cpl": "3 500", "target_cpb": 12000, "target_conversion": 0.45, "average_check": None})
    assert r.status_code == 200, r.text
    view = client.get("/p/crazy-drift/api/project", auth=AUTH).json()
    assert view["rules"]["economics"] == {"target_cpl": 3500, "target_cpb": 12000, "target_conversion": 0.45}
    assert view["economics"]["target_cpl"] == 3500 and view["economics"]["average_check"] == base["average_check"]
    kpi = {k["metric"]: k["value"] for k in client.get("/p/crazy-drift/api/datasets?days=7", auth=AUTH).json()["kpi"]}
    assert kpi["target_cpl"] == 3500 and kpi["target_cpb"] == 12000
    assert client.post("/p/crazy-drift/api/project/targets", auth=AUTH, headers=H, json={"target_conversion": 2}).status_code == 422
    assert client.post("/p/crazy-drift/api/project/targets", auth=AUTH, headers=H, json={"target_cpl": "abc"}).status_code == 422
    assert client.post("/p/crazy-drift/api/project/targets", auth=AUTH, headers=H, json={"limits": 1}).status_code == 422
    client.post("/p/crazy-drift/api/project/targets", auth=AUTH, headers=H,
                json={"target_cpl": None, "target_cpb": None, "target_conversion": None})
    view = client.get("/p/crazy-drift/api/project", auth=AUTH).json()
    assert "economics" not in view["rules"] and view["economics"]["target_cpl"] == 6000


def test_director_sees_only_project_page(client, monkeypatch):
    """Андрей 11.12: у директора свой вход — страница проекта и данные на просмотр, больше ничего."""
    monkeypatch.setenv("DIRECTOR_PASSWORD", "boss-pass-1")
    get_settings.cache_clear()
    client.post("/api/projects", auth=AUTH, headers=H, json={"name": "Crazy Drift"})
    D = ("director", "boss-pass-1")
    r = client.get("/", auth=D, follow_redirects=False)
    assert r.status_code == 307 and r.headers["location"] == "/p/crazy-drift/"
    page = client.get("/p/crazy-drift/", auth=D)
    assert page.status_code == 200 and 'data-role="director"' in page.text
    assert 'data-role="director"' not in client.get("/p/crazy-drift/", auth=AUTH).text
    assert client.get("/p/crazy-drift/api/datasets?days=7", auth=D).status_code == 200
    assert client.get("/p/crazy-drift/api/project", auth=D).status_code == 403  # ключи и настройки — нет
    assert client.get("/api/projects", auth=D).status_code == 403
    assert client.post("/p/crazy-drift/api/project/targets", auth=D, headers=H, json={"target_cpl": 1}).status_code == 403
    assert client.post("/p/crazy-drift/api/project/collect/metrika", auth=D, headers=H).status_code == 403
    assert client.get("/p/crazy-drift/", auth=("director", "wrong")).status_code == 401
    monkeypatch.delenv("DIRECTOR_PASSWORD")
    get_settings.cache_clear()
    assert client.get("/p/crazy-drift/", auth=D).status_code == 401  # пароль не задан — входа нет


def test_bookings_history_upload(client):
    """Андрей 11.12: история броней по дням из Google-таблицы «Брони» — файлом, заменяет прежнюю, идёт в «Брони по дням»."""
    client.post("/api/projects", auth=AUTH, headers=H, json={"name": "Crazy Drift"})
    up = lambda text: client.post("/p/crazy-drift/api/project/bookings-history", auth=AUTH, headers={"X-Requested-With": "partyhub"},
                                  files={"file": ("h.csv", text.encode(), "text/csv")})
    assert up("дата,брони\nвчера,3\n").status_code == 422
    r = up("дата;брони\n2025-12-03;4\n04.12.2025;2\n2025-12-03;1\n2024-12-31;5\n")
    assert r.status_code == 200, r.text
    assert r.json()["days"] == 3 and r.json()["bookings"] == 12 and r.json()["from"] == "2024-12-31"
    d = client.get("/p/crazy-drift/api/datasets?days=7&end=2026-12-10", auth=AUTH).json()
    by = {(x["year"], x["month"]): x["bookings"] for x in d["bookings_by_month"]}
    assert by[(2025, 12)] == 7 and by[(2024, 12)] == 5
    assert d["bookings_by_day_meta"][0]["history_until"] == "2025-12-04"
    assert up("2025-12-05,1\n").json()["days"] == 1  # новый файл заменяет прежний


def test_party_history_upload(client):
    """Андрей 11.12: праздники YCLIENTS — «праздник;продано;кол-во»; брони по дням считаются из дня продажи."""
    client.post("/api/projects", auth=AUTH, headers=H, json={"name": "Crazy Drift"})
    r = client.post("/p/crazy-drift/api/project/bookings-history", auth=AUTH, headers={"X-Requested-With": "partyhub"},
                    files={"file": ("p.csv", "праздник;продано;кол-во\n2025-12-20;2025-12-05;2\n2025-12-27;2025-12-05;1\n2026-01-10;2025-12-15;3\n".encode(), "text/csv")})
    assert r.status_code == 200, r.text
    assert r.json()["parties"] == 6 and r.json()["bookings"] == 6 and r.json()["days"] == 2
    d = client.get("/p/crazy-drift/api/datasets?days=7&end=2026-12-10", auth=AUTH).json()
    pm = {(x["year"], x["month"]): x for x in d["parties_by_month"]}
    assert pm[(2025, 12)]["parties"] == 3 and pm[(2026, 1)]["parties"] == 3


def test_kpi_no_compare_before_december(client):
    """Андрей 12.12: заявки, брони и Директ сравниваем только с периодами с 1 декабря 2026; заходы — как раньше."""
    client.post("/api/projects", auth=AUTH, headers=H, json={"name": "Crazy Drift"})
    k = {r["metric"]: r for r in client.get("/p/crazy-drift/api/datasets?days=11&end=2026-12-11", auth=AUTH).json()["dash_kpi"]}
    for m in ("leads_all", "leads_qualified", "bookings_all", "cost", "cpb"):
        assert k[m]["previous"] is None and k[m]["change"] is None, m
    k = {r["metric"]: r for r in client.get("/p/crazy-drift/api/datasets?days=7&end=2026-12-20", auth=AUTH).json()["dash_kpi"]}
    assert k["leads_all"]["previous"] is not None


def test_modules_on_off(client, monkeypatch):
    """Андрей 13.12.2026: блоки «Подключений» выключаются; выключенный не собирается и его ключи не действуют."""
    from partyhub import jobs
    from partyhub.config import get_settings
    from partyhub.projects import use_project

    client.post("/api/projects", auth=AUTH, headers=H, json={"name": "Дараванд", "slug": "daravand"})
    v = client.get("/p/daravand/api/project", auth=AUTH).json()
    on = {b["id"] for b in v["blocks"] if b["enabled"]}
    assert on == {"general", "director", "weather", "bookings", "forms", "direct", "metrika"}  # новый проект — базовый набор
    assert next(b for b in v["blocks"] if b["id"] == "direct")["goals"] == ["target_cpl", "target_cpb"]
    assert "average_check" in next(b for b in v["blocks"] if b["id"] == "bookings")["goals"]
    assert v["goal_fields"]["average_check"]["label"].startswith("Средний чек праздника")
    # тип бизнеса — гостиница: «средний чек брони»
    assert client.post("/p/daravand/api/project/settings", auth=AUTH, headers=H, json={"business_kind": "hotel"}).status_code == 200
    assert client.post("/p/daravand/api/project/settings", auth=AUTH, headers=H, json={"business_kind": "x"}).status_code == 422
    assert client.get("/p/daravand/api/project", auth=AUTH).json()["goal_fields"]["average_check"]["label"].startswith("Средний чек брони")
    # тип бизнеса — SEO-проект
    assert client.post("/p/daravand/api/project/settings", auth=AUTH, headers=H, json={"business_kind": "seo"}).status_code == 200
    v = client.get("/p/daravand/api/project", auth=AUTH).json()
    assert v["business_kind"] == "seo" and "seo" in v["kinds"]
    assert client.post("/p/daravand/api/project/settings", auth=AUTH, headers=H, json={"business_kind": "hotel"}).status_code == 200
    # ключ Callibri есть, но блок выключен — в настройках проекта его нет, сбор пропускается
    client.post("/p/daravand/api/project/modules", auth=AUTH, headers=H, json={"block": "callibri", "on": True})
    client.post("/p/daravand/api/project/settings", auth=AUTH, headers=H, json={"callibri_token": "t", "callibri_email": "a@b"})
    with use_project("daravand"):
        assert get_settings().callibri_token == "t"
    r = client.post("/p/daravand/api/project/modules", auth=AUTH, headers=H, json={"block": "callibri", "on": False})
    assert r.json()["modules_off"] and "callibri" in r.json()["modules_off"]
    with use_project("daravand"):
        assert get_settings().callibri_token == "" and not get_settings().module_on("callibri")
        assert jobs.collect(only=["callibri"]) == []
        assert jobs.live_sync("direct")["status"] == "off"
    assert client.post("/p/daravand/api/project/collect/callibri", auth=AUTH, headers=H).status_code == 409
    assert client.post("/p/daravand/api/project/modules", auth=AUTH, headers=H, json={"block": "general", "on": False}).status_code == 422
    # включили обратно — ключ на месте
    client.post("/p/daravand/api/project/modules", auth=AUTH, headers=H, json={"block": "callibri", "on": True})
    with use_project("daravand"):
        assert get_settings().callibri_token == "t"
    # формы сайта выключены — заявки по адресу проекта не принимаются
    tok = client.get("/p/daravand/api/project", auth=AUTH).json()["webhook_token"]
    client.post("/p/daravand/api/project/modules", auth=AUTH, headers=H, json={"block": "forms", "on": False})
    assert client.post(f"/p/daravand/api/webhooks/form?token={tok}", json={"phone": "+37491000000"}).status_code == 404
    meta = client.get("/p/daravand/api/datasets", auth=AUTH).json()["meta"][0]
    assert meta["kind"] == "hotel" and "forms" in meta["off"]
    # Метрика сайта выключена, карточка Яндекс Бизнеса включена — токен Метрики остаётся для карточки
    client.post("/p/daravand/api/project/settings", auth=AUTH, headers=H, json={"metrika_token": "m", "metrika_counter_id": "1"})
    client.post("/p/daravand/api/project/modules", auth=AUTH, headers=H, json={"block": "ybiz", "on": True})
    client.post("/p/daravand/api/project/modules", auth=AUTH, headers=H, json={"block": "metrika", "on": False})
    with use_project("daravand"):
        assert get_settings().metrika_token == "m" and get_settings().metrika_counter_id == ""


def test_old_project_keeps_all_modules():
    """Проект без поля modules_off (созданный до 13.12.2026) — всё включено."""
    import json

    from partyhub import projects as P

    P.create_project("Старый", "old")
    with P.platform_session() as s:
        p = s.scalar(P.select(P.Project).where(P.Project.slug == "old"))
        d = json.loads(p.settings_json); d.pop("modules_off"); p.settings_json = json.dumps(d)
    assert all(b["enabled"] for b in P.public_view(P.get_project("old"))["blocks"])


def test_megafon_keys_go_from_console_to_panel(client, monkeypatch):
    """«Подключения → ВАТС МегаФон»: ключи хранятся в консоли зашифрованными и передаются в панель заявок."""
    import httpx

    sent = []

    class Resp:
        status_code = 200

        def __init__(self, data): self.data = data
        def json(self): return self.data
        def raise_for_status(self): pass

    def fake_post(url, json=None, headers=None, timeout=None):
        sent.append((url, json, headers))
        return Resp({"changed": ["crm_token"], "webhook": bool(json["crm_token"]), "ats": bool(json["ats_url"] and json["ats_key"]),
                     "ats_domain": "vats134956.megapbx.ru", "ats_check": "ok", "last_call_at": "2026-12-14T10:22:00",
                     "stats": {"total": 8, "missed": 2, "with_record": 5}, "managers_with_login": 2, "unlinked_users": ["egor"]})

    monkeypatch.setattr(httpx, "post", fake_post)
    client.post("/api/projects", auth=AUTH, headers=H, json={"name": "Crazy Drift"})
    base = "/p/crazy-drift/api/project"
    assert client.post(f"{base}/check/megafon", auth=AUTH, headers=H).json()["status"] == "skip"   # нет панели заявок
    for block in ("zayavki", "megafon"):                # в новом проекте блоки включаются кнопкой
        assert client.post(f"{base}/modules", auth=AUTH, headers=H, json={"block": block, "on": True}).status_code == 200
    client.post(f"{base}/settings", auth=AUTH, headers=H,
                json={"zayavki_url": "https://zayavki.example.ru/", "zayavki_export_token": "out-tok"})
    assert "впишите адрес АТС" in client.post(f"{base}/check/megafon", auth=AUTH, headers=H).json()["message"]
    assert sent == []
    r = client.post(f"{base}/settings", auth=AUTH, headers=H, json={
        "megafon_ats_url": "https://vats134956.megapbx.ru/crmapi/v1", "megafon_ats_key": "ats-key-1", "megafon_crm_key": "crm-key-12345"})
    assert r.json() == {"ok": True}
    url, body, headers = sent[-1]                       # сохранение сразу передаёт ключи панели
    assert url == "https://zayavki.example.ru/api/telephony/settings" and headers == {"X-Export-Token": "out-tok"}
    assert body == {"ats_url": "https://vats134956.megapbx.ru/crmapi/v1", "ats_key": "ats-key-1", "crm_token": "crm-key-12345"}
    view = client.get(base, auth=AUTH).json()
    assert "ats-key-1" not in json.dumps(view) and "crm-key-12345" not in json.dumps(view)
    block = next(b for b in view["blocks"] if b["id"] == "megafon")
    assert block["group"] == "sales" and block["connected"] is True and block["check"] == "megafon"
    chk = client.post(f"{base}/check/megafon", auth=AUTH, headers=H).json()
    assert chk["status"] == "ok", chk
    assert "ключи переданы в панель заявок" in chk["message"] and "АТС vats134956.megapbx.ru отвечает" in chk["message"]
    assert "звонков за 7 дней 8 (пропущенных 2, с записью 5)" in chk["message"] and "egor" in chk["message"]

    class Old(Resp):
        status_code = 404
    monkeypatch.setattr(httpx, "post", lambda *a, **k: Old({}))
    old = client.post(f"{base}/check/megafon", auth=AUTH, headers=H).json()
    assert old["status"] == "error" and "ещё не обновлена" in old["message"]


def test_create_with_business_kind(client):
    """Андрей 17.12.2026: направление бизнеса выбирается из списка при создании проекта."""
    lst = client.get("/api/projects", auth=AUTH).json()
    assert lst["kinds"] == {"party": "Детские дни рождения", "hotel": "Гостиницы и отели", "seo": "SEO-проект", "dental": "Стоматологии",
                            "personal": "Личный сайт"}
    assert client.post("/api/projects", auth=AUTH, headers=H, json={"name": "Зубы", "business_kind": "x"}).status_code == 422
    assert client.get("/api/projects", auth=AUTH).json()["projects"] == []  # с неверным направлением проект не создан
    r = client.post("/api/projects", auth=AUTH, headers=H, json={"name": "Зубы", "slug": "zuby", "business_kind": "dental"})
    assert r.status_code == 200
    v = client.get("/p/zuby/api/project", auth=AUTH).json()
    assert v["business_kind"] == "dental" and v["goal_fields"]["average_check"]["label"].startswith("Средний чек приёма")
    p = client.get("/api/projects", auth=AUTH).json()["projects"][0]
    assert p["kind"] == "dental" and p["kind_title"] == "Стоматологии"
    # без направления — как раньше, детские дни рождения
    client.post("/api/projects", auth=AUTH, headers=H, json={"name": "Crazy Drift"})
    assert client.get("/p/crazy-drift/api/project", auth=AUTH).json()["business_kind"] == "party"


def test_hotel_gauges_and_gbp_tile():
    """Андрей 17.12.2026: у гостиниц «Погода в бизнесе» без праздников месяца, целевых в работе и цен Директа;
    переходы из Google Бизнес-профиля — отдельная плитка."""
    from partyhub.pipeline.business_weather import KIND_HIDE_GAUGES
    from partyhub.pipeline.channels import TILE_NAMES, traffic_tile

    assert KIND_HIDE_GAUGES["hotel"] == {"parties_month", "in_work", "cpb", "cpl"}
    assert TILE_NAMES["gbp"] == "Google Бизнес-профиль"
    assert traffic_tile("organic", "Google", "", "", "gbp") == "gbp"
    assert traffic_tile("referral", "", "", "maps.google.com") == "gbp"
    assert traffic_tile("referral", "", "", "Яндекс Карты") == "maps"
    assert traffic_tile("organic", "Google", "") == "search_google"


def test_personal_site_kind_with_subkind(client):
    """Андрей 19.12.2026: направление «Личный сайт» с подтипом «Фотограф»; ведёт себя как SEO-проект."""
    from partyhub.config import SITE_ONLY_KINDS

    assert {"seo", "personal"} <= SITE_ONLY_KINDS
    r = client.post("/api/projects", auth=AUTH, headers=H, json={"name": "Сайт Кристина", "slug": "kristina", "business_kind": "personal"})
    assert r.status_code == 200
    base = "/p/kristina/api/project"
    v = client.get(base, auth=AUTH).json()
    assert v["business_kind"] == "personal" and v["business_subkind"] == "" and v["subkinds"] == {"personal": {"photographer": "Фотограф"}}
    assert v["goal_fields"]["average_check"]["label"].startswith("Средний чек заявки")
    assert client.post(f"{base}/settings", auth=AUTH, headers=H, json={"business_subkind": "x"}).status_code == 422
    assert client.post(f"{base}/settings", auth=AUTH, headers=H, json={"business_subkind": "photographer"}).status_code == 200
    assert client.get(base, auth=AUTH).json()["business_subkind"] == "photographer"
    p = client.get("/api/projects", auth=AUTH).json()["projects"][0]
    assert p["kind"] == "personal" and p["kind_title"] == "Личный сайт · Фотограф"
    meta = client.get("/p/kristina/api/datasets", auth=AUTH).json()["meta"][0]
    assert meta["kind"] == "personal" and meta["subkind"] == "photographer"
    # у направления без подтипов подтип не принимается, а при смене направления прежний стирается
    assert client.post(f"{base}/settings", auth=AUTH, headers=H, json={"business_kind": "seo", "business_subkind": "photographer"}).status_code == 422
    assert client.post(f"{base}/settings", auth=AUTH, headers=H, json={"business_kind": "seo"}).status_code == 200
    v = client.get(base, auth=AUTH).json()
    assert v["business_kind"] == "seo" and v["business_subkind"] == ""


def test_project_director_login_is_isolated(client, monkeypatch):
    """Андрей 25.12: у Дараванда свой вход директора; директор Crazy Drift (общий из .env) туда не попадает, и наоборот."""
    monkeypatch.setenv("DIRECTOR_PASSWORD", "boss-pass-1")
    get_settings.cache_clear()
    client.post("/api/projects", auth=AUTH, headers=H, json={"name": "Crazy Drift"})
    client.post("/api/projects", auth=AUTH, headers=H, json={"name": "Daravand"})
    r = client.post("/p/daravand/api/project/settings", auth=AUTH, headers=H,
                    json={"director_user": "daravand", "director_password": "dar-pass-1"})
    assert r.status_code == 200, r.text
    CD, DV = ("director", "boss-pass-1"), ("daravand", "dar-pass-1")
    assert 'data-role="director"' in client.get("/p/daravand/", auth=DV).text
    assert client.get("/p/daravand/api/worklog", auth=DV).status_code == 200
    assert client.get("/p/daravand/", auth=CD).status_code == 401  # общий директор — не в Дараванд
    assert client.get("/p/crazy-drift/", auth=DV).status_code == 401  # директор Дараванда — не в Crazy Drift
    assert client.get("/p/crazy-drift/", auth=CD).status_code == 200
    # вход формой внутри проекта и кука только этого проекта
    page = client.get("/p/daravand/login")
    assert 'action="/p/daravand/login"' in page.text
    c2 = TestClient(client.app)
    r = c2.post("/p/daravand/login", data={"username": "daravand", "password": "dar-pass-1", "next": "/p/daravand/"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/p/daravand/"
    assert c2.get("/p/daravand/api/datasets?days=7").status_code == 200
    assert c2.get("/p/crazy-drift/api/datasets?days=7").status_code == 401
    assert c2.post("/p/daravand/api/worklog", headers=H, json={"done_on": "2026-12-22", "title": "x"}).status_code == 403
    assert c2.post("/login", data={"username": "daravand", "password": "dar-pass-1"}).status_code == 401  # общий вход его не знает


def test_worklog_weekly_report(client):
    """Андрей 25.12: отчёт о работе по неделям — выполнено, в работе, план на следующую неделю, резюме."""
    client.post("/api/projects", auth=AUTH, headers=H, json={"name": "Daravand"})
    items = [
        {"done_on": "2026-12-22", "area": "Сайт и SEO", "title": "Подключили Search Console", "result": "Видны все запросы Google", "author": "Claude"},
        {"done_on": "2026-12-23", "area": "Карты и отзывы", "title": "Карточка Яндекс Бизнеса в консоли", "status": "done"},
        {"done_on": "2026-12-24", "area": "Сайт и SEO", "title": "Семантика hy/ru/en", "status": "progress"},
        {"done_on": "2026-12-29", "area": "Реклама", "title": "Запуск Директа", "status": "Запланировано"},
    ]
    r = client.post("/p/daravand/api/worklog", auth=AUTH, headers=H, json={"items": items})
    assert r.status_code == 200, r.text
    ids = r.json()["ids"]
    assert client.post("/p/daravand/api/worklog", auth=AUTH, headers=H, json={"done_on": "вчера", "title": "x"}).status_code == 422
    assert client.post("/p/daravand/api/worklog", auth=AUTH, headers=H, json={"done_on": "2026-12-22", "title": ""}).status_code == 422
    assert client.post("/p/daravand/api/worklog", auth=AUTH, json={"done_on": "2026-12-22", "title": "x"}).status_code == 403  # без заголовка
    client.post("/p/daravand/api/worklog/week", auth=AUTH, headers=H, json={"week": "2026-12-24", "summary": "Неделя подключений."})
    rep = client.get("/p/daravand/api/worklog", auth=AUTH).json()
    w = next(x for x in rep["weeks"] if x["week_start"] == "2026-12-21")
    assert w["summary"] == "Неделя подключений." and w["counts"] == {"done": 2, "progress": 1, "plan": 1}
    assert w["plan_next"][0]["title"] == "Запуск Директа" and rep["can_edit"] is True
    # правка и удаление
    client.post("/p/daravand/api/worklog", auth=AUTH, headers=H, json={"id": ids[0], "done_on": "2026-12-22", "title": "Search Console подключена"})
    assert client.delete(f"/p/daravand/api/worklog/{ids[1]}", auth=AUTH, headers=H).status_code == 200
    w = client.get("/p/daravand/api/worklog", auth=AUTH).json()["weeks"]
    w = next(x for x in w if x["week_start"] == "2026-12-21")
    assert [x["title"] for x in w["done"]] == ["Search Console подключена"]
