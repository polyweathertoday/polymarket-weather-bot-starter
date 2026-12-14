#!/usr/bin/env python3
"""
polymarket-weather-bot-starter
==============================

Pairs PolyWeather's observed airport temperatures with Polymarket's daily
"Highest temperature in <city>" markets and flags buckets whose price
disagrees with what has already been observed.

    PolyWeather /api/open/v1/weather/latest      running daily high, every city
    PolyWeather /api/open/v1/weather/{icao}/window   minute-level runway sensors
    Polymarket Gamma API                         today's event and its buckets
    Polymarket CLOB (py-clob-client)             order books, and orders when live

The signal is deliberately simple and deterministic: a daily high can only go
up, so once the observed high (converted and rounded exactly as the market
rules say) is past a bucket's upper bound, that bucket cannot win. If the
market still prices it above ~0, that is a mispricing. Build your own model on
top of this; this file is a starting point, not a strategy.

DRY_RUN=true (the default) only prints signals. Nothing is ever signed or
sent unless DRY_RUN=false AND a Polymarket private key is configured.

Run:   python3 bot.py          (loop every POLL_SECONDS)
       python3 bot.py --once   (one pass, then exit)
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import ROUND_FLOOR, Decimal
from typing import Any, Optional
from zoneinfo import ZoneInfo

try:  # optional: read settings from a local .env file
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

POLYWEATHER_API = "https://www.polyweather.today/api/open/v1"
DEVELOPERS_URL = "https://www.polyweather.today/developers"
GAMMA_API = "https://gamma-api.polymarket.com"
CLOB_HOST = "https://clob.polymarket.com"
POLYGON_CHAIN_ID = 137
USER_AGENT = "polymarket-weather-bot-starter/0.1"


# ── Cities ──────────────────────────────────────────────────────────────────
# key = the city part of Polymarket's event slug
#       "highest-temperature-in-{key}-on-{month}-{day}-{year}"
# icao = the station named in that market's resolution rules. Always re-read
#        the rules of the market you trade: stations and rules can change.
@dataclass(frozen=True)
class City:
    key: str
    icao: str
    unit: str  # "F" or "C": the unit the buckets are written in
    tz: str  # the station's local time zone (the market's calendar day)


CITIES: dict[str, City] = {
    c.key: c
    for c in [
        City("nyc", "KLGA", "F", "America/New_York"),
        City("chicago", "KORD", "F", "America/Chicago"),
        City("miami", "KMIA", "F", "America/New_York"),
        City("atlanta", "KATL", "F", "America/New_York"),
        City("dallas", "KDAL", "F", "America/Chicago"),
        City("seattle", "KSEA", "F", "America/Los_Angeles"),
        City("london", "EGLC", "C", "Europe/London"),
        City("toronto", "CYYZ", "C", "America/Toronto"),
        City("paris", "LFPB", "C", "Europe/Paris"),
        City("seoul", "RKSI", "C", "Asia/Seoul"),
        City("tokyo", "RJTT", "C", "Asia/Tokyo"),
    ]
}


# ── Settings ────────────────────────────────────────────────────────────────
def _env_bool(name: str, default: bool) -> bool:
    v = os.environ.get(name)
    if v is None or v.strip() == "":
        return default
    return v.strip().lower() not in ("false", "0", "no", "off")


def _env_num(name: str, default: float) -> float:
    v = os.environ.get(name, "").strip()
    try:
        return float(v) if v else default
    except ValueError:
        sys.exit(f"Setting {name}={v!r} is not a number.")


@dataclass
class Settings:
    api_key: str
    dry_run: bool
    cities: list[City]
    poll_seconds: float
    min_edge: float
    safety_margin: int
    max_order_usd: float
    private_key: str
    funder: str
    signature_type: int

    @classmethod
    def from_env(cls) -> "Settings":
        api_key = os.environ.get("POLYWEATHER_API_KEY", "").strip()
        if not api_key:
            sys.exit(
                "POLYWEATHER_API_KEY is not set.\n"
                f"Get an API key at {DEVELOPERS_URL}, then put it in .env (see .env.example)."
            )
        names = [n.strip().lower() for n in os.environ.get("CITIES", "nyc,chicago,miami,london").split(",") if n.strip()]
        unknown = [n for n in names if n not in CITIES]
        if unknown:
            sys.exit(f"Unknown CITIES entries: {', '.join(unknown)}. Known: {', '.join(CITIES)}")
        return cls(
            api_key=api_key,
            dry_run=_env_bool("DRY_RUN", True),
            cities=[CITIES[n] for n in names],
            # PolyWeather data updates about once a minute; polling faster gains nothing.
            poll_seconds=max(30.0, _env_num("POLL_SECONDS", 60)),
            min_edge=_env_num("MIN_EDGE", 0.02),
            safety_margin=int(_env_num("SAFETY_MARGIN", 1)),
            max_order_usd=_env_num("MAX_ORDER_USD", 5),
            private_key=os.environ.get("POLYMARKET_PRIVATE_KEY", "").strip(),
            funder=os.environ.get("POLYMARKET_FUNDER", "").strip(),
            signature_type=int(_env_num("POLYMARKET_SIGNATURE_TYPE", 0)),
        )


# ── HTTP ────────────────────────────────────────────────────────────────────
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirects so the API key is only ever sent to the URL we built."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


_opener = urllib.request.build_opener(_NoRedirect)


class PolyWeatherError(Exception):
    def __init__(self, message: str, status: Optional[int] = None, code: str = "", fatal: bool = False, retry_after: float = 0):
        super().__init__(message)
        self.status = status
        self.code = code
        self.fatal = fatal  # no point retrying: fix the key / plan / IP first
        self.retry_after = retry_after


def _http_json(url: str, headers: dict[str, str], timeout: float = 15) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json", **headers})
    with _opener.open(req, timeout=timeout) as r:
        return json.load(r)


def describe_polyweather_error(status: int, body: dict, headers: Any) -> PolyWeatherError:
    code = str(body.get("error") or "")
    detail = str(body.get("detail") or "")
    if status == 403 and headers.get("x-vercel-mitigated"):
        return PolyWeatherError(
            "PolyWeather's firewall blocked this request before it reached the API (HTTP 403). "
            f"Usually the network you call from (VPN, proxy, datacenter IP). Contact PolyWeather via {DEVELOPERS_URL}.",
            status, "firewall", fatal=True,
        )
    if status == 401:
        return PolyWeatherError(
            f"PolyWeather rejected POLYWEATHER_API_KEY (HTTP 401, {code or 'unauthorized'}). "
            f"Check the full pmw_live_… key, or create a new one at {DEVELOPERS_URL}.",
            status, code, fatal=True,
        )
    if status == 402:
        return PolyWeatherError(
            f"No active PolyWeather API plan on this key's account (HTTP 402). Renew or choose a plan at {DEVELOPERS_URL}.",
            status, code, fatal=True,
        )
    if status == 403 and code == "ip_not_allowed":
        return PolyWeatherError(
            f"This API key is bound to fixed IPs and this request came from {detail or 'an IP not on its list'} (HTTP 403). "
            f"Add that IP to the key at {DEVELOPERS_URL}.",
            status, code, fatal=True,
        )
    if status == 403 and code == "key_has_no_bound_ip":
        return PolyWeatherError(
            f"This API key has no bound IP yet (HTTP 403). Add this machine's public IP to the key at {DEVELOPERS_URL}.",
            status, code, fatal=True,
        )
    if status == 403 and code == "plan_upgrade_required":
        return PolyWeatherError(f"{detail or 'This endpoint requires API Pro'} (HTTP 403). Upgrade at {DEVELOPERS_URL}.", status, code)
    if status == 429:
        try:
            retry = float(headers.get("retry-after") or 60)
        except ValueError:
            retry = 60
        return PolyWeatherError(
            f"PolyWeather rate limit reached (HTTP 429, {body.get('scope') or 'per-minute'}); pausing {retry:.0f} s. "
            f"Plan limits are listed at {DEVELOPERS_URL}.",
            status, code or "rate_limited", retry_after=retry,
        )
    return PolyWeatherError(f"PolyWeather request failed (HTTP {status}{', ' + code if code else ''}).", status, code)


class PolyWeather:
    """Minimal client for https://www.polyweather.today/api/open/v1 (see /openapi.json)."""

    def __init__(self, api_key: str):
        self._auth = {"Authorization": f"Bearer {api_key}"}

    def _get(self, path: str, params: Optional[dict] = None) -> dict:
        url = POLYWEATHER_API + path + ("?" + urllib.parse.urlencode(params) if params else "")
        try:
            return _http_json(url, self._auth)
        except urllib.error.HTTPError as e:
            try:
                body = json.loads(e.read().decode("utf-8") or "{}")
            except (ValueError, UnicodeDecodeError):
                body = {}
            raise describe_polyweather_error(e.code, body if isinstance(body, dict) else {}, e.headers) from None
        except (urllib.error.URLError, TimeoutError) as e:
            raise PolyWeatherError(f"Could not reach PolyWeather: {getattr(e, 'reason', e)}") from None

    def latest_all(self) -> dict:
        """Every city's latest in one call (API Pro)."""
        return self._get("/weather/latest")

    def latest(self, icao: str) -> dict:
        """One city's latest (every plan)."""
        return self._get(f"/weather/{icao}/latest")

    def window(self, icao: str, limit: int = 30) -> dict:
        """Minute-level runway-sensor readings, newest first (every plan)."""
        return self._get(f"/weather/{icao}/window", {"limit": limit})


# ── Market rules ────────────────────────────────────────────────────────────
def settled_value(high_c: float, unit: str) -> int:
    """Whole-degree value the market settles on, per the event rules:
    °F = °C × 9/5 + 32, then round to nearest with exact halves rounded UP
    (64.94 → 65, −8.5 → −8). Celsius markets round the °C value the same way.
    Decimal avoids binary floating-point surprises at the .5 boundary."""
    c = Decimal(str(high_c))
    v = c * 9 / 5 + 32 if unit == "F" else c
    return int((v + Decimal("0.5")).to_integral_value(rounding=ROUND_FLOOR))


_BELOW = re.compile(r"^(-?\d+)\s*°\s*[FC]\s+or\s+(?:below|lower|less)$", re.I)
_ABOVE = re.compile(r"^(-?\d+)\s*°\s*[FC]\s+or\s+(?:higher|above|more)$", re.I)
_RANGE = re.compile(r"^(-?\d+)\s*-\s*(-?\d+)\s*°\s*[FC]$", re.I)
_SINGLE = re.compile(r"^(-?\d+)\s*°\s*[FC]$", re.I)


def parse_bucket(label: str) -> Optional[tuple[float, float]]:
    """'53°F or below' → (-inf, 53); '54-55°F' → (54, 55); '7°C' → (7, 7); '72°F or higher' → (72, inf)."""
    s = label.strip()
    if m := _BELOW.match(s):
        return (-math.inf, int(m.group(1)))
    if m := _ABOVE.match(s):
        return (int(m.group(1)), math.inf)
    if m := _RANGE.match(s):
        return (int(m.group(1)), int(m.group(2)))
    if m := _SINGLE.match(s):
        return (int(m.group(1)), int(m.group(1)))
    return None


_MONTHS = ["january", "february", "march", "april", "may", "june", "july", "august",
           "september", "october", "november", "december"]


def event_slug(city: City, day: date) -> str:
    return f"highest-temperature-in-{city.key}-on-{_MONTHS[day.month - 1]}-{day.day}-{day.year}"


@dataclass
class Bucket:
    label: str
    lower: float
    upper: float
    yes_token: str
    no_token: str
    neg_risk: bool


def fetch_buckets(slug: str) -> list[Bucket]:
    """Today's event from the Gamma API, as tradable buckets."""
    data = _http_json(f"{GAMMA_API}/events?{urllib.parse.urlencode({'slug': slug})}", {})
    if not data:
        return []
    out = []
    for m in data[0].get("markets", []):
        if m.get("closed") or not m.get("active", True):
            continue
        rng = parse_bucket(m.get("groupItemTitle") or "")
        outcomes = json.loads(m.get("outcomes") or "[]")
        tokens = json.loads(m.get("clobTokenIds") or "[]")
        if not rng or len(outcomes) != 2 or len(tokens) != 2:
            continue
        yes_i = [o.lower() for o in outcomes].index("yes") if "yes" in [o.lower() for o in outcomes] else 0
        out.append(Bucket(m["groupItemTitle"], rng[0], rng[1], tokens[yes_i], tokens[1 - yes_i], bool(m.get("negRisk"))))
    return out


# ── Signals ─────────────────────────────────────────────────────────────────
@dataclass
class Signal:
    city: City
    bucket: Bucket
    action: str  # "BUY_NO" (bucket can no longer win) or "BUY_YES" (bucket already won)
    token_id: str
    reason: str
    ask: Optional[float] = None
    ask_size: float = 0.0
    edge: float = 0.0
    tick_size: str = "0.01"
    min_size: float = 5.0


def find_locked_buckets(city: City, buckets: list[Bucket], high_c: float, margin: int) -> list[Signal]:
    """Buckets the observed daily high has already decided.

    The high can only rise, so a bucket whose upper bound the settled high has
    passed can no longer win, and an open-ended "X or higher" bucket it has
    reached has already won. `margin` (whole degrees) keeps a buffer for METAR
    corrections and late reports: 0 = act right at the boundary."""
    v = settled_value(high_c, city.unit)
    out = []
    for b in buckets:
        if v > b.upper + margin:
            out.append(Signal(city, b, "BUY_NO", b.no_token, f"settled high {v}°{city.unit} > {b.label} upper bound"))
        elif math.isinf(b.upper) and v >= b.lower + margin:
            out.append(Signal(city, b, "BUY_YES", b.yes_token, f"settled high {v}°{city.unit} already in {b.label}"))
    return out


def price_signal(sig: Signal, book: Any, min_edge: float) -> bool:
    """Fill in the best ask from a py-clob-client OrderBookSummary; True if it is mispriced."""
    asks = [(float(a.price), float(a.size)) for a in (book.asks or [])]
    if not asks:
        return False
    sig.ask, sig.ask_size = min(asks)
    sig.ask_size = sum(s for p, s in asks if p == sig.ask)
    sig.edge = round(1.0 - sig.ask, 4)  # fair value of the locked side is 1.00
    sig.tick_size = str(book.tick_size or "0.01")
    sig.min_size = float(book.min_order_size or 5)
    return sig.edge >= min_edge


def runway_trend(window: dict) -> tuple[Optional[float], Optional[float]]:
    """(newest runway mean °C, change over the window in °C) from /window."""
    pts = [p for p in window.get("points", []) if isinstance(p.get("mean"), (int, float))]
    if not pts:
        return None, None
    return pts[0]["mean"], (round(pts[0]["mean"] - pts[-1]["mean"], 1) if len(pts) > 1 else None)


# ── Execution ───────────────────────────────────────────────────────────────
class Executor:
    def __init__(self, s: Settings):
        from py_clob_client.client import ClobClient  # imported here so --help works without it

        self.s = s
        self.traded: set[str] = set()
        self.reader = ClobClient(CLOB_HOST)  # Level 0: public order books only
        self.trader = None
        if not s.dry_run:
            if not s.private_key:
                sys.exit("DRY_RUN=false needs POLYMARKET_PRIVATE_KEY (and POLYMARKET_FUNDER for proxy wallets).")
            self.trader = ClobClient(
                CLOB_HOST,
                chain_id=POLYGON_CHAIN_ID,
                key=s.private_key,
                signature_type=s.signature_type,
                funder=s.funder or None,
            )
            self.trader.set_api_creds(self.trader.create_or_derive_api_creds())

    def book(self, token_id: str) -> Any:
        return self.reader.get_order_book(token_id)

    def execute(self, sig: Signal) -> None:
        if sig.token_id in self.traded or sig.ask is None:
            return
        size = math.floor(min(self.s.max_order_usd / sig.ask, sig.ask_size) * 100) / 100
        if size < sig.min_size:
            print(f"    skip: {size} shares at {sig.ask} is below the market minimum ({sig.min_size})")
            return
        if self.trader is None:
            print(f"    DRY_RUN: would BUY {size} @ {sig.ask} ({sig.action}, token …{sig.token_id[-8:]})")
            self.traded.add(sig.token_id)
            return
        from py_clob_client.clob_types import OrderArgs, PartialCreateOrderOptions
        from py_clob_client.order_builder.constants import BUY

        resp = self.trader.create_and_post_order(
            OrderArgs(token_id=sig.token_id, price=sig.ask, size=size, side=BUY),
            PartialCreateOrderOptions(tick_size=sig.tick_size, neg_risk=sig.bucket.neg_risk),
        )
        self.traded.add(sig.token_id)
        print(f"    ORDER sent: BUY {size} @ {sig.ask} → {resp}")


# ── Main loop ───────────────────────────────────────────────────────────────
def latest_by_icao(pw: PolyWeather, cities: list[City], state: dict) -> dict[str, dict]:
    """/weather/latest on API Pro; per-city /weather/{icao}/latest on Basic."""
    if not state.get("basic"):
        try:
            return {row["city"]: row for row in pw.latest_all().get("cities", [])}
        except PolyWeatherError as e:
            if e.code != "plan_upgrade_required":
                raise
            print("  /weather/latest needs API Pro; using per-city /weather/{icao}/latest instead.")
            state["basic"] = True
    return {c.icao: pw.latest(c.icao) for c in cities}


def run_once(s: Settings, pw: PolyWeather, ex: Executor, state: dict) -> None:
    now = datetime.now(timezone.utc)
    print(f"\n[{now:%Y-%m-%d %H:%M:%S}Z] scanning {len(s.cities)} cities ({'DRY_RUN' if s.dry_run else 'LIVE'})")
    latest = latest_by_icao(pw, s.cities, state)

    for city in s.cities:
        row = latest.get(city.icao)
        tz = ZoneInfo(city.tz)
        today = now.astimezone(tz).date()
        high_c = row.get("daily_high_c") if row else None
        high_at = row.get("daily_high_at") if row else None
        # The API's daily high is for the station's local calendar day; make
        # sure it is today's before comparing it with today's market.
        if high_c is None or not high_at or datetime.fromisoformat(high_at.replace("Z", "+00:00")).astimezone(tz).date() != today:
            print(f"  {city.icao:5} {city.key:8} no daily high yet for {today}")
            continue

        mean, delta = runway_trend(pw.window(city.icao, 30))
        trend = f" | runway {mean:.1f}°C ({delta:+.1f} over 30 readings)" if mean is not None and delta is not None else ""
        v = settled_value(high_c, city.unit)
        print(f"  {city.icao:5} {city.key:8} high {high_c:.1f}°C → settles {v}°{city.unit}{trend}")

        slug = event_slug(city, today)
        if slug not in state["events"]:
            try:
                state["events"][slug] = fetch_buckets(slug)
            except (urllib.error.URLError, ValueError) as e:
                print(f"    could not load Polymarket event {slug}: {e}")
                continue
        buckets = state["events"][slug]
        if not buckets:
            print(f"    no open Polymarket event {slug}")
            continue

        if mean is not None and settled_value(mean, city.unit) > v:
            print(f"    runway sensors already read {settled_value(mean, city.unit)}°{city.unit}: the next METAR may raise the high (watch only)")

        for sig in find_locked_buckets(city, buckets, high_c, s.safety_margin):
            try:
                book = ex.book(sig.token_id)
            except Exception as e:  # py-clob-client raises PolyApiException, e.g. for a market with no book
                print(f"    no order book for {sig.bucket.label}: {e}")
                continue
            if not price_signal(sig, book, s.min_edge):
                continue
            print(f"    SIGNAL {sig.action:7} {sig.bucket.label:16} ask {sig.ask:.3f} edge {sig.edge:.3f} ({sig.reason})")
            ex.execute(sig)


def main() -> None:
    ap = argparse.ArgumentParser(description="PolyWeather × Polymarket temperature mispricing scanner")
    ap.add_argument("--once", action="store_true", help="scan once and exit")
    args = ap.parse_args()

    s = Settings.from_env()
    pw = PolyWeather(s.api_key)
    ex = Executor(s)
    state: dict = {"events": {}, "basic": False}
    print(f"polymarket-weather-bot-starter: {'DRY_RUN (signals only)' if s.dry_run else 'LIVE TRADING'}; "
          f"cities {', '.join(c.key for c in s.cities)}; poll {s.poll_seconds:.0f} s")

    while True:
        try:
            run_once(s, pw, ex, state)
        except PolyWeatherError as e:
            print(f"  {e}")
            if e.fatal:
                sys.exit(2)
            if e.retry_after:
                time.sleep(e.retry_after)
        if args.once:
            return
        if len(state["events"]) > 200:
            state["events"].clear()  # yesterday's events; reloaded on demand
        time.sleep(s.poll_seconds)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nstopped")
