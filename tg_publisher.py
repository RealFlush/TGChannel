#!/usr/bin/env python3
"""Публикует готовые посты из facts.sqlite в Telegram-канал через Bot API.

Работает в паре с main_tg_v2.py: берёт самый старый пост со статусом
'draft_local', отправляет карточку с подписью и помечает пост как 'posted'.

Переменные окружения:
  BOT_TOKEN   токен от @BotFather (обязательно)
  CHANNEL_ID  "@my_channel" для публичного канала или "-100..." для приватного (обязательно)
  DB_PATH     путь к facts.sqlite (по умолчанию facts.sqlite, та же база, что у генератора)
  POST_TIMES  время публикаций по Москве, через запятую (по умолчанию 09:00,13:00,19:00)
  TZ_NAME     часовой пояс (по умолчанию Europe/Moscow)

Запуск:
  python tg_publisher.py --check            # проверить токен и права бота в канале
  python tg_publisher.py --once --dry-run   # показать, что уйдёт, ничего не отправляя
  python tg_publisher.py --once             # опубликовать один пост и выйти (для cron / Планировщика)
  python tg_publisher.py                    # работать постоянно по расписанию POST_TIMES
"""
import argparse
import html
import logging
import os
import sqlite3
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
import random

import httpx

BOT_TOKEN = os.getenv("BOT_TOKEN", "9149752066:AAFygXOMSeLPntMgPeIZX4IW-GVfH3nlsbs")
CHANNEL_ID = os.getenv("CHANNEL_ID", "@weird_wiki_moments")
DB_PATH = Path(os.getenv("DB_PATH", "facts.sqlite"))
POST_TIMES = [
    t.strip()
    for t in os.getenv(
        "POST_TIMES",
        "00:00-00:20,00:30-00:50,01:00-01:20,01:30-01:50,02:00-02:20,02:30-02:50,03:00-03:20,03:30-03:50,04:00-04:20,04:30-04:50,05:00-05:20,05:30-05:50,06:00-06:20,06:30-06:50,07:00-07:20,07:30-07:50,08:00-08:20,08:30-08:50,09:00-09:20,09:30-09:50,10:00-10:20,10:30-10:50,11:00-11:20,11:30-11:50,12:00-12:20,12:30-12:50,13:00-13:20,13:30-13:50,14:00-14:20,14:30-14:50,15:00-15:20,15:30-15:50,16:00-16:20,16:30-16:50,17:00-17:20,17:30-17:50,18:00-18:20,18:30-18:50,19:00-19:20,19:30-19:50,20:00-20:20,20:30-20:50,21:00-21:20,21:30-21:50,22:00-22:20,22:30-22:50,23:00-23:20,23:30-23:50",
    ).split(",")
    if t.strip()
]
POST_MODE = os.getenv("POST_MODE", "jitter_30m").strip()
JITTER_MINUTES = int(os.getenv("JITTER_MINUTES", "10"))
TZ = ZoneInfo(os.getenv("TZ_NAME", "Europe/Moscow"))

API = "https://api.telegram.org/bot{token}/{method}"
CAPTION_LIMIT = 1024  # лимит Telegram на подпись к фото

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("publisher")


# ---------------------------------------------------------------- Telegram API

def api(method: str, *, data: dict | None = None, files: dict | None = None, retries: int = 3):
    url = API.format(token=BOT_TOKEN, method=method)
    with httpx.Client(timeout=60.0) as client:
        for _ in range(retries):
            resp = client.post(url, data=data, files=files)
            body = resp.json() if resp.content else {}
            if body.get("ok"):
                return body["result"]
            if resp.status_code == 429:  # слишком много запросов: Telegram сам подсказывает паузу
                wait = body.get("parameters", {}).get("retry_after", 10)
                log.warning("Лимит Telegram, жду %s с", wait)
                time.sleep(wait)
                continue
            raise RuntimeError(f"{method}: HTTP {resp.status_code}, {body.get('description', resp.text)}")
    raise RuntimeError(f"{method}: превышено число попыток")


# ---------------------------------------------------------------- база

def ensure_columns():
    """Добавляет колонки для отметки публикации, если их ещё нет."""
    with sqlite3.connect(DB_PATH) as conn:
        for ddl in ("published_at TEXT", "tg_message_id INTEGER"):
            try:
                conn.execute(f"ALTER TABLE posts ADD COLUMN {ddl}")
            except sqlite3.OperationalError:
                pass  # колонка уже есть


def next_draft():
    with sqlite3.connect(DB_PATH) as conn:
        return conn.execute(
            "SELECT id, title, body, image_path FROM posts "
            "WHERE status = 'draft_local' ORDER BY id LIMIT 1"
        ).fetchone()


# ---------------------------------------------------------------- публикация

def build_caption(title: str, body: str) -> tuple[str, str | None]:
    """Подпись к фото. Если текст не влезает в лимит, он уходит отдельным сообщением."""
    head = f"<b>{html.escape(title)}</b>"
    full = f"{head}\n\n{html.escape(body)}"
    if len(full) <= CAPTION_LIMIT:
        return full, None
    return head, html.escape(body)


def publish_one(dry_run: bool = False) -> bool:
    row = next_draft()
    if not row:
        log.info("Готовых постов нет")
        return False

    post_id, title, body, image_path = row
    img = Path(image_path)
    if not img.is_file():
        # путь в базе относительный: запускайте скрипт из той же папки, что и генератор
        log.error("Картинка не найдена: %s (пост #%s пропущен, статус не меняю)", img, post_id)
        return False

    caption, extra_text = build_caption(title, body)
    if dry_run:
        log.info("[dry-run] пост #%s: фото %s, подпись %d симв.", post_id, img, len(caption))
        print(caption)
        if extra_text:
            print("--- отдельным сообщением ---\n" + extra_text)
        return True

    with img.open("rb") as f:
        msg = api(
            "sendPhoto",
            data={"chat_id": CHANNEL_ID, "caption": caption, "parse_mode": "HTML"},
            files={"photo": (img.name, f, "image/jpeg")},
        )
    if extra_text:
        api("sendMessage", data={"chat_id": CHANNEL_ID, "text": extra_text, "parse_mode": "HTML"})

    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE posts SET status = 'posted', published_at = ?, tg_message_id = ? WHERE id = ?",
            (datetime.now(TZ).isoformat(), msg["message_id"], post_id),
        )
    log.info("Опубликован пост #%s (message_id %s): %s", post_id, msg["message_id"], title)
    return True


# ---------------------------------------------------------------- проверка и расписание

def check():
    me = api("getMe")
    log.info("Бот: @%s (id %s)", me["username"], me["id"])
    chat = api("getChat", data={"chat_id": CHANNEL_ID})
    log.info("Канал: %s (%s)", chat.get("title"), chat.get("type"))
    member = api("getChatMember", data={"chat_id": CHANNEL_ID, "user_id": me["id"]})
    status = member.get("status")
    can_post = member.get("can_post_messages", False)
    if status == "administrator" and can_post:
        log.info("Всё готово: бот администратор и может публиковать сообщения")
    else:
        log.error("Бот не может публиковать: статус=%s, can_post_messages=%s", status, can_post)
        sys.exit(1)


def next_run(now: datetime) -> datetime:
    if POST_MODE == "every_30m":
        # Ровно каждые 30 минут (в :00 и :30)
        minute_block = (now.minute // 30 + 1) * 30
        candidate = now.replace(minute=0, second=0, microsecond=0) + timedelta(minutes=minute_block)
        return candidate

    if POST_MODE == "jitter_30m":
        # Базовый слот каждые 30 минут + случайный сдвиг, но не в прошлом
        for step in range(1, 5):
            minute_block = (now.minute // 30 + step) * 30
            base_slot = now.replace(minute=0, second=0, microsecond=0) + timedelta(minutes=minute_block)
            jitter = random.randint(-JITTER_MINUTES, JITTER_MINUTES)
            candidate = base_slot + timedelta(minutes=jitter, seconds=random.randint(0, 59))
            if candidate > now + timedelta(seconds=10):
                return candidate

    # По умолчанию — старый режим по POST_TIMES
    candidates = []
    for t in POST_TIMES:
        h, m = map(int, t.split(":"))
        dt = now.replace(hour=h, minute=m, second=0, microsecond=0)
        if dt <= now:
            dt += timedelta(days=1)
        candidates.append(dt)
    return min(candidates)


def run_forever():
    while True:
        nxt = next_run(datetime.now(TZ))
        log.info("Следующая публикация: %s", nxt.strftime("%Y-%m-%d %H:%M %Z"))
        time.sleep(max(1.0, (nxt - datetime.now(TZ)).total_seconds()))
        try:
            publish_one()
        except Exception:
            log.exception("Ошибка публикации, попробую в следующий слот")


def main():
    p = argparse.ArgumentParser(description="Автопубликация постов в Telegram-канал")
    p.add_argument("--check", action="store_true", help="проверить токен и права бота")
    p.add_argument("--once", action="store_true", help="опубликовать один пост и выйти")
    p.add_argument("--dry-run", action="store_true", help="не отправлять, только показать")
    args = p.parse_args()

    if not args.dry_run and not args.check and (not BOT_TOKEN or not CHANNEL_ID):
        sys.exit("Задайте BOT_TOKEN и CHANNEL_ID в переменных окружения.")
    if not DB_PATH.is_file():
        sys.exit(f"Не найдена база {DB_PATH}. Сначала запустите main_tg_v2.py или укажите DB_PATH.")
    ensure_columns()

    if args.check:
        check()
    elif args.once or args.dry_run:
        publish_one(dry_run=args.dry_run)
    else:
        log.info("Режим расписания, слоты: %s (%s)", ", ".join(POST_TIMES), TZ.key)
        run_forever()


if __name__ == "__main__":
    main()
