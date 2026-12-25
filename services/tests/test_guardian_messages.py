"""Tests for the bilingual alert texts."""

import unittest

from services.guardian import messages as m
from services.guardian import risk as r

OWNER = "0x" + "ab" * 20
ALERTS = [getattr(r, n) for n in dir(r) if n.startswith("ALERT_")]
LEVELS = [r.LEVEL_NO_DEBT, r.LEVEL_SAFE, r.LEVEL_WATCH, r.LEVEL_DANGER, r.LEVEL_CRITICAL, r.LEVEL_LIQUIDATABLE, r.LEVEL_UNKNOWN]


def text(alert, level, lang, distance=820):
    d = None if level in (r.LEVEL_NO_DEBT, r.LEVEL_UNKNOWN) else distance
    return m.render(alert, r.Assessment(level, d, None), "Aave V3", OWNER, 1_766_620_800, lang)


class TestMessages(unittest.TestCase):
    def test_every_alert_and_level_renders_in_both_languages(self):
        for lang in m.LANGUAGES:
            for alert in ALERTS:
                for level in LEVELS:
                    body = text(alert, level, lang)
                    self.assertIn("0xabab…abab", body)
                    self.assertIn("2025-12-25 00:00 UTC", body)
                    self.assertIn(m.TEXT[lang]["note"], body)
                    self.assertNotIn("{", body)
                    self.assertNotIn("None", body)

    def test_no_message_claims_safety(self):
        for lang, word in (("ar", "آمن"), ("en", "safe")):
            for alert in ALERTS:
                for level in LEVELS:
                    self.assertNotIn(word, text(alert, level, lang).lower())

    def test_numbers(self):
        self.assertIn("8.20%", text(r.ALERT_ESCALATED, r.LEVEL_DANGER, "ar"))
        self.assertIn("8.20%", text(r.ALERT_ESCALATED, r.LEVEL_DANGER, "en"))
        self.assertIn("can liquidate this position now", text(r.ALERT_ESCALATED, r.LEVEL_LIQUIDATABLE, "en", 0))
        self.assertNotIn("%", text(r.ALERT_DATA_UNAVAILABLE, r.LEVEL_UNKNOWN, "en"))

    def test_both_languages_in_one_message(self):
        body = m.render_both(r.ALERT_REMINDER, r.Assessment(r.LEVEL_CRITICAL, 120, None), "Aave V3", OWNER, None)
        self.assertLess(body.index("تذكير يومي"), body.index("Daily reminder"))

    def test_unknown_language(self):
        with self.assertRaises(ValueError):
            text(r.ALERT_REMINDER, r.LEVEL_DANGER, "fr")


if __name__ == "__main__":
    unittest.main()
