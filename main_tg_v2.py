#!/usr/bin/env python3
"""Генератор фактов и креативных карточек для Telegram-канала.

Тексты: Gemini API (бесплатный тариф, ключ в GEMINI_API_KEY).
Карточки: полностью локально через Pillow, без платных сервисов.
Фон процедурный: 5 стилей (аврора, фигуры, волны, точки, созвездия),
5 палитр, зернистость и виньетка, крупная типографика с акцентной строкой.

Примеры:
  python main_tg_v2.py --count 3 --open
  python main_tg_v2.py --demo --style aurora       # только карточки, без API
"""
import argparse
import json
import math
import os
import random
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps
from dotenv import load_dotenv

load_dotenv()

DB_PATH = Path(os.getenv("DB_PATH", "facts.sqlite"))
OUT_DIR = Path(os.getenv("OUT_DIR", "cards_out"))
CHANNEL_NAME = os.getenv("CHANNEL_NAME", "")  # например "@my_channel", пусто = не показывать

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
GEMINI_MODELS = [
    m.strip()
    for m in os.getenv(
        "GEMINI_MODELS",
        "gemini-flash-lite-latest,gemini-2.5-flash-lite,gemini-3.5-flash-lite",
    ).split(",")
    if m.strip()
]

W, H = 1200, 675

# ---------------------------------------------------------------- шрифты

BOLD_FONTS = [
    os.getenv("FONT_BOLD", ""),
    "C:/Windows/Fonts/arialbd.ttf",
    "C:/Windows/Fonts/segoeuib.ttf",
    "/Library/Fonts/Arial Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
]
REG_FONTS = [
    os.getenv("FONT_REGULAR", ""),
    "C:/Windows/Fonts/arial.ttf",
    "C:/Windows/Fonts/segoeui.ttf",
    "/Library/Fonts/Arial.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
]


def _first_existing(paths):
    return next((p for p in paths if p and Path(p).is_file()), None)


BOLD_PATH = _first_existing(BOLD_FONTS)
REG_PATH = _first_existing(REG_FONTS)
_font_cache: dict = {}


def get_font(size: int, bold: bool = True):
    path = BOLD_PATH if bold else REG_PATH
    key = (path, size)
    if key not in _font_cache:
        try:
            _font_cache[key] = (
                ImageFont.truetype(path, size) if path else ImageFont.load_default(size)
            )
        except (OSError, TypeError):
            _font_cache[key] = ImageFont.load_default()
    return _font_cache[key]


# ---------------------------------------------------------------- палитры

PALETTES = [
    {
        "name": "night_aurora",
        "bg_top": (8, 12, 30), "bg_bot": (30, 16, 70),
        "accents": [(56, 189, 248), (168, 85, 247), (244, 114, 182)],
        "accent": (250, 204, 21), "ink": (255, 255, 255),
        "pill_bg": (15, 23, 42, 225), "pill_fg": (250, 204, 21),
    },
    {
        "name": "deep_teal",
        "bg_top": (5, 38, 42), "bg_bot": (12, 78, 72),
        "accents": [(45, 212, 191), (134, 239, 172), (14, 165, 233)],
        "accent": (94, 234, 212), "ink": (240, 253, 250),
        "pill_bg": (240, 253, 250, 235), "pill_fg": (5, 38, 42),
    },
    {
        "name": "sunset_rose",
        "bg_top": (46, 16, 60), "bg_bot": (136, 19, 55),
        "accents": [(251, 113, 133), (251, 146, 60), (253, 224, 71)],
        "accent": (253, 224, 71), "ink": (255, 255, 255),
        "pill_bg": (255, 255, 255, 235), "pill_fg": (136, 19, 55),
    },
    {
        "name": "forest_lime",
        "bg_top": (4, 28, 18), "bg_bot": (22, 84, 48),
        "accents": [(190, 242, 100), (52, 211, 153), (250, 250, 229)],
        "accent": (190, 242, 100), "ink": (250, 250, 245),
        "pill_bg": (4, 28, 18, 230), "pill_fg": (190, 242, 100),
    },
    {
        "name": "paper_ink",  # светлая тема для разнообразия
        "bg_top": (251, 246, 236), "bg_bot": (238, 216, 186),
        "accents": [(234, 88, 12), (30, 64, 175), (22, 163, 74)],
        "accent": (234, 88, 12), "ink": (28, 25, 23),
        "pill_bg": (28, 25, 23, 235), "pill_fg": (251, 246, 236),
    },
]

# ---------------------------------------------------------------- фоны

def gradient(c_top, c_bot):
    mask = Image.linear_gradient("L").resize((W, H))  # 0 сверху, 255 снизу
    top = Image.new("RGB", (W, H), c_top)
    bot = Image.new("RGB", (W, H), c_bot)
    return Image.composite(bot, top, mask)


def bg_aurora(rng, pal):
    """Размытые цветные световые пятна, как северное сияние."""
    canvas = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    falloff = ImageOps.invert(Image.radial_gradient("L"))  # 255 в центре
    for _ in range(rng.randint(4, 6)):
        r = rng.randint(260, 520)
        alpha = rng.randint(120, 210)
        cx, cy = rng.randint(0, W), rng.randint(0, H)
        color = rng.choice(pal["accents"])
        mask = falloff.resize((2 * r, 2 * r)).point(lambda v: v * alpha // 255)
        solid = Image.new("RGBA", (2 * r, 2 * r), color + (255,))
        solid.putalpha(mask)
        blob = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        blob.paste(solid, (cx - r, cy - r))  # paste обрезает по краям канваса
        canvas = Image.alpha_composite(canvas, blob)
    return canvas.filter(ImageFilter.GaussianBlur(24))


def bg_shapes(rng, pal):
    """Полупрозрачные круги, кольца, треугольники и шестиугольники."""
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    for _ in range(rng.randint(14, 22)):
        color = rng.choice(pal["accents"]) + (rng.randint(50, 120),)
        cx, cy = rng.randint(0, W), rng.randint(0, H)
        r = rng.randint(50, 220)
        kind = rng.choice(["circle", "ring", "tri", "hex"])
        if kind == "circle":
            d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=color)
        elif kind == "ring":
            d.ellipse([cx - r, cy - r, cx + r, cy + r], outline=color, width=rng.randint(6, 16))
        else:
            n = 3 if kind == "tri" else 6
            rot = rng.uniform(0, math.tau)
            pts = [
                (cx + r * math.cos(rot + i * math.tau / n), cy + r * math.sin(rot + i * math.tau / n))
                for i in range(n)
            ]
            d.polygon(pts, fill=color)
    return layer


def bg_waves(rng, pal):
    """Наложенные синусоидальные линии, похожие на топографическую карту."""
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    n = rng.randint(14, 22)
    for i in range(n):
        base_y = H * i / n - 40
        amp = rng.uniform(20, 70)
        f1, f2 = rng.uniform(0.004, 0.011), rng.uniform(0.01, 0.02)
        ph = rng.uniform(0, math.tau)
        color = pal["accents"][i % len(pal["accents"])] + (rng.randint(50, 130),)
        pts = [
            (x, base_y + amp * math.sin(x * f1 + ph) + amp * 0.35 * math.sin(x * f2 + 2 * ph))
            for x in range(-20, W + 40, 12)
        ]
        d.line(pts, fill=color, width=rng.choice([2, 3, 4]))
    return layer


def bg_dots(rng, pal):
    """Полутоновая сетка точек: в центре крупнее, к краям исчезает."""
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    step = rng.choice([34, 42, 50])
    cx0, cy0 = rng.randint(0, W), rng.randint(0, H)
    for y in range(0, H + step, step):
        for x in range(0, W + step, step):
            t = max(0.0, 1 - math.hypot(x - cx0, y - cy0) / 900)
            r = step * 0.45 * t ** 1.2
            if r < 1:
                continue
            alpha = int(40 + 200 * t)
            d.ellipse([x - r, y - r, x + r, y + r], fill=pal["accent"] + (alpha,))
    return layer


def bg_stars(rng, pal):
    """Созвездия: точки, соединённые линиями, если они близко."""
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    pts = [(rng.uniform(0, W), rng.uniform(0, H)) for _ in range(rng.randint(45, 70))]
    for i, (x1, y1) in enumerate(pts):
        for x2, y2 in pts[i + 1:]:
            dist = math.hypot(x2 - x1, y2 - y1)
            if dist < 180:
                a = int(120 * (1 - dist / 180))
                d.line([(x1, y1), (x2, y2)], fill=pal["accent"] + (a,), width=1)
    for x, y in pts:
        r = rng.uniform(1.5, 4)
        d.ellipse([x - r, y - r, x + r, y + r], fill=(255, 255, 255, 230))
    return layer


STYLE_FUNCS = {
    "aurora": bg_aurora,
    "shapes": bg_shapes,
    "waves": bg_waves,
    "dots": bg_dots,
    "stars": bg_stars,
}


def compose_background(seed: int, pal: dict, style: str) -> Image.Image:
    rng = random.Random(seed * 7919 + 1)
    base = gradient(pal["bg_top"], pal["bg_bot"]).convert("RGBA")
    img = Image.alpha_composite(base, STYLE_FUNCS[style](rng, pal))

    # виньетка: края темнее центра
    vignette = Image.radial_gradient("L").resize((W, H)).point(lambda v: int(v * 0.6))
    shade = Image.new("RGBA", (W, H), (0, 0, 0, 255))
    shade.putalpha(vignette)
    img = Image.alpha_composite(img, shade)

    # лёгкая зернистость
    grain = Image.effect_noise((W, H), 40).convert("RGBA")
    grain.putalpha(Image.new("L", (W, H), 14))
    return Image.alpha_composite(img, grain)


# ---------------------------------------------------------------- текст карточки

def wrap_text(d, text, font, max_w):
    words = text.split()
    if not words:
        return []
    lines, cur = [], words[0]
    for w in words[1:]:
        test = f"{cur} {w}"
        if d.textlength(test, font=font) <= max_w:
            cur = test
        else:
            lines.append(cur)
            cur = w
    lines.append(cur)
    return lines


def fit_hero(d, text, max_w, max_h):
    for size in range(96, 35, -6):
        font = get_font(size)
        lines = wrap_text(d, text, font, max_w)
        line_h = int(size * 1.2)
        if len(lines) <= 4 and len(lines) * line_h <= max_h:
            return font, lines, line_h
    font = get_font(36)
    return font, wrap_text(d, text, font, max_w), 46


def draw_pill(d, text, y, pal):
    text = (text or "").strip().upper()
    if not text:
        return
    f = get_font(26)
    x0, y0, x1, y1 = d.textbbox((0, 0), text, font=f)
    bw, bh = (x1 - x0) + 56, (y1 - y0) + 26
    bx = (W - bw) // 2
    d.rounded_rectangle([bx, y, bx + bw, y + bh], radius=bh // 2, fill=pal["pill_bg"])
    d.text((bx + 28 - x0, y + 13 - y0), text, font=f, fill=pal["pill_fg"] + (255,))


def render_card(out_path: Path, top_label: str, bottom_label: str, highlight: str,
                pal: dict, style: str, seed: int):
    img = compose_background(seed, pal, style)
    overlay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(overlay)

    light_theme = sum(pal["ink"]) < 400
    outline = (255, 255, 255, 200) if light_theme else (0, 0, 0, 160)
    accent = pal["accent"] + (255,)

    # тонкая рамка и большая декоративная кавычка
    d.rounded_rectangle([24, 24, W - 24, H - 24], radius=28, outline=pal["accent"] + (90,), width=2)
    d.text((56, -30), "\u201C", font=get_font(300), fill=pal["accent"] + (90,))

    draw_pill(d, top_label, 44, pal)
    draw_pill(d, bottom_label, int(H * 0.80), pal)

    hero = (highlight or "").strip()
    font, lines, line_h = fit_hero(d, hero, W - 200, int(H * 0.44))
    block_h = len(lines) * line_h
    top = (H - block_h) // 2 - 10

    last_base = top
    for i, line in enumerate(lines):
        base_y = top + i * line_h + int(line_h * 0.8)
        last_base = base_y
        is_accent = i == len(lines) - 1 and len(lines) > 1
        color = accent if is_accent else pal["ink"] + (255,)
        d.text((W // 2 + 4, base_y + 6), line, font=font, anchor="ms", fill=(0, 0, 0, 110))
        d.text((W // 2, base_y), line, font=font, anchor="ms", fill=color,
               stroke_width=3, stroke_fill=outline)

    # акцентная черта под текстом
    bar_y = last_base + 22
    d.rounded_rectangle([W // 2 - 70, bar_y, W // 2 + 70, bar_y + 8], radius=4, fill=accent)

    if CHANNEL_NAME:
        d.text((W - 60, H - 52), CHANNEL_NAME, font=get_font(22, bold=False),
               anchor="rs", fill=pal["ink"] + (200,))

    out = Image.alpha_composite(img, overlay).convert("RGB")
    out.save(out_path, format="JPEG", quality=93, optimize=True)


# ---------------------------------------------------------------- БД

def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS posts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                body TEXT NOT NULL,
                top_label TEXT,
                bottom_label TEXT,
                highlight TEXT,
                theme_name TEXT,
                raw_json TEXT,
                image_path TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'draft_local',
                created_at TEXT NOT NULL
            )
        """)


def get_used_titles(limit: int = 50) -> list[str]:
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT title FROM posts ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    return [r[0] for r in rows]


# ---------------------------------------------------------------- Gemini

def clean_json_text(raw: str) -> str:
    txt = raw.strip()
    if txt.startswith("```"):
        lines = txt.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        txt = "\n".join(lines).strip()
    return txt


def gemini_request(payload: dict) -> dict:
    if not GEMINI_API_KEY:
        raise ValueError("Не задан GEMINI_API_KEY (переменная окружения).")
    last_err: Exception | None = None
    with httpx.Client(timeout=40.0) as client:
        for model in GEMINI_MODELS:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
            for attempt in range(3):
                resp = client.post(url, params={"key": GEMINI_API_KEY}, json=payload)
                if resp.status_code in (429, 500, 502, 503, 504):
                    wait = 5 * 2 ** attempt
                    print(f"[{model} | {resp.status_code}] повтор через {wait} с")
                    last_err = RuntimeError(f"{model}: HTTP {resp.status_code}")
                    time.sleep(wait)
                    continue
                if resp.status_code == 404:
                    print(f"[{model}] модель недоступна, пробую следующую")
                    last_err = RuntimeError(f"{model}: HTTP 404")
                    break
                resp.raise_for_status()
                return resp.json()
    raise RuntimeError("Все модели недоступны или вернули ошибку.") from last_err


def generate_fact(user_prompt: str) -> dict:
    used = get_used_titles(50)
    avoid_text = ", ".join(used) if used else "пока нет"

    system_instruction = (
        "Ты редактор Telegram-канала с редкими, точными и увлекательными фактами. "
        "Отвечай строго валидным JSON без markdown-блоков и лишнего текста."
    )
    prompt = f"""
Запрос: "{user_prompt}".
Дай ОДИН редкий, достоверный и интересный факт на русском языке. Без выдуманных фактов и кликбейта.
Не повторяй темы и заголовки из списка: {avoid_text}.
Не начинай текст штампами вроде «Знаете ли вы».

Верни JSON с ключами:
- "title": заголовок поста (до 7 слов)
- "body": текст факта (450-650 символов), живым языком, без воды
- "top_label": короткая верхняя плашка (1-3 слова)
- "bottom_label": короткая нижняя плашка (1-3 слова)
- "card_highlight": яркая фраза-крючок для центра карточки (2-5 слов, без точки в конце)
""".strip()

    payload = {
        "system_instruction": {"parts": [{"text": system_instruction}]},
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.9, "responseMimeType": "application/json"},
    }
    data = gemini_request(payload)
    raw = data["candidates"][0]["content"]["parts"][0]["text"]
    fact = json.loads(clean_json_text(raw))
    for key in ("title", "body"):
        if not str(fact.get(key, "")).strip():
            raise ValueError(f"В ответе нет поля {key!r}")
    fact["_raw_text"] = raw
    return fact


# ---------------------------------------------------------------- запуск

def open_file(path: Path):
    if sys.platform == "win32":
        os.startfile(str(path))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.run(["open", str(path)], check=False)
    else:
        subprocess.run(["xdg-open", str(path)], check=False)


def run_batch(prompt: str, count: int, style: str) -> list[Path]:
    init_db()
    created: list[Path] = []
    for i in range(1, count + 1):
        try:
            fact = generate_fact(prompt)
        except Exception as e:  # одна неудачная генерация не должна валить весь запуск
            print(f"[{i}/{count}] Ошибка генерации: {e}")
            continue

        title = fact["title"].strip()
        body = fact["body"].strip()
        top_label = str(fact.get("top_label", "")).strip()
        bottom_label = str(fact.get("bottom_label", "")).strip()
        highlight = str(fact.get("card_highlight") or title).strip()

        with sqlite3.connect(DB_PATH) as conn:
            if conn.execute(
                "SELECT 1 FROM posts WHERE lower(trim(title)) = ?", (title.lower(),)
            ).fetchone():
                print(f"[{i}/{count}] Пропущен дубль: {title}")
                continue

            next_num = conn.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM posts").fetchone()[0]
            rng = random.Random(next_num)
            pal = rng.choice(PALETTES)
            chosen = style if style != "random" else rng.choice(list(STYLE_FUNCS))
            img_path = OUT_DIR / f"fact_{next_num:03d}_{pal['name']}_{chosen}.jpg"

            render_card(img_path, top_label, bottom_label, highlight, pal, chosen, seed=next_num)

            conn.execute(
                """
                INSERT INTO posts
                    (title, body, top_label, bottom_label, highlight, theme_name, raw_json,
                     image_path, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'draft_local', ?)
                """,
                (
                    title, body, top_label, bottom_label, highlight,
                    f"{pal['name']}/{chosen}", fact["_raw_text"], str(img_path),
                    datetime.now(timezone.utc).isoformat(),
                ),
            )

        created.append(img_path)
        print("=" * 60)
        print(f"[{i}/{count}] #{next_num} ({pal['name']}, {chosen}) -> {img_path}")
        print(f"Заголовок: {title}")
        print(f"Плашки:    [{top_label}] / [{bottom_label}]")
        print(f"Акцент:    {highlight}")
        print(f"Текст ({len(body)} симв.):\n{body}")
        if i < count:
            time.sleep(2)
    return created


DEMO_TEXTS = [
    "Короткая фраза для проверки",
    "Очень длинная фраза, которая должна аккуратно переноситься на несколько строк",
    "Три слова тут",
    "Проверка переноса и акцентной строки",
]


def run_demo(style: str) -> list[Path]:
    created = []
    for n, text in enumerate(DEMO_TEXTS, 1):
        rng = random.Random(n)
        pal = rng.choice(PALETTES)
        chosen = style if style != "random" else rng.choice(list(STYLE_FUNCS))
        path = OUT_DIR / f"demo_{n:02d}_{pal['name']}_{chosen}.jpg"
        render_card(path, "Пример", "Демо", text, pal, chosen, seed=n)
        created.append(path)
        print(path)
    return created


def main():
    p = argparse.ArgumentParser(description="Факты и креативные карточки для Telegram (бесплатно)")
    p.add_argument("--prompt", default="задай интересные факты", help="тема для фактов")
    p.add_argument("--count", type=int, default=3, help="сколько постов сгенерировать")
    p.add_argument("--style", default="random", choices=["random", *STYLE_FUNCS],
                   help="стиль фона карточки")
    p.add_argument("--open", action="store_true", help="открыть созданные картинки")
    p.add_argument("--demo", action="store_true", help="только карточки-примеры, без Gemini и БД")
    args = p.parse_args()

    OUT_DIR.mkdir(exist_ok=True)
    if not BOLD_PATH:
        print("Внимание: TrueType-шрифт не найден. Задайте FONT_BOLD=путь/к/шрифту.ttf, "
              "иначе текст будет мелким.")

    created = run_demo(args.style) if args.demo else run_batch(args.prompt, args.count, args.style)
    if args.open:
        for path in created:
            open_file(path)


if __name__ == "__main__":
    main()
