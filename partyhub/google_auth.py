"""Токен Google по JSON-ключу сервисного аккаунта: для Search Console (и любого API Google с нужной областью).

Ключ берётся из настройки проекта GSC_SERVICE_ACCOUNT_JSON (вставлен целиком во вкладке «Подключения»),
а если её нет — из файла GOOGLE_SERVICE_ACCOUNT_FILE (тот же, что у Google-таблицы).
"""
from __future__ import annotations

import json
import time

import httpx

from .config import get_settings


def service_account_info() -> dict:
    s = get_settings()
    raw = (s.gsc_service_account_json or "").strip()
    if raw:
        try:
            info = json.loads(raw)
        except json.JSONDecodeError as e:
            raise RuntimeError("Ключ сервисного аккаунта Google — не JSON: вставьте содержимое файла .json целиком") from e
    elif s.google_service_account_file:
        with open(s.google_service_account_file, encoding="utf-8") as f:
            info = json.load(f)
    else:
        raise RuntimeError("Нет ключа сервисного аккаунта Google")
    if not info.get("client_email") or not info.get("private_key"):
        raise RuntimeError("В ключе сервисного аккаунта нет client_email или private_key")
    info.setdefault("token_uri", "https://oauth2.googleapis.com/token")
    return info


def has_service_account() -> bool:
    s = get_settings()
    return bool((s.gsc_service_account_json or "").strip() or s.google_service_account_file)


def service_account_email() -> str:
    try:
        return service_account_info().get("client_email", "")
    except Exception:
        return ""


def token(scope: str, http: httpx.Client, info: dict | None = None) -> tuple[str, float]:
    """(access_token, когда истекает) — JWT, подписанный ключом аккаунта."""
    from google.auth import crypt, jwt

    info = info or service_account_info()
    now = int(time.time())
    assertion = jwt.encode(crypt.RSASigner.from_service_account_info(info), {
        "iss": info["client_email"], "scope": scope, "aud": info["token_uri"], "iat": now, "exp": now + 3600})
    r = http.post(info["token_uri"], data={"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                                           "assertion": assertion.decode() if isinstance(assertion, bytes) else assertion})
    if r.status_code >= 400:
        raise RuntimeError(f"Google: не удалось получить токен сервисного аккаунта: {r.text[:300]}")
    data = r.json()
    return data["access_token"], time.time() + int(data.get("expires_in", 3600))
