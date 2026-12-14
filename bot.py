#!/usr/bin/env python3
"""
polymarket-weather-bot-starter
==============================

Pairs PolyWeather airport observations with Polymarket's daily
"Highest temperature in <city>" markets, prices every temperature bracket with
a small transparent model, and prints the brackets the market misprices.

    PolyWeather API       https://www.polyweather.today/api/open/v1 with
                          POLYWEATHER_API_KEY: /weather/latest (all cities)
                          and /{icao}/window (real-time runway sensors).
                          Sign up for a free key with 100 real-time calls:
                          https://www.polyweather.today/developers
    Sample mode (no key)  sample_data/sample.json: bundled METARs, daily
                          highs and bracket quotes. Offline, paper only.
    Polymarket            Gamma API (events, brackets, quotes) and the public
                          CLOB order book; py-clob-client only for live orders.

Nothing to install beyond Python 3.9+:

    python3 bot.py --once

Nothing is ever signed or sent unless a key is set, DRY_RUN=false, a
Polymarket private key is configured, and the signal is "locked" (decided by
what has already been observed). Model-based signals are always paper-only.
This file is a starting point, not a strategy.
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
from datetime import datetime, timedelta, timezone
from decimal import ROUND_FLOOR, Decimal
from pathlib import Path
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

try:  # optional: read settings from a local .env file
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

VERSION = "1.0.2"
USER_AGENT = f"polyweather-bot-starter/{VERSION}"
SITE = "https://www.polyweather.today"
POLYWEATHER_API = f"{SITE}/api/open/v1"
DEVELOPERS_URL = f"{SITE}/developers"
MCP_SERVER_URL = "https://www.npmjs.com/package/@polyweathertoday/mcp-server"
GAMMA_API = "https://gamma-api.polymarket.com"
CLOB_HOST = "https://clob.polymarket.com"
POLYGON_CHAIN_ID = 137

SAMPLE_FILE = Path(__file__).resolve().parent / "sample_data" / "sample.json"

SAMPLE_MODE_NOTE = (
    "Sample mode: no POLYWEATHER_API_KEY, so this run uses bundled sample data (sample_data/sample.json),\n"
    "offline and paper only. It shows the bracket math; the numbers are not live.\n"
    f"Get a free API key with 100 real-time calls: {DEVELOPERS_URL}"
)


# ── Cities ──────────────────────────────────────────────────────────────────
# key  = the city part of Polymarket's event slug
#        "highest-temperature-in-{key}-on-{month}-{day}-{year}"
# icao = the station named in that market's resolution rules. Always re-read
#        the rules of the market you trade: stations and rules can change.
@dataclass(frozen=True)
class City:
    key: str
    icao: str
    unit: str  # "F" or "C": the unit the brackets are written in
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
    api_key: str  # "" = sample mode
    dry_run: bool
    cities: list[City]
    poll_seconds: float = 60
    min_edge: float = 0.05
    safety_margin: int = 1
    max_order_usd: float = 5
    private_key: str = ""
    funder: str = ""
    signature_type: int = 0

    @property
    def sample(self) -> bool:
        return not self.api_key

    @classmethod
    def from_env(cls, force_dry_run: bool = False) -> "Settings":
        api_key = os.environ.get("POLYWEATHER_API_KEY", "").strip()
        names = [n.strip().lower() for n in os.environ.get("CITIES", "nyc,chicago,miami,london").split(",") if n.strip()]
        unknown = [n for n in names if n not in CITIES]
        if unknown:
            sys.exit(f"Unknown CITIES entries: {', '.join(unknown)}. Known: {', '.join(CITIES)}")
        dry_run = force_dry_run or _env_bool("DRY_RUN", True)
        if not api_key and not dry_run:
            print(f"DRY_RUN=false needs a POLYWEATHER_API_KEY (free sign-up: {DEVELOPERS_URL}); running paper-only.")
        return cls(
            api_key=api_key,
            dry_run=dry_run or not api_key,  # sample data never trades
            cities=[CITIES[n] for n in names],
            # PolyWeather data updates about once a minute; polling faster gains nothing.
            poll_seconds=max(30.0, _env_num("POLL_SECONDS", 60)),
            min_edge=_env_num("MIN_EDGE", 0.05),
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


def _http_json(url: str, headers: dict[str, str], timeout: float = 15) -> Any:
    return _http_json_h(url, headers, timeout)[0]


def _http_json_h(url: str, headers: dict[str, str], timeout: float = 15) -> tuple[Any, Any]:
    """JSON body and response headers."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json", **headers})
    with _opener.open(req, timeout=timeout) as r:
        return json.load(r), r.headers


class PolyWeatherError(Exception):
    def __init__(self, message: str, status: Optional[int] = None, code: str = "", fatal: bool = False, retry_after: float = 0):
        super().__init__(message)
        self.status = status
        self.code = code
        self.fatal = fatal  # no point retrying: fix the key / plan / IP / network first
        self.retry_after = retry_after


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
            f"Check the full pmw_live_… key, or get one at {DEVELOPERS_URL}. "
            "Leave POLYWEATHER_API_KEY empty to run on the bundled sample data.",
            status, code, fatal=True,
        )
    if status == 402:
        # trial_exhausted carries the server's own message with the upgrade link.
        message = str(body.get("message") or "")
        if not message and code == "trial_exhausted":
            message = f"Your 100 free MCP calls have been used. Upgrade to Basic or Pro at {DEVELOPERS_URL}."
        return PolyWeatherError(
            f"{message} (HTTP 402)" if message
            else f"No active PolyWeather API plan on this key's account (HTTP 402). Renew or choose a plan at {DEVELOPERS_URL}.",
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
            f"PolyWeather rate limit reached (HTTP 429); pausing {retry:.0f} s. Plan limits: {DEVELOPERS_URL}",
            status, code or "rate_limited", retry_after=retry,
        )
    return PolyWeatherError(f"PolyWeather request failed (HTTP {status}{', ' + code if code else ''}).", status, code)


class PolyWeather:
    """Minimal client for the PolyWeather API (see /openapi.json)."""

    def __init__(self, api_key: str):
        self._auth = {"Authorization": f"Bearer {api_key}"}
        self.trial_remaining: Optional[int] = None  # set when the key is the free sign-up key

    def _get(self, url: str) -> dict:
        try:
            body, headers = _http_json_h(url, self._auth)
            left = headers.get("X-Trial-Calls-Remaining") if headers else None
            if left is not None and str(left).isdigit():
                self.trial_remaining = int(left)
            return body
        except urllib.error.HTTPError as e:
            try:
                body = json.loads(e.read().decode("utf-8") or "{}")
            except (ValueError, UnicodeDecodeError):
                body = {}
            raise describe_polyweather_error(e.code, body if isinstance(body, dict) else {}, e.headers) from None
        except (urllib.error.URLError, TimeoutError) as e:
            raise PolyWeatherError(f"Could not reach PolyWeather: {getattr(e, 'reason', e)}") from None

    def latest_all(self) -> dict:
        """Every city's latest in one call (free key and API Pro)."""
        return self._get(f"{POLYWEATHER_API}/weather/latest")

    def latest(self, icao: str) -> dict:
        return self._get(f"{POLYWEATHER_API}/weather/{urllib.parse.quote(icao)}/latest")

    def window(self, icao: str, limit: int = 30) -> dict:
        """Minute-level runway-sensor readings, newest first."""
        return self._get(f"{POLYWEATHER_API}/weather/{urllib.parse.quote(icao)}/window?limit={limit}")


# ── Observations ────────────────────────────────────────────────────────────
def _num(v: Any) -> Optional[float]:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else None


def _time(s: Any) -> Optional[datetime]:
    if not isinstance(s, str) or not s:
        return None
    try:
        t = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def tgroup_c(raw: Optional[str]) -> Optional[float]:
    """Temperature from a METAR's T-group remark, in tenths of °C: T01390133 → 13.9, T10171022 → -1.7."""
    m = re.search(r"\bT([01])(\d{3})[01]\d{3}\b", raw or "")
    if not m:
        return None
    v = int(m.group(2)) / 10
    return -v if m.group(1) == "1" else v


def _rate_per_hour(points: list[tuple[datetime, float]], min_hours: float = 0.25) -> float:
    """°C per hour between the newest and oldest point (newest first)."""
    if len(points) < 2:
        return 0.0
    (t0, v0), (t1, v1) = points[0], points[-1]
    hours = (t0 - t1).total_seconds() / 3600
    return (v0 - v1) / hours if hours >= min_hours else 0.0


@dataclass
class Observation:
    icao: str
    high_c: Optional[float]  # running daily high (routine METARs, local day)
    high_at: Optional[datetime]
    current_c: Optional[float]  # best "now" temperature for the model
    current_src: str
    current_at: Optional[datetime]
    trend_c_per_h: float
    metar_raw: Optional[str] = None
    runway_c: Optional[float] = None
    runway_at: Optional[datetime] = None


def observation_from_metars(icao: str, d: dict) -> Observation:
    """From recent METARs (newest first) and the running daily high: the
    shape of one station in sample_data/sample.json."""
    metars = [m for m in (d.get("metars") or []) if isinstance(m, dict)]
    rows = []
    for m in metars:
        t = _time(m.get("_at"))
        c = tgroup_c(m.get("raw_ob"))
        rows.append((t, c if c is not None else _num(m.get("temperature_c")), c is not None, m.get("raw_ob")))
    newest = rows[0] if rows else (None, None, False, None)
    recent = [(t, c) for t, c, _, _ in rows if t and c is not None and newest[0] and newest[0] - t <= timedelta(hours=3)]
    dh = d.get("daily_high") if isinstance(d.get("daily_high"), dict) else {}
    return Observation(
        icao=icao,
        high_c=_num(dh.get("temperature_c")),
        high_at=_time(dh.get("_at")),
        current_c=newest[1],
        current_src="METAR T-group" if newest[2] else "METAR",
        current_at=newest[0],
        trend_c_per_h=_rate_per_hour(recent, min_hours=0.75),
        metar_raw=newest[3],
    )


def observation_from_api(icao: str, latest: dict, window: dict) -> Observation:
    """From /weather/latest (or /{icao}/latest) plus /{icao}/window."""
    pts = [(t, p["mean"]) for p in (window.get("points") or []) if (t := _time(p.get("at"))) and _num(p.get("mean")) is not None]
    runway_c = pts[0][1] if pts else _num(latest.get("runway_temp_c"))
    return Observation(
        icao=icao,
        high_c=_num(latest.get("daily_high_c")),
        high_at=_time(latest.get("daily_high_at")),
        current_c=runway_c if runway_c is not None else _num(latest.get("metar_temp_c")),
        current_src="runway sensors" if runway_c is not None else "METAR",
        current_at=pts[0][0] if pts else _time(latest.get("metar_at")),
        trend_c_per_h=_rate_per_hour(pts),
        runway_c=runway_c,
        runway_at=pts[0][0] if pts else _time(latest.get("runway_at")),
    )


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


def event_slug(city: City, day: Any) -> str:
    return f"highest-temperature-in-{city.key}-on-{_MONTHS[day.month - 1]}-{day.day}-{day.year}"


@dataclass
class Bucket:
    label: str
    lower: float
    upper: float
    yes_token: str
    no_token: str
    neg_risk: bool
    yes_bid: Optional[float] = None
    yes_ask: Optional[float] = None


def fetch_buckets(slug: str) -> list[Bucket]:
    """Today's event from the Gamma API, with each bracket's current quote."""
    data = _http_json(f"{GAMMA_API}/events?{urllib.parse.urlencode({'slug': slug})}", {})
    if not data:
        return []
    out = []
    for m in data[0].get("markets", []):
        if m.get("closed") or not m.get("active", True):
            continue
        rng = parse_bucket(m.get("groupItemTitle") or "")
        outcomes = [str(o).lower() for o in json.loads(m.get("outcomes") or "[]")]
        tokens = json.loads(m.get("clobTokenIds") or "[]")
        if not rng or len(outcomes) != 2 or len(tokens) != 2:
            continue
        yes_i = outcomes.index("yes") if "yes" in outcomes else 0
        out.append(Bucket(
            m["groupItemTitle"], rng[0], rng[1], tokens[yes_i], tokens[1 - yes_i], bool(m.get("negRisk")),
            _num(m.get("bestBid")), _num(m.get("bestAsk")),
        ))
    return out


def fetch_book(token_id: str) -> dict:
    """Public CLOB order book: {asks: [{price, size}], bids, tick_size, min_order_size}."""
    return _http_json(f"{CLOB_HOST}/book?{urllib.parse.urlencode({'token_id': token_id})}", {})


# ── Model ───────────────────────────────────────────────────────────────────
# A deliberately small baseline. The final high is max(running high, Y), where
# Y = now + expected further rise + noise. The rise comes from the recent trend
# and the hours left before a typical afternoon peak; uncertainty grows with
# those hours. Replace this with your own model: it is the part that matters.
PEAK_HOUR = 16.0  # local hour the daily high typically falls before
TREND_CARRY = 0.6  # share of the current warming rate expected to continue to the peak


def _phi(x: float) -> float:
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def _to_c(v: float, unit: str) -> float:
    return (v - 32) * 5 / 9 if unit == "F" else v


def bracket_probabilities(city: City, buckets: list[Bucket], obs: Observation, now: datetime) -> list[float]:
    """Model probability that each bracket wins."""
    local = now.astimezone(ZoneInfo(city.tz))
    hours_left = max(0.0, PEAK_HOUR - (local.hour + local.minute / 60))
    cur = obs.current_c if obs.current_c is not None else obs.high_c
    mu = cur + max(obs.trend_c_per_h, 0.0) * hours_left * TREND_CARRY
    sigma = 0.3 + 0.5 * math.sqrt(hours_left)
    settled_high = settled_value(obs.high_c, city.unit)

    def cdf(k: float) -> float:  # P(settled final high <= k)
        if k == math.inf:
            return 1.0
        if k == -math.inf or settled_high > k:
            return 0.0  # the high has already passed k
        return _phi((_to_c(k + 0.5, city.unit) - mu) / sigma)

    return [max(0.0, cdf(b.upper) - cdf(b.lower - 1)) for b in buckets]


# ── Signals ─────────────────────────────────────────────────────────────────
@dataclass
class Signal:
    city: City
    bucket: Bucket
    action: str  # "BUY_YES" or "BUY_NO"
    token_id: str
    fair: float  # model value of the side being bought
    ask: float
    locked: bool  # decided by what has already been observed (live-eligible)
    reason: str = ""
    ask_size: float = 0.0
    tick_size: str = "0.01"
    min_size: float = 5.0

    @property
    def edge(self) -> float:
        return round(self.fair - self.ask, 4)


def find_locked_buckets(city: City, buckets: list[Bucket], high_c: float, margin: int) -> list[tuple[Bucket, str, str]]:
    """Brackets the observed daily high has already decided, as (bucket, action, reason).

    The high can only rise, so a bracket whose upper bound the settled high has
    passed can no longer win, and an open-ended "X or higher" bracket it has
    reached has already won. `margin` (whole degrees) keeps a buffer for METAR
    corrections and late reports: 0 = act right at the boundary."""
    v = settled_value(high_c, city.unit)
    out = []
    for b in buckets:
        if v > b.upper + margin:
            out.append((b, "BUY_NO", f"high settles {v}°{city.unit}, above this bracket"))
        elif math.isinf(b.upper) and v >= b.lower + margin:
            out.append((b, "BUY_YES", f"high settles {v}°{city.unit}, already in this bracket"))
    return out


def candidate_signals(city: City, buckets: list[Bucket], probs: list[float], obs: Observation, margin: int, min_edge: float) -> list[Signal]:
    """Brackets whose quoted price is at least min_edge below the model's fair value."""
    locked = {(b.label, action): why for b, action, why in find_locked_buckets(city, buckets, obs.high_c, margin)}
    out = []
    for b, p in zip(buckets, probs):
        no_ask = round(1 - b.yes_bid, 4) if b.yes_bid is not None else None
        for action, token, fair, ask in (("BUY_YES", b.yes_token, p, b.yes_ask), ("BUY_NO", b.no_token, 1 - p, no_ask)):
            if ask is None or ask <= 0 or fair - ask < min_edge:
                continue
            why = locked.get((b.label, action))
            out.append(Signal(city, b, action, token, round(fair, 4), ask, why is not None, why or "model"))
    return out


def confirm_with_book(sig: Signal, book: dict, min_edge: float) -> bool:
    """Re-price a candidate from the live order book; True if the edge holds."""
    asks = [(float(a["price"]), float(a["size"])) for a in (book.get("asks") or []) if isinstance(a, dict)]
    if not asks:
        return False
    sig.ask = min(p for p, _ in asks)
    sig.ask_size = sum(s for p, s in asks if p == sig.ask)
    sig.tick_size = str(book.get("tick_size") or "0.01")
    sig.min_size = float(book.get("min_order_size") or 5)
    return sig.edge >= min_edge


# ── Execution ───────────────────────────────────────────────────────────────
class Executor:
    """Prints paper orders; in live mode sends locked signals through py-clob-client."""

    def __init__(self, s: Settings):
        self.s = s
        self.done: set[str] = set()
        self.trader = None
        if not s.dry_run:
            if not s.private_key:
                sys.exit("DRY_RUN=false needs POLYMARKET_PRIVATE_KEY (and POLYMARKET_FUNDER for proxy wallets).")
            try:
                from py_clob_client.client import ClobClient
            except ImportError:
                sys.exit("Live trading needs py-clob-client: pip install -r requirements.txt")
            self.trader = ClobClient(CLOB_HOST, chain_id=POLYGON_CHAIN_ID, key=s.private_key,
                                     signature_type=s.signature_type, funder=s.funder or None)
            self.trader.set_api_creds(self.trader.create_or_derive_api_creds())

    def execute(self, sig: Signal) -> None:
        if sig.token_id in self.done:
            return
        size = math.floor(min(self.s.max_order_usd / sig.ask, sig.ask_size) * 100) / 100
        if size < sig.min_size:
            print(f"      skip: {size} shares at {sig.ask} is below the market minimum ({sig.min_size:g})")
            return
        self.done.add(sig.token_id)
        if self.trader is None or not sig.locked:
            why = "model signal, paper only" if not sig.locked and self.trader is not None else "paper"
            print(f"      {why}: would BUY {size:g} @ {sig.ask:g} ≈ ${size * sig.ask:.2f}")
            return
        from py_clob_client.clob_types import OrderArgs, PartialCreateOrderOptions
        from py_clob_client.order_builder.constants import BUY

        resp = self.trader.create_and_post_order(
            OrderArgs(token_id=sig.token_id, price=sig.ask, size=size, side=BUY),
            PartialCreateOrderOptions(tick_size=sig.tick_size, neg_risk=sig.bucket.neg_risk),
        )
        print(f"      ORDER sent: BUY {size:g} @ {sig.ask:g} → {resp}")


# ── Main loop ───────────────────────────────────────────────────────────────
# ── Sample mode ─────────────────────────────────────────────────────────────
def load_sample(path: Path = SAMPLE_FILE) -> dict:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def sample_buckets(sample: dict, city: City) -> list[Bucket]:
    return [
        Bucket(m["label"], *parse_bucket(m["label"]), f"yes:{m['label']}", f"no:{m['label']}", True, m.get("yes_bid"), m.get("yes_ask"))
        for m in sample.get("markets", {}).get(city.key, [])
        if parse_bucket(m["label"])
    ]


def sample_book(buckets: list[Bucket], token_id: str) -> dict:
    """A one-level book from the bracket's quote: YES ask, or NO ask = 1 - YES bid."""
    side, _, label = token_id.partition(":")
    b = next(x for x in buckets if x.label == label)
    price = b.yes_ask if side == "yes" else (None if b.yes_bid is None else round(1 - b.yes_bid, 4))
    return {"asks": [] if price is None else [{"price": str(price), "size": "100"}], "tick_size": "0.01", "min_order_size": "5"}


def run_sample(s: Settings, path: Path = SAMPLE_FILE) -> list[Signal]:
    """One offline scan over the bundled sample, for the cities it covers."""
    sample = load_sample(path)
    cities = [c for c in s.cities if c.icao in sample["stations"]] or [c for c in CITIES.values() if c.icao in sample["stations"]]
    s = Settings(**{**s.__dict__, "cities": cities, "dry_run": True})
    buckets = {c.key: sample_buckets(sample, c) for c in cities}
    by_slug = {}
    now = _time(sample["as_of"]) or datetime.now(timezone.utc)
    for c in cities:
        by_slug[event_slug(c, now.astimezone(ZoneInfo(c.tz)).date())] = buckets[c.key]
    all_buckets = [b for bs in buckets.values() for b in bs]
    obs = {c.icao: observation_from_metars(c.icao, sample["stations"][c.icao]) for c in cities}
    return run_once(s, None, Executor(s), {}, now=now,
                    buckets_for=lambda slug: by_slug.get(slug, []),
                    book_for=lambda token: sample_book(all_buckets, token),
                    observations=obs)


def load_observations(s: Settings, pw: PolyWeather, state: dict) -> dict[str, Observation | PolyWeatherError]:
    out: dict[str, Observation | PolyWeatherError] = {}
    latest: dict[str, dict] = {}
    if not state.get("basic"):
        try:
            latest = {row["city"]: row for row in pw.latest_all().get("cities", [])}
        except PolyWeatherError as e:
            if e.code != "plan_upgrade_required":
                raise
            print("  /weather/latest needs API Pro; using per-city /weather/{icao}/latest instead.")
            state["basic"] = True
    for c in s.cities:
        row = latest.get(c.icao) or (pw.latest(c.icao) if state.get("basic") else {})
        out[c.icao] = observation_from_api(c.icao, row, pw.window(c.icao, 30))
    return out


def _hm(t: Optional[datetime]) -> str:
    return t.astimezone(timezone.utc).strftime("%H:%MZ") if t else "?"


def scan_city(s: Settings, city: City, obs: Observation, ex: Executor, now: datetime,
              buckets_for: Callable[[str], list[Bucket]], book_for: Callable[[str], dict]) -> list[Signal]:
    tz = ZoneInfo(city.tz)
    today = now.astimezone(tz).date()
    # The daily high is for the station's local calendar day: make sure it is
    # today's before comparing it with today's market.
    if obs.high_c is None or not obs.high_at or obs.high_at.astimezone(tz).date() != today:
        print(f"  {city.icao:5} {city.key:8} no daily high yet for {today}")
        return []

    unit = city.unit
    line = f"  {city.icao:5} {city.key:8} high {obs.high_c:.1f}°C → {settled_value(obs.high_c, unit)}°{unit}"
    if obs.current_c is not None:
        line += f" · now {obs.current_c:.1f}°C ({obs.current_src}, {_hm(obs.current_at)})"
    line += f" · trend {obs.trend_c_per_h:+.1f}°C/h"
    print(line)

    slug = event_slug(city, today)
    try:
        buckets = buckets_for(slug)
    except (urllib.error.URLError, ValueError, TimeoutError) as e:
        print(f"      could not load Polymarket event {slug}: {e}")
        return []
    if not buckets:
        print(f"      no open Polymarket event {slug}")
        return []

    probs = bracket_probabilities(city, buckets, obs, now)
    shown = [f"{b.label} {p:.0%}" for b, p in zip(buckets, probs) if p >= 0.02]
    print("      model  " + " · ".join(shown))

    confirmed = []
    for sig in candidate_signals(city, buckets, probs, obs, s.safety_margin, s.min_edge):
        try:
            book = book_for(sig.token_id)
        except (urllib.error.URLError, ValueError, TimeoutError) as e:
            print(f"      no order book for {sig.bucket.label}: {e}")
            continue
        if not confirm_with_book(sig, book, s.min_edge):
            continue
        kind = f"locked: {sig.reason}" if sig.locked else "model"
        print(f"      SIGNAL {sig.action:7} {sig.bucket.label:15} fair {sig.fair:.2f}  ask {sig.ask:.3f}  edge {sig.edge:+.2f}  ({kind})")
        ex.execute(sig)
        confirmed.append(sig)
    return confirmed


def run_once(s: Settings, pw: Optional[PolyWeather], ex: Executor, state: dict, now: Optional[datetime] = None,
             buckets_for: Callable[[str], list[Bucket]] = fetch_buckets,
             book_for: Callable[[str], dict] = fetch_book,
             observations: Optional[dict[str, Observation | PolyWeatherError]] = None) -> list[Signal]:
    now = now or datetime.now(timezone.utc)
    mode = "SAMPLE · offline paper" if s.sample else ("paper" if s.dry_run else "LIVE")
    print(f"\n[{now:%Y-%m-%d %H:%M:%S}Z] {len(s.cities)} cities ({mode})")
    signals: list[Signal] = []
    if observations is None:
        observations = load_observations(s, pw, state)
    for city in s.cities:
        obs = observations.get(city.icao)
        if isinstance(obs, PolyWeatherError):
            print(f"  {city.icao:5} {city.key:8} {obs}")
            continue
        if obs is not None:
            signals += scan_city(s, city, obs, ex, now, buckets_for, book_for)
    if pw is not None and pw.trial_remaining is not None:
        print(f"  free key: {pw.trial_remaining} of 100 calls left · plans: {DEVELOPERS_URL}")
    return signals


def main() -> None:
    ap = argparse.ArgumentParser(description="PolyWeather × Polymarket temperature bracket scanner")
    ap.add_argument("--once", action="store_true", help="scan once and exit")
    ap.add_argument("--dry-run", action="store_true", help="paper trading only, whatever DRY_RUN says")
    args = ap.parse_args()

    s = Settings.from_env(force_dry_run=args.dry_run)
    if s.sample:
        print(f"polyweather-bot-starter {VERSION} · sample data · paper trading")
        print(SAMPLE_MODE_NOTE)
        run_sample(s)
        print(f"\nSame data in Claude or Cursor: {MCP_SERVER_URL}")
        return

    pw = PolyWeather(s.api_key)
    ex = Executor(s)
    state: dict = {"basic": False}
    print(f"polyweather-bot-starter {VERSION} · API key · "
          f"{'paper trading' if s.dry_run else 'LIVE TRADING'} · {', '.join(c.key for c in s.cities)} · every {s.poll_seconds:.0f} s")
    print(f"Same data in Claude or Cursor: {MCP_SERVER_URL}")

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
        time.sleep(s.poll_seconds)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nstopped")
