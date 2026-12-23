#!/usr/bin/env python3
"""Надёжная публикация готовых постов из SQLite в Telegram.

Обязательные переменные окружения: BOT_TOKEN, CHANNEL_ID.
Опциональные: DB_PATH, TZ_NAME, POST_MODE, POST_TIMES, JITTER_MINUTES.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import html
import json
import logging
import os
import random
import sqlite3
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
CHANNEL_ID = os.getenv("CHANNEL_ID", "").strip()
DB_PATH = Path(os.getenv("DB_PATH", "facts.sqlite")).expanduser()
TZ = ZoneInfo(os.getenv("TZ_NAME", "Europe/Moscow"))
POST_MODE = os.getenv("POST_MODE", "jitter_30m").strip().lower()
POST_TIMES = [x.strip() for x in os.getenv("POST_TIMES", "09:00,13:00,19:00").split(",") if x.strip()]
JITTER_MINUTES = max(0, int(os.getenv("JITTER_MINUTES", "10")))
API = "https://api.telegram.org/bot{token}/{method}"
CAPTION_LIMIT = 1024
MAX_ATTEMPTS = 5
STALE_PUBLISH_MINUTES = 20

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("publisher")


def now_iso() -> str:
    return datetime.now(TZ).isoformat()


def api(method: str, *, data: dict | None = None, files: dict | None = None, retries: int = 3):
    """Telegram API call with bounded retry for rate limits and transient HTTP errors."""
    if not BOT_TOKEN:
        raise RuntimeError("Не задан BOT_TOKEN в переменных окружения")
    url = API.format(token=BOT_TOKEN, method=method)
    with httpx.Client(timeout=httpx.Timeout(45.0, connect=15.0)) as client:
        for attempt in range(retries):
            try:
                resp = client.post(url, data=data, files=files)
                try:
                    body = resp.json()
                except ValueError:
                    body = {}
                if resp.is_success and body.get("ok"):
                    return body["result"]
                if resp.status_code == 429:
                    wait = int(body.get("parameters", {}).get("retry_after", 5))
                    time.sleep(min(max(wait, 1), 120))
                    continue
                if resp.status_code in (500, 502, 503, 504) and attempt + 1 < retries:
                    time.sleep(2 ** attempt)
                    continue
                raise RuntimeError(f"{method}: HTTP {resp.status_code}: {body.get('description', resp.text[:300])}")
            except (httpx.TimeoutException, httpx.NetworkError):
                if attempt + 1 >= retries:
                    raise
                time.sleep(2 ** attempt)
    raise RuntimeError(f"{method}: превышено число попыток")


def connect_db() -> sqlite3.Connection:
    if not DB_PATH.is_file():
        raise FileNotFoundError(f"Не найдена база данных: {DB_PATH.resolve()}")
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


@contextmanager
def db_connection():
    conn = connect_db()
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def ensure_columns() -> None:
    with db_connection() as conn:
        existing = {r["name"] for r in conn.execute("PRAGMA table_info(posts)")}
        if not existing:
            raise RuntimeError("В базе нет таблицы posts. Сначала запустите генератор или news_pipeline.py")
        additions = {
            "source_url": "TEXT",
            "category": "TEXT",
            "content_hash": "TEXT",
            "published_at": "TEXT",
            "tg_message_id": "INTEGER",
            "attempt_count": "INTEGER NOT NULL DEFAULT 0",
            "last_error": "TEXT",
            "next_attempt_at": "TEXT",
            "publish_started_at": "TEXT",
        }
        for name, ddl in additions.items():
            if name not in existing:
                conn.execute(f"ALTER TABLE posts ADD COLUMN {name} {ddl}")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_posts_queue ON posts(status, id)")
        conn.commit()


def resolve_image(raw_path: str | None) -> Path | None:
    if not raw_path:
        return None
    path = Path(raw_path).expanduser()
    if not path.is_absolute():
        path = DB_PATH.resolve().parent / path
    return path.resolve()


def build_caption(title: str, body: str, category: str | None = None) -> str:
    prefix = f"<b>{html.escape((category or '').strip())}</b>\\n" if category else ""
    head = f"{prefix}<b>{html.escape((title or '').strip())}</b>"
    clean_body = (body or "").strip()
    candidate = f"{head}\\n\\n{html.escape(clean_body)}" if clean_body else head
    tg_length = lambda value: len(value.encode("utf-16-le")) // 2
    if tg_length(candidate) <= CAPTION_LIMIT:
        return candidate
    budget = CAPTION_LIMIT - tg_length(head) - 2
    kept = []
    used = 0
    for char in clean_body:
        cost = tg_length(html.escape(char))
        if used + cost > max(0, budget - 1):
            break
        kept.append(char)
        used += cost
    short_body = "".join(kept).rstrip(" ,;:")
    if short_body:
        short_body += "…"
    return f"{head}\\n\\n{html.escape(short_body)}" if short_body else head[:CAPTION_LIMIT]

def source_keyboard(source_url: str | None) -> str | None:
    url = (source_url or "").strip()
    if not url.startswith(("https://", "http://")):
        return None
    return json.dumps({"inline_keyboard": [[{"text": "Читать полностью", "url": url}]]}, ensure_ascii=False)


def claim_next_post():
    """Atomically reserve one draft; concurrent publishers cannot claim the same row."""
    with db_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            """SELECT * FROM posts
               WHERE status IN ('draft_local', 'retry')
                 AND (next_attempt_at IS NULL OR next_attempt_at <= ?)
                 AND COALESCE(attempt_count, 0) < ?
               ORDER BY id LIMIT 1""",
            (now_iso(), MAX_ATTEMPTS),
        ).fetchone()
        if row is None:
            conn.commit()
            return None
        cur = conn.execute(
            """UPDATE posts SET status='publishing', publish_started_at=?,
               attempt_count=COALESCE(attempt_count, 0)+1, last_error=NULL
               WHERE id=? AND status IN ('draft_local','retry')""",
            (now_iso(), row["id"]),
        )
        conn.commit()
        return dict(row) if cur.rowcount == 1 else None


def finish_post(post_id: int, *, status: str, message_id: int | None = None, error: str | None = None):
    with db_connection() as conn:
        row = conn.execute("SELECT attempt_count FROM posts WHERE id=?", (post_id,)).fetchone()
        attempts = int(row["attempt_count"] or 1) if row else 1
        next_attempt = (datetime.now(TZ) + timedelta(minutes=min(60, 2 ** max(0, attempts - 1)))).isoformat() if status == "retry" else None
        conn.execute(
            """UPDATE posts SET status=?, published_at=?, tg_message_id=?,
               last_error=?, publish_started_at=NULL, next_attempt_at=?
               WHERE id=?""",
            (status, now_iso() if status == "posted" else None, message_id, error, next_attempt, post_id),
        )

def publish_claimed(post: dict, dry_run: bool = False) -> bool:
    post_id = int(post["id"])
    title = str(post.get("title") or "").strip()
    body = str(post.get("body") or "").strip()
    image = resolve_image(post.get("image_path"))
    source_url = post.get("source_url")
    category = post.get("category")
    if not title or not body:
        finish_post(post_id, status="failed", error="Пустой заголовок или текст")
        return False
    if post.get("image_path") and (image is None or not image.is_file()):
        finish_post(post_id, status="failed", error=f"Изображение не найдено: {image}")
        return False

    caption = build_caption(title, body, category)
    keyboard = source_keyboard(source_url)
    if dry_run:
        log.info("[dry-run] #%s image=%s source=%s", post_id, image, bool(keyboard))
        print(caption)
        print("Кнопка: Читать полностью" if keyboard else "Кнопка источника отсутствует")
        # dry-run не должен резервировать или менять состояние; caller handles preview separately.
        return True

    data = {"chat_id": CHANNEL_ID, "parse_mode": "HTML"}
    if keyboard:
        data["reply_markup"] = keyboard
    try:
        if image and image.is_file():
            data["caption"] = caption
            with image.open("rb") as stream:
                message = api("sendPhoto", data=data, files={"photo": (image.name, stream, "application/octet-stream")})
        else:
            data["text"] = caption + (f"\n\n<a href=\"{html.escape(source_url, quote=True)}\">Источник</a>" if source_url else "")
            data["disable_web_page_preview"] = "true"
            message = api("sendMessage", data=data)
        finish_post(post_id, status="posted", message_id=message.get("message_id"))
        log.info("Опубликован пост #%s (message_id=%s)", post_id, message.get("message_id"))
        return True
    except Exception as exc:
        # После сетевого таймаута Telegram мог принять сообщение. Не повторяем автоматически,
        # чтобы не создавать дубли; uncertain требует ручной проверки канала.
        uncertain = isinstance(exc, (httpx.TimeoutException, httpx.NetworkError))
        retryable = uncertain or any(code in str(exc) for code in ("HTTP 429", "HTTP 500", "HTTP 502", "HTTP 503", "HTTP 504"))
        status = "uncertain" if uncertain else ("retry" if retryable else "failed")
        finish_post(post_id, status=status, error=f"{type(exc).__name__}: {exc}"[:1000])
        log.exception("Ошибка публикации #%s", post_id)
        return False


def preview_next() -> bool:
    with db_connection() as conn:
        row = conn.execute("SELECT * FROM posts WHERE status IN ('draft_local','retry') ORDER BY id LIMIT 1").fetchone()
    if row is None:
        log.info("Готовых постов нет")
        return False
    return publish_claimed(dict(row), dry_run=True)


def publish_one() -> bool:
    post = claim_next_post()
    if post is None:
        log.info("Нет готовых постов для публикации")
        return False
    return publish_claimed(post)


def check() -> None:
    if not CHANNEL_ID:
        raise RuntimeError("Не задан CHANNEL_ID")
    me = api("getMe")
    chat = api("getChat", data={"chat_id": CHANNEL_ID})
    member = api("getChatMember", data={"chat_id": CHANNEL_ID, "user_id": me["id"]})
    if member.get("status") != "administrator" or not member.get("can_post_messages", False):
        raise RuntimeError("Бот должен быть администратором канала с правом публикации")
    log.info("OK: @%s имеет право публиковать в %s", me.get("username"), chat.get("title"))


def next_run(now: datetime) -> datetime:
    if POST_MODE in ("every_30m", "jitter_30m"):
        next_minute = ((now.minute // 30) + 1) * 30
        base = now.replace(minute=0, second=0, microsecond=0) + timedelta(minutes=next_minute)
        if POST_MODE == "jitter_30m":
            candidate = base + timedelta(minutes=random.randint(-JITTER_MINUTES, JITTER_MINUTES),
                                          seconds=random.randint(0, 59))
            if candidate <= now + timedelta(seconds=5):
                candidate = base + timedelta(minutes=30 + random.randint(-JITTER_MINUTES, JITTER_MINUTES),
                                              seconds=random.randint(0, 59))
            return candidate
        return base

    candidates = []
    for slot in POST_TIMES:
        try:
            hour, minute = map(int, slot.split(":"))
            if not (0 <= hour <= 23 and 0 <= minute <= 59):
                raise ValueError
        except ValueError:
            raise ValueError(f"Неверный POST_TIMES элемент {slot!r}; ожидается HH:MM")
        candidate = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if candidate <= now:
            candidate += timedelta(days=1)
        candidates.append(candidate)
    if not candidates:
        raise ValueError("POST_TIMES не содержит времени")
    return min(candidates)


def recover_stale_claims() -> None:
    """A publisher crash after sending is ambiguous: mark it uncertain, never auto-resend."""
    cutoff = (datetime.now(TZ) - timedelta(minutes=STALE_PUBLISH_MINUTES)).isoformat()
    with db_connection() as conn:
        cur = conn.execute(
            """UPDATE posts SET status='uncertain', last_error='Процесс завершился во время публикации; проверьте канал вручную',
               publish_started_at=NULL WHERE status='publishing' AND publish_started_at < ?""",
            (cutoff,),
        )
        if cur.rowcount:
            log.warning("Переведено в uncertain после аварии: %s", cur.rowcount)


def run_forever() -> None:
    recover_stale_claims()
    while True:
        nxt = next_run(datetime.now(TZ))
        log.info("Следующая публикация: %s", nxt.strftime("%Y-%m-%d %H:%M %Z"))
        time.sleep(max(1, (nxt - datetime.now(TZ)).total_seconds()))
        try:
            publish_one()
        except Exception:
            log.exception("Ошибка рабочего цикла")


def main():
    parser = argparse.ArgumentParser(description="Надёжная публикация постов в Telegram")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--recover", action="store_true", help="проверить зависшие публикации")
    args = parser.parse_args()
    if not args.dry_run and not args.recover and (not BOT_TOKEN or not CHANNEL_ID):
        parser.error("Задайте BOT_TOKEN и CHANNEL_ID в переменных окружения")
    if args.check:
        check()
        return
    ensure_columns()
    if args.recover:
        recover_stale_claims()
    elif args.dry_run:
        preview_next()
    elif args.once:
        publish_one()
    else:
        run_forever()


if __name__ == "__main__":
    main()
