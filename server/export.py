#!/usr/bin/env python3
"""
Displex: выгрузка данных для сайта apple-displex.ru → https://displex.su/site/*.json

Только ЧТЕНИЕ данных ботов, ботов не трогает:
  used.json   ← /opt/displex-usedbot/data/state.json  (опубликованные б/у)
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
import urllib.parse
import urllib.request
from pathlib import Path

USED_DIR = Path("/opt/displex-usedbot")
OUT = USED_DIR / "public" / "site"
STATE = USED_DIR / "data" / "state.json"
PUBLIC_URL = "https://displex.su"
CHECK = os.environ.get("DX_EXPORT_CHECK") == "1"   # проверка новой версии автообновлением: собрать всё, ничего не записывать

REPAIR_SHEET_ID = "1KmS3Z3HDfsBMgsD8eL148tdp_gS2BE-d4OmBWZJdu00"
REPAIR_SHEET = "Сайт_Ремонт"
REPAIR_SHEET_GID = "1878025541"
TRADEIN_SHEET = "Сайт_TradeIn"

sys.path.insert(0, str(USED_DIR))
import config  # noqa: E402  (usedbot: BRANCHES, CONDITIONS)

BRANCHES = [{"id": i, "name": n, "hint": h, "phone": t} for i, (n, h, t) in enumerate(config.BRANCHES)]

# Миниатюры фото б/у для сайта: оригиналы с камеры (до 4284×5712, несколько МБ) показываются в карточке шириной ~300 px.
# Делаем копию 900 px по длинной стороне, JPEG ~80%, один раз на файл; лишние копии удаляем. Нет Pillow — сайт берёт оригиналы.
PUBLIC_DIR = USED_DIR / "public"
THUMBS = OUT / "thumbs"
THUMB_PX, THUMB_Q = 900, 80
try:
    from PIL import Image, ImageOps  # noqa: E402
except Exception:  # pragma: no cover
    Image = None
_thumbs_used: set[str] = set()


def thumb(url: str) -> str:
    """URL оригинала displex.su/media/... → URL миниатюры (или исходный URL, если сделать нельзя)."""
    if Image is None or CHECK or not url.startswith(PUBLIC_URL + "/"):
        return url
    src = PUBLIC_DIR / urllib.parse.unquote(url[len(PUBLIC_URL) + 1:])
    try:
        st = src.stat()
    except OSError:
        return url
    name = hashlib.sha1(f"{src}:{st.st_mtime_ns}".encode()).hexdigest()[:20] + ".jpg"
    dst = THUMBS / name
    _thumbs_used.add(name)
    if not dst.exists():
        try:
            THUMBS.mkdir(parents=True, exist_ok=True)
            with Image.open(src) as im:
                im = ImageOps.exif_transpose(im).convert("RGB")
                im.thumbnail((THUMB_PX, THUMB_PX), Image.LANCZOS)
                tmp = dst.with_suffix(".tmp")
                im.save(tmp, "JPEG", quality=THUMB_Q, optimize=True, progressive=True)
                os.replace(tmp, dst)
        except Exception as e:
            print(f"миниатюра {src.name}: {type(e).__name__}: {e}", file=sys.stderr)
            return url
    return f"{PUBLIC_URL}/site/thumbs/{name}"


def clean_thumbs() -> None:
    if Image is None or CHECK or not THUMBS.is_dir() or not _thumbs_used:
        return
    for f in THUMBS.glob("*.jpg"):
        if f.name not in _thumbs_used:
            try:
                f.unlink()
            except OSError:
                pass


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
def build_used() -> dict:
    st = json.loads(STATE.read_text(encoding="utf-8"))
    items = []
    for oid, rec in (st.get("ls") or {}).items():
        if rec.get("state") != "published":
            continue
        it = rec.get("item") or {}
        if not it.get("price") or not rec.get("media"):
            continue
        cond = it.get("condition")
        cond_label, cond_desc = config.CONDITIONS[cond] if isinstance(cond, int) and 0 <= cond < len(config.CONDITIONS) else ("", "")
        br = it.get("branch")
        cat = category(it.get("model", ""), it.get("kind", "phone"))
        kit = [str(k) for k in (it.get("kit") or [])]
        if cat != "iphone":   # в CRM у Mac/iPad/Watch пишут «Телефон» — на сайте это зарядка
            kit = ["Зарядное устройство" if k.strip().lower() == "телефон" else k for k in kit]
        items.append({
            "id": pub_id(oid),
            "cat": cat,
            "model": it.get("model", ""),
            "memory": it.get("memory", ""),
            "color": it.get("color", ""),
            "sim": it.get("sim", ""),
            "battery": it.get("battery", ""),
            "condition": cond_label,
            "condition_desc": cond_desc,
            "note": it.get("note", ""),            # публичное «Примечание для объявления» (как в посте)
            "kit": kit,
            "warranty": it.get("warranty", ""),
            "price": int(it["price"]),
            "branch": br if isinstance(br, int) else None,   # None = оба филиала
            "photos": [thumb(u) for u in rec["media"] if isinstance(u, str) and u.startswith(PUBLIC_URL + "/media/")][:8],
            "ts": int(rec.get("ts") or 0),
        })
    items.sort(key=lambda x: -x["ts"])
    clean_thumbs()
    return {"updated": int(time.time()), "branches": BRANCHES, "items": items}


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
            print(f"{name}: ОШИБКА {type(e).__name__}: {e}", file=sys.stderr)
    return 1 if errors == 4 else 0


if __name__ == "__main__":
    sys.exit(main())
