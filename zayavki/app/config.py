import os
from dataclasses import dataclass
from functools import lru_cache
from zoneinfo import ZoneInfo


@dataclass(frozen=True)
class Settings:
    database_url: str
    secret: str
    tz: ZoneInfo
    # токен для приёма заявок с сайтов (Тильда, самописный сайт, консоль)
    intake_token: str
    # токен, по которому консоль забирает заявки, статусы и оплаты
    export_token: str
    # сколько минут заявка считается «свежей» до яркой подсветки
    # новая заявка не взята дольше — строка ярче и сирена у менеджера (решение Андрея 25.11: 5 минут)
    new_lead_alert_minutes: int = 8
    # повторный клиент уходит прежнему менеджеру, если прошло меньше N дней
    repeat_client_days: int = 30
    # смена менеджера на день D: заявки с 22:00 дня D-1 до 21:59 дня D
    shift_change_hour: int = 22
    cookie_secure: bool = False
    # «ключ CRM» из кабинета ВАТС МегаФон: с ним АТС шлёт звонки в панель
    megafon_crm_token: str = ""
    # адрес АТС (vats….megapbx.ru) и «ключ АТС»: с ними панель сама запрашивает у АТС историю звонков
    megafon_ats_domain: str = ""
    megafon_ats_key: str = ""
    # с каких доменов панель берёт записи разговоров; пусто — с любого внешнего адреса из сообщений АТС
    megafon_record_hosts: tuple = ()
    # акции для карточки заявки — файл сайта (Андрей 16.12.2026); пусто — только встроенная «Экскурсия»
    promos_url: str = ""


@lru_cache
def get_settings() -> Settings:
    return Settings(
        database_url=os.environ.get("ZAYAVKI_DATABASE_URL", "sqlite:///./zayavki.db"),
        secret=os.environ.get("ZAYAVKI_SECRET", "dev-secret-change-me"),
        tz=ZoneInfo(os.environ.get("ZAYAVKI_TZ", "Europe/Moscow")),
        intake_token=os.environ.get("ZAYAVKI_INTAKE_TOKEN", ""),
        export_token=os.environ.get("ZAYAVKI_EXPORT_TOKEN", ""),
        cookie_secure=os.environ.get("ZAYAVKI_COOKIE_SECURE", "0") == "1",
        megafon_crm_token=os.environ.get("ZAYAVKI_MEGAFON_CRM_TOKEN", ""),
        megafon_ats_domain=os.environ.get("ZAYAVKI_MEGAFON_ATS_DOMAIN", "").strip().lower()
        .removeprefix("https://").removeprefix("http://").strip("/"),
        megafon_ats_key=os.environ.get("ZAYAVKI_MEGAFON_ATS_KEY", ""),
        promos_url=os.environ.get("ZAYAVKI_PROMOS_URL", "https://happy-birthday-msk.ru/api/promos.json"),
        megafon_record_hosts=tuple(h.strip().lower() for h in os.environ.get("ZAYAVKI_MEGAFON_RECORD_HOSTS", "").split(",") if h.strip()),
    )
