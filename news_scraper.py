#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Парсер новостей конкурентов (ПЛК и реле), присутствующих в каталоге ЭТМ.

Источники: только официальные сайты производителей.
Результат: news.json (структура для вкладки "Новости" на лендинге).

Режимы:
  python news_scraper.py --year 2026 --replace     # полный сбор за 2026 год
  python news_scraper.py --days 7 --merge          # еженедельное обновление (последние 7 дней)

Запуск еженедельно: GitHub Actions, понедельник 09:00 МСК (06:00 UTC).
"""

import argparse
import hashlib
import json
import re
import sys
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qsl, urlencode

import requests
import urllib3
from bs4 import BeautifulSoup

try:
    from playwright.sync_api import sync_playwright
except Exception:  # pragma: no cover
    sync_playwright = None

from workday import is_parsing_day, moscow_today, skip_reason

sys.stdout.reconfigure(encoding="utf-8")
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

PARSER_VERSION = "1.0-news"
NEWS_FILE = "news.json"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

BANNED_LINK_RE = re.compile(r"(\.(css|js|png|jpg|jpeg|webp|svg|pdf|zip)(\?|$)|/tag/|/tags/|#|mailto:|javascript:)", re.I)

SESSION = requests.Session()
SESSION.verify = False
SESSION.headers.update({
    "User-Agent": UA,
    "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
})

# ============================================================
# СПРАВОЧНИКИ
# ============================================================

BRANDS = ["КЭАЗ", "ОВЕН", "EKF", "Systeme Electric", "DKC", "ONI", "Segnetics", "Rievtech", "Тракт-Автоматика"]

CATEGORIES = {
    "products": "Продукты и решения",
    "company": "О компании",
    "production": "Производство и качество",
    "partnerships": "Партнёры и проекты",
    "events": "Выставки и мероприятия",
    "people": "Обучение и кадры",
    "market": "Бизнес и рынок",
    "other": "Прочее",
}

CATEGORY_COLORS = {
    "products": "#2563eb",
    "company": "#7c3aed",
    "production": "#0891b2",
    "partnerships": "#16a34a",
    "events": "#d97706",
    "people": "#db2777",
    "market": "#475569",
    "other": "#94a3b8",
}

MONTHS = {
    "янв": 1, "фев": 2, "мар": 3, "апр": 4, "май": 5, "мая": 5,
    "июн": 6, "июл": 7, "авг": 8, "сен": 9, "окт": 10, "ноя": 11, "дек": 12,
}

# ============================================================
# ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ
# ============================================================

def clean_text(value):
    if not value:
        return ""
    value = str(value).replace("\xa0", " ").replace("\u2009", " ")
    return re.sub(r"\s+", " ", value).strip()


def decode_response(resp):
    if resp.encoding and resp.encoding.lower() not in ("iso-8859-1", "latin-1"):
        try:
            return resp.content.decode(resp.encoding, "replace")
        except Exception:
            pass
    try:
        return resp.content.decode("utf-8")
    except Exception:
        return resp.content.decode("cp1251", "replace")


def http_get(url, timeout=30, retries=2, session=None):
    sess = session or SESSION
    last_err = None
    for attempt in range(retries + 1):
        try:
            r = sess.get(url, timeout=timeout, verify=False)
            if r.status_code == 200:
                return r
            last_err = RuntimeError(f"HTTP {r.status_code} для {url}")
        except Exception as exc:  # noqa: BLE001
            last_err = exc
        if attempt < retries:
            time.sleep(1.2 * (attempt + 1))
    raise last_err if last_err else RuntimeError(f"Не удалось загрузить {url}")


def soup_from_url(url, timeout=30, retries=2):
    r = http_get(url, timeout=timeout, retries=retries)
    return BeautifulSoup(decode_response(r), "lxml"), r.url


def parse_date(value, fallback_year=None):
    """Возвращает date или None. Поддерживает 2026-12-17, 17.12.2026, 17.12.26,
    '17 декабря 2026', '17 дек. 2026 г.'"""
    if not value:
        return None
    s = clean_text(value).lower()
    s = s.replace("г.", "").replace("года", "")
    try:
        m = re.search(r"\b(20\d{2})-(\d{1,2})-(\d{1,2})\b", s)
        if m:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        m = re.search(r"\b(\d{1,2})[./](\d{1,2})[./](\d{2,4})\b", s)
        if m:
            day, month, year = int(m.group(1)), int(m.group(2)), int(m.group(3))
            if year < 100:
                year += 2000
            return date(year, month, day)
        m = re.search(r"\b(\d{1,2})\s+([а-яё]+)\.?\s*(20\d{2})?", s)
        if m:
            day = int(m.group(1))
            month_key = m.group(2)[:3]
            month = MONTHS.get(month_key)
            if month:
                year = int(m.group(3)) if m.group(3) else fallback_year
                if year:
                    return date(year, month, day)
    except Exception:
        return None
    return None


def normalize_url(url, base=""):
    if not url:
        return ""
    url = url.strip()
    if url.startswith("//"):
        url = "https:" + url
    elif url.startswith("/"):
        url = urljoin(base, url)
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
             if not k.lower().startswith(("utm_", "bxajaxid", "s"))]
    path = parts.path.rstrip("/") or "/"
    return urlunsplit((parts.scheme or "https", parts.netloc.lower().replace("www.", ""), path,
                       urlencode(query), ""))


def make_id(brand, url):
    return hashlib.sha1(f"{brand}|{normalize_url(url)}".encode("utf-8")).hexdigest()[:14]


# ============================================================
# КЛАССИФИКАЦИЯ НОВОСТЕЙ
# ============================================================

RULES = [
    ("people", r"(обучени|учебн\w+ центр|курс\w*|студент|школьник|наставнич|кадр|вакансии|карьер|"
               r"благотворительн|гуманитарн|esg|образовательн|университет|институт|мастер-класс|"
               r"конкурс для студент|олимпиад|стипенди)"),
    ("events", r"(вебинар|семинар|форум|выставк|конференц|приглашает|примет участие|приняла участие|"
               r"участие в|встречаемся|встреч[ауе]|мероприят|день открытых дверей|хакатон|митап|лекци|"
               r"ток дкс|ток дкc|отраслев\w+ событ|roadshow|роад-шоу|чемпионат|retail day|growth day|"
               r"конгресс|симпозиум)"),
    ("market", r"(аудит|выручк|прибыл|финанс|дивиденд|конкурс по выбору|акци[ия]|рынок|экспорт|"
               r"доля рынка|отч[её]т|бюджет|тендер|закупк|стоимость контракт|налог|облигац)"),
    ("production", r"(производств|завод|локализац|импортозамещ|реестр минпромторг|минпромторг|"
                   r"сертификац|сертификат|качеств|бережлив|фрп|инвестиц|автоматизировал|"
                   r"искусственн\w+ интеллект|технологи\w+ ии|цифровизац|лини[яи] производств|цех|"
                   r"мощност|проверку ассоциац|честная позиция|стенд|испытательн|маркировк|безопасност)"),
    ("partnerships", r"(поставлен|поставка|внедрен|внедрил|сотрудничеств|партн[её]р|договор|соглашени|"
                     r"проект|оснастил|оснащен|обеспечивает|решения для|модернизац|заказчик|"
                     r"инжиниринг|интеграц|технологическое присоединение|электроснабжени|"
                     r"дистрибуц|дилер|совместн\w+ проект|оборудование .*установл|установили|поставили)"),
    ("products", r"(новинк|старт продаж|снят\w* с продаж|расшир\w* (линейк|ассортимент)|"
                 r"расширени\w+ ассортимент|новая (серия|модификация|версия|линейка)|"
                 r"новые (модификации|серии|датчики|контроллеры|устройства|панели|клеммы)|"
                 r"новый (контроллер|модуль|преобразователь|датчик|изделие|продукт|опн|шкаф|альбом|релиз)|"
                 r"обновлен|обновлени|обновил|версия|релиз|плагин|конфигуратор|цифровые инструменты|"
                 r"мастерщит|autocad|nanocad|линейк|ассортимент|контроллер|модул|реле|датчик|"
                 r"преобразовател|панел|клемм|устройств|привод|источник питания|барьер|коммутатор|"
                 r"кнопк|пост|светосигналь|светильник|корпус|шкаф|опн|выключател|автомат|"
                 r"предохранител|розетк|электроустановочн|кабел|лоток|труб|короб|аксессуар|"
                 r"комплект|издели|продукц|продукт|межповерочн|прошивк|snmp|opc ua|bacnet|mqtt|"
                 r"modbus|представляет|сери[юяи]|комплексн|систем[аы]|разъем|bim|multibox|"
                 r"молниезащит|заземлен|рубильник|ибп|заземлител|расцепител|регулятор|"
                 r"приложение|онлайн|техподдержк|ии-ассистент|услуг|сервис|контактор|"
                 r"электромонтаж|материал|станц|дизайн|плк|пч|матриц|пресс-клещ|сигнализатор|"
                 r"номенклатур|din-рейк|системе|флагман|блоки|оборудован|тепл|мониторинг|эпика)"),
    ("company", r"(юбиле|награ[дд]|орден|удостоен|преми[ия]|лауреат|бренд\w* года|"
                r"признана|побед\w* в|отмечает|отметил|председател|генеральн\w+ директор|"
                r"график\w* работы|выбор[аы] года|рейтинг\w*|компан\w+ стала|склад|открыл|"
                r"лидер|соцсет|с дн[её]м|губернатор|вручил|трудовые династии|праздник|"
                r"всемирный день|спорт|пленэр|фестиваль|интервью|стабильность)"),
]


def classify(title, summary="", tags=None, kind="news"):
    text = " ".join([title or "", " ".join(tags or [])]).lower().replace("ё", "е")
    summary_text = (summary or "").lower().replace("ё", "е")
    # "Поздравляем компанию «Форум Нева»" — не мероприятие
    if re.search(r"поздравляем|день рождения", text):
        return "company"
    for key, pattern in RULES:
        if re.search(pattern, text):
            return key
    # для статей Rievtech и похожих материалов без явной категории — продуктовая часть
    if kind == "article":
        return "products"
    # если в заголовке/тегах не нашли — проверяем описание только на продуктовые признаки
    if re.search(RULES[-1][1], summary_text):
        return "products"
    return "other"


# ============================================================
# ИСТОЧНИКИ
# ============================================================

def fetch_keaz(since, until):
    """КЭАЗ: открытый JSON API пресс-центра (вкладка «Новости»)."""
    items = []
    url = "https://keaz.ru/press-center/api/get-list/3"
    page = 1
    while page <= 40:
        r = SESSION.post(url, data={"page": page, "countPerPage": 100, "isAjax": "true"}, timeout=40)
        r.raise_for_status()
        payload = r.json()
        lst = (payload.get("data") or {}).get("list") or []
        if not lst:
            break
        page_has_fresh = False
        for raw in lst:
            link = raw.get("url") or ""
            year_match = re.search(r"/(20\d{2})/", link)
            year = int(year_match.group(1)) if year_match else None
            dt = parse_date(raw.get("stringDate"), fallback_year=year or until.year)
            if not dt:
                continue
            if dt < since or dt > until:
                continue
            title = clean_text(raw.get("title"))
            if not title:
                continue
            items.append({
                "brand": "КЭАЗ",
                "date": dt.isoformat(),
                "title": title,
                "summary": clean_text(raw.get("description")),
                "url": normalize_url(link, "https://keaz.ru"),
                "source": "keaz.ru",
                "source_name": "Пресс-центр КЭАЗ",
                "kind": "news",
                "tags": [],
                "category": None,
            })
            page_has_fresh = True
        total_pages = int(payload.get("totalPages") or 0)
        if not page_has_fresh and page > 1:
            break
        if total_pages and page >= total_pages:
            break
        page += 1
    return items


def fetch_owen(since, until, playwright_page):
    """ОВЕН: помесячные архивы новостей (страницы защищены антиботом, нужен браузер)."""
    items = []
    months = []
    cur = date(since.year, since.month, 1)
    while cur <= until:
        months.append((cur.year, cur.month))
        cur = date(cur.year + (cur.month // 12), (cur.month % 12) + 1, 1)
    for year, month in months:
        url = f"https://owen.ru/news/{year}/{month}"
        try:
            playwright_page.goto(url, wait_until="domcontentloaded", timeout=60000)
            playwright_page.wait_for_timeout(2200)
            html = playwright_page.content()
        except Exception as exc:  # noqa: BLE001
            print(f"  [ОВЕН] ошибка загрузки {url}: {exc}")
            continue
        soup = BeautifulSoup(html, "lxml")
        for card in soup.select(".news-list__item"):
            link_el = card.select_one(".news-item__header") or card.select_one("a[href*='/news/']")
            if not link_el:
                continue
            href = link_el.get("href") if link_el.name == "a" else None
            if not href:
                a_parent = link_el.find_parent("a", href=True)
                href = a_parent.get("href") if a_parent else None
            if not href:
                continue
            title = clean_text(card.select_one(".news-item__header").get_text(" ") if card.select_one(".news-item__header") else link_el.get_text(" "))
            dt = parse_date(card.select_one(".news-item-date").get_text(" ") if card.select_one(".news-item-date") else "", fallback_year=year)
            if not dt or dt < since or dt > until:
                continue
            tags = [clean_text(x.get_text(" ")) for x in card.select(".tags-line__label")]
            items.append({
                "brand": "ОВЕН",
                "date": dt.isoformat(),
                "title": title,
                "summary": "",
                "url": normalize_url(href, "https://owen.ru"),
                "source": "owen.ru",
                "source_name": "Новости ОВЕН",
                "kind": "news",
                "tags": tags,
                "category": None,
            })
    return items


EKF_CATEGORIES = ["new_products", "events", "press", "projects", "services"]


def fetch_ekf(since, until):
    items = []
    for cat in EKF_CATEGORIES:
        page = 1
        while page <= 60:
            url = f"https://ekfgroup.com/ru/about/news/category/{cat}" + (f"?page={page}" if page > 1 else "")
            try:
                soup, _ = soup_from_url(url)
            except Exception as exc:  # noqa: BLE001
                print(f"  [EKF] ошибка {url}: {exc}")
                break
            cards = soup.select(".card-news-item")
            if not cards:
                break
            page_dates = []
            for card in cards:
                a = None
                for cand in card.find_all("a", href=True):
                    if re.search(r"/ru/about/news/[a-z0-9-]+$", cand["href"]):
                        a = cand
                        break
                if not a:
                    continue
                link = normalize_url(a["href"], "https://ekfgroup.com")
                text_all = clean_text(card.get_text(" "))
                title = clean_text(a.get_text(" ")) or clean_text(card.select_one("h3, .card-title"))
                if not title:
                    title = re.sub(r"\d{1,2}\s+\w+\.?\s+20\d{2}.*$", "", text_all).strip()
                dt = parse_date(text_all, fallback_year=until.year)
                if not dt:
                    continue
                page_dates.append(dt)
                if dt < since or dt > until:
                    continue
                items.append({
                    "brand": "EKF",
                    "date": dt.isoformat(),
                    "title": title,
                    "summary": "",
                    "url": link,
                    "source": "ekfgroup.com",
                    "source_name": "Новости EKF",
                    "kind": "news",
                    "tags": [],
                    "category": None,
                })
            if not page_dates:
                break
            if max(page_dates) < since:
                break
            page += 1
    return items


def fetch_systeme(since, until):
    items = []
    page = 1
    while page <= 60:
        url = "https://systeme.ru/news" + (f"/page/{page}" if page > 1 else "")
        try:
            soup, _ = soup_from_url(url)
        except Exception as exc:  # noqa: BLE001
            print(f"  [Systeme] ошибка {url}: {exc}")
            break
        cards = soup.select(".event-card.press-card")
        if not cards:
            break
        page_dates = []
        for card in cards:
            a = card.select_one("a[href*='/news/']")
            if not a:
                continue
            title_el = card.select_one("[itemprop=headline]") or a
            title = clean_text(title_el.get_text(" "))
            dt = parse_date(card.select_one(".event-card__date").get_text(" ") if card.select_one(".event-card__date") else "", fallback_year=until.year)
            if not dt:
                continue
            page_dates.append(dt)
            if dt < since or dt > until:
                continue
            tags = [clean_text(x.get_text(" ")) for x in card.select(".press-card__tag")]
            items.append({
                "brand": "Systeme Electric",
                "date": dt.isoformat(),
                "title": title,
                "summary": "",
                "url": normalize_url(a["href"], "https://systeme.ru"),
                "source": "systeme.ru",
                "source_name": "Новости Systeme Electric",
                "kind": "news",
                "tags": tags,
                "category": None,
            })
        if not page_dates:
            break
        if max(page_dates) < since:
            break
        page += 1
    return items


def fetch_dkc(since, until):
    items = []
    page = 1
    while page <= 150:
        url = "https://www.dkc.ru/ru/about/news/" + (f"?PAGEN_1={page}" if page > 1 else "")
        try:
            soup, _ = soup_from_url(url)
        except Exception as exc:  # noqa: BLE001
            print(f"  [DKC] ошибка {url}: {exc}")
            break
        cards = soup.select(".news-card")
        if not cards:
            break
        page_dates = []
        for card in cards:
            href = card.get("href")
            if not href:
                continue
            date_el = card.select_one(".news-card__date")
            dt = parse_date((date_el.get("datetime") if date_el else "") or (date_el.get_text(" ") if date_el else ""), fallback_year=until.year)
            if not dt:
                continue
            page_dates.append(dt)
            if dt < since or dt > until:
                continue
            title_el = card.select_one(".news-card__title")
            title = clean_text(title_el.get_text(" ")) if title_el else ""
            if not title:
                continue
            tags = [clean_text(x.get_text(" ")) for x in card.select(".news-card__tag .tag__text")]
            items.append({
                "brand": "DKC",
                "date": dt.isoformat(),
                "title": title,
                "summary": "",
                "url": normalize_url(href, "https://www.dkc.ru"),
                "source": "dkc.ru",
                "source_name": "Новости DKC",
                "kind": "news",
                "tags": tags,
                "category": None,
            })
        if not page_dates:
            break
        if max(page_dates) < since:
            break
        page += 1
    return items


def fetch_oni(since, until):
    items = []
    page = 1
    while page <= 30:
        url = "https://oni-system.com/press-centr/" + (f"?PAGEN_1={page}" if page > 1 else "")
        try:
            soup, _ = soup_from_url(url)
        except Exception as exc:  # noqa: BLE001
            print(f"  [ONI] ошибка {url}: {exc}")
            break
        cards = soup.select(".news-list-item")
        if not cards:
            break
        page_dates = []
        for card in cards:
            a = card.select_one("a.news-list-item__title") or card.select_one("a[href*='/press-centr/']")
            if not a or not a.get("href"):
                continue
            date_el = card.select_one(".news-list-item__date")
            dt = parse_date(date_el.get_text(" ") if date_el else "", fallback_year=until.year)
            if not dt:
                continue
            page_dates.append(dt)
            if dt < since or dt > until:
                continue
            title = clean_text(a.get_text(" "))
            desc_el = card.select_one(".news-list-item__descr")
            items.append({
                "brand": "ONI",
                "date": dt.isoformat(),
                "title": title,
                "summary": clean_text(desc_el.get_text(" ")) if desc_el else "",
                "url": normalize_url(a["href"], "https://oni-system.com"),
                "source": "oni-system.com",
                "source_name": "Новости ONI",
                "kind": "news",
                "tags": [],
                "category": None,
            })
        if not page_dates:
            break
        if max(page_dates) < since:
            break
        page += 1
    return items


def fetch_segnetics(since, until):
    items = []
    offset = 0
    while offset <= 400:
        url = "https://segnetics.com/ru/novosti" + (f"?action=rsrtme&offset={offset}" if offset else "")
        try:
            soup, _ = soup_from_url(url)
        except Exception as exc:  # noqa: BLE001
            print(f"  [Segnetics] ошибка {url}: {exc}")
            break
        rows = []
        for date_el in soup.select(".news_item_date"):
            tr = date_el.find_parent("tr")
            if tr and tr not in rows:
                rows.append(tr)
        if not rows:
            break
        page_dates = []
        for tr in rows:
            date_el = tr.select_one(".news_item_date")
            dt = parse_date(date_el.get_text(" ") if date_el else "", fallback_year=until.year)
            if not dt:
                continue
            page_dates.append(dt)
            if dt < since or dt > until:
                continue
            link_el = tr.select_one(".news_item_header a") or tr.select_one("a[href*='/novosti/']")
            if not link_el:
                continue
            title = clean_text(link_el.get_text(" "))
            ann = tr.select_one(".news_item_announce")
            summary = clean_text(ann.get_text(" ")) if ann else ""
            summary = summary[:400]
            items.append({
                "brand": "Segnetics",
                "date": dt.isoformat(),
                "title": title,
                "summary": summary,
                "url": normalize_url(link_el.get("href"), "https://segnetics.com/ru/novosti"),
                "source": "segnetics.com",
                "source_name": "Новости Segnetics",
                "kind": "news",
                "tags": [],
                "category": None,
            })
        if not page_dates or min(page_dates) < since:
            break
        offset += 8
    return items


def fetch_rievtech(since, until):
    items = []
    url = "https://rievtech.ru/resources/"
    try:
        soup, _ = soup_from_url(url)
    except Exception as exc:  # noqa: BLE001
        print(f"  [Rievtech] ошибка {url}: {exc}")
        return items
    for card in soup.select(".boxed-item"):
        date_el = card.select_one(".box-date")
        dt = parse_date(date_el.get_text(" ") if date_el else "", fallback_year=until.year)
        if not dt or dt < since or dt > until:
            continue
        title_el = card.select_one(".item-header")
        link_el = card.select_one(".box-link a")
        if not title_el or not link_el:
            continue
        group_el = card.select_one(".box-group")
        body = card.select_one(".box-body")
        summary = clean_text(body.get_text(" ")) if body else ""
        title = clean_text(title_el.get_text(" "))
        summary = summary.replace(title, "", 1).strip()
        items.append({
            "brand": "Rievtech",
            "date": dt.isoformat(),
            "title": title,
            "summary": summary,
            "url": normalize_url(link_el.get("href"), "https://rievtech.ru"),
            "source": "rievtech.ru",
            "source_name": "Новости и статьи Rievtech",
            "kind": "article",
            "tags": [clean_text(group_el.get_text(" "))] if group_el else [],
            "category": None,
        })
    return items


def fetch_tractavt(since, until):
    items = []
    page = 1
    while page <= 20:
        url = "https://tractavt.ru/about/news/" + (f"page/{page}/" if page > 1 else "")
        try:
            soup, _ = soup_from_url(url)
        except Exception as exc:  # noqa: BLE001
            print(f"  [Тракт-Автоматика] ошибка {url}: {exc}")
            break
        cards = soup.select("a.ta-nws__card")
        if not cards:
            break
        page_dates = []
        for card in cards:
            date_el = card.select_one(".ta-nws__date")
            dt = parse_date(date_el.get_text(" ") if date_el else "", fallback_year=until.year)
            if not dt:
                continue
            page_dates.append(dt)
            if dt < since or dt > until:
                continue
            title_el = card.select_one(".ta-nws__name")
            excerpt_el = card.select_one(".ta-nws__excerpt")
            title = clean_text(title_el.get_text(" ")) if title_el else ""
            if not title:
                continue
            items.append({
                "brand": "Тракт-Автоматика",
                "date": dt.isoformat(),
                "title": title,
                "summary": clean_text(excerpt_el.get_text(" ")) if excerpt_el else "",
                "url": normalize_url(card.get("href"), "https://tractavt.ru"),
                "source": "tractavt.ru",
                "source_name": "Новости Тракт-Автоматика",
                "kind": "news",
                "tags": [],
                "category": None,
            })
        if not page_dates or min(page_dates) < since:
            break
        page += 1
    return items


# ============================================================
# ДОПОЛНЕНИЕ ОПИСАНИЙ (meta description)
# ============================================================

def fetch_meta_description(url):
    try:
        r = SESSION.get(url, timeout=15, verify=False)
        if r.status_code != 200:
            return ""
        soup = BeautifulSoup(decode_response(r), "lxml")
        for selector in ("article p", ".article p", ".content p", ".news-detail p",
                         ".detail-text p", ".news-content p", "main p", "p"):
            for p in soup.select(selector):
                text = clean_text(p.get_text(" "))
                if len(text) < 80:
                    continue
                if re.search(r"cookies|пользовательск|подпис|©|все права|новости\. дкс|"
                             r"мы создаем комплексные|мы обрабатываем|оставить отзыв", text, re.I):
                    continue
                return text[:450]
        for selector in ('meta[property="og:description"]', 'meta[name="description"]'):
            el = soup.select_one(selector)
            if el and el.get("content"):
                text = clean_text(el["content"])
                if len(text) >= 60 and not re.search(r"cookies|новости\. дкс|мы создаем комплексные", text, re.I):
                    return text[:450]
    except Exception:
        return ""
    return ""


def enrich_summaries(items, max_workers=6):
    need = [it for it in items if not it.get("summary")]
    if not need:
        return
    print(f"Дополнение описаний: {len(need)} материалов...")
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futs = {pool.submit(fetch_meta_description, it["url"]): it for it in need}
        done = 0
        for fut in as_completed(futs):
            it = futs[fut]
            try:
                desc = fut.result()
                if desc:
                    it["summary"] = desc
            except Exception:
                pass
            done += 1
            if done % 50 == 0:
                print(f"  описания: {done}/{len(need)}")


# ============================================================
# СБОРКА И СОХРАНЕНИЕ
# ============================================================

def dedupe_items(items):
    by_key = {}
    for it in items:
        key = (it.get("brand"), normalize_url(it.get("url")), it.get("date"), it.get("title"))
        if key not in by_key:
            by_key[key] = it
        else:
            # дополняем пустые поля
            for k in ("summary", "source_name", "kind"):
                if not by_key[key].get(k) and it.get(k):
                    by_key[key][k] = it[k]
            if not by_key[key].get("tags") and it.get("tags"):
                by_key[key]["tags"] = it["tags"]
    result = list(by_key.values())
    result.sort(key=lambda x: (x.get("date") or "", x.get("brand") or ""), reverse=True)
    return result


def load_existing(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            payload = json.load(f)
        if isinstance(payload, dict) and isinstance(payload.get("items"), list):
            return payload
    except Exception:
        pass
    return None


def main():
    parser = argparse.ArgumentParser(description="Парсер новостей конкурентов")
    parser.add_argument("--year", type=int, help="Собрать новости за год (с 1 января по сегодня)")
    parser.add_argument("--days", type=int, default=7, help="Собрать новости за последние N дней")
    parser.add_argument("--since", help="Дата начала YYYY-MM-DD")
    parser.add_argument("--until", help="Дата окончания YYYY-MM-DD (по умолчанию сегодня)")
    parser.add_argument("--merge", action="store_true", help="Дополнить существующий news.json")
    parser.add_argument("--replace", action="store_true", help="Заменить news.json только собранными данными")
    parser.add_argument("--no-enrich", action="store_true", help="Не загружать описания статей")
    parser.add_argument("--output", default=NEWS_FILE)
    args = parser.parse_args()

    reason = skip_reason()
    if reason:
        print(f"Парсинг новостей пропущен: {moscow_today().isoformat()} — {reason}. "
              f"Сбор выполняется только в рабочие дни (пн–пт, кроме праздников); "
              f"в период 30.12–10.01 сбор не проводится.")
        return

    today = date.today()
    until = date.fromisoformat(args.until) if args.until else today
    if args.since:
        since = date.fromisoformat(args.since)
    elif args.year:
        since = date(args.year, 1, 1)
    else:
        since = until - timedelta(days=max(1, args.days) - 1)
    if since > until:
        raise SystemExit("Дата начала позже даты окончания")

    print(f"Сбор новостей: {since.isoformat()} — {until.isoformat()}")

    sources_meta = [
        ("КЭАЗ", "keaz.ru", "Пресс-центр КЭАЗ"),
        ("ОВЕН", "owen.ru", "Новости ОВЕН"),
        ("EKF", "ekfgroup.com", "Новости EKF"),
        ("Systeme Electric", "systeme.ru", "Новости Systeme Electric"),
        ("DKC", "dkc.ru", "Новости DKC"),
        ("ONI", "oni-system.com", "Новости ONI"),
        ("Segnetics", "segnetics.com", "Новости Segnetics"),
        ("Rievtech", "rievtech.ru", "Новости и статьи Rievtech"),
        ("Тракт-Автоматика", "tractavt.ru", "Новости Тракт-Автоматика"),
    ]
    source_status = {b: {"brand": b, "site": site, "name": name, "status": "pending", "items": 0, "error": ""}
                     for b, site, name in sources_meta}
    all_items = []

    def run_source(brand, fn, *fn_args):
        try:
            t0 = time.time()
            got = fn(*fn_args)
            source_status[brand]["status"] = "ok"
            source_status[brand]["items"] = len(got)
            print(f"  {brand}: {len(got)} материалов ({time.time() - t0:.1f} с)")
            return got
        except Exception as exc:  # noqa: BLE001
            source_status[brand]["status"] = "error"
            source_status[brand]["error"] = f"{type(exc).__name__}: {exc}"
            print(f"  {brand}: ОШИБКА — {exc}")
            traceback.print_exc()
            return []

    # Статические источники
    for brand, fn in [
        ("КЭАЗ", fetch_keaz),
        ("EKF", fetch_ekf),
        ("Systeme Electric", fetch_systeme),
        ("DKC", fetch_dkc),
        ("ONI", fetch_oni),
        ("Segnetics", fetch_segnetics),
        ("Rievtech", fetch_rievtech),
        ("Тракт-Автоматика", fetch_tractavt),
    ]:
        all_items.extend(run_source(brand, fn, since, until))

    # ОВЕН — через Playwright
    if sync_playwright is None:
        source_status["ОВЕН"]["status"] = "error"
        source_status["ОВЕН"]["error"] = "playwright не установлен"
        print("  ОВЕН: ОШИБКА — playwright не установлен")
    else:
        try:
            t0 = time.time()
            with sync_playwright() as p:
                browser = p.chromium.launch(channel="chrome", headless=True)
                ctx = browser.new_context(locale="ru-RU", user_agent=UA)
                pg = ctx.new_page()
                got = fetch_owen(since, until, pg)
                browser.close()
            source_status["ОВЕН"]["status"] = "ok"
            source_status["ОВЕН"]["items"] = len(got)
            print(f"  ОВЕН: {len(got)} материалов ({time.time() - t0:.1f} с)")
            all_items.extend(got)
        except Exception as exc:  # noqa: BLE001
            source_status["ОВЕН"]["status"] = "error"
            source_status["ОВЕН"]["error"] = f"{type(exc).__name__}: {exc}"
            print(f"  ОВЕН: ОШИБКА — {exc}")
            traceback.print_exc()

    # классификация
    for it in all_items:
        cat = classify(it.get("title", ""), it.get("summary", ""), it.get("tags", []), it.get("kind", "news"))
        it["category"] = cat
        it["category_label"] = CATEGORIES.get(cat, CATEGORIES["other"])
        it["id"] = make_id(it.get("brand", ""), it.get("url", ""))
        it["fetched_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    # объединение с существующей базой
    existing = load_existing(args.output) if (args.merge or not args.replace) else None
    if existing and args.merge:
        old_items = existing.get("items", [])
        old_by_id = {it.get("id"): it for it in old_items if it.get("id")}
        for it in all_items:
            old_by_id[it["id"]] = it
        merged = list(old_by_id.values())
        print(f"Объединение с существующей базой: было {len(old_items)}, добавлено/обновлено {len(all_items)}")
    else:
        merged = list(all_items)

    merged = dedupe_items(merged)
    if not args.no_enrich:
        enrich_summaries(merged)
    # после возможного дополнения описаний пересчитываем классификацию для "other"
    for it in merged:
        if not it.get("category") or it.get("category") == "other":
            cat = classify(it.get("title", ""), it.get("summary", ""), it.get("tags", []), it.get("kind", "news"))
            it["category"] = cat
            it["category_label"] = CATEGORIES.get(cat, CATEGORIES["other"])

    # статистика
    by_brand = {}
    by_category = {}
    for it in merged:
        by_brand[it["brand"]] = by_brand.get(it["brand"], 0) + 1
        by_category[it["category"]] = by_category.get(it["category"], 0) + 1
    dates = [it["date"] for it in merged if it.get("date")]
    years = sorted({d[:4] for d in dates})

    # статусы источников для текущего запуска
    prev_meta = (existing or {}).get("sources") if existing else None
    prev_by_brand = {}
    if isinstance(prev_meta, list):
        prev_by_brand = {s.get("brand"): s for s in prev_meta if s.get("brand")}
    sources_out = []
    for b, site, name in sources_meta:
        st = source_status[b]
        if st["status"] == "pending" and args.merge and b in prev_by_brand:
            sources_out.append(prev_by_brand[b])
        else:
            sources_out.append(st)

    payload = {
        "schema_version": 1,
        "parser_version": PARSER_VERSION,
        "last_updated": datetime.now(timezone.utc).strftime("%d.%m.%Y %H:%M UTC"),
        "last_run_since": since.isoformat(),
        "last_run_until": until.isoformat(),
        "years": years,
        "total_items": len(merged),
        "statistics": {
            "by_brand": by_brand,
            "by_category": by_category,
        },
        "sources": sources_out,
        "categories": [{"key": k, "label": v, "color": CATEGORY_COLORS.get(k, "#94a3b8")}
                       for k, v in CATEGORIES.items()],
        "items": merged,
    }

    with open(args.output, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)

    print(f"Готово: {len(merged)} материалов, сохранено в {args.output}")
    print("По брендам:", ", ".join(f"{k}: {v}" for k, v in sorted(by_brand.items(), key=lambda x: -x[1])))
    print("По категориям:", ", ".join(f"{k}: {v}" for k, v in sorted(by_category.items(), key=lambda x: -x[1])))


if __name__ == "__main__":
    main()
