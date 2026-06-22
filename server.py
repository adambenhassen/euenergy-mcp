"""euenergy MCP — a small read-only MCP server that wraps the **euenergy.live**
day-ahead electricity price API as curated, well-described tools for AI agents.

euenergy.live publishes ENTSO-E day-ahead market results for ~41 European
bidding zones (prices in EUR/MWh, average load in MW). Results for the next
delivery day land around midday CEST and are static thereafter, so the data only
changes ~once per day — the response cache uses a long TTL (default 1h) keyed by
endpoint + params (zone, date, …).

Verified live API (base https://euenergy.live/api/v1, Bearer token):
  GET /zones
      -> {"zones": [{"code","eic","country","label","resolution",
                     "lat","lon","currency"}, ...]}                 (41 zones)
  GET /summary/latest
      -> {"date": "YYYY-MM-DD",
          "zones": [{"zone","avgPriceEur","avgLoadMw","priceChangePct"}, ...]}
         (any of avgPriceEur/avgLoadMw/priceChangePct may be null, e.g. UA-BEI)
  GET /prices/today?zone=NO5   and   GET /prices/tomorrow?zone=NO5
      -> {"zone","country","currency","unit":"EUR/MWh","date":"YYYY-MM-DD",
          "hours": [{"ts":"YYYY-MM-DDTHH:00:00.000Z","price": <EUR/MWh>}, ...]}
  GET /prices?zone=NO5&from=YYYY-MM-DD&to=YYYY-MM-DD   (date range)
      -> {"zone","country","unit","from","to",
          "hours": [{"ts","price","currency"}, ...]}
  GET /cheapest-hours?zone=NO5&n=4    (today only; n is clamped to 24 upstream)
      -> {"zone","date","n","unit","hours": [{"ts","price"}, ...]}
  Errors: HTTP 401 {"error":"unauthorized"}; HTTP 400 {"error":"unknown_zone"}
          or {"error":"from_and_to_required"}.

UNITS & TIME (read carefully):
  - Prices are EUR/MWh on the wire; every tool ALSO surfaces a EUR/kWh
    convenience value (price / 1000). The raw EUR/MWh is the source of truth and
    is returned unrounded; the kWh value is rounded to 5 dp (banker's rounding).
  - Hour timestamps are **UTC** ("…Z") and the API's "day" is a UTC calendar day
    (00:00Z–23:00Z), NOT a local CET/CEST day. The day-ahead market itself clears
    in CET/CEST, so a zone's local midnight does not line up with hour 0 here.
    Timestamps are surfaced exactly as received (UTC) — never silently shifted.

"Never fake a number": a missing/unparseable upstream price or load is surfaced
as null plus a `warnings` entry and a `partial: true` flag — never coerced to 0.

Streamable HTTP at /mcp (FastMCP default). Strictly read-only.
"""

import datetime
import functools
import json
import os
import time

import httpx
from mcp.server.fastmcp import FastMCP

_DEFAULT_BASE_URL = "https://euenergy.live/api/v1"
_MWH_TO_KWH = 1000.0  # prices arrive in EUR/MWh; EUR/kWh = price / 1000
_KWH_DP = 5           # decimal places for the EUR/kWh convenience value


def _require_env(name: str) -> str:
    val = os.environ.get(name, "").strip()
    if not val:
        raise RuntimeError(f"Missing required environment variable {name!r}")
    return val


@functools.lru_cache(maxsize=1)
def _creds() -> tuple[str, str]:
    """(base_url, token) from the environment, validated. Read lazily and cached so
    importing this module never requires the env to be set — only making a request
    does. EUENERGY_BASE_URL is optional and defaults to the real base URL."""
    base = os.environ.get("EUENERGY_BASE_URL", "").strip() or _DEFAULT_BASE_URL
    return base.rstrip("/"), _require_env("EUENERGY_TOKEN")


TIMEOUT = float(os.environ.get("EUENERGY_TIMEOUT", "20"))
CACHE_TTL = float(os.environ.get("EUENERGY_CACHE_TTL", "3600"))  # data changes ~1x/day
PORT = int(os.environ.get("MCP_PORT", "3000"))


class _TTLCache:
    """Tiny time-bounded cache for read-only responses. `get` returns None on a miss
    or expiry; callers only ever store truthy payloads, so None is unambiguous."""

    def __init__(self, ttl: float):
        self._ttl = ttl
        self._store: dict[str, tuple[float, object]] = {}

    def get(self, key: str):
        hit = self._store.get(key)
        if hit and time.time() - hit[0] < self._ttl:
            return hit[1]
        return None

    def set(self, key: str, value) -> None:
        self._store[key] = (time.time(), value)

    def clear(self) -> None:
        self._store.clear()


mcp = FastMCP("euenergy", host="0.0.0.0", port=PORT)
_client = httpx.Client(timeout=TIMEOUT)
_cache = _TTLCache(CACHE_TTL)


def _now_utc() -> datetime.datetime:
    """Current time in UTC. Wrapped so tests can pin 'now' for get_current_price."""
    return datetime.datetime.now(datetime.timezone.utc)


def _send(method: str, url: str, **kw) -> dict:
    """HTTP request with errors classified into actionable messages. A non-2xx with a
    JSON {"error": …} body (the API's 400s like unknown_zone) surfaces that code."""
    try:
        r = _client.request(method, url, **kw)
    except httpx.RequestError as e:
        raise RuntimeError(f"Could not reach euenergy.live: {e}") from e
    if not r.is_success:
        code = r.status_code
        if code in (401, 403):
            raise RuntimeError(f"euenergy auth failed (HTTP {code}) — check EUENERGY_TOKEN")
        if code == 429:
            raise RuntimeError("euenergy rate-limited (HTTP 429) — retry shortly")
        api_msg = ""
        try:
            body = r.json()
            if isinstance(body, dict):
                api_msg = body.get("error") or body.get("message") or ""
        except ValueError:
            pass
        raise RuntimeError(f"euenergy HTTP {code}: {api_msg or r.text[:200]}")
    try:
        return r.json()
    except ValueError as e:  # a 2xx with a non-JSON body (proxy/CDN HTML, empty 200)
        raise RuntimeError(f"euenergy returned a non-JSON response: {r.text[:200]}") from e


def _get(path: str, **params) -> dict:
    """Cached HTTPS GET to the euenergy API (Bearer token injected). Cache key is the
    path + sorted params, so each zone/date combination is cached independently."""
    key = f"{path}:{sorted(params.items())}"
    hit = _cache.get(key)
    if hit is not None:
        return hit
    base, token = _creds()
    data = _send("GET", f"{base}/{path.lstrip('/')}", params=params,
                 headers={"Authorization": f"Bearer {token}"})
    if data:  # don't pin a transient empty response for the whole TTL
        _cache.set(key, data)
    return data


def _to_json(data) -> str:
    """Serialize a payload to a pretty JSON string (the tools' return type)."""
    return json.dumps(data, indent=2, default=str)


def _err(message: str, error_type: str) -> dict:
    """A structured error value: message + a machine-readable error_type, kept uniform
    across the exception boundary and request validation."""
    return {"error": message, "error_type": error_type}


def _error(e: Exception) -> dict:
    """Tool-boundary error from an exception — error_type is the exception class so the
    agent can tell a classified API failure (RuntimeError from _send) from an internal
    bug (KeyError/TypeError on schema drift)."""
    return _err(str(e), type(e).__name__)


def _num(val, warnings: list | None = None, label: str = "") -> float | None:
    """Coerce to float, keeping 'missing/null/unparseable' distinct from a real value.
    Returns None (and, when `warnings` is given, records why) for the former so callers
    never present absent data as 0. Pass no `warnings` for genuinely-optional fields."""
    if val is None:
        if warnings is not None:
            warnings.append(f"{label}: missing")
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        if warnings is not None:
            warnings.append(f"{label}: not numeric ({val!r})")
        return None


def _eur_kwh(mwh: float | None) -> float | None:
    """EUR/MWh -> EUR/kWh (price / 1000), rounded to _KWH_DP (5) decimal places via
    Python's round (banker's / round-half-to-even). None for a missing price (never a
    fake 0). The raw EUR/MWh stays the unrounded source of truth alongside this value."""
    return None if mwh is None else round(mwh / _MWH_TO_KWH, _KWH_DP)


def _price_hours(hours: list, warnings: list) -> list:
    """Map an upstream `hours` array to {ts, price_eur_mwh, price_eur_kwh}. A null or
    unparseable price becomes null on both (and records a warning) — never a fake 0.
    The raw EUR/MWh is returned unrounded; only the kWh convenience value is rounded."""
    out = []
    for i, h in enumerate(hours):
        p = _num(h.get("price"), warnings, f"hours[{i}].price")
        out.append({
            "ts": h.get("ts"),
            "price_eur_mwh": p,
            "price_eur_kwh": _eur_kwh(p),
        })
    return out


def _hours(data: dict, warnings: list) -> list:
    """Upstream `hours`, coercing a missing/null value to []. A present-but-null
    `hours` is a 'no data published' shape, not a bug — without this it would reach
    _price_hours as None and surface as a misleading internal TypeError. An empty
    result is flagged so 'no prices for this query' is as honest as a null price."""
    rows = data.get("hours") or []
    if not rows:
        warnings.append("hours: no prices published for this query")
    return rows


def _flag_partial(out: dict, warnings: list) -> dict:
    """Annotate a response with warnings + partial=True when any value was missing, so
    an incomplete payload is never presented as whole."""
    if warnings:
        out["warnings"] = warnings
        out["partial"] = True
    return out


@mcp.tool()
def list_zones() -> str:
    """List the European bidding zones euenergy.live covers (≈41 ENTSO-E zones).

    Returns one entry per zone with its `code` (the identifier to pass as `zone` to
    the other tools, e.g. "NO5", "DE-LU", "FR"), ENTSO-E `eic` code, `country`,
    human `label`, market `resolution` (e.g. "PT60M" = hourly), `currency` (EUR),
    and approximate `lat`/`lon`. Use this to discover valid zone codes. Read-only."""
    try:
        data = _get("zones")
        out = [
            {
                "code": z.get("code"),
                "country": z.get("country"),
                "label": z.get("label"),
                "eic": z.get("eic"),
                "resolution": z.get("resolution"),
                "currency": z.get("currency"),
                "lat": z.get("lat"),
                "lon": z.get("lon"),
            }
            for z in data.get("zones", [])
        ]
        return _to_json(out)
    except Exception as e:  # noqa: BLE001 — surface to the agent, don't crash
        return _to_json(_error(e))


@mcp.tool()
def get_prices(zone: str, day: str = "today") -> str:
    """Hourly day-ahead electricity prices for one bidding zone.

    Args:
      zone: bidding-zone code from list_zones() (e.g. "NO5", "DE-LU", "FR").
      day:  "today" (default) or "tomorrow" — the two published day-ahead days.
            Tomorrow's prices appear after the daily auction clears (~midday CEST);
            before then "tomorrow" may return an error. For PAST days use
            price_history(zone, date_from, date_to).

    Returns the zone, country, currency, the upstream unit (EUR/MWh), the UTC `date`,
    and an `hours` array. Each hour has a UTC `ts`, `price_eur_mwh` (raw, as published)
    and `price_eur_kwh` (= price / 1000, convenience). Timestamps are UTC and the day
    runs 00:00Z–23:00Z, which does NOT align with the zone's local CET/CEST midnight.
    A missing hourly price is surfaced as null with a warning (`partial: true`), never 0;
    if no prices are published, `hours` is `[]` with a warning and `partial: true`."""
    try:
        if day not in ("today", "tomorrow"):
            return _to_json(_err("day must be 'today' or 'tomorrow'", "validation"))
        data = _get(f"prices/{day}", zone=zone)
        warnings: list = []
        out = {
            "zone": data.get("zone"),
            "country": data.get("country"),
            "date": data.get("date"),
            "currency": data.get("currency", "EUR"),
            "unit": data.get("unit", "EUR/MWh"),
            "tz": "UTC",
            "hours": _price_hours(_hours(data, warnings), warnings),
        }
        return _to_json(_flag_partial(out, warnings))
    except Exception as e:  # noqa: BLE001
        return _to_json(_error(e))


@mcp.tool()
def get_current_price(zone: str) -> str:
    """The day-ahead price for the CURRENT hour (and the next hour) in a zone.

    Args:
      zone: bidding-zone code from list_zones().

    Picks the hour in today's published prices whose UTC timestamp matches the current
    UTC hour, plus the following hour when available (null after the last hour of the
    UTC day). Returns `current_hour` and `next_hour`, each with UTC `ts`, `price_eur_mwh`
    and `price_eur_kwh`. If the current hour isn't present (data not yet published),
    returns a structured error rather than a fabricated value. Times are UTC."""
    try:
        data = _get("prices/today", zone=zone)
        hours = data.get("hours") or []
        cur_ts = _now_utc().strftime("%Y-%m-%dT%H:00:00.000Z")
        idx = next((i for i, h in enumerate(hours) if h.get("ts") == cur_ts), None)
        if idx is None:
            return _to_json(_err(
                f"no price for the current UTC hour ({cur_ts}) in zone {zone!r} — "
                "the day's prices may not be published yet", "no_data"))
        warnings: list = []
        current = _price_hours([hours[idx]], warnings)[0]
        nxt = _price_hours([hours[idx + 1]], warnings)[0] if idx + 1 < len(hours) else None
        out = {
            "zone": data.get("zone"),
            "currency": data.get("currency", "EUR"),
            "unit": data.get("unit", "EUR/MWh"),
            "tz": "UTC",
            "current_hour": current,
            "next_hour": nxt,
        }
        return _to_json(_flag_partial(out, warnings))
    except Exception as e:  # noqa: BLE001
        return _to_json(_error(e))


@mcp.tool()
def cheapest_hours(zone: str, hours: int = 4) -> str:
    """The cheapest individual hours in a zone TODAY — for load-shifting decisions.

    Args:
      zone:  bidding-zone code from list_zones().
      hours: how many cheapest hours to return (default 4, must be ≥ 1). The upstream
             API returns at most 24 (a full day). The response echoes `requested` (what
             you asked for) and `returned` (how many it actually sent — fewer if the cap
             applied or less data exists).

    Returns the hours sorted cheapest-first, each with UTC `ts`, `price_eur_mwh` and
    `price_eur_kwh`. Covers TODAY only (UTC day). For other days, fetch the series with
    get_prices(zone, "tomorrow") or price_history and compare. Times are UTC; a null
    upstream price is surfaced as null with a warning, never 0. If no prices are
    published for the query, `hours` is `[]` with a warning and `partial: true`."""
    try:
        if not isinstance(hours, int) or hours < 1:
            return _to_json(_err("hours must be a positive integer", "validation"))
        data = _get("cheapest-hours", zone=zone, n=hours)
        warnings: list = []
        rows = _price_hours(_hours(data, warnings), warnings)
        out = {
            "zone": data.get("zone"),
            "date": data.get("date"),
            "unit": data.get("unit", "EUR/MWh"),
            "tz": "UTC",
            "requested": hours,
            "returned": len(rows),
            "hours": rows,
        }
        return _to_json(_flag_partial(out, warnings))
    except Exception as e:  # noqa: BLE001
        return _to_json(_error(e))


@mcp.tool()
def price_summary() -> str:
    """Cross-zone snapshot of the latest day-ahead results, with day-over-day change.

    Takes no arguments. Returns the `date` and, for every covered zone: the day's
    average price (`avg_price_eur_mwh` + `avg_price_eur_kwh`), average load
    (`avg_load_mw`, in MW), and `price_change_pct` — the change versus the previous
    published day, as a fraction provided verbatim by the API (e.g. 0.5 ≈ +50%).
    Some zones legitimately have null values (no data for the day); those are surfaced
    as null with a warning and `partial: true`, never as 0. Best single call for a
    Europe-wide overview of where power is cheap/expensive today. Prices are EUR/MWh."""
    try:
        data = _get("summary/latest")
        warnings: list = []
        zones = []
        for z in data.get("zones", []):
            code = z.get("zone")
            avg = _num(z.get("avgPriceEur"), warnings, f"{code}.avgPriceEur")
            zones.append({
                "zone": code,
                "avg_price_eur_mwh": avg,
                "avg_price_eur_kwh": _eur_kwh(avg),
                "avg_load_mw": _num(z.get("avgLoadMw"), warnings, f"{code}.avgLoadMw"),
                "price_change_pct": _num(z.get("priceChangePct"), warnings, f"{code}.priceChangePct"),
            })
        out = {
            "date": data.get("date"),
            "unit": "EUR/MWh",
            "price_change_pct_note": "fraction vs previous published day, as provided by the API",
            "zones": zones,
        }
        return _to_json(_flag_partial(out, warnings))
    except Exception as e:  # noqa: BLE001
        return _to_json(_error(e))


@mcp.tool()
def price_history(zone: str, date_from: str, date_to: str) -> str:
    """Hourly day-ahead prices for a zone over a DATE RANGE (historical look-back).

    Args:
      zone:      bidding-zone code from list_zones().
      date_from: inclusive start date as "YYYY-MM-DD" (UTC calendar day).
      date_to:   inclusive end date as "YYYY-MM-DD". For a single past day, pass the
                 same value for both.

    Returns the zone, country, unit (EUR/MWh), the echoed `from`/`to`, and an `hours`
    array spanning the range — each hour with UTC `ts`, `price_eur_mwh` and
    `price_eur_kwh`. Use get_prices for today/tomorrow; use this for past days or
    multi-day windows. Times are UTC; missing prices are null + a warning, never 0. If
    no prices are published for the range, `hours` is `[]` with a warning and `partial: true`."""
    try:
        data = _get("prices", zone=zone, **{"from": date_from, "to": date_to})
        warnings: list = []
        out = {
            "zone": data.get("zone"),
            "country": data.get("country"),
            "unit": data.get("unit", "EUR/MWh"),
            "tz": "UTC",
            "from": data.get("from"),
            "to": data.get("to"),
            "hours": _price_hours(_hours(data, warnings), warnings),
        }
        return _to_json(_flag_partial(out, warnings))
    except Exception as e:  # noqa: BLE001
        return _to_json(_error(e))


if __name__ == "__main__":
    mcp.run(transport="streamable-http")
