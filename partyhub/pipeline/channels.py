"""Источник заявки для сводки «Заявки и брони по источникам».

Источник определяется тремя способами, по убыванию надёжности (так решил Андрей 06.11.2026):
1. колтрекинг: канал, к которому Callibri отнёс звонок или заявку (подменный номер Директа,
   статичный номер в 2ГИС, в профиле Instagram и т. п.);
2. UTM-метки обращения (ссылка рекламы, форма сайта);
3. тег, который администратор поставил в панели заявок («Как узнали»).

Срабатывает первый способ, который узнал источник. Если ни один не узнал — «Без источника».
Сами названия источников — CHANNELS; порядок списка — порядок строк на дашборде.
"""
from __future__ import annotations

import re

DIRECT = "Яндекс Директ"
INSTAGRAM = "Instagram"
SEARCH = "Поиск"
MAPS = "Яндекс Карты"
GIS = "2ГИС"
OZON = "Ozon реклама"
FRIENDS = "Были на празднике у друзей"
VK = "ВКонтакте"
RETURNING = "Уже знают нас"
SITE = "Сайт"
OTHER_ADS = "Другая реклама"
OTHER = "Другое"
NONE = "Без источника"

CHANNELS = [DIRECT, INSTAGRAM, SEARCH, MAPS, GIS, OZON, FRIENDS, VK, RETURNING, SITE, OTHER_ADS, OTHER, NONE]

METHOD_UTM, METHOD_CALL, METHOD_TAG = "utm", "call", "tag"
METHOD_LABELS = {METHOD_UTM: "UTM", METHOD_CALL: "колтрекинг", METHOD_TAG: "тег"}

# Слова в названии канала колтрекинга или тега → источник. Проверяются по порядку,
# поэтому частные случаи («Яндекс Карты», «Яндекс Директ») стоят раньше общих («Яндекс»).
_WORDS: list[tuple[str, tuple[str, ...]]] = [
    (OZON, ("ozon", "озон")),
    (GIS, ("2gis", "2гис", "2 гис", "дубльгис", "dublgis")),
    (INSTAGRAM, ("instagram", "инстаграм", "инстаграмм", "insta", "инста", "meta", "facebook", "фейсбук")),
    (MAPS, ("яндекс карт", "yandex map", "yandex_map", "yandexmap", "я.карт", "карты", "maps")),
    (DIRECT, ("директ", "direct", "реклама яндекс", "яндекс реклам", "yandex ads", "рся", "yandex.direct")),
    (FRIENDS, ("празднике у друзей", "чужом празднике", "у друзей", "друз", "подруг", "знакомы", "сарафан", "рекомендац",
               "посоветовал")),
    (RETURNING, ("приходили раньше", "были у нас", "постоян", "повторн", "вывеск", "живут рядом", "мимо")),
    (VK, ("вконтакт", "vkontakte", "vk.com", "вк ", "vk ")),
    (SEARCH, ("органик", "organic", "поиск", "search", "seo", "google", "гугл", "интернет")),
    (SITE, ("сайт", "site", "tilda", "тильд")),
    (OTHER_ADS, ("реклам", "biglion", "биглион", "cpc", "ppc", "таргет", "комсомольск", "kp.ru", "time out", "timeout",
                 "тайм аут")),
]

# utm_source → источник (без учёта utm_medium).
_UTM_SOURCES = {
    "instagram": INSTAGRAM, "ig": INSTAGRAM, "insta": INSTAGRAM, "facebook": INSTAGRAM, "fb": INSTAGRAM, "meta": INSTAGRAM,
    "2gis": GIS, "dgis": GIS, "2гис": GIS,
    "ozon": OZON, "ozon_ads": OZON, "ozonads": OZON,
    "vk": VK, "vkontakte": VK, "vk.com": VK, "vkads": VK,
    "yandex_maps": MAPS, "yandexmaps": MAPS, "ymaps": MAPS, "maps": MAPS, "ya_maps": MAPS, "yamaps": MAPS, "ya-maps": MAPS,
    "google": SEARCH, "bing": SEARCH,
    "biglion": OTHER_ADS, "kp": OTHER_ADS, "kp.ru": OTHER_ADS, "timeout": OTHER_ADS, "time_out": OTHER_ADS,
}
_PAID = {"cpc", "ppc", "paid", "cpm", "cpa", "ads", "context", "smm_paid", "target", "targeting"}
_YANDEX = {"yandex", "yandex.direct", "direct", "yandex_direct", "ya", "yd"}


def from_words(text: str | None) -> str | None:
    """Название канала колтрекинга или тег панели → источник; None, если не узнали."""
    t = " " + re.sub(r"\s+", " ", (text or "").lower().replace("ё", "е")) + " "
    if not t.strip():
        return None
    if t.strip() in {"другое", "other", "не указан", "неизвестно", "-", "—"}:
        return OTHER
    for channel, words in _WORDS:
        if any(w in t for w in words):
            return channel
    return None


def from_utm(utm_source: str | None, utm_medium: str | None) -> str | None:
    s = (utm_source or "").strip().lower()
    m = (utm_medium or "").strip().lower()
    if not s and not m:
        return None
    if s in _YANDEX:
        if m in {"organic", "search"}:
            return SEARCH
        if m in {"maps", "map", "yandex_maps"}:
            return MAPS
        return DIRECT  # yandex без medium или с cpc — разметка Директа
    if s in _UTM_SOURCES:
        return _UTM_SOURCES[s]
    if m == "organic":
        return SEARCH
    by_words = from_words(s)
    if by_words and by_words not in (SITE, OTHER):
        return by_words
    if m in _PAID:
        return OTHER_ADS
    if m in {"social", "smm"}:
        return from_words(s) or OTHER
    return OTHER


def callibri_channel(extra: dict | None) -> str:
    """Название канала, к которому Callibri отнёс обращение (кладётся в Touch.extra сборщиком)."""
    extra = extra or {}
    return str(extra.get("callibri_channel") or extra.get("traffic_type") or "")


def classify(touches, tag: str | None = None) -> tuple[str, str]:
    """Обращения заявки (в порядке времени) и тег панели → (источник, способ).

    touches — объекты с полями utm_source, utm_medium, system, extra.
    """
    # колтрекинг точнее всего: номер жёстко привязан к каналу
    for t in touches:
        if t.system == "callibri":
            ch = from_words(callibri_channel(t.extra))
            if ch and ch != OTHER:
                return ch, METHOD_CALL
    unknown_utm = False  # метки есть, но непонятно чьи: уступаем тегу
    for t in touches:
        ch = from_utm(t.utm_source, t.utm_medium)
        if ch == OTHER:
            unknown_utm = True
        elif ch:
            return ch, METHOD_UTM
    tags = [tag] if tag else []
    for t in touches:
        if t.system == "zayavki":
            extra = t.extra or {}
            tags += [extra.get("tag"), extra.get("tag_group")]
    for value in tags:
        ch = from_words(value)
        if ch:
            return ch, METHOD_TAG
    return (OTHER, METHOD_UTM) if unknown_utm else (NONE, "")


# ------------------------------------------------------------ плитки «Источники» на дашборде ---
# Андрей 04.12.2026: у каждого источника — своя плитка: переходы на сайт мелко, брони крупно зелёным.
# Поиск делится на Яндекс и Google, из «Другой рекламы» выделены Комсомольская правда и Time Out.
TILES = [
    ("direct", "Яндекс Директ"),
    ("search_yandex", "Яндекс Поиск"),
    ("search_google", "Google Поиск"),
    ("maps", "Яндекс Карты"),
    ("gbp", "Google Бизнес-профиль"),  # Андрей 17.12.2026: гостиницы. Метрика видит его по метке utm_source=gbp на ссылке сайта в профиле
    ("instagram", "Instagram"),
    ("timeout", "Time Out"),
    ("gis", "2ГИС"),
    ("vk", "ВКонтакте"),
    ("kp", "Комсомольская правда"),
    ("ozon", "Ozon"),
]
TILE_NAMES = dict(TILES)
SEARCH_UNKNOWN = "search"  # из поиска, но система не известна

_BY_CHANNEL = {DIRECT: "direct", MAPS: "maps", INSTAGRAM: "instagram", GIS: "gis", VK: "vk", OZON: "ozon"}
_TILE_WORDS: list[tuple[str, tuple[str, ...]]] = [
    ("kp", ("комсомольск", "kp.ru", " kp ", " кп ")),
    ("timeout", ("time out", "timeout", "time_out", "тайм аут", "таймаут", "тайм-аут")),
    ("search_google", ("google", "гугл")),
    ("search_yandex", ("яндекс", "yandex", " ya ")),
]


def tile_from_text(text: str | None) -> str | None:
    """«Поиск Google», «utm_source=kp», «Комсомолка · реклама» → ключ плитки (только поиск, КП и Time Out)."""
    t = " " + re.sub(r"[\s_]+", " ", (text or "").lower().replace("ё", "е")) + " "
    for key, words in _TILE_WORDS:
        if any(w in t for w in words):
            return key
    return None


def detail(touches, channel: str, tag: str | None = None) -> str:
    """Плитка дашборда для заявки с источником channel: ключ из TILES, SEARCH_UNKNOWN или ''.

    Директ, Карты, Instagram, 2ГИС, ВКонтакте и Ozon берутся прямо из источника. Для «Поиска» ищем
    название системы, для «Другой рекламы» — Комсомольскую правду и Time Out: в канале колтрекинга,
    UTM-метке и теге панели.
    """
    if channel in _BY_CHANNEL:
        return _BY_CHANNEL[channel]
    if channel not in (SEARCH, OTHER_ADS, OTHER):
        return ""
    texts = [callibri_channel(t.extra) for t in touches if t.system == "callibri"]
    texts += [t.utm_source for t in touches]
    texts += [tag] if tag else []
    for t in touches:
        if t.system == "zayavki":
            extra = t.extra or {}
            texts += [extra.get("tag"), extra.get("tag_group")]
    found = [k for k in (tile_from_text(x) for x in texts) if k]
    if channel == SEARCH:
        return next((k for k in found if k.startswith("search_")), SEARCH_UNKNOWN)
    return next((k for k in found if k in ("kp", "timeout")), "")


GBP_UTM = {"gbp", "google_business", "googlebusiness", "gmb", "google_my_business", "googlemybusiness", "google_maps"}


def traffic_tile(source: str, engine: str = "", network: str = "", detail_: str = "", utm_source: str = "") -> str | None:
    """Строка посещаемости Метрики → ключ плитки или None.

    source — тип источника (organic, ad, social, referral…), engine — поисковая система, network — соцсеть,
    detail_ — «детальный источник» Метрики («Яндекс: Директ», «2gis.ru», «kp.ru»), utm_source — метка визита.
    """
    src = (source or "").lower()
    low = " ".join((engine or "", network or "", detail_ or "")).lower().replace("ё", "е")
    utm = (utm_source or "").strip().lower()
    # Google Бизнес-профиль (карточка в Google Картах): ссылка на сайт с меткой utm_source=gbp или переход с Google Карт
    if utm in GBP_UTM or any(w in low for w in ("google maps", "maps.google", "google.com/maps", "google карты", "business.google")):
        return "gbp"
    for key, words in (("kp", ("kp.ru", "комсомольск")), ("timeout", ("timeout.ru", "time out", "timeout")),
                       ("ozon", ("ozon",)), ("gis", ("2gis", "2гис")),
                       ("maps", ("карты", "maps")),
                       ("instagram", ("instagram", "инстаграм")),
                       ("vk", ("vkontakte", "вконтакте", "vk.com", "vk.ru"))):
        if any(w in low for w in words):
            return key
    if utm:
        by_utm = {"kp": "kp", "kp.ru": "kp", "timeout": "timeout", "time_out": "timeout", "ozon": "ozon", "ozon_ads": "ozon",
                  "2gis": "gis", "dgis": "gis", "instagram": "instagram", "ig": "instagram", "vk": "vk", "vkontakte": "vk",
                  "yandex_maps": "maps", "ymaps": "maps"}
        if utm in by_utm:
            return by_utm[utm]
    if src == "organic" or "поисков" in src:
        if "yandex" in low or "яндекс" in low:
            return "search_yandex"
        return "search_google" if "google" in low else None
    if src == "ad" or "реклам" in src:
        if "директ" in low or "direct" in low or utm in _YANDEX:
            return "direct"
    return None


def split_tag(value: str | None) -> tuple[str, str]:
    """«Знакомые · Друзья, подруга» → ('Друзья, подруга', 'Знакомые'): название канала важнее группы."""
    value = (value or "").strip()
    if " · " in value:
        group, _, name = value.partition(" · ")
        return name.strip(), group.strip()
    return value, ""


def from_metrika(traffic_source: str | None, engine: str | None, utm_source: str | None, utm_medium: str | None) -> str:
    """Строка отчёта Метрики → источник консоли. Сначала метки, затем «система» Метрики, затем тип трафика."""
    ch = from_utm(utm_source, utm_medium)
    if ch and ch != OTHER:
        return ch
    t = (traffic_source or "").lower()
    e = from_words(engine)
    if e and e not in (OTHER, SITE):
        if e == SEARCH or "поиск" in t or "organic" in t:
            return SEARCH if e != MAPS else MAPS
        return e
    if "поиск" in t or "organic" in t:
        return SEARCH
    if "реклам" in t or t == "ad":
        return OTHER_ADS
    if "социальн" in t or "social" in t:
        return OTHER
    if "прям" in t or "внутрен" in t or "direct" in t or "internal" in t or not t:
        return NONE  # Метрика тоже не знает, откуда пришёл посетитель
    return ch or OTHER
