#!/usr/bin/env python3
"""Полный автоматический цикл: RSS-сбор -> SQLite -> публикация в Telegram."""
from __future__ import annotations

import argparse
import logging
import os
import time
from datetime import datetime, timedelta
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

db_path = Path(os.getenv("DB_PATH", "facts.sqlite")).expanduser()
if not db_path.is_absolute():
    db_path = BASE_DIR / db_path
os.environ["DB_PATH"] = str(db_path.resolve())

import news_pipeline
import tg_publisher

LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO")
COLLECT_INTERVAL = max(1, int(os.getenv("COLLECT_INTERVAL_MINUTES", "15"))) * 60
FEED_LIMIT = max(1, int(os.getenv("FEED_LIMIT", "20")))
POLL_SECONDS = max(5, int(os.getenv("POLL_SECONDS", "15")))

logging.basicConfig(level=LOG_LEVEL, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("run_bot")


def initialize() -> None:
    news_pipeline.init_db()
    tg_publisher.ensure_columns()
    tg_publisher.recover_stale_claims()


def run_once(collect: bool = True, publish: bool = True) -> None:
    initialize()
    if collect:
        news_pipeline.collect_once(FEED_LIMIT)
    if publish:
        tg_publisher.publish_one()


def run_forever() -> None:
    initialize()
    tg_publisher.check()
    now = datetime.now(tg_publisher.TZ)
    next_collect = now
    next_publish = tg_publisher.next_run(now)
    log.info("Автоматический режим запущен. Сбор RSS: каждые %s мин.", COLLECT_INTERVAL // 60)
    while True:
        now = datetime.now(tg_publisher.TZ)
        if now >= next_collect:
            try:
                news_pipeline.collect_once(FEED_LIMIT)
            except Exception:
                log.exception("Ошибка сбора RSS")
            next_collect = datetime.now(tg_publisher.TZ) + timedelta(seconds=COLLECT_INTERVAL)

        if now >= next_publish:
            try:
                tg_publisher.publish_one()
            except Exception:
                log.exception("Ошибка публикации")
            next_publish = tg_publisher.next_run(datetime.now(tg_publisher.TZ))

        time.sleep(POLL_SECONDS)


def main() -> None:
    parser = argparse.ArgumentParser(description="Полная автоматизация новостного Telegram-канала")
    parser.add_argument("--once", action="store_true", help="собрать RSS и опубликовать один пост")
    parser.add_argument("--collect-only", action="store_true", help="только собрать RSS")
    parser.add_argument("--dry-run", action="store_true", help="показать следующий пост без отправки")
    parser.add_argument("--check", action="store_true", help="проверить настройки, БД и права бота")
    args = parser.parse_args()

    initialize()
    if args.check:
        tg_publisher.check()
        log.info("Проверка завершена. База: %s", db_path)
    elif args.dry_run:
        tg_publisher.preview_next()
    elif args.collect_only:
        news_pipeline.collect_once(FEED_LIMIT)
    elif args.once:
        news_pipeline.collect_once(FEED_LIMIT)
        tg_publisher.publish_one()
    else:
        run_forever()


if __name__ == "__main__":
    main()
