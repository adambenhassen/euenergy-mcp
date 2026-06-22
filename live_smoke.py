"""Live smoke test against the real euenergy.live API — exercises EVERY tool and
underlying HTTP endpoint with parameter variations. Reads the token from the env
(EUENERGY_TOKEN; source secret.env first). Paced gently to be a good API citizen.

Run as a script: `python live_smoke.py` (exits non-zero if any call fails).

Underlying endpoints covered:
  GET /zones                         (list_zones)
  GET /summary/latest                (price_summary)
  GET /prices/today                  (get_prices, get_current_price)
  GET /prices/tomorrow               (get_prices day=tomorrow)
  GET /cheapest-hours                (cheapest_hours)
  GET /prices?from&to                (price_history)
"""

from __future__ import annotations

import datetime
import json
import time
from typing import Any, Callable

import server

PACE = 0.7       # seconds between calls — gentle on the free API
_PREVIEW = 900   # chars of each response body to echo

Result = tuple[str, bool, str, str]  # (label, ok, note, endpoint)


def _evaluate(data: Any, expect_error: bool) -> tuple[bool, str]:
    """Decide pass/fail for one response. An empty payload or a top-level error is a
    FAIL for the success path ('nothing' must not pass as success). A `partial: true`
    payload still passes — null fields are surfaced honestly, not a failure."""
    if expect_error:
        ok = isinstance(data, dict) and "error" in data
        return ok, (data.get("error", "") if isinstance(data, dict) else "")
    if isinstance(data, list):
        ok = len(data) > 0
    elif isinstance(data, dict):
        ok = len(data) > 0 and "error" not in data
    else:
        ok = False
    if ok:
        return True, "partial" if isinstance(data, dict) and data.get("partial") else ""
    note = data.get("error", "empty response") if isinstance(data, dict) else "empty/invalid"
    return False, note


def run(results: list[Result], label: str, fn: Callable[[], str], *,
        expect_error: bool = False, endpoint: str = "") -> Any:
    """Invoke one tool, record pass/fail into `results`, and echo a preview."""
    time.sleep(PACE)
    try:
        data = json.loads(fn())
    except Exception as e:  # a tool raising is itself a failure
        results.append((label, False, f"raised {type(e).__name__}: {e}", endpoint))
        print(f"\n## {label}  [FAIL] raised {e}")
        return None
    ok, note = _evaluate(data, expect_error)
    results.append((label, ok, note, endpoint))
    n = len(data) if isinstance(data, (list, dict)) else "-"
    print(f"\n## {label}  [{'OK' if ok else 'FAIL'}]  ({n} items){'  ' + note if note else ''}")
    print(json.dumps(data, indent=2)[:_PREVIEW])
    return data


def _print_summary(results: list[Result]) -> int:
    """Print the run summary; return a process exit code (0 = all passed)."""
    print("\n" + "=" * 60)
    endpoints = sorted({e for _, _, _, e in results if e})
    passed = sum(1 for _, ok, _, _ in results if ok)
    print(f"SMOKE SUMMARY: {passed}/{len(results)} calls ok across {len(endpoints)} endpoints")
    for label, ok, note, ep in results:
        print(f"  [{'OK ' if ok else 'FAIL'}] {label:42s} {ep}")
    print("\nEndpoints exercised:")
    for e in endpoints:
        print(f"  - {e}")
    return 0 if passed == len(results) else 1


def main() -> int:
    results: list[Result] = []

    def call(*args: Any, **kwargs: Any) -> Any:
        return run(results, *args, **kwargs)

    # 1) zones inventory
    zones = call("list_zones", server.list_zones, endpoint="GET /zones")
    zone = zones[0]["code"] if isinstance(zones, list) and zones else "NO5"
    print(f"\n(zone = {zone})")

    # 2) cross-zone summary
    call("price_summary", server.price_summary, endpoint="GET /summary/latest")

    # 3) today / tomorrow prices
    call("get_prices (today)", lambda: server.get_prices(zone), endpoint="GET /prices/today")
    call("get_prices (tomorrow)", lambda: server.get_prices(zone, "tomorrow"),
         endpoint="GET /prices/tomorrow")

    # 4) current hour
    call("get_current_price", lambda: server.get_current_price(zone), endpoint="GET /prices/today")

    # 5) cheapest hours
    call("cheapest_hours (n=4)", lambda: server.cheapest_hours(zone, 4),
         endpoint="GET /cheapest-hours")

    # 6) historical range (last 3 days, UTC)
    today = datetime.datetime.now(datetime.timezone.utc).date()
    frm = (today - datetime.timedelta(days=2)).isoformat()
    to = today.isoformat()
    call("price_history (3-day range)", lambda: server.price_history(zone, frm, to),
         endpoint="GET /prices?from&to")

    # 7) error boundaries — unknown zone + bad day must return structured errors
    call("get_prices (unknown zone -> error)", lambda: server.get_prices("ZZZ"),
         expect_error=True, endpoint="GET /prices/today")
    call("get_prices (bad day -> validation)", lambda: server.get_prices(zone, "yesterday"),
         expect_error=True, endpoint="(validation)")

    return _print_summary(results)


if __name__ == "__main__":
    raise SystemExit(main())
