"""Offline tests (stdlib only): python3 -m unittest discover -s tests"""
import contextlib
import io
import math
import sys
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import bot  # noqa: E402

NOW = datetime(2026, 12, 14, 15, 0, tzinfo=timezone.utc)  # 10:00 in New York, 15:00 in London


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def bucket(label, bid=None, ask=None):
    lo, hi = bot.parse_bucket(label)
    return bot.Bucket(label, lo, hi, "yes:" + label, "no:" + label, True, bid, ask)


def public_payload(temps, high_c, wethr_first=True):
    """/api/pub/{icao}-shaped payload; temps newest first, one METAR per hour."""
    metars = []
    if wethr_first:
        metars.append({"_at": iso(NOW), "temperature_c": 30.0, "raw_ob": None, "source": "wethr"})
    for i, t in enumerate(temps):
        tg = f"T{'1' if t < 0 else '0'}{abs(round(t * 10)):03d}0011"
        at = NOW - timedelta(minutes=9) - timedelta(hours=i)
        metars.append({"_at": iso(at), "temperature_c": round(t), "raw_ob": f"KLGA {at:%d%H%M}Z 31012KT 10SM FEW250 RMK AO2 {tg}", "source": "awc"})
    return {
        "metars": metars,
        "daily_high": {"temperature_c": high_c, "_at": iso(NOW - timedelta(minutes=9))},
        "runway_minutes": [{"_at": iso(NOW - timedelta(minutes=2)), "locked": True},
                           {"_at": iso(NOW - timedelta(minutes=11)), "ends": {"04": 7.0, "22": 7.4}}],
        "locked_window_minutes": 10,
    }


class Rules(unittest.TestCase):
    # Examples quoted from the Polymarket event rules.
    def test_settled_value(self):
        for c, unit, want in [(18.3, "F", 65), (17.8, "F", 64), (19.0, "F", 66), (-22.5, "F", -8),
                              (13.9, "C", 14), (17.4, "C", 17), (16.5, "C", 17), (-1.7, "C", -2), (-8.5, "C", -8)]:
            self.assertEqual(bot.settled_value(c, unit), want, (c, unit))

    def test_parse_bucket(self):
        self.assertEqual(bot.parse_bucket("53°F or below"), (-math.inf, 53))
        self.assertEqual(bot.parse_bucket("54-55°F"), (54, 55))
        self.assertEqual(bot.parse_bucket("72°F or higher"), (72, math.inf))
        self.assertEqual(bot.parse_bucket("7°C"), (7, 7))
        self.assertEqual(bot.parse_bucket("-3--2°C"), (-3, -2))
        self.assertIsNone(bot.parse_bucket("something else"))

    def test_slug_and_tgroup(self):
        self.assertEqual(bot.event_slug(bot.CITIES["nyc"], date(2026, 12, 14)), "highest-temperature-in-nyc-on-december-14-2026")
        self.assertEqual(bot.tgroup_c("KLGA 140751Z ... RMK AO2 T01390133"), 13.9)
        self.assertEqual(bot.tgroup_c("... T10171022"), -1.7)
        self.assertIsNone(bot.tgroup_c("KLGA 140751Z 03/01 A3012"))


class Observations(unittest.TestCase):
    def test_public(self):
        o = bot.observation_from_public("KLGA", public_payload([7.2, 6.1, 5.0, 4.4], 7.2))
        self.assertEqual(o.current_c, 7.2)  # the wethr copy (30.0) is ignored
        self.assertEqual(o.current_src, "METAR T-group")
        self.assertAlmostEqual(o.trend_c_per_h, (7.2 - 4.4) / 3, places=3)  # 3 h of METARs
        self.assertEqual((o.runway_c, o.runway_delay_min), (7.2, 10))  # locked tail skipped

    def test_api(self):
        win = {"points": [{"at": iso(NOW - timedelta(minutes=i)), "mean": 8.0 - i * 0.02} for i in range(30)]}
        o = bot.observation_from_api("KLGA", {"daily_high_c": 8.0, "daily_high_at": iso(NOW), "metar_temp_c": 7.2}, win)
        self.assertEqual((o.current_c, o.current_src, o.runway_delay_min), (8.0, "runway sensors", 0))
        self.assertAlmostEqual(o.trend_c_per_h, 1.2, places=3)


class Model(unittest.TestCase):
    nyc = [bucket(x) for x in ["45°F or below", "46-47°F", "48-49°F", "50-51°F", "52-53°F", "54-55°F", "56°F or higher"]]

    def test_probabilities_sum_to_one(self):
        o = bot.observation_from_public("KLGA", public_payload([7.2, 6.1, 5.0], 7.2))
        p = bot.bracket_probabilities(bot.CITIES["nyc"], self.nyc, o, NOW)
        self.assertAlmostEqual(sum(p), 1.0, places=6)
        self.assertGreater(p[4], p[0])  # warming morning: mass above the current high

    def test_decided_brackets(self):
        # 15.6 °C = 60.08 °F → 60 °F: every bracket below is dead, "56°F or higher" has won.
        o = bot.observation_from_public("KLGA", public_payload([15.6], 15.6))
        p = bot.bracket_probabilities(bot.CITIES["nyc"], self.nyc, o, NOW)
        self.assertEqual(p[:-1], [0.0] * 6)
        self.assertAlmostEqual(p[-1], 1.0)
        locked = {(b.label, a) for b, a, _ in bot.find_locked_buckets(bot.CITIES["nyc"], self.nyc, 15.6, margin=1)}
        self.assertIn(("54-55°F", "BUY_NO"), locked)
        self.assertIn(("56°F or higher", "BUY_YES"), locked)

    def test_signals_and_book(self):
        city = bot.CITIES["london"]
        bs = [bucket("6°C or below", bid=0.10, ask=0.12), bucket("7°C", bid=0.01, ask=0.02), bucket("8°C"), bucket("9°C"), bucket("10°C or higher")]
        o = bot.observation_from_public("EGLC", public_payload([9.4], 9.4))
        sigs = bot.candidate_signals(city, bs, bot.bracket_probabilities(city, bs, o, NOW), o, margin=1, min_edge=0.05)
        got = {(s.bucket.label, s.action, s.locked) for s in sigs}
        self.assertIn(("6°C or below", "BUY_NO", True), got)  # NO ask = 1 - 0.10
        sig = next(s for s in sigs if s.bucket.label == "6°C or below")
        book = {"asks": [{"price": "0.93", "size": "40"}, {"price": "0.91", "size": "10"}], "tick_size": "0.01", "min_order_size": "5"}
        self.assertTrue(bot.confirm_with_book(sig, book, 0.05))
        self.assertEqual((sig.ask, sig.ask_size, sig.edge), (0.91, 10.0, 0.09))
        self.assertFalse(bot.confirm_with_book(sig, {"asks": [{"price": "0.97", "size": "9"}]}, 0.05))


class Errors(unittest.TestCase):
    def test_messages_point_to_developers(self):
        for status, body in [(401, {"error": "invalid_api_key"}), (401, {"error": "login_required"}), (402, {}),
                             (403, {"error": "ip_not_allowed", "detail": "203.0.113.7"}), (429, {})]:
            self.assertIn(bot.DEVELOPERS_URL, str(bot.describe_polyweather_error(status, body, {"retry-after": "12"})))
        self.assertTrue(bot.describe_polyweather_error(401, {}, {}).fatal)
        self.assertFalse(bot.describe_polyweather_error(401, {"error": "login_required"}, {}).fatal)
        self.assertEqual(bot.describe_polyweather_error(429, {}, {"retry-after": "12"}).retry_after, 12)
        self.assertTrue(bot.describe_polyweather_error(403, {}, {"x-vercel-mitigated": "deny"}).fatal)


class FakePolyWeather:
    """Stands in for bot.PolyWeather; records which endpoints were used."""

    def __init__(self, payloads):
        self.payloads, self.calls = payloads, []

    def public(self, icao):
        self.calls.append(f"/api/pub/{icao}")
        return self.payloads[icao]


class EndToEnd(unittest.TestCase):
    def test_free_mode_simulation(self):
        s = bot.Settings(api_key="", dry_run=True, cities=[bot.CITIES["nyc"], bot.CITIES["london"]])
        pw = FakePolyWeather({"KLGA": public_payload([7.2, 6.1, 5.0], 7.2), "EGLC": public_payload([9.4, 9.0], 9.4)})
        markets = {
            "highest-temperature-in-nyc-on-december-14-2026": [
                bucket("45°F or below", 0.02, 0.03), bucket("46-47°F", 0.08, 0.10), bucket("48-49°F", 0.15, 0.17),
                bucket("50-51°F", 0.25, 0.27), bucket("52-53°F", 0.08, 0.10), bucket("54-55°F", 0.10, 0.12),
                bucket("56°F or higher", 0.05, 0.07)],
            "highest-temperature-in-london-on-december-14-2026": [
                bucket("6°C or below", 0.10, 0.12), bucket("7°C", 0.01, 0.02), bucket("8°C", 0.02, 0.03),
                bucket("9°C", 0.50, 0.55), bucket("10°C or higher", 0.30, 0.35)],
        }

        def books(token):
            price = "0.10" if token.startswith("yes:") else "0.90"
            return {"asks": [{"price": price, "size": "100"}], "tick_size": "0.01", "min_order_size": "5"}

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            sigs = bot.run_once(s, pw, bot.Executor(s), {}, now=NOW, buckets_for=lambda slug: markets[slug], book_for=books)
        text = out.getvalue()
        self.assertEqual(pw.calls, ["/api/pub/KLGA", "/api/pub/EGLC"])  # one station per request, never /latest
        self.assertIn("FREE · paper", text)
        self.assertIn("METAR T-group", text)
        self.assertIn("10 min behind", text)
        self.assertIn("model  ", text)
        self.assertTrue(any(sg.bucket.label == "52-53°F" and sg.action == "BUY_YES" and not sg.locked for sg in sigs), text)
        self.assertTrue(any(sg.bucket.label == "6°C or below" and sg.action == "BUY_NO" and sg.locked for sg in sigs), text)
        self.assertIn("paper: would BUY", text)
        self.assertNotIn("ORDER sent", text)

    def test_settings_free_mode_never_trades(self):
        env = {"POLYWEATHER_API_KEY": "", "DRY_RUN": "false"}
        old = {k: bot.os.environ.get(k) for k in env}
        bot.os.environ.update(env)
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                s = bot.Settings.from_env()
        finally:
            for k, v in old.items():
                if v is None:
                    bot.os.environ.pop(k, None)
                else:
                    bot.os.environ[k] = v
        self.assertTrue(s.free and s.dry_run)


if __name__ == "__main__":
    unittest.main()
