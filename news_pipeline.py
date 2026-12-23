#!/usr/bin/env python3
"""Локальный сборщик новостей: RSS -> извлечение статьи -> краткое содержание -> SQLite.

Никаких LLM/API-ключей не требуется. Содержание не переписывается с добавлением
новых фактов: краткое описание собирается из предложений оригинальной статьи.
"""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import logging
import os
import re
import sqlite3
import time
from io import BytesIO
from datetime import datetime, timezone
from difflib import SequenceMatcher
from pathlib import Path
from urllib.parse import urlparse

import feedparser
import httpx
import trafilatura
from PIL import Image, ImageOps
from dotenv import load_dotenv

load_dotenv()

try:
    from bs4 import BeautifulSoup
except ImportError:  # fallback без BeautifulSoup
    BeautifulSoup = None

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = Path(os.getenv("DB_PATH", str(BASE_DIR / "facts.sqlite"))).expanduser()
FEEDS_FILE = Path(os.getenv("FEEDS_FILE", str(BASE_DIR / "feeds.txt"))).expanduser()
MAX_ARTICLE_CHARS = int(os.getenv("MAX_ARTICLE_CHARS", "30000"))
MIN_ARTICLE_CHARS = int(os.getenv("MIN_ARTICLE_CHARS", "500"))
SUMMARY_MIN_CHARS = int(os.getenv("SUMMARY_MIN_CHARS", "350"))
SUMMARY_MAX_CHARS = int(os.getenv("SUMMARY_MAX_CHARS", "650"))
REQUEST_DELAY = float(os.getenv("REQUEST_DELAY", "1.5"))
REQUEST_TIMEOUT = float(os.getenv("REQUEST_TIMEOUT", "20"))
USER_AGENT = os.getenv("USER_AGENT", "TGChannelNewsBot/1.0 (+RSS reader)")
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO")

logging.basicConfig(level=LOG_LEVEL, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("news_pipeline")

CATEGORY_KEYWORDS = {
    "Технологии": ("технолог", "искусственный интеллект", "нейросет", "software", "technology", "ai ", "chip", "смартфон", "робот"),
    "Наука": ("наук", "исследован", "учёные", "ученые", "science", "study", "research", "космос", "климат"),
    "Экономика": ("эконом", "рынок", "инфляц", "ставк", "банк", "финанс", "econom", "market", "finance", "бизнес"),
    "Спорт": ("спорт", "футбол", "теннис", "баскетбол", "sport", "football", "tennis", "nba", "матч"),
    "Культура": ("кино", "музык", "театр", "культур", "фильм", "music", "culture", "movie", "art"),
    "Мир": ("президент", "правительств", "парламент", "выбор", "конфликт", "международ", "world", "government", "election"),
}
STOPWORDS = set("""это этот эта эти того чтобы также очень после перед между когда который которая которые
the and for with that this from have has was were are but not you your they their will into about
что как его она они оно мы вы их для при или если уже еще ещё быть был была были можно такой""".split())


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def normalize_text(value: str) -> str:
    value = html.unescape(value or "")
    value = re.sub(r"<[^>]+>", " ", value)
    value = re.sub(r"https?://\S+", " ", value)
    value = value.lower().replace("ё", "е")
    value = re.sub(r"[^\w\s]", " ", value, flags=re.UNICODE)
    return re.sub(r"\s+", " ", value).strip()


def content_hash(title: str, url: str) -> str:
    canonical = normalize_text(title) + "|" + (url or "").strip().rstrip("/").lower()
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def classify(title: str, text: str) -> str:
    sample = normalize_text(f"{title} {text[:2500]}")
    scores = {category: sum(1 for word in words if normalize_text(word) in sample)
              for category, words in CATEGORY_KEYWORDS.items()}
    best = max(scores, key=scores.get)
    return best if scores[best] else "Новости"


def clean_html(raw: str) -> str:
    if BeautifulSoup:
        soup = BeautifulSoup(raw or "", "html.parser")
        for node in soup(["script", "style", "noscript", "svg"]):
            node.decompose()
        return re.sub(r"\s+", " ", soup.get_text(" ", strip=True)).strip()
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", raw or ""))).strip()


def extract_article(url: str, client: httpx.Client) -> str:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""
    response = client.get(url, follow_redirects=True)
    response.raise_for_status()
    if len(response.content) > 8_000_000:
        raise ValueError("Статья слишком большая (>8 MB)")
    extracted = trafilatura.extract(
        response.text, include_comments=False, include_tables=False,
        include_links=False, favor_precision=True, deduplicate=True,
    )
    text = extracted or clean_html(response.text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()[:MAX_ARTICLE_CHARS]


def sentence_split(text: str) -> list[str]:
    text = re.sub(r"\s+", " ", text or "").strip()
    return [s.strip() for s in re.split(r"(?<=[.!?…])\s+(?=[А-ЯA-ZЁ0-9«“])", text) if len(s.strip()) >= 45]


def extractive_summary(article: str, fallback: str = "") -> str:
    """Выбирает информативные исходные предложения, не генерируя новых утверждений."""
    source = article if len(article.strip()) >= MIN_ARTICLE_CHARS else fallback
    sentences = sentence_split(source)
    if not sentences:
        return ""
    tokens = [w for w in normalize_text(source).split() if len(w) > 3 and w not in STOPWORDS]
    freq: dict[str, int] = {}
    for word in tokens:
        freq[word] = freq.get(word, 0) + 1
    scored = []
    for index, sentence in enumerate(sentences):
        words = [w for w in normalize_text(sentence).split() if len(w) > 3 and w not in STOPWORDS]
        score = sum(freq.get(w, 0) for w in words) / max(len(words), 1)
        if index == 0:
            score *= 1.15
        if len(sentence) > 320:
            score *= 0.8
        scored.append((score, index, sentence))
    selected, length = [], 0
    for _, _, sentence in sorted(scored, reverse=True):
        if length + len(sentence) + 1 > SUMMARY_MAX_CHARS:
            continue
        selected.append(sentence)
        length += len(sentence) + 1
        if length >= SUMMARY_MIN_CHARS:
            break
    if not selected:
        selected = [sentences[0][:SUMMARY_MAX_CHARS]]
    # Сохраняем исходный порядок предложений.
    selected_set = set(selected)
    result = " ".join(s for s in sentences if s in selected_set)
    if len(result) > SUMMARY_MAX_CHARS:
        result = result[:SUMMARY_MAX_CHARS].rsplit(" ", 1)[0].rstrip(" ,;:") + "…"
    return result


def init_db() -> None:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS posts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL, body TEXT NOT NULL,
            top_label TEXT, bottom_label TEXT, highlight TEXT,
            theme_name TEXT, raw_json TEXT,
            image_path TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'draft_local',
            created_at TEXT NOT NULL
        )""")
        existing = {row[1] for row in conn.execute("PRAGMA table_info(posts)")}
        additions = {
            "source_url": "TEXT", "source_name": "TEXT", "category": "TEXT",
            "content_hash": "TEXT", "published_at": "TEXT", "tg_message_id": "INTEGER",
            "attempt_count": "INTEGER NOT NULL DEFAULT 0", "last_error": "TEXT",
            "next_attempt_at": "TEXT", "publish_started_at": "TEXT",
        }
        for name, ddl in additions.items():
            if name not in existing:
                conn.execute(f"ALTER TABLE posts ADD COLUMN {name} {ddl}")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_posts_source_url ON posts(source_url)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_posts_status_id ON posts(status, id)")
        conn.commit()


def load_feeds() -> list[str]:
    env_feeds = os.getenv("RSS_FEEDS", "").strip()
    values = [x.strip() for x in re.split(r"[\n,;]+", env_feeds) if x.strip()]
    if FEEDS_FILE.is_file():
        values.extend(line.strip() for line in FEEDS_FILE.read_text(encoding="utf-8").splitlines()
                      if line.strip() and not line.lstrip().startswith("#"))
    # сохраняем порядок и удаляем повторы
    return list(dict.fromkeys(values))


def is_duplicate(conn: sqlite3.Connection, title: str, url: str, digest: str) -> bool:
    if conn.execute("SELECT 1 FROM posts WHERE source_url=? OR content_hash=? LIMIT 1", (url, digest)).fetchone():
        return True
    candidate = normalize_text(title)
    if not candidate:
        return True
    recent = conn.execute("SELECT title FROM posts ORDER BY id DESC LIMIT 300").fetchall()
    for (old_title,) in recent:
        old = normalize_text(old_title)
        if old and SequenceMatcher(None, candidate, old).ratio() >= 0.88:
            return True
    return False


def entry_image_url(entry) -> str:
    candidates = []
    for item in entry.get("media_content", []) or []:
        if item.get("url") and (not item.get("type") or item.get("type", "").startswith("image/")):
            candidates.append(item["url"])
    for item in entry.get("media_thumbnail", []) or []:
        if item.get("url"):
            candidates.append(item["url"])
    for item in entry.get("enclosures", []) or []:
        if item.get("href") and item.get("type", "").startswith("image/"):
            candidates.append(item["href"])
    return next((u for u in candidates if urlparse(u).scheme in ("http", "https")), "")


def save_entry_image(url: str, digest: str, client: httpx.Client) -> str:
    if not url:
        return ""
    try:
        response = client.get(url, follow_redirects=True)
        response.raise_for_status()
        if len(response.content) > 8_000_000 or not response.headers.get("content-type", "").lower().startswith("image/"):
            return ""
        with Image.open(BytesIO(response.content)) as source:
            source = ImageOps.exif_transpose(source).convert("RGB")
            source.thumbnail((1600, 1600))
            folder = DB_PATH.parent / "news_images"
            folder.mkdir(parents=True, exist_ok=True)
            target = folder / f"{digest[:24]}.jpg"
            source.save(target, "JPEG", quality=88, optimize=True)
            return str(target.relative_to(DB_PATH.parent))
    except Exception as exc:
        log.debug("Не удалось сохранить изображение %s: %s", url, exc)
        return ""


def entry_summary(entry) -> str:
    return clean_html(entry.get("summary", "") or entry.get("description", ""))


def process_feed(feed_url: str, client: httpx.Client, limit: int) -> tuple[int, int]:
    response = client.get(feed_url, follow_redirects=True)
    response.raise_for_status()
    feed = feedparser.parse(response.content)
    feed_name = clean_html(feed.feed.get("title", "")) or urlparse(feed_url).netloc
    added = skipped = 0
    for entry in feed.entries[:limit]:
        title = clean_html(entry.get("title", "")).strip()
        url = (entry.get("link") or "").strip()
        if not title or not url or urlparse(url).scheme not in ("http", "https"):
            skipped += 1
            continue
        fallback = entry_summary(entry)
        try:
            article = extract_article(url, client)
        except Exception as exc:
            log.warning("Не удалось извлечь статью %s: %s", url, exc)
            article = ""
        summary = extractive_summary(article, fallback)
        if len(summary) < 120:
            log.info("Пропуск слишком короткой статьи: %s", title)
            skipped += 1
            continue
        digest = content_hash(title, url)
        category = classify(title, summary)
        raw = json.dumps({"feed": feed_url, "published": entry.get("published"),
                          "article_chars": len(article)}, ensure_ascii=False)
        image_path = save_entry_image(entry_image_url(entry), digest, client)
        with sqlite3.connect(DB_PATH, timeout=30) as conn:
            conn.execute("PRAGMA busy_timeout=30000")
            if is_duplicate(conn, title, url, digest):
                skipped += 1
                continue
            try:
                conn.execute(
                    """INSERT INTO posts
                       (title, body, top_label, bottom_label, highlight, theme_name, raw_json,
                        image_path, status, created_at, source_url, source_name, category, content_hash)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'draft_local', ?, ?, ?, ?, ?)""",
                    (title, summary, category, feed_name, title, "news/rss", raw, image_path, utc_now(),
                     url, feed_name, category, digest),
                )
                conn.commit()
                added += 1
                log.info("Добавлена новость [%s]: %s", category, title)
            except sqlite3.IntegrityError:
                skipped += 1
        time.sleep(max(0, REQUEST_DELAY))
    return added, skipped


def inspect_feed_response(feed_url: str, status_code: int, content: bytes) -> tuple[bool, str, int, str]:
    """Проверяет HTTP-ответ и структуру RSS/Atom без загрузки самих статей."""
    if status_code < 200 or status_code >= 300:
        return False, urlparse(feed_url).netloc, 0, f"HTTP {status_code}"
    parsed = feedparser.parse(content)
    title = clean_html(parsed.feed.get("title", "")) or urlparse(feed_url).netloc
    count = len(parsed.entries)
    if count == 0:
        reason = str(getattr(parsed, "bozo_exception", "") or "лента не содержит записей")
        return False, title, 0, reason
    return True, title, count, ""


def check_feeds() -> tuple[int, int]:
    """Быстрая диагностика RSS-источников: только запрос ленты, без скачивания статей."""
    feeds = load_feeds()
    if not feeds:
        log.error("RSS-ленты не настроены; добавьте URL в feeds.txt")
        return 0, 0
    ok_count = failed_count = 0
    with httpx.Client(timeout=REQUEST_TIMEOUT, headers={"User-Agent": USER_AGENT}) as client:
        for feed_url in feeds:
            try:
                response = client.get(feed_url, follow_redirects=True)
                is_ok, title, entries, reason = inspect_feed_response(
                    feed_url, response.status_code, response.content
                )
                if is_ok:
                    ok_count += 1
                    log.info("[OK] %s — записей: %s (%s)", title, entries, feed_url)
                else:
                    failed_count += 1
                    log.warning("[FAIL] %s — %s (%s)", title, reason, feed_url)
            except Exception as exc:
                failed_count += 1
                log.warning("[FAIL] %s — %s", feed_url, exc)
    log.info("Проверка RSS завершена: работает %s, ошибок %s, всего %s",
             ok_count, failed_count, len(feeds))
    return ok_count, failed_count


def collect_once(limit: int = 20) -> tuple[int, int]:
    init_db()
    feeds = load_feeds()
    if not feeds:
        log.warning("RSS-ленты не настроены; добавьте URL в feeds.txt")
        return 0, 0
    totals = [0, 0]
    with httpx.Client(timeout=REQUEST_TIMEOUT, headers={"User-Agent": USER_AGENT}) as client:
        for feed_url in feeds:
            try:
                added, skipped = process_feed(feed_url, client, max(1, limit))
                totals[0] += added
                totals[1] += skipped
            except Exception:
                log.exception("Ошибка RSS-ленты: %s", feed_url)
    log.info("Готово. Добавлено: %s; пропущено: %s; лент: %s", totals[0], totals[1], len(feeds))
    return totals[0], totals[1]


def main():
    parser = argparse.ArgumentParser(description="Сбор новостей из RSS в SQLite без LLM")
    parser.add_argument("--limit", type=int, default=20, help="максимум записей из одной ленты")
    parser.add_argument("--init-only", action="store_true", help="только создать/обновить БД")
    parser.add_argument("--check-feeds", action="store_true", help="проверить RSS-ленты без загрузки статей")
    args = parser.parse_args()
    init_db()
    if args.check_feeds:
        _, failed = check_feeds()
        raise SystemExit(1 if failed else 0)
    if args.init_only:
        log.info("База готова: %s", DB_PATH.resolve())
        return
    collect_once(args.limit)

if __name__ == "__main__":
    main()
