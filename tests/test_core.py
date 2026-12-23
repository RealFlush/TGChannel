import unittest
import sqlite3
import tempfile
from pathlib import Path
import tg_publisher
from datetime import datetime
from zoneinfo import ZoneInfo

from news_pipeline import classify, content_hash, extractive_summary, inspect_feed_response, normalize_text
from tg_publisher import build_caption, next_run, source_keyboard


class NewsPipelineTests(unittest.TestCase):
    def test_normalize_text(self):
        self.assertEqual(normalize_text("Ёжик, <b>ТЕСТ</b>!"), "ежик тест")

    def test_hash_stable(self):
        self.assertEqual(content_hash("Заголовок", "https://example.com/a/"),
                         content_hash("Заголовок", "https://example.com/a"))

    def test_classification(self):
        self.assertEqual(classify("Новый смартфон", "Технологии и смартфоны"), "Технологии")

    def test_feed_health_accepts_valid_rss(self):
        xml = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>Example</title>
        <item><title>Story</title><link>https://example.com/story</link></item>
        </channel></rss>"""
        ok, title, count, reason = inspect_feed_response("https://example.com/rss", 200, xml)
        self.assertTrue(ok)
        self.assertEqual(title, "Example")
        self.assertEqual(count, 1)
        self.assertEqual(reason, "")

    def test_feed_health_rejects_http_error_and_empty_feed(self):
        ok, _, count, reason = inspect_feed_response("https://example.com/rss", 503, b"")
        self.assertFalse(ok)
        self.assertEqual(count, 0)
        self.assertIn("HTTP 503", reason)
        ok, _, count, reason = inspect_feed_response(
            "https://example.com/rss", 200, b"<rss><channel><title>Empty</title></channel></rss>"
        )
        self.assertFalse(ok)
        self.assertEqual(count, 0)
        self.assertTrue(reason)

    def test_summary_uses_source_sentences(self):
        source = (
            "Учёные представили результаты нового исследования в области биологии. "
            "Команда исследователей изучала поведение животных в естественной среде. "
            "Полученные данные помогут лучше понять механизмы адаптации организмов. "
        ) * 4
        summary = extractive_summary(source)
        self.assertTrue(summary)
        self.assertLessEqual(len(summary), 650)
        self.assertIn(summary.split(".")[0], source)


class PublisherTests(unittest.TestCase):
    def test_caption_is_html_escaped_and_limited(self):
        caption = build_caption("<Новости>", "A & B " * 500, "Наука")
        self.assertIn("&lt;Новости&gt;", caption)
        self.assertLessEqual(len(caption), 1024)

    def test_source_keyboard_only_http(self):
        self.assertIn("Читать полностью", source_keyboard("https://example.com"))
        self.assertIsNone(source_keyboard("javascript:alert(1)"))

    def test_queue_claim_is_atomic_and_only_claims_once(self):
        old_db = tg_publisher.DB_PATH
        with tempfile.TemporaryDirectory() as folder:
            db_path = Path(folder) / "test.sqlite"
            with sqlite3.connect(db_path) as conn:
                conn.execute("""CREATE TABLE posts (
                    id INTEGER PRIMARY KEY, title TEXT NOT NULL, body TEXT NOT NULL,
                    image_path TEXT NOT NULL DEFAULT '', status TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )""")
                conn.execute(
                    "INSERT INTO posts(title, body, image_path, status, created_at) VALUES (?, ?, ?, ?, ?)",
                    ("Тест", "Текст новости", "", "draft_local", "2026-12-23T00:00:00+00:00"),
                )
            try:
                tg_publisher.DB_PATH = db_path
                tg_publisher.ensure_columns()
                first = tg_publisher.claim_next_post()
                second = tg_publisher.claim_next_post()
                self.assertEqual(first["title"], "Тест")
                self.assertIsNone(second)
            finally:
                tg_publisher.DB_PATH = old_db

    def test_next_run_every_30_minutes(self):
        now = datetime(2026, 12, 23, 10, 10, tzinfo=ZoneInfo("Europe/Riga"))
        old_mode = tg_publisher.POST_MODE
        try:
            tg_publisher.POST_MODE = "every_30m"
            self.assertEqual(next_run(now).strftime("%H:%M"), "10:30")
        finally:
            tg_publisher.POST_MODE = old_mode


if __name__ == "__main__":
    unittest.main()
