"""ВАТС МегаФон: приём звонков, привязка к заявке и менеджеру, ответ на contact, выгрузка для консоли."""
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
    assert call["record_url"].endswith("555.mp3")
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
