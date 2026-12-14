# polymarket-weather-bot-starter

A small, readable Python bot that pairs **[PolyWeather](https://www.polyweather.today)** airport observations with **Polymarket**'s daily "Highest temperature in &lt;city&gt;" markets. It prices every temperature bracket and prints the ones the market misprices.

Free mode needs no API key and nothing to install. You can clone it and see a full simulation within a minute.

```
[2026-12-14 15:00:00Z] 2 cities (FREE · paper)
  KLGA  nyc      high 7.2°C → 45°F · now 7.2°C (METAR T-group, 14:51Z) · trend +1.1°C/h
      runway sensors 7.2°C at 14:49Z (public feed: 10 min behind)
      model  46-47°F 4% · 48-49°F 13% · 50-51°F 24% · 52-53°F 28% · 54-55°F 20% · 56°F or higher 11%
      SIGNAL BUY_YES 52-53°F         fair 0.28  ask 0.100  edge +0.18  (model)
      paper: would BUY 50 @ 0.1 ≈ $5.00
  EGLC  london   high 9.4°C → 9°C · now 9.4°C (METAR T-group, 14:51Z) · trend +0.4°C/h
      SIGNAL BUY_NO  6°C or below    fair 1.00  ask 0.900  edge +0.10  (locked: high settles 9°C, above this bracket)
      paper: would BUY 5.55 @ 0.9 ≈ $5.00
```

The output above comes from the test fixtures, not from real trades.

## Quickstart

### Free mode: paper trading, no key, no install

```bash
git clone https://github.com/polyweathertoday/polymarket-weather-bot-starter.git
cd polymarket-weather-bot-starter
python3 bot.py --once        # one scan
python3 bot.py               # scan every 60 s
```

Requires Python 3.9 or newer. The bot reads the free public feed (`/api/pub/{icao}`), one station per request. Runway-sensor readings on that feed are held back 10 minutes, so every signal stays on paper.

### Key mode: real-time data

```bash
cp .env.example .env         # set POLYWEATHER_API_KEY=pmw_live_…
python3 bot.py --once
```

Get a key at **https://www.polyweather.today/developers**. Each key works only from the IP addresses you add to it, so add the public IP of the machine that runs the bot.

### Live orders (optional)

```bash
pip install -r requirements.txt   # py-clob-client, only needed for live orders
# in .env: DRY_RUN=false, POLYMARKET_PRIVATE_KEY=…, POLYMARKET_FUNDER=…
python3 bot.py
```

Live mode places an order only for **locked** signals, where what has already been observed has decided the bracket. Model signals always stay on paper. `--dry-run` forces paper trading whatever `.env` says.

## Free vs. paid data

| | Free (no key) | API Basic | API Pro |
|---|---|---|---|
| Endpoint | `/api/pub/{icao}`, one station per request | `/api/open/v1` | `/api/open/v1` |
| METARs with 0.1 °C T-group, running daily high | ✓ | ✓ | ✓ |
| Minute-level runway sensors | 10 minutes behind | Real time (`/{icao}/window`) | Real time (`/{icao}/window`) |
| All cities in one call (`/weather/latest`) | — | — (bot uses per-city calls) | ✓ |
| NWS climate reports (US stations) | — | — | ✓ |
| Rate limit | Shared public limit | 60 req/min | 300 req/min |
| IP allowlist | — | 1 IP | Up to 3 IPs |
| Live orders from this bot | — (paper only) | ✓ | ✓ |

Plans and prices: https://www.polyweather.today/developers

## How it works

| Step | Source |
|---|---|
| Running daily high, latest METAR (T-group), recent trend | Free: `GET /api/pub/{icao}`. Key: `GET /api/open/v1/weather/latest` (API Pro; per-city `/{icao}/latest` on Basic). |
| Minute-level runway-sensor trend (key mode) | `GET /api/open/v1/weather/{icao}/window?limit=30` |
| Today's event, its brackets and quotes | `GET https://gamma-api.polymarket.com/events?slug=highest-temperature-in-{city}-on-{month}-{day}-{year}` |
| Order-book check before each signal | `GET https://clob.polymarket.com/book?token_id=…` |
| Live orders | `py-clob-client` |

1. **Settlement value.** The bot converts the running high exactly as the market rules do: °F = °C × 9/5 + 32, rounded to the nearest whole degree, with exact halves rounded up.
2. **Bracket probabilities.** A deliberately small model: the final high is the larger of the running high and *now + expected further rise + noise*. The expected rise comes from the recent trend and the hours left before a typical afternoon peak. It's a baseline for you to replace; the `Model` section of `bot.py` is where your edge goes.
3. **Signals.** A bracket is flagged when its quoted price is at least `MIN_EDGE` below the model's fair value, and the live order book confirms it.
   - **Locked:** the high has already passed the bracket's upper bound by `SAFETY_MARGIN`, so YES can't win; or an "X or higher" bracket has already been reached. Fair value is exactly 0 or 1.
   - **Model:** everything else. Paper only.

### Settlement rules

At the time of writing, these events resolve on the highest temperature in the **T-group remark (tenths of °C) of any routine METAR** at the named station, on the station's local calendar day; SPECI reports don't count. PolyWeather's daily high follows the same rule (`GET /api/open/v1/weather/{icao}/daily-high` returns `settlement_rules`). **Always read the rules of the market you trade:** stations and rules can change, and the `CITIES` table in `bot.py` is yours to keep current.

## Configuration

All settings are optional; see [`.env.example`](.env.example).

| Variable | Default | Meaning |
|---|---|---|
| `POLYWEATHER_API_KEY` | — | Empty = free mode. |
| `DRY_RUN` | `true` | `false` sends locked signals as real orders (key mode only). |
| `CITIES` | `nyc,chicago,miami,london` | Any of `nyc, chicago, miami, atlanta, dallas, seattle, london, toronto, paris, seoul, tokyo`. |
| `POLL_SECONDS` | `60` | Seconds between scans (minimum 30; data updates about once a minute). |
| `MIN_EDGE` | `0.05` | Flag a bracket when fair value minus the best ask is at least this. |
| `SAFETY_MARGIN` | `1` | Whole degrees past a boundary before a bracket counts as locked. |
| `MAX_ORDER_USD` | `5` | Largest single order. |
| `POLYMARKET_PRIVATE_KEY`, `POLYMARKET_FUNDER`, `POLYMARKET_SIGNATURE_TYPE` | — | Live mode only; see the `py-clob-client` docs. |

Never commit `.env`; it is already in `.gitignore`.

## Tests

```bash
python3 -m unittest discover -s tests
```

The tests are offline and use only the standard library. They cover the rounding rule (using the examples from the market rules), bracket parsing, T-group decoding, both data feeds, the model, signals, error messages, and a full free-mode scan with stubbed network calls.

## Also from PolyWeather

- **[@polyweathertoday/mcp-server](https://www.npmjs.com/package/@polyweathertoday/mcp-server):** the same data inside Claude, Cursor and other AI assistants.
  ```bash
  claude mcp add polyweather -- npx -y @polyweathertoday/mcp-server
  ```
- API reference: https://www.polyweather.today/docs · OpenAPI: https://www.polyweather.today/openapi.json

## Disclaimer

This is educational sample code, not financial advice. Prediction-market trading carries risk of loss, and the software is provided as is, without warranty (see [LICENSE](LICENSE)). Make sure trading on Polymarket is permitted where you live.
