#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Проверка наличия фотографий товаров на сайте ЭТМ.

Читает список позиций из photo_items.tsv (Код Товара, Артикул, Полное Наименование),
открывает карточку товара https://www.etm.ru/cat/nn/<Код Товара> в Chromium через
Playwright и определяет, есть ли у товара фотография:
  - основное фото товара (cdn.etm.ru/ipro/...)  -> Да
  - заглушка noImage.webp / failImage.webp       -> Нет

Результат сохраняется в отдельный автономный HTML-файл (по умолчанию photos.html).
"""
import argparse
import html
import re
import sys
import time
from datetime import datetime, timedelta, timezone

from playwright.sync_api import sync_playwright

from workday import moscow_today, skip_reason

sys.stdout.reconfigure(encoding="utf-8")

INPUT_FILE = "photo_items.tsv"
OUTPUT_FILE = "photos.html"

NAVIGATION_TIMEOUT = 45000
IMAGE_WAIT_TIMEOUT = 15000
NAVIGATION_RETRIES = 2


def load_items(path):
    """Читает TSV: Код Товара, Артикул, Полное Наименование."""
    rows = []
    with open(path, "r", encoding="utf-8-sig") as f:
        lines = f.read().splitlines()

    for line in lines[1:]:
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        etm_code = parts[0].strip()
        article = parts[1].strip()
        name = " ".join(parts[2].split())
        if not etm_code:
            continue
        rows.append({
            "etm_code": etm_code,
            "article": article,
            "name": name,
        })
    return rows


INSPECT_JS = r"""
() => {
  const imgs = Array.from(document.querySelectorAll('img'));
  const bodyText = document.body ? document.body.innerText : '';
  const codeMatch = bodyText.match(/Код товара:\s*(\d+)/);
  const h1El = document.querySelector('h1');
  const title = document.title || '';
  const h1 = h1El ? (h1El.innerText || '') : '';

  let mainImg = document.querySelector('img[class*="defaultImage"]');
  if (!mainImg) {
    mainImg = imgs.find(i => {
      const src = i.currentSrc || i.src || '';
      return /cdn\.etm\.ru/i.test(src) && /\/ipro\//.test(src) && !/\/img\/manuf\//.test(src);
    }) || null;
  }

  return {
    title: title,
    h1: h1,
    codeOnPage: codeMatch ? codeMatch[1] : '',
    pageNotFound: /страница не найдена/i.test(title + ' ' + bodyText.slice(0, 1500)),
    img: mainImg ? {
      src: mainImg.currentSrc || mainImg.src || '',
      alt: mainImg.alt || '',
      naturalWidth: mainImg.naturalWidth || 0
    } : null
  };
}
"""


def is_placeholder(src):
    return bool(re.search(r"(noimage|failimage|placeholder|no-image)", src or "", re.I))


def check_item(page, item):
    """Открывает карточку и возвращает результат проверки фото."""
    code = item["etm_code"]
    url = f"https://www.etm.ru/cat/nn/{code}"
    last_error = None

    for attempt in range(1, NAVIGATION_RETRIES + 1):
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=NAVIGATION_TIMEOUT)
            try:
                page.wait_for_selector('img[class*="defaultImage"], h1', timeout=IMAGE_WAIT_TIMEOUT)
            except Exception:
                pass
            page.wait_for_timeout(600)
            info = page.evaluate(INSPECT_JS)

            if info.get("pageNotFound"):
                return {
                    **item,
                    "url": url,
                    "has_photo": None,
                    "photo_url": "",
                    "status": "not_found",
                    "note": "Карточка товара не найдена на сайте ЭТМ",
                }

            code_on_page = (info.get("codeOnPage") or "").strip()
            if code_on_page and code_on_page != code:
                return {
                    **item,
                    "url": url,
                    "has_photo": None,
                    "photo_url": "",
                    "status": "code_mismatch",
                    "note": f"На странице код товара {code_on_page}, ожидался {code}",
                }

            img = info.get("img")
            if not img or not img.get("src"):
                return {
                    **item,
                    "url": url,
                    "has_photo": False,
                    "photo_url": "",
                    "status": "no_image",
                    "note": "Изображение товара не найдено",
                }

            src = img.get("src") or ""
            has_photo = (not is_placeholder(src)) and ("/ipro/" in src) and (img.get("naturalWidth") or 0) > 0

            return {
                **item,
                "url": url,
                "has_photo": bool(has_photo),
                "photo_url": src if has_photo else "",
                "status": "photo" if has_photo else "no_image",
                "note": "" if has_photo else "На сайте ЭТМ установлена заглушка (нет фото)",
            }

        except Exception as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            if attempt < NAVIGATION_RETRIES:
                time.sleep(1.5 * attempt)

    return {
        **item,
        "url": url,
        "has_photo": None,
        "photo_url": "",
        "status": "error",
        "note": last_error or "Ошибка загрузки страницы",
    }


def build_html(results, output_path):
    total = len(results)
    yes_count = sum(1 for r in results if r["has_photo"] is True)
    no_count = sum(1 for r in results if r["has_photo"] is False)
    unknown_count = total - yes_count - no_count

    msk_now = datetime.now(timezone.utc) + timedelta(hours=3)
    generated = msk_now.strftime("%d.%m.%Y %H:%M МСК")

    rows_html = []
    for idx, r in enumerate(results, start=1):
        code = html.escape(r["etm_code"])
        article = html.escape(r["article"] or "—")
        name = html.escape(r["name"] or "—")
        url = html.escape(r.get("url") or f"https://www.etm.ru/cat/nn/{r['etm_code']}")

        if r["has_photo"] is True:
            photo_url = html.escape(r.get("photo_url") or "")
            photo_cell = (
                f'<a class="badge badge-yes" href="{photo_url}" target="_blank" '
                f'rel="noopener" title="Открыть фото на сайте ЭТМ">Да</a>'
            )
            data_state = "yes"
        elif r["has_photo"] is False:
            photo_cell = '<span class="badge badge-no">Нет</span>'
            data_state = "no"
        else:
            note = html.escape(r.get("note") or "Нет данных")
            photo_cell = f'<span class="badge badge-unknown" title="{note}">—</span>'
            data_state = "unknown"

        rows_html.append(
            f'<tr data-photo="{data_state}" data-search="{html.escape((r["etm_code"] + " " + (r["article"] or "") + " " + (r["name"] or "")).lower())}">'
            f'<td class="num">{idx}</td>'
            f'<td class="code"><a href="{url}" target="_blank" rel="noopener">{code}</a></td>'
            f'<td class="article">{article}</td>'
            f'<td class="name">{name}</td>'
            f'<td class="photo-cell">{photo_cell}</td>'
            f'</tr>'
        )

    html_doc = f"""<!DOCTYPE html>
<html lang="ru">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Наличие фото на сайте ЭТМ — проверка</title>
  <style>
    :root {{
      --bg: #f8fafc;
      --card: #ffffff;
      --border: #e2e8f0;
      --text: #1e293b;
      --muted: #64748b;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      padding: 24px;
      background: var(--bg);
      color: var(--text);
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
      font-size: 14px;
    }}
    .wrap {{ max-width: 1280px; margin: 0 auto; }}
    h1 {{ font-size: 22px; margin: 0 0 6px; }}
    .sub {{ color: var(--muted); font-size: 13px; margin-bottom: 18px; }}
    .cards {{ display: flex; flex-wrap: wrap; gap: 12px; margin-bottom: 16px; }}
    .card {{
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 10px 16px;
      min-width: 130px;
    }}
    .card .label {{ color: var(--muted); font-size: 11px; text-transform: uppercase; font-weight: 700; letter-spacing: .3px; }}
    .card .value {{ font-size: 22px; font-weight: 800; margin-top: 2px; }}
    .value.yes {{ color: #15803d; }}
    .value.no {{ color: #b91c1c; }}
    .toolbar {{
      display: flex; flex-wrap: wrap; gap: 10px; align-items: center;
      background: var(--card); border: 1px solid var(--border); border-radius: 10px;
      padding: 10px 12px; margin-bottom: 12px;
    }}
    .toolbar input {{
      flex: 1 1 260px; min-width: 220px; padding: 8px 10px;
      border: 1px solid var(--border); border-radius: 7px; font-size: 14px;
    }}
    .filter-btn {{
      padding: 7px 12px; border: 1px solid var(--border); background: #fff; color: #334155;
      border-radius: 7px; cursor: pointer; font-weight: 600; font-size: 13px;
    }}
    .filter-btn.active {{ background: #2563eb; border-color: #2563eb; color: #fff; }}
    .table-wrap {{
      background: var(--card); border: 1px solid var(--border); border-radius: 10px;
      overflow: auto; max-height: 78vh;
    }}
    table {{ width: 100%; border-collapse: collapse; min-width: 900px; }}
    thead th {{
      position: sticky; top: 0; z-index: 2;
      background: #f1f5f9; color: #475569; font-size: 12px; text-transform: uppercase;
      text-align: left; padding: 10px 12px; border-bottom: 1px solid var(--border);
      white-space: nowrap;
    }}
    tbody td {{ padding: 9px 12px; border-bottom: 1px solid #f1f5f9; vertical-align: top; }}
    tbody tr:hover {{ background: #f8fafc; }}
    td.num {{ width: 48px; color: var(--muted); text-align: right; }}
    td.code {{ width: 110px; white-space: nowrap; font-family: ui-monospace, Consolas, monospace; }}
    td.code a {{ color: #1d4ed8; text-decoration: none; }}
    td.code a:hover {{ text-decoration: underline; }}
    td.article {{ width: 130px; white-space: nowrap; font-family: ui-monospace, Consolas, monospace; color: #334155; }}
    td.name {{ line-height: 1.35; }}
    td.photo-cell {{ width: 120px; white-space: nowrap; }}
    .badge {{
      display: inline-block; min-width: 42px; text-align: center; padding: 4px 10px;
      border-radius: 6px; font-weight: 800; font-size: 12px; text-decoration: none;
    }}
    .badge-yes {{ background: #dcfce7; color: #15803d; border: 1px solid #86efac; }}
    .badge-no {{ background: #fee2e2; color: #b91c1c; border: 1px solid #fca5a5; }}
    .badge-unknown {{ background: #f1f5f9; color: #64748b; border: 1px solid #cbd5e1; }}
    .footnote {{ color: var(--muted); font-size: 12px; margin-top: 10px; line-height: 1.5; }}
    .hidden {{ display: none !important; }}
  </style>
</head>
<body>
  <div class="wrap">
    <h1>Проверка наличия фото на сайте ЭТМ</h1>
    <div class="sub">Источник: карточки товаров на etm.ru &bull; Сформировано: {html.escape(generated)}</div>

    <div class="cards">
      <div class="card"><div class="label">Всего позиций</div><div class="value">{total}</div></div>
      <div class="card"><div class="label">Фото есть (Да)</div><div class="value yes">{yes_count}</div></div>
      <div class="card"><div class="label">Фото нет (Нет)</div><div class="value no">{no_count}</div></div>
      <div class="card"><div class="label">Не найдено / ошибки</div><div class="value">{unknown_count}</div></div>
    </div>

    <div class="toolbar">
      <input id="search" type="search" placeholder="Поиск по коду, артикулу или наименованию...">
      <button class="filter-btn active" data-filter="all">Все</button>
      <button class="filter-btn" data-filter="yes">Только «Да»</button>
      <button class="filter-btn" data-filter="no">Только «Нет»</button>
    </div>

    <div class="table-wrap">
      <table>
        <thead>
          <tr>
            <th>#</th>
            <th>Код товара</th>
            <th>Артикул</th>
            <th>Наименование</th>
            <th>Фото на сайте ЭТМ</th>
          </tr>
        </thead>
        <tbody id="tbody">
          {''.join(rows_html)}
        </tbody>
      </table>
    </div>

    <div class="footnote">
      «Да» — в карточке товара на сайте ЭТМ отображается фотография товара (ссылка «Да» открывает изображение).
      «Нет» — установлена заглушка «нет изображения». «—» — карточка не найдена или не удалось проверить (наведите курсор для подробностей).
    </div>
  </div>

  <script>
    (function() {{
      var search = document.getElementById('search');
      var buttons = document.querySelectorAll('.filter-btn');
      var rows = Array.prototype.slice.call(document.querySelectorAll('#tbody tr'));
      var currentFilter = 'all';

      function apply() {{
        var q = (search.value || '').trim().toLowerCase();
        rows.forEach(function(row) {{
          var matchesSearch = !q || (row.getAttribute('data-search') || '').indexOf(q) !== -1;
          var matchesFilter = currentFilter === 'all' || row.getAttribute('data-photo') === currentFilter;
          row.classList.toggle('hidden', !(matchesSearch && matchesFilter));
        }});
      }}

      buttons.forEach(function(btn) {{
        btn.addEventListener('click', function() {{
          currentFilter = btn.getAttribute('data-filter');
          buttons.forEach(function(b) {{ b.classList.remove('active'); }});
          btn.classList.add('active');
          apply();
        }});
      }});
      search.addEventListener('input', apply);
    }})();
  </script>
</body>
</html>
"""
    with open(output_path, "w", encoding="utf-8") as f:
        f.write(html_doc)


def main():
    parser = argparse.ArgumentParser(description="Проверка наличия фото товаров на сайте ЭТМ")
    parser.add_argument("--input", default=INPUT_FILE, help="TSV со списком позиций")
    parser.add_argument("--output", default=OUTPUT_FILE, help="Итоговый HTML-файл")
    parser.add_argument("--limit", type=int, default=0, help="Ограничить число позиций (0 = все)")
    parser.add_argument("--code", default="", help="Проверить только один код товара ЭТМ")
    parser.add_argument("--force", action="store_true", help="Игнорировать проверку рабочего дня")
    args = parser.parse_args()

    if not args.force:
        reason = skip_reason()
        if reason:
            print(f"Проверка фото пропущена: {moscow_today().isoformat()} — {reason}. "
                  f"Для ручного запуска в нерабочий день используйте --force.")
            return

    items = load_items(args.input)
    if args.code:
        items = [it for it in items if it["etm_code"] == args.code.strip()]
    if args.limit and args.limit > 0:
        items = items[:args.limit]

    if not items:
        print("Позиции для проверки не найдены.")
        return

    print(f"Позиций к проверке: {len(items)}")
    started = time.time()
    results = []

    with sync_playwright() as p:
        browser = p.chromium.launch(
            channel="chrome",
            headless=True,
            args=[
                "--no-sandbox",
                "--disable-blink-features=AutomationControlled",
                "--window-size=1600,1200",
            ],
        )
        context = browser.new_context(
            viewport={"width": 1600, "height": 1200},
            locale="ru-RU",
            timezone_id="Europe/Moscow",
        )
        page = context.new_page()

        try:
            for idx, item in enumerate(items, start=1):
                res = check_item(page, item)
                results.append(res)
                status_text = "Да" if res["has_photo"] is True else ("Нет" if res["has_photo"] is False else "—")
                print(f"[{idx}/{len(items)}] {item['etm_code']} / {item['article']}: {status_text}"
                      + (f" ({res['note']})" if res.get("note") else ""))
        finally:
            browser.close()

    build_html(results, args.output)
    elapsed = time.time() - started
    yes_count = sum(1 for r in results if r["has_photo"] is True)
    no_count = sum(1 for r in results if r["has_photo"] is False)
    unknown_count = len(results) - yes_count - no_count
    print(f"\nГотово за {elapsed:.1f} с. Всего: {len(results)} | Да: {yes_count} | Нет: {no_count} | Не найдено/ошибки: {unknown_count}")
    print(f"HTML сохранён: {args.output}")


if __name__ == "__main__":
    main()
