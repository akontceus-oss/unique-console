"""Таблицы платформы.

Время хранится как «наивное» локальное время бизнеса (settings.timezone):
так проще считать «вчера», «за 7 дней» и строить отчёты.
"""
from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base


# ---------------------------------------------------------------- Реклама ---
class AdStat(Base):
    """Дневная статистика Директа: кампания × группа × тип сети × площадка."""

    __tablename__ = "ad_stats_daily"
    __table_args__ = (
        UniqueConstraint("date", "platform", "campaign_id", "ad_group_id", "network", "placement", name="uq_ad_stat"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    date: Mapped[date] = mapped_column(Date, index=True)
    platform: Mapped[str] = mapped_column(String(20), default="direct")
    campaign_id: Mapped[int] = mapped_column(BigInteger, index=True)
    campaign_name: Mapped[str] = mapped_column(String(255))
    ad_group_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    ad_group_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    network: Mapped[str] = mapped_column(String(20))  # SEARCH | AD_NETWORK
    placement: Mapped[str] = mapped_column(String(255), index=True)
    impressions: Mapped[int] = mapped_column(Integer, default=0)
    clicks: Mapped[int] = mapped_column(Integer, default=0)
    cost: Mapped[float] = mapped_column(Numeric(14, 2), default=0)


class SearchQuery(Base):
    """Поисковые запросы, по которым показывались объявления."""

    __tablename__ = "search_queries"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    date: Mapped[date] = mapped_column(Date, index=True)
    campaign_id: Mapped[int] = mapped_column(BigInteger, index=True)
    campaign_name: Mapped[str] = mapped_column(String(255))
    ad_group_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    query: Mapped[str] = mapped_column(String(500))
    impressions: Mapped[int] = mapped_column(Integer, default=0)
    clicks: Mapped[int] = mapped_column(Integer, default=0)
    cost: Mapped[float] = mapped_column(Numeric(14, 2), default=0)
    # Чем подобран запрос: KEYWORD — ключевая фраза, AUTOTARGETING — автотаргетинг (None — старые данные).
    criterion_type: Mapped[str | None] = mapped_column(String(30), nullable=True)
    criterion: Mapped[str | None] = mapped_column(String(500), nullable=True)
    targeting_category: Mapped[str | None] = mapped_column(String(30), nullable=True)  # категория автотаргетинга
    conversions: Mapped[int | None] = mapped_column(Integer, nullable=True)  # по целям DIRECT_GOAL_IDS


class DirectSliceStat(Base):
    """Срезы статистики Директа для корректировок ставок: устройство, пол × возраст.

    slice: device | demography; value: MOBILE | GENDER_FEMALE|AGE_25_34 и т. п. (значения API Директа).
    Конверсии — по целям DIRECT_GOAL_IDS, как их считает сам Директ.
    """

    __tablename__ = "direct_slice_stats"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    date: Mapped[date] = mapped_column(Date, index=True)
    campaign_id: Mapped[int] = mapped_column(BigInteger, index=True)
    campaign_name: Mapped[str] = mapped_column(String(255))
    slice: Mapped[str] = mapped_column(String(20), index=True)
    value: Mapped[str] = mapped_column(String(64))
    impressions: Mapped[int] = mapped_column(Integer, default=0)
    clicks: Mapped[int] = mapped_column(Integer, default=0)
    cost: Mapped[float] = mapped_column(Numeric(14, 2), default=0)
    conversions: Mapped[int] = mapped_column(Integer, default=0)


class DirectAdStat(Base):
    """Дневная статистика Директа по объявлениям: кампания × группа × объявление (Андрей 25.12.2026:
    цена заявки и брони по кампаниям, группам и объявлениям во вкладке «Директ»)."""

    __tablename__ = "direct_ad_stats"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    date: Mapped[date] = mapped_column(Date, index=True)
    campaign_id: Mapped[int] = mapped_column(BigInteger, index=True)
    campaign_name: Mapped[str] = mapped_column(String(255), default="")
    ad_group_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True, index=True)
    ad_group_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    ad_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True, index=True)
    impressions: Mapped[int] = mapped_column(Integer, default=0)
    clicks: Mapped[int] = mapped_column(Integer, default=0)
    cost: Mapped[float] = mapped_column(Numeric(14, 2), default=0)


class DirectObject(Base):
    """Справочник объектов Директа для привязки заявок: объявления (заголовок) и условия показа
    (ключ / автотаргетинг → группа). Заявка несёт в utm_content номер объявления, группы или условия."""

    __tablename__ = "direct_objects"
    __table_args__ = (UniqueConstraint("kind", "obj_id", name="uq_direct_object"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String(12))  # ad | criterion
    obj_id: Mapped[int] = mapped_column(BigInteger, index=True)
    campaign_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    ad_group_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    title: Mapped[str | None] = mapped_column(String(500), nullable=True)
    text: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    state: Mapped[str | None] = mapped_column(String(30), nullable=True)


class WebStat(Base):
    """Визиты из Метрики по UTM-меткам. Хранятся суммы, а не доли, чтобы их можно было складывать."""

    __tablename__ = "web_stats_daily"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    date: Mapped[date] = mapped_column(Date, index=True)
    utm_source: Mapped[str] = mapped_column(String(255), default="")
    utm_medium: Mapped[str] = mapped_column(String(255), default="")
    utm_campaign: Mapped[str] = mapped_column(String(255), default="")
    utm_content: Mapped[str] = mapped_column(String(500), default="")
    utm_term: Mapped[str] = mapped_column(String(500), default="")
    placement: Mapped[str] = mapped_column(String(255), default="", index=True)  # разобрано из utm_content
    visits: Mapped[int] = mapped_column(Integer, default=0)
    bounces: Mapped[int] = mapped_column(Integer, default=0)
    duration_sum: Mapped[int] = mapped_column(Integer, default=0)  # секунды, сумма по визитам
    goal_reaches: Mapped[int] = mapped_column(Integer, default=0)  # достижения основной цели «заявка»
    goals: Mapped[dict | None] = mapped_column(JSON, nullable=True)  # {"id цели": достижения} по всем целям сайта


class TrafficStat(Base):
    """Визиты из Метрики по источникам трафика: поисковики, соцсети, реклама, прямые заходы.

    source — тип источника Метрики (organic, ad, direct, referral, social, messenger, recommend, internal, email…),
    engine — поисковая система для organic («yandex», «google»…), network — соцсеть для social («instagram»…).
    Модель атрибуции — «последний значимый переход», как в отчётах Метрики по умолчанию.
    """

    __tablename__ = "traffic_daily"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    date: Mapped[date] = mapped_column(Date, index=True)
    source: Mapped[str] = mapped_column(String(64), default="")
    engine: Mapped[str] = mapped_column(String(128), default="")
    network: Mapped[str] = mapped_column(String(128), default="")
    visits: Mapped[int] = mapped_column(Integer, default=0)
    bounces: Mapped[int] = mapped_column(Integer, default=0)
    goal_reaches: Mapped[int] = mapped_column(Integer, default=0)  # основная цель «заявка»
    # сайт (домен счётчика) — чтобы на дашборде показать посещаемость каждого сайта; пусто у строк до 01.12.2026
    site: Mapped[str] = mapped_column(String(128), default="", server_default="")
    # «детальный источник» Метрики («Яндекс: Директ», «2gis.ru», «kp.ru») и utm_source визита —
    # для плиток «Источники» на дашборде; пусто у строк до 04.12.2026
    detail: Mapped[str] = mapped_column(String(255), default="", server_default="")
    utm_source: Mapped[str] = mapped_column(String(255), default="", server_default="")


class MetrikaSourceStat(Base):
    """Визиты и цель «заявка» по источникам трафика Метрики — для сверки с заявками консоли.

    Источник Метрика определяет сама (последний значимый переход): реклама, поиск, соцсети, ссылки…
    """

    __tablename__ = "metrika_source_daily"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    date: Mapped[date] = mapped_column(Date, index=True)
    traffic_source: Mapped[str] = mapped_column(String(100), default="")  # «Переходы по рекламе», «Прямые заходы»…
    source_engine: Mapped[str] = mapped_column(String(255), default="")  # «Яндекс: Директ», «Instagram», «2gis.ru»…
    utm_source: Mapped[str] = mapped_column(String(255), default="")
    utm_medium: Mapped[str] = mapped_column(String(255), default="")
    visits: Mapped[int] = mapped_column(Integer, default=0)
    goal_reaches: Mapped[int] = mapped_column(Integer, default=0)  # основная цель «заявка» (METRIKA_GOAL_ID)


class MetrikaVisit(Base):
    """Отдельный визит из Logs API Метрики: кто (ClientID), когда и откуда пришёл.

    По ClientID из заявки находятся все визиты клиента до неё — из них строится путь клиента
    (первое, второе, третье касание, pipeline/journey.py). Источник — самого визита (атрибуция «last»),
    а не «последний значимый»: прямой заход виден как прямой заход.
    """

    __tablename__ = "metrika_visits"
    __table_args__ = (UniqueConstraint("counter_id", "visit_id", name="uq_metrika_visit"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    counter_id: Mapped[str] = mapped_column(String(20), index=True)
    site: Mapped[str] = mapped_column(String(128), default="")
    visit_id: Mapped[str] = mapped_column(String(32))
    client_id: Mapped[str] = mapped_column(String(32), index=True)
    started_at: Mapped[datetime] = mapped_column(DateTime, index=True)  # время счётчика (Москва)
    traffic_source: Mapped[str] = mapped_column(String(32), default="")  # organic | ad | direct | referral | social | internal…
    search_engine: Mapped[str] = mapped_column(String(64), default="")  # yandex | google…
    adv_engine: Mapped[str] = mapped_column(String(64), default="")  # ya_direct…
    referal_source: Mapped[str] = mapped_column(String(255), default="")  # 2gis.ru, kp.ru…
    social_network: Mapped[str] = mapped_column(String(64), default="")  # instagram, vkontakte…
    utm_source: Mapped[str] = mapped_column(String(255), default="")
    utm_medium: Mapped[str] = mapped_column(String(255), default="")
    utm_campaign: Mapped[str] = mapped_column(String(255), default="")
    utm_term: Mapped[str] = mapped_column(String(500), default="")
    direct_campaign_id: Mapped[str] = mapped_column(String(32), default="")
    referer: Mapped[str] = mapped_column(String(500), default="")
    start_url: Mapped[str] = mapped_column(String(500), default="")
    is_new: Mapped[bool] = mapped_column(Boolean, default=False)
    goals: Mapped[list | None] = mapped_column(JSON, nullable=True)  # id достигнутых целей


# ------------------------------------------------------------- Обращения ---
class Touch(Base):
    """Сырое обращение: звонок, заявка с формы, чат. Из них собираются заявки (Lead)."""

    __tablename__ = "touches"
    __table_args__ = (UniqueConstraint("source", "external_id", name="uq_touch_source"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source: Mapped[str] = mapped_column(String(30), index=True)  # call | form | chat | site_form | panel
    system: Mapped[str] = mapped_column(String(30), default="")  # callibri | site | bitrix | zayavki
    external_id: Mapped[str] = mapped_column(String(100))
    created_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    phone: Mapped[str | None] = mapped_column(String(32), index=True, nullable=True)
    name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    utm_source: Mapped[str] = mapped_column(String(255), default="")
    utm_medium: Mapped[str] = mapped_column(String(255), default="")
    utm_campaign: Mapped[str] = mapped_column(String(255), default="")
    utm_content: Mapped[str] = mapped_column(String(500), default="")
    utm_term: Mapped[str] = mapped_column(String(500), default="")
    ym_client_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    yclid: Mapped[str | None] = mapped_column(String(64), nullable=True)
    duration_sec: Mapped[int | None] = mapped_column(Integer, nullable=True)
    answered: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    response_sec: Mapped[int | None] = mapped_column(Integer, nullable=True)
    manager: Mapped[str | None] = mapped_column(String(255), nullable=True)
    extra: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    lead_id: Mapped[int | None] = mapped_column(ForeignKey("leads.id", ondelete="SET NULL"), nullable=True, index=True)


class CrmRecord(Base):
    """Лид или сделка из CRM (Битрикс24) с нормализованным статусом."""

    __tablename__ = "crm_records"
    __table_args__ = (UniqueConstraint("entity", "external_id", name="uq_crm_entity"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    entity: Mapped[str] = mapped_column(String(10))  # lead | deal (Битрикс24) | booking (YCLIENTS) | panel (панель заявок)
    external_id: Mapped[str] = mapped_column(String(64))
    phone: Mapped[str | None] = mapped_column(String(32), index=True, nullable=True)
    title: Mapped[str | None] = mapped_column(String(500), nullable=True)
    status_raw: Mapped[str] = mapped_column(String(64), default="")
    status: Mapped[str] = mapped_column(String(20), default="new")
    amount: Mapped[float] = mapped_column(Numeric(14, 2), default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    modified_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    manager: Mapped[str | None] = mapped_column(String(255), nullable=True)
    party_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    guests: Mapped[int | None] = mapped_column(Integer, nullable=True)
    lost_reason: Mapped[str | None] = mapped_column(String(255), nullable=True)
    utm_source: Mapped[str] = mapped_column(String(255), default="")
    utm_campaign: Mapped[str] = mapped_column(String(255), default="")
    utm_content: Mapped[str] = mapped_column(String(500), default="")
    booked_at: Mapped[date | None] = mapped_column(Date, nullable=True)  # день брони: предоплата в панели, запись YCLIENTS
    # день праздника в журнале записи панели (дата, время и комната выбраны) — так праздники считает панель
    slot_date: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    packages: Mapped[int | None] = mapped_column(Integer, nullable=True)  # пакетов в брони панели (две комнаты — 2)
    cancelled_at: Mapped[date | None] = mapped_column(Date, nullable=True)  # день отмены праздника директором (панель)


class Lead(Base):
    """Заявка = одно обращение клиента (все звонки/чаты с одного телефона в окне склейки)."""

    __tablename__ = "leads"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    phone: Mapped[str | None] = mapped_column(String(32), index=True, nullable=True)
    name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    first_touch_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    last_touch_at: Mapped[datetime] = mapped_column(DateTime)
    channel: Mapped[str] = mapped_column(String(30))  # первый канал: call | form | chat | site_form
    touches_count: Mapped[int] = mapped_column(Integer, default=1)
    source_label: Mapped[str] = mapped_column(String(50))  # «Директ · Поиск», «Директ · РСЯ», «SEO», …
    # Источник для сводки «Заявки и брони по источникам» (pipeline/channels.py) и чем он определён:
    # utm | call (колтрекинг) | tag (тег администратора в панели заявок) | "" (не определён)
    source_channel: Mapped[str] = mapped_column(String(40), default="")
    source_method: Mapped[str] = mapped_column(String(8), default="")
    # плитка дашборда «Источники»: search_yandex / search_google / kp / timeout … (channels.detail)
    source_detail: Mapped[str] = mapped_column(String(20), default="", server_default="")
    utm_source: Mapped[str] = mapped_column(String(255), default="")
    utm_medium: Mapped[str] = mapped_column(String(255), default="")
    utm_campaign: Mapped[str] = mapped_column(String(255), default="")
    utm_content: Mapped[str] = mapped_column(String(500), default="")
    utm_term: Mapped[str] = mapped_column(String(500), default="")
    campaign_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True, index=True)
    network: Mapped[str | None] = mapped_column(String(20), nullable=True)
    placement: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    keyword: Mapped[str | None] = mapped_column(String(500), nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="new")
    amount: Mapped[float] = mapped_column(Numeric(14, 2), default=0)
    manager: Mapped[str | None] = mapped_column(String(255), nullable=True)
    party_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    guests: Mapped[int | None] = mapped_column(Integer, nullable=True)
    crm_external_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # день брони (Андрей 07.12.2026: «сегодня 6 броней» — это оплаченные сегодня, в том числе по старым заявкам).
    # Предоплата в панели, иначе запись YCLIENTS; нет — None, тогда брони считаются по дню заявки.
    booked_at: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    packages: Mapped[int | None] = mapped_column(Integer, nullable=True)  # Андрей 19.12.2026: брони считаем пакетами
    # целевая ли заявка — как в «Сводке» панели заявок: не целевые — новая, «написали, ждём ответа»,
    # «перестал отвечать», «не дозвонились», «просто покататься», «нецелевой лид». None — заявка не из панели.
    qualified: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    status_raw: Mapped[str] = mapped_column(String(64), default="", server_default="")  # статус как в панели / CRM
    missed_call: Mapped[bool] = mapped_column(Boolean, default=False)


# ------------------------------------------------------------------- SEO ---
class SeoPosition(Base):
    __tablename__ = "seo_positions"
    __table_args__ = (UniqueConstraint("date", "keyword", "region", name="uq_seo"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    date: Mapped[date] = mapped_column(Date, index=True)
    keyword: Mapped[str] = mapped_column(String(500))
    region: Mapped[str] = mapped_column(String(64), default="")  # «проект:индекс региона» Топвизора
    position: Mapped[int | None] = mapped_column(Integer, nullable=True)
    url: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    region_name: Mapped[str | None] = mapped_column(String(200), nullable=True)  # «Ереван · Яндекс»
    project: Mapped[str | None] = mapped_column(String(200), nullable=True)
    group_name: Mapped[str | None] = mapped_column(String(200), nullable=True)


class SeoKeyword(Base):
    """Частотность запроса из Топвизора: по ней видно, какие запросы важные."""

    __tablename__ = "seo_keywords"
    __table_args__ = (UniqueConstraint("project", "keyword", name="uq_seo_keyword"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project: Mapped[str] = mapped_column(String(200), default="")
    keyword: Mapped[str] = mapped_column(String(500))
    group_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    volume_yandex: Mapped[int | None] = mapped_column(Integer, nullable=True)  # «"запрос"» — фразовая частота в месяц
    volume_google: Mapped[int | None] = mapped_column(Integer, nullable=True)
    updated: Mapped[date | None] = mapped_column(Date, nullable=True)


# --------------------------------------------- Настройки и журнал правок ---
class CampaignSnapshot(Base):
    """Ежедневный снимок настроек кампании — по разнице снимков видно все внешние правки."""

    __tablename__ = "campaign_snapshots"
    __table_args__ = (UniqueConstraint("date", "campaign_id", name="uq_snapshot"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    date: Mapped[date] = mapped_column(Date, index=True)
    campaign_id: Mapped[int] = mapped_column(BigInteger, index=True)
    campaign_name: Mapped[str] = mapped_column(String(255))
    data: Mapped[dict] = mapped_column(JSON)


class SettingsChange(Base):
    """Изменение настроек, найденное сравнением снимков (кто-то поменял не через платформу)."""

    __tablename__ = "settings_changes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    date: Mapped[date] = mapped_column(Date, index=True)
    campaign_id: Mapped[int] = mapped_column(BigInteger, index=True)
    campaign_name: Mapped[str] = mapped_column(String(255))
    field: Mapped[str] = mapped_column(String(100))
    before: Mapped[str | None] = mapped_column(Text, nullable=True)
    after: Mapped[str | None] = mapped_column(Text, nullable=True)
    author: Mapped[str] = mapped_column(String(30), default="external")  # external | platform


class Action(Base):
    """Правка, которую предложила или сделала платформа. Каждая — с причиной, цифрами и откатом."""

    __tablename__ = "actions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    rule: Mapped[str] = mapped_column(String(50))
    level: Mapped[str] = mapped_column(String(20))  # auto | approval | alert
    kind: Mapped[str] = mapped_column(String(30))  # exclude_site | add_negative | bid_modifier | set_cpa | alert
    campaign_ids: Mapped[list] = mapped_column(JSON, default=list)
    campaign_names: Mapped[list] = mapped_column(JSON, default=list)
    target: Mapped[str] = mapped_column(String(500))  # площадка, минус-слово или кампания
    reason: Mapped[str] = mapped_column(Text)
    metrics: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(20), index=True)
    # proposed | approved | applied | partial | rejected | rolled_back | failed | alert
    decided_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    decided_by: Mapped[str | None] = mapped_column(String(100), nullable=True)
    applied_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    apply_mode: Mapped[str | None] = mapped_column(String(20), nullable=True)  # dry_run | sandbox | live
    rolled_back_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    result: Mapped[str | None] = mapped_column(Text, nullable=True)
    eval_due: Mapped[date | None] = mapped_column(Date, nullable=True)
    eval_result: Mapped[dict | None] = mapped_column(JSON, nullable=True)


class CrmOrderUpload(Base):
    """Заявка как заказ CRM в Метрике (статусы для обучения Директа): что и когда отправлено в последний раз.

    Повторно заказ уходит, только если изменилось что-то из отправляемого (статус, сумма, ClientID, телефон).
    """

    __tablename__ = "crm_order_uploads"

    lead_key: Mapped[str] = mapped_column(String(100), primary_key=True)  # id заказа в Метрике
    signature: Mapped[str] = mapped_column(String(500), default="")
    order_status: Mapped[str] = mapped_column(String(20), default="")  # IN_PROGRESS | PAID | CANCELLED | SPAM
    qualified: Mapped[bool] = mapped_column(Boolean, default=False)
    revenue: Mapped[float] = mapped_column(Numeric(14, 2), default=0)
    sent_at: Mapped[datetime] = mapped_column(DateTime)
    uploading_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    validation: Mapped[str | None] = mapped_column(String(20), nullable=True)  # PASSED | FAILED


class ConversionUpload(Base):
    """Какие брони уже отправлены в Метрику как офлайн-конверсии — чтобы не слать повторно."""

    __tablename__ = "conversion_uploads"
    __table_args__ = (UniqueConstraint("lead_key", "target", name="uq_conversion"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    lead_key: Mapped[str] = mapped_column(String(100))  # телефон или crm-id — стабилен между пересборками заявок
    target: Mapped[str] = mapped_column(String(100))
    client_id: Mapped[str] = mapped_column(String(64))
    id_type: Mapped[str] = mapped_column(String(20))  # CLIENT_ID | YCLID
    conversion_at: Mapped[datetime] = mapped_column(DateTime)
    amount: Mapped[float] = mapped_column(Numeric(14, 2), default=0)
    uploaded_at: Mapped[datetime] = mapped_column(DateTime)
    upload_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Ответ Метрики по загрузке: PREPARED → UPLOADED → … → PROCESSED (принята) или LINKAGE_FAILURE
    # (ни один ClientID/yclid не нашёлся среди визитов). Обновляется утренним циклом.
    status: Mapped[str | None] = mapped_column(String(30), nullable=True)
    status_checked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class ReportLog(Base):
    __tablename__ = "report_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    sent_at: Mapped[datetime] = mapped_column(DateTime)
    report_date: Mapped[date] = mapped_column(Date)
    text: Mapped[str] = mapped_column(Text)
    delivered: Mapped[bool] = mapped_column(Boolean, default=False)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)


class CollectorRun(Base):
    """Журнал запусков сборщиков — чтобы видеть, какой источник не обновился."""

    __tablename__ = "collector_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    started_at: Mapped[datetime] = mapped_column(DateTime)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    collector: Mapped[str] = mapped_column(String(30))
    date_from: Mapped[date] = mapped_column(Date)
    date_to: Mapped[date] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(20))  # ok | error | skipped
    rows: Mapped[int] = mapped_column(Integer, default=0)
    message: Mapped[str | None] = mapped_column(Text, nullable=True)
    duration_sec: Mapped[float | None] = mapped_column(Float, nullable=True)


# --------------------------------------------------------- ИИ-агент Директа ---
class DirectAgentRun(Base):
    """Задание ИИ-агенту: диалог с моделью, шаги для экрана, ответ и план изменений."""

    __tablename__ = "direct_agent_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    task: Mapped[str] = mapped_column(Text)
    provider: Mapped[str] = mapped_column(String(30))
    status: Mapped[str] = mapped_column(String(20), default="running")  # running | done | error
    messages: Mapped[list] = mapped_column(JSON, default=list)  # диалог с моделью в общем формате ai/providers
    steps: Mapped[list] = mapped_column(JSON, default=list)  # что показать человеку: вызовы, таблицы, ответы
    answer: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    changeset_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    author: Mapped[str | None] = mapped_column(String(100), nullable=True)


class DirectChangeset(Base):
    """План изменений в Директе от агента. Применяется целиком только по решению человека."""

    __tablename__ = "direct_changesets"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    run_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    title: Mapped[str] = mapped_column(String(500), default="")
    status: Mapped[str] = mapped_column(String(20), default="draft")
    # draft | applying | applied | partial | failed | rejected | rolled_back
    ops: Mapped[list] = mapped_column(JSON, default=list)  # [{op, params, description, result, error, undo}]
    mode: Mapped[str | None] = mapped_column(String(20), nullable=True)
    decided_by: Mapped[str | None] = mapped_column(String(100), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    applied_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    rolled_back_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class SyncCursor(Base):
    """Докуда прочитан источник (например, последний ID сообщения в чате Битрикс24)."""

    __tablename__ = "sync_cursors"

    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[str] = mapped_column(String(255), default="")


class WeatherDay(Base):
    """Погода за день в городе проекта (Open-Meteo): чтобы сравнить с заявками и показать прогноз.

    forecast — строка из прогноза (будущий день); после того как день прошёл, её перезапишет факт.
    """

    __tablename__ = "weather_daily"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    date: Mapped[date] = mapped_column(Date, unique=True, index=True)
    temp_mean: Mapped[float | None] = mapped_column(Float, nullable=True)
    temp_min: Mapped[float | None] = mapped_column(Float, nullable=True)
    temp_max: Mapped[float | None] = mapped_column(Float, nullable=True)
    precipitation: Mapped[float | None] = mapped_column(Float, nullable=True)  # мм, всего
    rain: Mapped[float | None] = mapped_column(Float, nullable=True)  # мм
    snowfall: Mapped[float | None] = mapped_column(Float, nullable=True)  # см свежего снега
    pressure: Mapped[float | None] = mapped_column(Float, nullable=True)  # гПа, на уровне моря
    sunshine_h: Mapped[float | None] = mapped_column(Float, nullable=True)  # часов солнца
    forecast: Mapped[bool] = mapped_column(Boolean, default=False)


class BookingHistory(Base):
    """Брони по дням из старой Google-таблицы «Брони» (Андрей 11.12.2026): до перехода на панель заявок.

    Только число броней за день, без клиентов. Загружается файлом во вкладке «Подключения»;
    на «Бронях по дням» дни до последней даты истории берутся отсюда.
    """

    __tablename__ = "booking_history"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    date: Mapped[date] = mapped_column(Date, unique=True, index=True)
    bookings: Mapped[int] = mapped_column(Integer, default=0)


class PartyHistory(Base):
    """Праздники из YCLIENTS до перехода на панель (Андрей 11.12.2026): дата праздника × день продажи → сколько.

    Без клиентов. Нужна для «Праздников по месяцам»: сколько праздников прошло (или записано) в месяце
    и сколько из них было записано к этому же числу — для честного сравнения с прошлым годом.
    """

    __tablename__ = "party_history"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    party_date: Mapped[date] = mapped_column(Date, index=True)
    sold_date: Mapped[date] = mapped_column(Date, index=True)
    parties: Mapped[int] = mapped_column(Integer, default=0)


# ------------------------------------------------- Google Search Console ---
class GscStat(Base):
    """Search Console по дням (Андрей 13.12.2026, Дараванд).

    kind="q" — строки с запросом (Google скрывает редкие запросы, поэтому их сумма меньше настоящей);
    kind="p" — те же дни без запроса, по страницам: из них считаются честные итоги показов и кликов.
    position — средняя позиция строки; общую среднюю считаем с весом показов.
    """

    __tablename__ = "gsc_stats"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    date: Mapped[date] = mapped_column(Date, index=True)
    kind: Mapped[str] = mapped_column(String(1), default="q")
    query: Mapped[str] = mapped_column(String(500), default="")
    page: Mapped[str] = mapped_column(String(1000), default="")
    country: Mapped[str] = mapped_column(String(8), default="")  # ISO 3166-1 alpha-3, как отдаёт Google: arm, rus
    device: Mapped[str] = mapped_column(String(16), default="")  # DESKTOP, MOBILE, TABLET
    clicks: Mapped[int] = mapped_column(Integer, default=0)
    impressions: Mapped[int] = mapped_column(Integer, default=0)
    position: Mapped[float | None] = mapped_column(Float, nullable=True)


# ----------------------------------------------------- Упоминания в сети ---
class Mention(Base):
    """Упоминание бренда в сети: запись из ленты Google Оповещений (или любой RSS/Atom-ленты).

    Ленты отдают только последние записи, поэтому старые упоминания не стираются — копятся с первого сбора.
    """

    __tablename__ = "mentions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    url: Mapped[str] = mapped_column(String(1000), unique=True)
    title: Mapped[str] = mapped_column(String(500), default="")
    snippet: Mapped[str] = mapped_column(Text, default="")
    source: Mapped[str] = mapped_column(String(200), default="")  # домен: booking.com, tripadvisor.ru
    feed: Mapped[str] = mapped_column(String(200), default="")  # название ленты: «Google Оповещения — "Daravand"»
    published: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    found_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


# ------------------------------------------------- Карточка в Яндекс Бизнесе ---
class YbizStat(Base):
    """Статистика карточки организации в Яндекс Бизнесе (Андрей 13.12.2026): по дням и сервисам Яндекса.

    metric: audience (переходы в профиль), route (маршруты), call (нажатия «Позвонить»), site (переходы на сайт);
    service: maps (Яндекс Карты), search (Поиск), navi (Навигатор), other; пусто — итог по всем сервисам.
    Данные — из кабинета Яндекс Бизнеса (yandex.ru/business/statistic), загружаются через /api/project/ybiz/import.
    """

    __tablename__ = "ybiz_stats"
    __table_args__ = (UniqueConstraint("date", "metric", "service", name="uq_ybiz"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    date: Mapped[date] = mapped_column(Date, index=True)
    metric: Mapped[str] = mapped_column(String(16))
    service: Mapped[str] = mapped_column(String(16), default="")
    value: Mapped[int] = mapped_column(Integer, default=0)


# ------------------------------------------------- Календарь активностей ---
class MarketingActivity(Base):
    """Разовые активности (Андрей 13.12.2026): блогеры, статьи, телеграм-каналы, розыгрыши — не Директ.

    Отмечаются полосой на графиках заходов и жёлтым в «Главном за период» — с выводом, дала ли активность что-то.
    date_to пусто — один день.
    """

    __tablename__ = "marketing_activities"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    date_from: Mapped[date] = mapped_column(Date, index=True)
    date_to: Mapped[date | None] = mapped_column(Date, nullable=True)
    kind: Mapped[str] = mapped_column(String(32), default="other")
    title: Mapped[str] = mapped_column(String(200), default="")
    link: Mapped[str] = mapped_column(String(500), default="")
    note: Mapped[str] = mapped_column(String(500), default="")
    created_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # Андрей 13.12.2026: где вышла (instagram, telegram, vk, youtube, site, offline, other) и в каком формате
    # (story — живёт сутки, reels, story_reels, post, article, other); куда вели ссылки; итоги из статистики площадки
    channel: Mapped[str | None] = mapped_column(String(32), nullable=True)
    format: Mapped[str | None] = mapped_column(String(32), nullable=True)
    link_site: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    link_profile: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    followers: Mapped[int | None] = mapped_column(Integer, nullable=True)  # пришло подписчиков (из статистики Instagram)
    reach: Mapped[int | None] = mapped_column(Integer, nullable=True)      # охват / просмотры
    cost: Mapped[int | None] = mapped_column(Integer, nullable=True)       # сколько стоило


# ------------------------------------------------- Остаток на счёте Директа ---
class DirectBalance(Base):
    """Остаток общего счёта Директа (Андрей 19.12.2026): снимок при каждом сборе Директа."""

    __tablename__ = "direct_balance"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime, index=True)
    amount: Mapped[float] = mapped_column(Numeric(14, 2))
    currency: Mapped[str] = mapped_column(String(8), default="RUB")


# ------------------------------------------------------------ отчёт о работе ---
class WorkItem(Base):
    """Отчёт о работе (Андрей 25.12.2026): что сделано по проекту — для директора, по неделям.

    status: done — выполнено, progress — в работе, plan — запланировано. Дата — когда сделано (для плана — на когда).
    Записи добавляет разработчик на вкладке «Отчёт о работе» или Claude через POST /api/worklog.
    """

    __tablename__ = "work_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    done_on: Mapped[date] = mapped_column(Date, index=True)
    area: Mapped[str] = mapped_column(String(60), default="")
    title: Mapped[str] = mapped_column(String(300))
    details: Mapped[str] = mapped_column(Text, default="")
    result: Mapped[str] = mapped_column(Text, default="")
    link: Mapped[str] = mapped_column(String(500), default="")
    status: Mapped[str] = mapped_column(String(16), default="done")
    author: Mapped[str] = mapped_column(String(60), default="")
    created_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class WorkWeek(Base):
    """Резюме недели в отчёте о работе: несколько предложений сверху недели."""

    __tablename__ = "work_weeks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    week_start: Mapped[date] = mapped_column(Date, unique=True)  # понедельник
    summary: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
