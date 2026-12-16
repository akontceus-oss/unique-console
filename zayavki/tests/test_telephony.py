"""ВАТС МегаФон: приём звонков, привязка к заявке и менеджеру, ответ на contact, выгрузка для консоли."""
from datetime import date

import pytest
from fastapi.testclient import TestClient

from test_panel import env, login, make_manager  # noqa: F401  общая база и вход


@pytest.fixture
def tel(env, monkeypatch):  # noqa: F811
    monkeypatch.setenv("ZAYAVKI_MEGAFON_CRM_TOKEN", "crm-tok")
    from app import config
    config.get_settings.cache_clear()
    return env


def ats(app, **data):
    return TestClient(app).post("/api/telephony/megafon", data={"crm_token": "crm-tok", **data})


def new_lead(c, phone="+7 950 699-30-82", name="Ольга"):
    r = c.post("/api/leads", json={"phone": phone, "name": name})
    assert r.status_code == 200, r.text
    return r.json()["id"] if "id" in r.json() else r.json()["lead"]["id"]


def test_bad_token_refused(tel):
    r = TestClient(tel).post("/api/telephony/megafon", data={"crm_token": "nope", "cmd": "event", "callid": "1"})
    assert r.status_code == 401


def test_no_token_configured_refuses(env, monkeypatch):  # noqa: F811
    monkeypatch.delenv("ZAYAVKI_MEGAFON_CRM_TOKEN", raising=False)
    r = TestClient(env).post("/api/telephony/megafon", data={"crm_token": "", "cmd": "event", "callid": "1"})
    assert r.status_code == 401


def test_event_then_history_one_call(tel):
    c = login(tel)
    liana = make_manager(c, "liana", "Лиана")
    assert c.patch(f"/api/users/{liana}", json={"ats_login": "liana.m"}).status_code == 200
    lead_id = new_lead(c)

    assert ats(tel, cmd="event", type="INCOMING", callid="555", phone="79506993082", user="liana.m",
               direction="in", diversion="74951234567").json()["ok"]
    assert ats(tel, cmd="event", type="ACCEPTED", callid="555", phone="79506993082", user="liana.m",
               direction="in").json()["ok"]
    r = ats(tel, cmd="history", type="in", callid="555", phone="79506993082", user="liana.m", diversion="74951234567",
            start="20261105T090000Z", duration="124", status="Success", link="https://ats/rec/555.mp3")
    assert r.json()["ok"]

    calls = c.get(f"/api/leads/{lead_id}/calls").json()["calls"]
    assert len(calls) == 1
    call = calls[0]
    assert call["lead_id"] == lead_id and call["manager"] == "Лиана"
    assert call["status"] == "Success" and call["answered"] is True and call["duration_sec"] == 124
    assert call["has_record"] and call["record_src"] == f"/api/calls/{call['id']}/record"
    assert "record_url" not in call        # ссылку АТС панель браузеру не отдаёт
    assert call["started_at"] == "2026-11-05T12:00:00"   # 09:00 UTC → 12:00 Москва


def test_json_body_and_status_case(tel):
    c = login(tel)
    lead_id = new_lead(c)
    r = TestClient(tel).post("/api/telephony/megafon", json={
        "cmd": "history", "crm_token": "crm-tok", "type": "in", "callid": "777", "phone": "89506993082",
        "user": "x", "diversion": "", "start": "20261105T080000Z", "duration": 0, "status": "MISSED"})
    assert r.status_code == 200, r.text
    call = c.get(f"/api/leads/{lead_id}/calls").json()["calls"][0]
    assert call["status"] == "Missed" and call["answered"] is False and call["manager"] == ""


def test_contact_returns_client_and_responsible(tel):
    c = login(tel)
    liana = make_manager(c, "liana", "Лиана")
    c.patch(f"/api/users/{liana}", json={"ats_login": "liana.m"})
    lead_id = new_lead(c)
    assert c.patch(f"/api/leads/{lead_id}", json={"manager_id": liana}).status_code == 200
    r = ats(tel, cmd="contact", phone="79506993082", callid="9").json()
    assert r == {"contact_name": "Ольга", "responsible": "liana.m"}
    assert ats(tel, cmd="contact", phone="79990000000", callid="10").json() == {}


def test_call_without_lead_and_export(tel):
    ats(tel, cmd="history", type="out", callid="42", phone="79161112233", user="egor", start="20261105T070000Z",
        duration="30", status="Busy")
    r = TestClient(tel).get("/api/export/calls?started_from=2026-11-05&started_to=2026-11-05",
                            headers={"x-export-token": "out-tok"})
    assert r.status_code == 200
    calls = r.json()["calls"]
    assert len(calls) == 1 and calls[0]["direction"] == "out" and calls[0]["lead_id"] is None
    assert calls[0]["phone_norm"] == "79161112233"
    assert TestClient(tel).get("/api/export/calls", headers={"x-export-token": "bad"}).status_code == 403


def test_rating_and_unknown_cmd(tel):
    ats(tel, cmd="history", type="in", callid="1", phone="79161112233", user="u", start="20261105T070000Z",
        duration="10", status="Success")
    assert ats(tel, cmd="rating", callid="1", phone="79161112233", user="u", rating="5").json()["ok"]
    assert ats(tel, cmd="something", callid="1").json()["ignored"] == "something"
    calls = TestClient(tel).get("/api/export/calls", headers={"x-export-token": "out-tok"}).json()["calls"]
    assert calls[0]["rating"] == 5


# ---------------------------------------------------------------- «Записи разговоров»

def seed_calls(tel):
    c = login(tel)
    liana = make_manager(c, "liana", "Лиана")
    c.patch(f"/api/users/{liana}", json={"ats_login": "liana.m"})
    lead_id = new_lead(c)
    ats(tel, cmd="history", type="in", callid="a1", phone="79506993082", user="liana.m", start="20261105T090000Z",
        duration="124", status="Success", link="https://records.example.com/a1.mp3")
    ats(tel, cmd="history", type="in", callid="a2", phone="79161112233", user="", start="20261105T100000Z",
        duration="0", status="Missed")
    ats(tel, cmd="history", type="out", callid="a3", phone="79161112233", user="liana.m", start="20261106T100000Z",
        duration="40", status="Success", link="https://records.example.com/a3.mp3")
    return c, liana, lead_id


def test_calls_page_filters_and_stats(tel):
    c, liana, lead_id = seed_calls(tel)
    r = c.get("/api/calls?date_from=2026-11-05&date_to=2026-11-06").json()
    assert [x["callid"] for x in r["calls"]] == ["a3", "a2", "a1"]
    assert r["stats"] == {"total": 3, "talk_sec": 164, "incoming": 2, "outgoing": 1, "missed": 1, "with_record": 2}
    assert r["setup"]["webhook"] is True and r["setup"]["ats"] is False
    first = next(x for x in r["calls"] if x["callid"] == "a1")
    assert first["client"] == "Ольга" and first["lead_id"] == lead_id and first["manager"] == "Лиана"
    one_day = c.get("/api/calls?date_from=2026-11-05&date_to=2026-11-05").json()
    assert one_day["stats"]["total"] == 2
    assert [x["callid"] for x in c.get("/api/calls?date_from=2026-11-05&date_to=2026-11-06&kind=missed").json()["calls"]] == ["a2"]
    assert [x["callid"] for x in c.get("/api/calls?date_from=2026-11-05&date_to=2026-11-06&kind=record").json()["calls"]] == ["a3", "a1"]
    assert [x["callid"] for x in c.get("/api/calls?date_from=2026-11-05&date_to=2026-11-06&direction=out").json()["calls"]] == ["a3"]
    assert [x["callid"] for x in c.get(f"/api/calls?date_from=2026-11-05&date_to=2026-11-06&manager_id={liana}").json()["calls"]] == ["a3", "a1"]
    assert [x["callid"] for x in c.get("/api/calls?date_from=2026-11-05&date_to=2026-11-06&manager_id=-1").json()["calls"]] == ["a2"]
    assert [x["callid"] for x in c.get("/api/calls?date_from=2026-11-05&date_to=2026-11-06&q=8 (916) 111").json()["calls"]] == ["a3", "a2"]
    assert [x["callid"] for x in c.get("/api/calls?date_from=2026-11-05&date_to=2026-11-06&q=ольг").json()["calls"]] == ["a1"]


def test_calls_page_only_for_owner_and_director(tel):
    c, liana, _ = seed_calls(tel)
    m = login(tel, "liana", "pass123")
    assert m.get("/api/calls").status_code == 403
    assert m.post("/api/calls/sync", json={}).status_code == 403


class FakeAts:
    """Подмена АТС: отдаёт «запись» и понимает Range."""
    DATA = bytes(range(256)) * 4

    def __init__(self):
        self.seen = []

    def handler(self, request):
        import httpx
        self.seen.append(request)
        rng = request.headers.get("range")
        if rng:
            a, b = rng.removeprefix("bytes=").split("-")
            a, b = int(a), int(b) if b else len(self.DATA) - 1
            return httpx.Response(206, stream=httpx.ByteStream(self.DATA[a:b + 1]), headers={
                "content-type": "audio/mpeg", "content-range": f"bytes {a}-{b}/{len(self.DATA)}", "accept-ranges": "bytes"})
        return httpx.Response(200, stream=httpx.ByteStream(self.DATA), headers={"content-type": "application/octet-stream"})


@pytest.fixture
def fake_ats(monkeypatch, tmp_path):
    import httpx
    from app import main, telephony
    monkeypatch.setattr(main, "RECORD_CACHE", tmp_path / "records")     # у каждого теста свой кэш записей
    fake = FakeAts()
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(fake.handler), **kw))
    monkeypatch.setattr(telephony, "record_url_ok", lambda url: True)
    return fake


def test_record_plays_through_panel(tel, fake_ats):
    c, liana, lead_id = seed_calls(tel)
    call = c.get(f"/api/leads/{lead_id}/calls").json()["calls"][0]
    r = c.get(call["record_src"])
    assert r.status_code == 200 and r.content == FakeAts.DATA
    assert r.headers["content-type"].startswith("audio/mpeg")
    assert r.headers["content-disposition"].startswith("inline")       # играет на странице, не скачивается
    part = c.get(call["record_src"], headers={"Range": "bytes=10-19"})   # перемотка
    assert part.status_code == 206 and part.content == FakeAts.DATA[10:20]
    assert part.headers["content-range"] == f"bytes 10-19/{len(FakeAts.DATA)}"
    assert str(fake_ats.seen[0].url) == "https://records.example.com/a1.mp3"
    assert c.get(call["record_src"] + "?dl=1").headers["content-disposition"].startswith("attachment")
    assert TestClient(tel).get(call["record_src"]).status_code == 401    # без входа записи нет


def test_record_access_for_manager(tel, fake_ats):
    c, liana, lead_id = seed_calls(tel)
    make_manager(c, "egor", "Егор")
    c.patch(f"/api/leads/{lead_id}", json={"manager_id": liana})
    r = c.get("/api/calls?date_from=2026-11-05&date_to=2026-11-06").json()["calls"]
    own = next(x for x in r if x["callid"] == "a1")
    foreign = next(x for x in r if x["callid"] == "a3")
    m = login(tel, "liana", "pass123")
    assert m.get(own["record_src"]).status_code == 200          # звонок по своей заявке
    assert m.get(foreign["record_src"]).status_code == 404      # номер без заявки менеджера
    e = login(tel, "egor", "pass123")
    assert e.get(own["record_src"]).status_code == 404


def test_record_url_must_be_external(tel, monkeypatch):
    from app import config, telephony
    assert telephony.record_url_ok("http://127.0.0.1:8100/x.mp3") is False
    assert telephony.record_url_ok("http://localhost/x.mp3") is False
    assert telephony.record_url_ok("file:///etc/passwd") is False
    assert telephony.record_url_ok("https://10.0.0.5/x.mp3") is False
    monkeypatch.setenv("ZAYAVKI_MEGAFON_RECORD_HOSTS", "megapbx.ru")
    config.get_settings.cache_clear()
    assert telephony.record_url_ok("https://8.8.8.8/x.mp3") is False     # не из списка доменов


def test_history_sync_adds_and_does_not_duplicate(tel, monkeypatch):
    from app import config, telephony
    c, liana, lead_id = seed_calls(tel)
    assert c.post("/api/calls/sync", json={"date_from": "2026-11-05", "date_to": "2026-11-05"}).status_code == 502
    monkeypatch.setenv("ZAYAVKI_MEGAFON_ATS_DOMAIN", "https://vats123.megapbx.ru/")
    monkeypatch.setenv("ZAYAVKI_MEGAFON_ATS_KEY", "ats-key")
    config.get_settings.cache_clear()
    asked = []

    def fake_fetch(d1, d2, **kw):
        asked.append((d1.isoformat(), d2.isoformat()))
        if d1.isoformat() != "2026-11-05":
            return []
        return [
            # уже пришёл от АТС как a1 (другой id, то же начало) — не дублируем
            {"uid": "9001", "type": "in", "status": "success", "client": "79506993082", "user": "liana.m",
             "start": "2026-11-05T09:00:20Z", "duration": 124, "record": "https://records.example.com/9001.mp3"},
            # пропущенный a2 — в истории у него нашлась запись автоответчика
            {"uid": "a2", "type": "in", "status": "missed", "client": "79161112233", "user": "",
             "start": "2026-11-05T10:00:00Z", "duration": 0, "record": "https://records.example.com/a2.mp3"},
            # новый звонок, которого панель не видела
            {"uid": "9003", "type": "out", "status": "success", "client": "79031234567", "user": "liana.m",
             "start": "2026-11-05T11:30:00Z", "duration": 75, "record": "https://records.example.com/9003.mp3",
             "group_name": "Продажи"},
            {"uid": "", "start": "bad"},
        ]

    monkeypatch.setattr(telephony, "fetch_history", fake_fetch)
    r = c.post("/api/calls/sync", json={"date_from": "2026-11-05", "date_to": "2026-11-06"})
    assert r.status_code == 200 and {k: r.json()[k] for k in ("added", "updated", "skipped", "seen")} == {"added": 1, "updated": 1, "skipped": 0, "seen": 4}
    assert asked == [("2026-11-05", "2026-11-05"), ("2026-11-06", "2026-11-06")]
    calls = c.get("/api/calls?date_from=2026-11-05&date_to=2026-11-05").json()
    assert [x["callid"] for x in calls["calls"]] == ["9003", "a2", "a1"]
    new = calls["calls"][0]
    assert new["started_at"] == "2026-11-05T14:30:00" and new["manager"] == "Лиана" and new["duration_sec"] == 75
    assert calls["calls"][1]["has_record"] is True
    assert calls["setup"]["ats"] is True
    again = c.post("/api/calls/sync", json={"date_from": "2026-11-05", "date_to": "2026-11-05"}).json()
    assert again["added"] == 0 and again["updated"] == 0
    assert c.post("/api/calls/sync", json={"date_from": "2026-01-01", "date_to": "2026-11-05"}).status_code == 422


# ---------------------------------------------------------------- ключи передаёт консоль

def test_console_passes_keys_and_gets_status(tel, monkeypatch):
    from app import telephony
    c, liana, lead_id = seed_calls(tel)
    api = TestClient(tel)
    hdr = {"x-export-token": "out-tok"}
    assert api.post("/api/telephony/settings", json={"crm_token": "new-crm-key-123"}).status_code == 403
    assert api.get("/api/telephony/status", headers={"x-export-token": "bad"}).status_code == 403
    bad = api.post("/api/telephony/settings", headers=hdr, json={"ats_url": "https://evil.example.com/crmapi/v1"})
    assert bad.status_code == 422                       # ключ АТС уходит только на адрес МегаФона
    assert api.post("/api/telephony/settings", headers=hdr, json={"crm_token": "short"}).status_code == 422
    asked = []
    monkeypatch.setattr(telephony, "fetch_history", lambda d1, d2, **kw: asked.append(kw["k"]) or [])
    r = api.post("/api/telephony/settings", headers=hdr, json={
        "crm_token": "new-crm-key-123", "ats_url": "https://vats134956.megapbx.ru/crmapi/v1", "ats_key": "ats-key-1"})
    assert r.status_code == 200, r.text
    st = r.json()
    assert sorted(st["changed"]) == ["ats_domain", "ats_key", "crm_token"]
    assert st["webhook"] and st["ats"] and st["ats_domain"] == "vats134956.megapbx.ru" and st["ats_check"] == "ok"
    assert asked[0]["ats_key"] == "ats-key-1" and asked[0]["ats_domain"] == "vats134956.megapbx.ru"
    assert "ats-key-1" not in r.text and "new-crm-key-123" not in r.text      # ключи обратно не отдаются
    assert st["calls_total"] == 3 and st["managers_with_login"] == 1
    # новый ключ CRM действует сразу, прежний (из .env) — больше нет
    assert ats(tel, cmd="history", type="in", callid="z1", phone="79161112233", user="", start="20261105T120000Z",
               duration="5", status="Success").status_code == 401
    ok = TestClient(tel).post("/api/telephony/megafon", data={
        "cmd": "history", "crm_token": "new-crm-key-123", "type": "in", "callid": "z1", "phone": "79161112233",
        "user": "liana.m", "start": "20261105T120000Z", "duration": "5", "status": "Success"})
    assert ok.status_code == 200
    # пустые поля ключи не стирают; повтор ничего не меняет
    again = api.post("/api/telephony/settings", headers=hdr, json={"crm_token": "", "ats_url": "vats134956.megapbx.ru"}).json()
    assert again["changed"] == [] and again["webhook"] is True
    assert c.get("/api/calls?date_from=2026-11-05&date_to=2026-11-05").json()["setup"]["ats"] is True


def test_status_counts_calls_by_manager(tel):
    from app import clock
    from datetime import datetime
    c, liana, lead_id = seed_calls(tel)
    clock.freeze(datetime(2026, 11, 6, 15, 0))
    try:
        st = TestClient(tel).get("/api/telephony/status?days=7", headers={"x-export-token": "out-tok"}).json()
    finally:
        clock.freeze(None)
    assert st["stats"]["total"] == 3 and st["stats"]["missed"] == 1 and st["stats"]["talk_sec"] == 164
    assert st["by_manager"][0] == {"manager": "Лиана", "calls": 2, "talk_sec": 164}
    assert st["by_manager"][1]["manager"] == "Без менеджера"
    assert "ats_check" not in st


def test_history_real_ats_cases(tel, monkeypatch):
    """По первой загрузке с настоящей АТС (14.12): статус noanswer, необычный номер, логин вписан позже."""
    from app import config, telephony
    c = login(tel)
    liana = make_manager(c, "liana", "Лиана")
    monkeypatch.setenv("ZAYAVKI_MEGAFON_ATS_DOMAIN", "vats1.megapbx.ru")
    monkeypatch.setenv("ZAYAVKI_MEGAFON_ATS_KEY", "k")
    config.get_settings.cache_clear()
    items = [
        {"uid": "n1", "type": "out", "status": "noanswer", "client": "79161112233", "user": "liana",
         "start": "2026-11-01T09:00:00Z", "duration": 0},
        {"uid": "n2", "type": "in", "status": "success", "client": "sip:0044770090012345678901234567890@gw.example", "user": "liana",
         "start": "2026-11-01T10:00:00Z", "duration": 12},
        {"uid": "n3", "type": "in", "status": "success", "client": "79161112233", "user": "LIANA",
         "start": "2026-11-01T11:00:00Z", "duration": {"bad": 1}},
    ]
    monkeypatch.setattr(telephony, "fetch_history", lambda d1, d2, **kw: items)
    r = c.post("/api/calls/sync", json={"date_from": "2026-11-01", "date_to": "2026-11-01"})
    assert r.status_code == 200, r.text
    assert r.json()["added"] + r.json()["skipped"] == 3 and r.json()["added"] >= 2
    calls = {x["callid"]: x for x in c.get("/api/calls?date_from=2026-11-01&date_to=2026-11-01").json()["calls"]}
    assert calls["n1"]["status"] == "NoAnswer" and calls["n1"]["status_text"] == "не дозвонились"
    assert len(calls["n2"]["phone_norm"]) <= 16
    assert calls["n1"]["manager"] == ""                   # логин ещё не вписан
    c.patch(f"/api/users/{liana}", json={"ats_login": "Liana"})
    after = c.get("/api/calls?date_from=2026-11-01&date_to=2026-11-01").json()
    assert all(x["manager"] == "Лиана" for x in after["calls"]) and after["setup"]["unlinked_users"] == []


def test_speaker_and_banquet_manager_are_shown_separately(tel):
    """Андрей 14.12: в строке было имя банкетного менеджера заявки, а говорил другой человек — путаница.
    «manager» — только тот, кто говорил; менеджер заявки — отдельным полем."""
    c = login(tel)
    liana = make_manager(c, "liana", "Лиана")
    egor = make_manager(c, "egor", "Егор")
    lead_id = new_lead(c)
    c.patch(f"/api/leads/{lead_id}", json={"manager_id": liana})
    ats(tel, cmd="history", type="in", callid="b1", phone="79506993082", user="admin", start="20261105T090000Z",
        duration="30", status="Success")
    ats(tel, cmd="history", type="in", callid="b2", phone="79990001122", user="admin", start="20261105T100000Z",
        duration="30", status="Success")
    get = lambda: {x["callid"]: x for x in c.get("/api/calls?date_from=2026-11-05&date_to=2026-11-05").json()["calls"]}
    rows = get()
    assert rows["b1"]["manager"] == "" and rows["b1"]["ats_user"] == "admin" and rows["b1"]["lead_manager"] == "Лиана"
    assert rows["b2"]["manager"] == "" and "lead_manager" not in rows["b2"]
    by = lambda m: [x["callid"] for x in c.get(f"/api/calls?date_from=2026-11-05&date_to=2026-11-05&manager_id={m}").json()["calls"]]
    assert by(liana) == ["b1"] and by(egor) == [] and by(-1) == ["b2"]
    c.patch(f"/api/users/{egor}", json={"ats_login": "admin"})     # логин вписан — видно, кто говорил
    rows = get()
    assert rows["b1"]["manager"] == "Егор" and rows["b1"]["lead_manager"] == "Лиана" and rows["b2"]["manager"] == "Егор"
    assert by(egor) == ["b2", "b1"] and by(liana) == ["b1"]


def test_history_keeps_redials_apart_and_tolerates_odd_answers(tel, monkeypatch):
    """14.12, настоящая АТС: перезвон через минуту — два звонка, а не один; ответ АТС «null» — не ошибка."""
    import httpx
    from app import config, telephony
    c = login(tel)
    monkeypatch.setenv("ZAYAVKI_MEGAFON_ATS_DOMAIN", "vats1.megapbx.ru")
    monkeypatch.setenv("ZAYAVKI_MEGAFON_ATS_KEY", "k")
    config.get_settings.cache_clear()
    items = [
        {"uid": "r1", "type": "out", "status": "noanswer", "client": "79161112233", "user": "u", "start": "2026-11-02T09:00:00Z", "duration": 0},
        {"uid": "r2", "type": "out", "status": "success", "client": "79161112233", "user": "u", "start": "2026-11-02T09:00:50Z",
         "duration": 60, "record": "https://records.example.com/r2.mp3"},
    ]
    monkeypatch.setattr(telephony, "fetch_history", lambda d1, d2, **kw: items)
    assert c.post("/api/calls/sync", json={"date_from": "2026-11-02", "date_to": "2026-11-02"}).json()["added"] == 2
    again = c.post("/api/calls/sync", json={"date_from": "2026-11-02", "date_to": "2026-11-02"}).json()
    assert again["added"] == 0 and again["updated"] == 0
    rows = {x["callid"]: x for x in c.get("/api/calls?date_from=2026-11-02&date_to=2026-11-02").json()["calls"]}
    assert rows["r1"]["status"] == "NoAnswer" and not rows["r1"]["has_record"]
    assert rows["r2"]["status"] == "Success" and rows["r2"]["has_record"]
    monkeypatch.undo()
    monkeypatch.setenv("ZAYAVKI_MEGAFON_ATS_DOMAIN", "vats1.megapbx.ru")
    monkeypatch.setenv("ZAYAVKI_MEGAFON_ATS_KEY", "k")
    config.get_settings.cache_clear()
    for body, expect in (("null", []), ('"nothing"', []), ('{"error": "period too old"}', "period too old"), ("oops", "oops")):
        monkeypatch.setattr(httpx, "get", lambda *a, **k: httpx.Response(200, text=body))
        if isinstance(expect, list):
            assert telephony.fetch_history(date(2026, 11, 1), date(2026, 11, 1)) == expect
        else:
            with pytest.raises(telephony.AtsError, match=expect):
                telephony.fetch_history(date(2026, 11, 1), date(2026, 11, 1))
    monkeypatch.setattr(httpx, "get", lambda *a, **k: httpx.Response(400, text="bad period"))
    with pytest.raises(telephony.AtsError, match="400: bad period"):
        telephony.fetch_history(date(2026, 11, 1), date(2026, 11, 1))


def test_ats_login_with_domain_matches(tel):
    """Андрей вписал логины как в кабинете ВАТС — liana@vats134956.megapbx.ru; в звонках приходит liana."""
    c = login(tel)
    liana = make_manager(c, "liana", "Лиана")
    ats(tel, cmd="history", type="in", callid="d1", phone="79161112233", user="liana", start="20261105T090000Z",
        duration="30", status="Success")
    c.patch(f"/api/users/{liana}", json={"ats_login": "Liana@vats134956.megapbx.ru"})     # прежний звонок привязался
    ats(tel, cmd="history", type="in", callid="d2", phone="79161112233", user="liana", start="20261105T100000Z",
        duration="30", status="Success")
    ats(tel, cmd="history", type="in", callid="d3", phone="79161112233", user="admin", start="20261105T110000Z",
        duration="30", status="Success")
    r = c.get("/api/calls?date_from=2026-11-05&date_to=2026-11-05").json()
    assert {x["callid"]: x["manager"] for x in r["calls"]} == {"d1": "Лиана", "d2": "Лиана", "d3": ""}
    assert r["setup"]["unlinked_users"] == ["admin"]


def test_admin_calls_are_marked_and_ats_names_are_used(tel, monkeypatch):
    """Андрей 14.12: звонок по заявке Лианы, а говорят админы — в строке должно быть видно, чей звонок."""
    from app import config, telephony
    c = login(tel)
    liana = make_manager(c, "liana", "Лиана")
    c.patch(f"/api/users/{liana}", json={"ats_login": "liana@vats1.megapbx.ru"})
    lead_id = new_lead(c)
    c.patch(f"/api/leads/{lead_id}", json={"manager_id": liana})
    ats(tel, cmd="history", type="in", callid="s1", phone="79506993082", user="admin", start="20261105T090000Z", duration="40", status="Success")
    ats(tel, cmd="history", type="out", callid="s2", phone="79506993082", user="liana", start="20261105T100000Z", duration="40", status="Success")
    ats(tel, cmd="history", type="in", callid="s3", phone="79506993082", user="reception2", start="20261105T110000Z", duration="40", status="Success")
    card = {x["callid"]: x for x in c.get(f"/api/leads/{lead_id}/calls").json()["calls"]}
    assert (card["s1"]["speaker"], card["s1"]["speaker_kind"]) == ("Админы", "ats")       # не «Лиана»
    assert (card["s2"]["speaker"], card["s2"]["speaker_kind"]) == ("Лиана", "manager")
    assert (card["s3"]["speaker"], card["s3"]["speaker_kind"]) == ("reception2", "ats")
    # имена из справочника сотрудников АТС
    monkeypatch.setenv("ZAYAVKI_MEGAFON_ATS_DOMAIN", "vats1.megapbx.ru")
    monkeypatch.setenv("ZAYAVKI_MEGAFON_ATS_KEY", "k")
    config.get_settings.cache_clear()
    monkeypatch.setattr(telephony, "fetch_history", lambda d1, d2, **kw: [])
    monkeypatch.setattr(telephony, "fetch_ats_users", lambda k: [
        {"login": "admin@vats1.megapbx.ru", "name": "Ресепшен картинга", "ext": "100"}, {"login": "reception2", "name": "Касса"}, {"name": "без логина"}])
    r = c.post("/api/calls/sync", json={"date_from": "2026-11-05", "date_to": "2026-11-05"}).json()
    assert r["ats_users"] == 2
    rows = {x["callid"]: x for x in c.get("/api/calls?date_from=2026-11-05&date_to=2026-11-05").json()["calls"]}
    assert rows["s1"]["speaker"] == "Ресепшен картинга" and rows["s3"]["speaker"] == "Касса" and rows["s2"]["speaker"] == "Лиана"
    assert rows["s1"]["lead_manager"] == "Лиана"
    # справочник не открылся — загрузка звонков всё равно проходит
    def boom(k): raise telephony.AtsError("нет доступа")
    monkeypatch.setattr(telephony, "fetch_ats_users", boom)
    r = c.post("/api/calls/sync", json={"date_from": "2026-11-05", "date_to": "2026-11-05"})
    assert r.status_code == 200 and r.json()["ats_users"] is None


def test_record_cached_after_first_play(tel, fake_ats):
    """Запись скачивается у АТС один раз целиком, дальше — из кэша, с перемоткой (обрывалась на 5–7 с, 16.12.2026)."""
    c, liana, lead_id = seed_calls(tel)
    src = c.get(f"/api/leads/{lead_id}/calls").json()["calls"][0]["record_src"]
    assert c.get(src).content == FakeAts.DATA
    n = len(fake_ats.seen)
    tail = c.get(src, headers={"Range": "bytes=-16"})
    assert tail.status_code == 206 and tail.content == FakeAts.DATA[-16:]
    mid = c.get(src, headers={"Range": "bytes=1000-"})
    assert mid.status_code == 206 and mid.content == FakeAts.DATA[1000:]
    assert c.get(src, headers={"Range": "bytes=5000-"}).status_code == 416
    assert len(fake_ats.seen) == n                    # к АТС больше не ходили
