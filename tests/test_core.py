import unittest
import tg_publisher
from datetime import datetime
from zoneinfo import ZoneInfo

from news_pipeline import classify, content_hash, extractive_summary, normalize_text
from tg_publisher import build_caption, next_run, source_keyboard


class NewsPipelineTests(unittest.TestCase):
    def test_normalize_text(self):
        self.assertEqual(normalize_text("Ёжик, <b>ТЕСТ</b>!"), "ежик тест")

    def test_hash_stable(self):
        self.assertEqual(content_hash("Заголовок", "https://example.com/a/"),
                         content_hash("Заголовок", "https://example.com/a"))

    def test_classification(self):
        self.assertEqual(classify("Новый смартфон", "Технологии и смартфоны"), "Технологии")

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
