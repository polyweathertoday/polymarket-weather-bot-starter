"""Offline tests for the market-rule helpers (stdlib only: python3 -m unittest)."""
import math
import sys
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import bot  # noqa: E402


class SettledValue(unittest.TestCase):
    # Examples quoted from the Polymarket event rules.
    def test_fahrenheit(self):
        self.assertEqual(bot.settled_value(18.3, "F"), 65)  # 64.94
        self.assertEqual(bot.settled_value(17.8, "F"), 64)  # 64.04
        self.assertEqual(bot.settled_value(19.0, "F"), 66)  # 66.2
        self.assertEqual(bot.settled_value(-22.5, "F"), -8)  # exactly -8.5 rounds up

    def test_celsius(self):
        self.assertEqual(bot.settled_value(13.9, "C"), 14)
        self.assertEqual(bot.settled_value(17.4, "C"), 17)
        self.assertEqual(bot.settled_value(16.5, "C"), 17)
        self.assertEqual(bot.settled_value(-1.7, "C"), -2)
        self.assertEqual(bot.settled_value(-8.5, "C"), -8)


class ParseBucket(unittest.TestCase):
    def test_labels(self):
        self.assertEqual(bot.parse_bucket("53°F or below"), (-math.inf, 53))
        self.assertEqual(bot.parse_bucket("54-55°F"), (54, 55))
        self.assertEqual(bot.parse_bucket("72°F or higher"), (72, math.inf))
        self.assertEqual(bot.parse_bucket("7°C"), (7, 7))
        self.assertEqual(bot.parse_bucket("-1°C or below"), (-math.inf, -1))
        self.assertEqual(bot.parse_bucket("-3--2°C"), (-3, -2))
        self.assertIsNone(bot.parse_bucket("something else"))

    def test_slug(self):
        self.assertEqual(bot.event_slug(bot.CITIES["nyc"], date(2026, 12, 14)), "highest-temperature-in-nyc-on-december-14-2026")


def _bucket(label):
    lo, hi = bot.parse_bucket(label)
    return bot.Bucket(label, lo, hi, "yes-" + label, "no-" + label, True)


class LockedBuckets(unittest.TestCase):
    buckets = [_bucket(x) for x in ["53°F or below", "54-55°F", "56-57°F", "58-59°F", "60°F or higher"]]

    def test_dead_and_won(self):
        # 15.6 °C = 60.08 °F → settles 60 °F
        sigs = bot.find_locked_buckets(bot.CITIES["nyc"], self.buckets, 15.6, margin=0)
        got = {(s.bucket.label, s.action) for s in sigs}
        self.assertEqual(got, {("53°F or below", "BUY_NO"), ("54-55°F", "BUY_NO"), ("56-57°F", "BUY_NO"),
                               ("58-59°F", "BUY_NO"), ("60°F or higher", "BUY_YES")})

    def test_margin(self):
        sigs = bot.find_locked_buckets(bot.CITIES["nyc"], self.buckets, 15.6, margin=1)
        got = {(s.bucket.label, s.action) for s in sigs}
        self.assertEqual(got, {("53°F or below", "BUY_NO"), ("54-55°F", "BUY_NO"), ("56-57°F", "BUY_NO")})

    def test_price(self):
        sig = bot.find_locked_buckets(bot.CITIES["nyc"], self.buckets, 15.6, margin=1)[0]
        book = SimpleNamespace(
            asks=[SimpleNamespace(price="0.97", size="40"), SimpleNamespace(price="0.95", size="10")],
            tick_size="0.01", min_order_size="5",
        )
        self.assertTrue(bot.price_signal(sig, book, 0.02))
        self.assertEqual((sig.ask, sig.ask_size, sig.edge), (0.95, 10.0, 0.05))
        self.assertFalse(bot.price_signal(sig, book, 0.10))


class Errors(unittest.TestCase):
    def test_messages_point_to_developers(self):
        for status, body in [(401, {"error": "invalid_api_key"}), (402, {"error": "no_active_api_plan"}),
                             (403, {"error": "ip_not_allowed", "detail": "203.0.113.7"}), (429, {"error": "rate_limited"})]:
            e = bot.describe_polyweather_error(status, body, {"retry-after": "12"})
            self.assertIn(bot.DEVELOPERS_URL, str(e))
        self.assertTrue(bot.describe_polyweather_error(401, {}, {}).fatal)
        self.assertEqual(bot.describe_polyweather_error(429, {}, {"retry-after": "12"}).retry_after, 12)
        self.assertFalse(bot.describe_polyweather_error(403, {"error": "plan_upgrade_required"}, {}).fatal)


class Window(unittest.TestCase):
    def test_trend(self):
        w = {"points": [{"mean": 12.4}, {"mean": 12.1}, {"mean": None}, {"mean": 11.8}]}
        self.assertEqual(bot.runway_trend(w), (12.4, 0.6))
        self.assertEqual(bot.runway_trend({"points": []}), (None, None))


if __name__ == "__main__":
    unittest.main()
