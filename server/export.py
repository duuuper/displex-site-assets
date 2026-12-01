#!/usr/bin/env python3
"""
Displex: выгрузка данных для сайта apple-displex.ru → https://displex.su/site/*.json

Источники каталога:
  used.json   ← одобренные б/у устройства Displex CRM
  new.json    ← /opt/displex-pricebot/data/pricebot.db через newtech.load_prices() (розница, наценка уже в цене)
  repair.json ← лист «Сайт_Ремонт» публичной таблицы (CSV)

Белый список полей: в JSON НЕ попадают IMEI/SN, ФИО, номер заказа, заметки CRM, закупочные цены и строки источника.
Запуск: systemd-таймер раз в 2 минуты (venv usedbot).
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

USED_DIR = Path("/opt/displex-usedbot")
OUT = USED_DIR / "public" / "site"
USED_CATALOG_URL = "https://crm.apple-displex.ru/api/feeds/site/used"
PUBLIC_URL = "https://displex.su"
CHECK = os.environ.get("DX_EXPORT_CHECK") == "1"   # проверка новой версии автообновлением: собрать всё, ничего не записывать

REPAIR_SHEET_ID = "1KmS3Z3HDfsBMgsD8eL148tdp_gS2BE-d4OmBWZJdu00"
REPAIR_SHEET = "Сайт_Ремонт"
REPAIR_SHEET_GID = "1878025541"
TRADEIN_SHEET = "Сайт_TradeIn"

sys.path.insert(0, str(USED_DIR))
# newtech импортируется из USED_DIR в build_new().


def write_json(name: str, data: dict) -> None:
    if CHECK:
        return
    """Атомарная запись: временный файл с точкой (Caddy его не отдаёт) → rename."""
    OUT.mkdir(parents=True, exist_ok=True)
    tmp = OUT / f".{name}.tmp"
    tmp.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, OUT / name)


def pub_id(s: str) -> str:
    return hashlib.sha1(("dx:" + s).encode()).hexdigest()[:10]


def slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (s or "").lower()).strip("-")


def category(model: str, kind: str) -> str:
    m = model.lower()
    if kind == "mac" or "macbook" in m or "imac" in m or "mac mini" in m:
        return "mac"
    if kind == "ipad" or "ipad" in m:
        return "ipad"
    if kind == "watch" or "watch" in m:
        return "watch"
    if "airpods" in m:
        return "airpods"
    return "iphone"


# ── Б/у ──────────────────────────────────────────────────────────────────────
def site_photo(url: str) -> str | None:
    crm = urllib.parse.urlsplit(USED_CATALOG_URL)
    photo = urllib.parse.urlsplit(url)
    if ((photo.scheme, photo.netloc) != (crm.scheme, crm.netloc)
            or not re.fullmatch(r"/api/feeds/photo/[\w-]+", photo.path)):
        raise ValueError("Некорректный адрес фото CRM")
    key = hashlib.sha256(url.encode()).hexdigest()[:32] + ".jpg"
    target = OUT / "thumbs" / ("crm-" + key)
    if not CHECK and not target.is_file():
        try:
            with urllib.request.urlopen(url, timeout=15) as response:
                body = response.read(4 * 1024 * 1024 + 1)
                if len(body) > 4 * 1024 * 1024 or not body.startswith(b"\xff\xd8") or not body.endswith(b"\xff\xd9"):
                    raise ValueError("Некорректное изображение CRM")
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return None
            raise
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(".tmp")
        tmp.write_bytes(body)
        os.replace(tmp, target)
    return f"{PUBLIC_URL}/site/thumbs/{target.name}"


def build_used() -> dict:
    with urllib.request.urlopen(USED_CATALOG_URL, timeout=20) as response:
        data = json.load(response)
    if (not isinstance(data, dict) or data.get("source") != "displex-crm"
            or type(data.get("updated")) is not int or not isinstance(data.get("items"), list)
            or not isinstance(data.get("branches"), list)):
        raise ValueError("CRM вернула некорректный каталог б/у")
    # Публикуем только поля витрины. Пустой валидный список снимает все карточки.
    fields = ("id", "cat", "model", "memory", "color", "sim", "battery", "condition",
              "condition_desc", "note", "kit", "warranty", "price", "branch", "photos", "ts")
    items = [{k: row[k] for k in fields} for row in data["items"]]
    if any(not isinstance(row["model"], str) or not row["model"].strip()
           or not isinstance(row["photos"], list) or not isinstance(row["kit"], list)
           or not isinstance(row["id"], str) or not re.fullmatch(r"crm-u-[0-9]+", row["id"])
           or not isinstance(row["price"], (int, float)) or row["price"] <= 0 for row in items):
        raise ValueError("Выгрузка CRM содержит повреждённую карточку")
    branches = [{k: b[k] for k in ("id", "name", "hint", "phone")} for b in data["branches"]]
    for row in items:
        row["photos"] = [cached for url in row["photos"] if (cached := site_photo(url))]
    return {"source": "displex-crm", "updated": data["updated"], "branches": branches, "items": items}


def keep_crm_snapshot() -> None:
    """При сбое после переключения можно сохранить только предыдущую CRM-выгрузку."""
    try:
        previous = json.loads((OUT / "used.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        previous = None
    if not isinstance(previous, dict) or previous.get("source") != "displex-crm":
        write_json("used.json", {"source": "displex-crm", "updated": 0, "branches": [], "items": []})


# ── Новая техника ────────────────────────────────────────────────────────────
def build_new() -> dict:
    import newtech  # парсер прайса usedbot (тот же, что для Авито)
    skus = newtech.load_prices(days=14)
    if not skus:
        return {"updated": int(time.time()), "day": "", "items": []}
    last_day = max(s["day"] for s in skus.values())
    names = newtech._photo_index()
    items = []
    for s in skus.values():
        if s["day"] != last_day:          # пропало из сегодняшнего прайса → на сайте не показываем
            continue
        photo = newtech.find_photo(s, names)
        row = {
            "id": pub_id(s["key"]),
            "cat": category(s["model"], s["kind"]),
            "model": s["model"],
            "memory": s.get("memory", ""),
            "color": s.get("color_en", ""),
            "price": int(s["price"]),
            "stock": "in_stock",
            "photo": f"{PUBLIC_URL}/media/new/{photo}.jpg" if photo else "",
        }
        for k in ("sim", "ram", "ssd", "size", "strap"):
            if s.get(k):
                row[k] = s[k]
        if s["kind"] == "ipad":
            row["net"] = "Wi-Fi + Cellular" if s.get("lte") else "Wi-Fi"
        items.append(row)
    items += build_airpods(newtech.PRICE_DB, last_day)
    items.sort(key=lambda x: (x["cat"], x["model"], x["price"]))
    return {"updated": int(time.time()), "day": last_day, "items": items}


AIRPODS_COLORS = ["Midnight", "Starlight", "Blue", "Purple", "Orange", "Black", "White", "Pink", "Green", "Silver",
                  "Space Gray", "Sky Blue"]
PART_NO = re.compile(r"\b[A-Z]{2,4}\d[A-Z0-9]{0,2}\b")
PRICE_TAIL = re.compile(r"\s*[—–-]\s*\d[\d\s.]*\s*(?:₽|р\.?|руб\.?)?\s*$", re.I)


def parse_airpods(raw: str) -> dict | None:
    """'Airpods Max Orange 2024 USB-C MWW73 — 36500' → {model, color}. Закупочная часть строки отбрасывается."""
    b = PRICE_TAIL.sub("", raw)
    b = PART_NO.sub(" ", b)
    b = re.sub(r"\bair\s*pods\b", "AirPods", b, flags=re.I)
    b = re.sub(r"\s{2,}", " ", b).strip()
    if not b.startswith("AirPods"):
        return None
    color = next((c for c in AIRPODS_COLORS if re.search(rf"\b{c}\b", b, re.I)), "")
    if color:
        b = re.sub(rf"\s*\b{color}\b", "", b, flags=re.I).strip()
    b = re.sub(r"\b20\d\d\b", "", b)                       # год — в модель не нужен
    b = re.sub(r"\bCharging Case\b", "", b, flags=re.I)
    model = re.sub(r"\s{2,}", " ", b).strip()
    return {"model": model, "color": color}


def build_airpods(db: Path, day: str) -> list[dict]:
    import sqlite3
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    rows = con.execute("SELECT raw, price FROM prices WHERE day = ? AND cat = 'airpods' AND price IS NOT NULL",
                       (day,)).fetchall()
    con.close()
    best: dict[str, dict] = {}
    for raw, price in rows:
        a = parse_airpods(raw)
        if not a:
            continue
        k = f"{a['model']}|{a['color']}"
        if k not in best or price < best[k]["price"]:     # дубли от разных поставщиков — меньшая розница
            best[k] = {"id": pub_id("airpods|" + k), "cat": "airpods", "model": a["model"], "memory": "",
                       "color": a["color"], "price": int(price), "stock": "in_stock", "photo": ""}
    return list(best.values())


# ── Ремонт ───────────────────────────────────────────────────────────────────
REPAIR_COLS = ["model", "service", "variant", "price", "duration", "warranty"]
REPAIR_HEAD = ["модель", "услуга", "вариант", "цена", "срок", "гарантия"]


def build_repair() -> dict | None:
    # Прямая выгрузка сохраняет текстовые статусы в столбце с числовыми ценами.
    url = f"https://docs.google.com/spreadsheets/d/{REPAIR_SHEET_ID}/export?format=csv&gid={REPAIR_SHEET_GID}"
    with urllib.request.urlopen(url, timeout=20) as r:
        text = r.read().decode("utf-8-sig")
    rows = list(csv.reader(io.StringIO(text)))
    if len(rows) < 2:
        return None
    head = [c.strip().lower() for c in rows[0][:6]]
    if head != REPAIR_HEAD:
        raise ValueError(f"лист «{REPAIR_SHEET}» не найден или заголовки не совпадают: {rows[0][:6]}")
    items = []
    for r in rows[1:]:
        r = (r + [""] * 6)[:6]
        d = dict(zip(REPAIR_COLS, (c.strip() for c in r)))
        if not d["model"] or not d["service"]:
            continue
        source_price = d["price"].lower()
        numeric_price = re.sub(r"\s+", "", source_price)
        d["price"] = None
        d["price_text"] = ""
        if d["service"] == "Ремонт платы (пайка)":
            d["price_text"] = "после диагностики"
        elif source_price in {"под заказ", "после диагностики"}:
            d["price_text"] = source_price
        elif numeric_price.isdecimal():
            d["price"] = int(numeric_price)
            d["price_text"] = source_price
        items.append(d)
    return {"updated": int(time.time()), "items": items}


TRADEIN_HEAD = ["модель", "память", "идеальное", "хорошее", "заметный износ", "дефекты"]
TRADEIN_COND = ["Идеальное", "Хорошее", "Заметный износ", "Дефекты"]


def build_tradein() -> dict | None:
    """Лист «Сайт_TradeIn»: модель · память · максимальная сумма выкупа по 4 состояниям. Пустая ячейка — не оцениваем."""
    url = (f"https://docs.google.com/spreadsheets/d/{REPAIR_SHEET_ID}/gviz/tq?tqx=out:csv&sheet="
           + urllib.parse.quote(TRADEIN_SHEET))
    with urllib.request.urlopen(url, timeout=20) as r:
        text = r.read().decode("utf-8")
    rows = list(csv.reader(io.StringIO(text)))
    if len(rows) < 2:
        return None
    head = [c.strip().lower() for c in rows[0][:6]]
    if head != TRADEIN_HEAD:
        raise ValueError(f"лист «{TRADEIN_SHEET}» не найден или заголовки не совпадают: {rows[0][:6]}")
    items = []
    for r in rows[1:]:
        r = (r + [""] * 6)[:6]
        model, mem = r[0].strip(), r[1].strip()
        if not model:
            continue
        prices = {}
        for name, cell in zip(TRADEIN_COND, r[2:6]):
            p = re.sub(r"\D", "", cell)
            if p:
                prices[name] = int(p)
        if prices:
            items.append({"model": model, "memory": mem, "prices": prices})
    return {"updated": int(time.time()), "conditions": TRADEIN_COND, "items": items}


def main() -> int:
    errors = 0
    for name, fn in (("used.json", build_used), ("new.json", build_new), ("repair.json", build_repair), ("tradein.json", build_tradein)):
        try:
            data = fn()
            if data is None:
                print(f"{name}: пусто, файл не трогаю")
                continue
            write_json(name, data)
            print(f"{name}: {len(data['items'])} позиций")
        except Exception as e:  # один источник упал — остальные пишем, старый файл остаётся
            errors += 1
            if name == "used.json" and not CHECK:
                keep_crm_snapshot()
            print(f"{name}: ОШИБКА {type(e).__name__}: {e}", file=sys.stderr)
    return 1 if errors == 4 else 0


if __name__ == "__main__":
    sys.exit(main())
