# polymarket-weather-bot-starter

A small, readable Python starter that pairs **[PolyWeather](https://www.polyweather.today)** airport observations with **Polymarket**'s daily "Highest temperature in &lt;city&gt;" markets, using [`py-clob-client`](https://github.com/Polymarket/py-clob-client), to spot temperature buckets whose price disagrees with what has already been observed.

It runs in **paper-trading mode by default** (`DRY_RUN=true`): it prints signals and never signs or sends anything. All you need to start is a `POLYWEATHER_API_KEY`.

```
[2026-12-14 15:02:11Z] scanning 4 cities (DRY_RUN)
  KLGA  nyc      high 13.9°C → settles 57°F | runway 14.2°C (+0.6 over 30 readings)
    runway sensors already read 58°F: the next METAR may raise the high (watch only)
    SIGNAL BUY_NO  53°F or below    ask 0.960 edge 0.040 (settled high 57°F > 53°F or below upper bound)
    DRY_RUN: would BUY 5.2 @ 0.96 (BUY_NO, token …a1b2c3d4)
```

The output above is an illustration of the format, not a real trade.

## How it works

| Step | Source | Endpoint |
|---|---|---|
| Running daily high for every city | PolyWeather | `GET /api/open/v1/weather/latest` (API Pro). On API Basic the bot falls back to `GET /api/open/v1/weather/{icao}/latest` for each city. |
| Minute-level runway-sensor trend | PolyWeather | `GET /api/open/v1/weather/{icao}/window?limit=30` |
| Today's event and its buckets | Polymarket Gamma | `GET https://gamma-api.polymarket.com/events?slug=highest-temperature-in-{city}-on-{month}-{day}-{year}` |
| Order books, and orders in live mode | Polymarket CLOB | `py-clob-client` |

**The signal.** A daily high can only go up. The bot converts the observed high exactly as the market rules do: °F = °C × 9/5 + 32, rounded to the nearest whole degree, with exact halves rounded up. Once that settled value has passed a bucket's upper bound, the bucket **cannot win**. Its NO side is worth $1.00, and if the best ask is cheaper by at least `MIN_EDGE`, the bot reports `BUY_NO`. Likewise, an open-ended "X or higher" bucket the high has already reached has **already won** (`BUY_YES`).

`SAFETY_MARGIN` (default 1 degree) keeps a buffer past each boundary for METAR corrections and late reports. The runway-sensor trend from `/window` is printed as a leading indicator only: runway sensors are not the settlement source.

This is intentionally a starting point, not a strategy. Locked buckets are usually priced efficiently; the edge comes from what you build on top, such as forecasting the next METAR from the runway trend, timing around report times, or sizing.

### Settlement rules

At the time of writing, these events resolve on the **highest temperature in the T-group remark (tenths of °C) of any routine METAR** at the named station on the station's local calendar day; SPECI reports don't count. PolyWeather's `daily_high_c` follows the same rule (`GET /weather/{icao}/daily-high` returns `settlement_rules`). **Always read the rules of the market you trade:** stations and rules can change, and the `CITIES` table in `bot.py` is yours to keep current.

## Quick start

```bash
git clone https://github.com/polyweathertoday/polymarket-weather-bot-starter.git
cd polymarket-weather-bot-starter
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env        # then set POLYWEATHER_API_KEY
python3 bot.py --once       # one scan
python3 bot.py              # scan every POLL_SECONDS
```

Requires Python 3.9 or newer.

### Getting an API key

Create a key at **https://www.polyweather.today/developers**. Keys are **bound to fixed IP addresses**, so add the public IP of the machine that runs the bot. If the key is missing, invalid, expired or used from an unlisted IP, the bot stops with a message that says exactly what to fix.

| Plan | `/weather/latest` (all cities in one call) | `/{icao}/latest`, `/{icao}/window` | Rate limit |
|---|---|---|---|
| API Basic | — (the bot uses per-city calls instead) | ✓ | 60 req/min |
| API Pro | ✓ | ✓ | 300 req/min |

The default 4 cities on a 60-second poll use about 5 requests per minute on Pro and 8 on Basic.

## Configuration

All settings live in `.env`; see [`.env.example`](.env.example).

| Variable | Default | Meaning |
|---|---|---|
| `POLYWEATHER_API_KEY` | — | Required. |
| `DRY_RUN` | `true` | `false` places real orders. |
| `CITIES` | `nyc,chicago,miami,london` | Any of `nyc, chicago, miami, atlanta, dallas, seattle, london, toronto, paris, seoul, tokyo`. |
| `POLL_SECONDS` | `60` | Seconds between scans (minimum 30). |
| `MIN_EDGE` | `0.02` | Report a signal when `1.00 − best ask ≥ MIN_EDGE`. |
| `SAFETY_MARGIN` | `1` | Whole degrees past a boundary before a bucket counts as decided. |
| `MAX_ORDER_USD` | `5` | Largest single order (live mode). |
| `POLYMARKET_PRIVATE_KEY`, `POLYMARKET_FUNDER`, `POLYMARKET_SIGNATURE_TYPE` | — | Live mode only; see the `py-clob-client` docs. |

### Live trading

Set `DRY_RUN=false` and the Polymarket wallet variables. The bot then posts a limit BUY at the best ask, sized to at most `MAX_ORDER_USD` and the size available at that price, once per token per run. Start with tiny sizes, check fees and the market rules, and **never commit `.env`**; it is already in `.gitignore`.

## Tests

```bash
python3 -m unittest discover -s tests
```

The tests are offline and use only the standard library. They cover the rounding rule (using the examples from the market rules), bucket parsing, locked-bucket detection, pricing and error messages.

## Related

- [`@polyweathertoday/mcp-server`](https://github.com/polyweathertoday/polyweather-mcp-server): PolyWeather data inside Claude, Cursor and other MCP clients.
- API reference: https://www.polyweather.today/docs · OpenAPI: https://www.polyweather.today/openapi.json

## Disclaimer

This is educational sample code, not financial advice. Prediction-market trading carries risk of loss, and the software is provided as is, without warranty (see [LICENSE](LICENSE)). Make sure trading on Polymarket is permitted where you live.
