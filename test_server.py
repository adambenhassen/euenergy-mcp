"""Unit tests for server.py — network-free.

Mock the HTTP transport / the `_get` helper. These guard the parsing helpers, the
EUR/MWh→EUR/kWh conversion, the error boundaries of every tool, and the
'missing data is surfaced as null, never a fake 0' invariant.
"""

import datetime
import json
import os

import httpx
import pytest

_FAKE_BASE = "https://example.invalid/api/v1"  # never contacted; tests mock the transport
_FAKE_URL = "http://x"                          # placeholder URL for _send transport tests

os.environ.setdefault("EUENERGY_BASE_URL", _FAKE_BASE)
os.environ.setdefault("EUENERGY_TOKEN", "test-token")

import server  # noqa: E402


# --- _num: missing vs zero ---------------------------------------------------

def test_num_distinguishes_missing_from_zero():
    w: list = []
    assert server._num(0, w, "x") == 0.0   # genuine zero stays a value
    assert server._num(None, w, "x") is None
    assert server._num("nope", w, "x") is None
    assert len(w) == 2  # the None and the unparseable both recorded


def test_num_optional_is_silent():
    assert server._num(None) is None  # no warnings list => best-effort, no record


# --- _eur_kwh: conversion + missing ------------------------------------------

def test_eur_kwh_converts_and_guards():
    assert server._eur_kwh(45.125) == 0.04512  # EUR/MWh -> EUR/kWh, rounded (banker's)
    assert server._eur_kwh(0) == 0.0           # genuine zero stays zero
    assert server._eur_kwh(None) is None       # missing stays missing, not a fake 0


# --- _price_hours: missing vs zero on the wire -------------------------------

def test_price_hours_maps_and_converts():
    w: list = []
    rows = server._price_hours([{"ts": "T0", "price": 50.0}], w)
    assert rows == [{"ts": "T0", "price_eur_mwh": 50.0, "price_eur_kwh": 0.05}]
    assert w == []


def test_price_hours_null_price_is_null_not_zero():
    w: list = []
    rows = server._price_hours([{"ts": "T0", "price": None}], w)
    assert rows[0]["price_eur_mwh"] is None
    assert rows[0]["price_eur_kwh"] is None  # NOT 0.0
    assert rows[0]["ts"] == "T0"             # the hour is still reported
    assert w  # and the miss is recorded


def test_price_hours_genuine_zero_stays_zero_no_warning():
    w: list = []
    rows = server._price_hours([{"ts": "T0", "price": 0}], w)
    assert rows[0]["price_eur_mwh"] == 0.0
    assert rows[0]["price_eur_kwh"] == 0.0
    assert w == []  # a real 0 is not a missing value


def test_price_hours_keeps_raw_mwh_unrounded():
    # the raw EUR/MWh is the source of truth and must not be rounded
    rows = server._price_hours([{"ts": "T0", "price": 50.900000000000006}], [])
    assert rows[0]["price_eur_mwh"] == 50.900000000000006


# --- _flag_partial -----------------------------------------------------------

def test_flag_partial_sets_flag_only_when_warnings():
    assert server._flag_partial({"a": 1}, []) == {"a": 1}
    out = server._flag_partial({"a": 1}, ["x: missing"])
    assert out["partial"] is True and out["warnings"] == ["x: missing"]


# --- _send: error classification (mocked transport) --------------------------

class _FakeResp:
    def __init__(self, status=200, payload=None, text=""):
        self.status_code = status
        self.is_success = 200 <= status < 300
        self.text = text
        self._payload = payload

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


@pytest.mark.parametrize("status, needle", [
    (401, "auth failed"),
    (403, "auth failed"),
    (429, "rate-limited"),
    (500, "HTTP 500"),
])
def test_send_http_errors_classified(monkeypatch, status, needle):
    monkeypatch.setattr(server._client, "request",
                        lambda *a, **k: _FakeResp(status, text="body"))
    with pytest.raises(RuntimeError, match=needle):
        server._send("GET", _FAKE_URL)


def test_send_surfaces_api_error_body(monkeypatch):
    # a 400 with {"error": "unknown_zone"} must surface that code, not a generic message
    monkeypatch.setattr(server._client, "request",
                        lambda *a, **k: _FakeResp(400, payload={"error": "unknown_zone"}))
    with pytest.raises(RuntimeError, match="unknown_zone"):
        server._send("GET", _FAKE_URL)


def test_send_network_error_classified(monkeypatch):
    def boom(*a, **k):
        raise httpx.ConnectError("down")
    monkeypatch.setattr(server._client, "request", boom)
    with pytest.raises(RuntimeError, match="Could not reach"):
        server._send("GET", _FAKE_URL)


def test_send_success_returns_json(monkeypatch):
    monkeypatch.setattr(server._client, "request",
                        lambda *a, **k: _FakeResp(200, payload={"ok": 1}))
    assert server._send("GET", _FAKE_URL) == {"ok": 1}


# --- _get: cache + Bearer injection (mocked _send) ---------------------------

def test_get_caches_and_injects_bearer(monkeypatch):
    server._cache.clear()
    calls = []

    def fake_send(method, url, **kw):
        calls.append((url, kw))
        return {"x": 1}

    monkeypatch.setattr(server, "_send", fake_send)
    a = server._get("prices/today", zone="NO5")
    b = server._get("prices/today", zone="NO5")  # within TTL -> served from cache
    assert a == b == {"x": 1}
    assert len(calls) == 1  # second call did not hit the network
    url, kw = calls[0]
    assert url.endswith("/prices/today")
    assert kw["params"] == {"zone": "NO5"}
    assert kw["headers"]["Authorization"] == f"Bearer {server._creds()[1]}"


def test_get_caches_by_params(monkeypatch):
    server._cache.clear()
    calls = 0

    def fake_send(*a, **k):
        nonlocal calls
        calls += 1
        return {"zone": k["params"].get("zone")}

    monkeypatch.setattr(server, "_send", fake_send)
    server._get("prices/today", zone="NO5")
    server._get("prices/today", zone="DE-LU")  # different params -> separate cache key
    assert calls == 2


def test_get_does_not_cache_empty(monkeypatch):
    server._cache.clear()
    calls = 0

    def fake_send(*a, **k):
        nonlocal calls
        calls += 1
        return {}

    monkeypatch.setattr(server, "_send", fake_send)
    server._get("zones")
    server._get("zones")
    assert calls == 2  # transient-empty result must not be pinned for the TTL


# --- tool wrappers (mocked _get) ---------------------------------------------

def test_list_zones_maps_fields(monkeypatch):
    monkeypatch.setattr(server, "_get", lambda *a, **k: {"zones": [
        {"code": "NO5", "eic": "10Y...", "country": "NO", "label": "NO5 (West)",
         "resolution": "PT60M", "currency": "EUR", "lat": 60.4, "lon": 5.3}]})
    out = json.loads(server.list_zones())
    assert out[0]["code"] == "NO5" and out[0]["label"] == "NO5 (West)"
    assert out[0]["resolution"] == "PT60M"


def test_list_zones_error_boundary(monkeypatch):
    monkeypatch.setattr(server, "_get", _raise(RuntimeError("api down")))
    out = json.loads(server.list_zones())
    assert out["error"] == "api down" and out["error_type"] == "RuntimeError"


def test_get_prices_maps_and_converts(monkeypatch):
    monkeypatch.setattr(server, "_get", lambda path, **k: {
        "zone": "NO5", "country": "NO", "currency": "EUR", "unit": "EUR/MWh",
        "date": "2026-06-22", "hours": [{"ts": "2026-06-22T00:00:00.000Z", "price": 45.0}]})
    out = json.loads(server.get_prices("NO5"))
    assert out["zone"] == "NO5" and out["tz"] == "UTC"
    assert out["hours"][0]["price_eur_mwh"] == 45.0
    assert out["hours"][0]["price_eur_kwh"] == 0.045
    assert "partial" not in out


def test_get_prices_uses_day_path(monkeypatch):
    seen = {}
    monkeypatch.setattr(server, "_get", lambda path, **k: seen.setdefault("path", path) or {"hours": []})
    server.get_prices("NO5", day="tomorrow")
    assert seen["path"] == "prices/tomorrow"


def test_get_prices_rejects_bad_day(monkeypatch):
    out = json.loads(server.get_prices("NO5", day="yesterday"))
    assert out["error_type"] == "validation"


def test_get_prices_null_price_flags_partial(monkeypatch):
    monkeypatch.setattr(server, "_get", lambda path, **k: {
        "zone": "NO5", "hours": [{"ts": "T0", "price": None}]})
    out = json.loads(server.get_prices("NO5"))
    assert out["partial"] is True and out["warnings"]
    assert out["hours"][0]["price_eur_mwh"] is None


def test_get_prices_error_boundary(monkeypatch):
    monkeypatch.setattr(server, "_get", _raise(RuntimeError("euenergy HTTP 400: unknown_zone")))
    out = json.loads(server.get_prices("ZZZ"))
    assert "unknown_zone" in out["error"]


def test_get_current_price_picks_current_hour(monkeypatch):
    monkeypatch.setattr(server, "_get", lambda path, **k: {"zone": "NO5", "hours": [
        {"ts": "2026-06-22T09:00:00.000Z", "price": 30.0},
        {"ts": "2026-06-22T10:00:00.000Z", "price": 40.0},
        {"ts": "2026-06-22T11:00:00.000Z", "price": 50.0}]})
    monkeypatch.setattr(server, "_now_utc",
                        lambda: datetime.datetime(2026, 6, 22, 10, 30, tzinfo=datetime.timezone.utc))
    out = json.loads(server.get_current_price("NO5"))
    assert out["current_hour"]["ts"] == "2026-06-22T10:00:00.000Z"
    assert out["current_hour"]["price_eur_mwh"] == 40.0
    assert out["next_hour"]["price_eur_mwh"] == 50.0


def test_get_current_price_last_hour_next_is_null(monkeypatch):
    monkeypatch.setattr(server, "_get", lambda path, **k: {"zone": "NO5", "hours": [
        {"ts": "2026-06-22T23:00:00.000Z", "price": 30.0}]})
    monkeypatch.setattr(server, "_now_utc",
                        lambda: datetime.datetime(2026, 6, 22, 23, 5, tzinfo=datetime.timezone.utc))
    out = json.loads(server.get_current_price("NO5"))
    assert out["current_hour"]["price_eur_mwh"] == 30.0
    assert out["next_hour"] is None


def test_get_current_price_missing_hour_is_error_not_zero(monkeypatch):
    monkeypatch.setattr(server, "_get", lambda path, **k: {"zone": "NO5", "hours": [
        {"ts": "2026-06-22T09:00:00.000Z", "price": 30.0}]})
    monkeypatch.setattr(server, "_now_utc",
                        lambda: datetime.datetime(2026, 6, 22, 15, 0, tzinfo=datetime.timezone.utc))
    out = json.loads(server.get_current_price("NO5"))
    assert out["error_type"] == "no_data"
    assert "current_hour" not in out  # no fabricated value


def test_get_current_price_error_boundary(monkeypatch):
    monkeypatch.setattr(server, "_get", _raise(RuntimeError("boom")))
    assert "boom" in json.loads(server.get_current_price("NO5"))["error"]


def test_cheapest_hours_maps_and_counts(monkeypatch):
    monkeypatch.setattr(server, "_get", lambda path, **k: {
        "zone": "NO5", "date": "2026-06-22", "unit": "EUR/MWh", "n": 2,
        "hours": [{"ts": "T1", "price": 10.0}, {"ts": "T2", "price": 12.0}]})
    out = json.loads(server.cheapest_hours("NO5", hours=2))
    assert out["requested"] == 2 and out["returned"] == 2
    assert out["hours"][0]["price_eur_kwh"] == 0.01


def test_cheapest_hours_error_boundary(monkeypatch):
    monkeypatch.setattr(server, "_get", _raise(RuntimeError("rate-limited (HTTP 429)")))
    assert "429" in json.loads(server.cheapest_hours("NO5"))["error"]


def test_price_summary_maps_and_converts(monkeypatch):
    monkeypatch.setattr(server, "_get", lambda *a, **k: {"date": "2026-06-22", "zones": [
        {"zone": "NO5", "avgPriceEur": 49.0, "avgLoadMw": 1578.0, "priceChangePct": 0.55}]})
    out = json.loads(server.price_summary())
    z = out["zones"][0]
    assert z["avg_price_eur_mwh"] == 49.0 and z["avg_price_eur_kwh"] == 0.049
    assert z["avg_load_mw"] == 1578.0 and z["price_change_pct"] == 0.55
    assert "partial" not in out


def test_price_summary_null_zone_flags_partial_not_zero(monkeypatch):
    # UA-BEI legitimately reports nulls — they must stay null, never become 0
    monkeypatch.setattr(server, "_get", lambda *a, **k: {"date": "2026-06-22", "zones": [
        {"zone": "UA-BEI", "avgPriceEur": None, "avgLoadMw": None, "priceChangePct": None}]})
    out = json.loads(server.price_summary())
    z = out["zones"][0]
    assert z["avg_price_eur_mwh"] is None and z["avg_price_eur_kwh"] is None
    assert z["avg_load_mw"] is None and z["price_change_pct"] is None
    assert out["partial"] is True and out["warnings"]


def test_price_summary_error_boundary(monkeypatch):
    monkeypatch.setattr(server, "_get", _raise(RuntimeError("api down")))
    assert "api down" in json.loads(server.price_summary())["error"]


def test_price_history_passes_from_to_and_maps(monkeypatch):
    seen = {}

    def fake_get(path, **k):
        seen.update(path=path, params=k)
        return {"zone": "NO5", "country": "NO", "unit": "EUR/MWh",
                "from": "2026-06-20", "to": "2026-06-22",
                "hours": [{"ts": "2026-06-20T00:00:00.000Z", "price": 31.0, "currency": "EUR"}]}

    monkeypatch.setattr(server, "_get", fake_get)
    out = json.loads(server.price_history("NO5", "2026-06-20", "2026-06-22"))
    assert seen["path"] == "prices"
    assert seen["params"] == {"zone": "NO5", "from": "2026-06-20", "to": "2026-06-22"}
    assert out["from"] == "2026-06-20" and out["to"] == "2026-06-22"
    assert out["hours"][0]["price_eur_kwh"] == 0.031


def test_price_history_error_boundary(monkeypatch):
    monkeypatch.setattr(server, "_get", _raise(RuntimeError("from_and_to_required")))
    assert "from_and_to_required" in json.loads(server.price_history("NO5", "", ""))["error"]


# --- _send: non-JSON 2xx body is classified, not surfaced as an internal bug ---

def test_send_non_json_success_raises_runtime_error(monkeypatch):
    monkeypatch.setattr(server._client, "request",
                        lambda *a, **k: _FakeResp(200, payload=None, text="<html>oops</html>"))
    with pytest.raises(RuntimeError, match="non-JSON"):
        server._send("GET", _FAKE_URL)


# --- null / empty hours: schema-drift safety + honest "no data" ---------------

def test_get_prices_null_hours_coerced_not_typeerror(monkeypatch):
    # a present-but-null `hours` is a "no data published" shape, NOT an internal bug
    monkeypatch.setattr(server, "_get", lambda path, **k: {"zone": "NO5", "hours": None})
    out = json.loads(server.get_prices("NO5"))
    assert "error_type" not in out          # not surfaced as a TypeError
    assert out["hours"] == []
    assert out["partial"] is True and any("no prices" in w for w in out["warnings"])


def test_get_prices_empty_hours_flags_partial(monkeypatch):
    monkeypatch.setattr(server, "_get", lambda path, **k: {"zone": "NO5", "hours": []})
    out = json.loads(server.get_prices("NO5"))
    assert out["hours"] == []
    assert out["partial"] is True and any("no prices" in w for w in out["warnings"])


def test_get_current_price_null_hours_is_no_data_not_typeerror(monkeypatch):
    monkeypatch.setattr(server, "_get", lambda path, **k: {"zone": "NO5", "hours": None})
    monkeypatch.setattr(server, "_now_utc",
                        lambda: datetime.datetime(2026, 6, 22, 10, 0, tzinfo=datetime.timezone.utc))
    out = json.loads(server.get_current_price("NO5"))
    assert out["error_type"] == "no_data"   # honest, not "TypeError"


def test_get_prices_unparseable_price_is_null_not_error(monkeypatch):
    # schema drift (a string price) must surface as null+partial, not an internal error_type
    monkeypatch.setattr(server, "_get", lambda path, **k: {
        "zone": "NO5", "hours": [{"ts": "T0", "price": "n/a"}]})
    out = json.loads(server.get_prices("NO5"))
    assert "error_type" not in out
    assert out["hours"][0]["price_eur_mwh"] is None
    assert out["partial"] is True


# --- cheapest_hours: clamp divergence + input validation ----------------------

def test_cheapest_hours_clamp_divergence_surfaced(monkeypatch):
    # request 50, upstream returns its 24-hour cap -> requested/returned must diverge
    monkeypatch.setattr(server, "_get", lambda path, **k: {
        "zone": "NO5", "date": "2026-06-22",
        "hours": [{"ts": f"T{i}", "price": float(i)} for i in range(24)]})
    out = json.loads(server.cheapest_hours("NO5", hours=50))
    assert out["requested"] == 50 and out["returned"] == 24


def test_cheapest_hours_rejects_nonpositive(monkeypatch):
    # must fail fast WITHOUT hitting the network
    monkeypatch.setattr(server, "_get", _raise(AssertionError("should not be called")))
    out = json.loads(server.cheapest_hours("NO5", hours=0))
    assert out["error_type"] == "validation"


# --- next_hour present but its price is null flips partial ---------------------

def test_get_current_price_null_next_hour_flags_partial(monkeypatch):
    monkeypatch.setattr(server, "_get", lambda path, **k: {"zone": "NO5", "hours": [
        {"ts": "2026-06-22T10:00:00.000Z", "price": 40.0},
        {"ts": "2026-06-22T11:00:00.000Z", "price": None}]})
    monkeypatch.setattr(server, "_now_utc",
                        lambda: datetime.datetime(2026, 6, 22, 10, 30, tzinfo=datetime.timezone.utc))
    out = json.loads(server.get_current_price("NO5"))
    assert out["current_hour"]["price_eur_mwh"] == 40.0   # current still real
    assert out["next_hour"]["price_eur_mwh"] is None       # next null, not faked
    assert out["partial"] is True and out["warnings"]


# --- _error carries the exception class for schema-drift bugs ------------------

def test_tool_surfaces_non_runtime_error_class(monkeypatch):
    # a KeyError (internal/schema-drift bug) surfaces as error_type "KeyError",
    # distinct from a classified RuntimeError API failure
    monkeypatch.setattr(server, "_get", _raise(KeyError("zones")))
    out = json.loads(server.list_zones())
    assert out["error_type"] == "KeyError"


# --- _TTLCache expiry + _require_env fail-fast --------------------------------

def test_ttlcache_expires():
    c = server._TTLCache(ttl=0)   # ttl=0 -> any elapsed time is already expired
    c.set("k", {"x": 1})
    assert c.get("k") is None     # the expiry branch, not just hit/miss-by-key


def test_require_env_raises_on_missing(monkeypatch):
    monkeypatch.delenv("DEFINITELY_UNSET_VAR", raising=False)
    with pytest.raises(RuntimeError, match="DEFINITELY_UNSET_VAR"):
        server._require_env("DEFINITELY_UNSET_VAR")


# --- helpers -----------------------------------------------------------------

def _raise(exc):
    def f(*a, **k):
        raise exc
    return f
