#!/usr/bin/env python3
"""Coverage-and-gate evaluation for the FVD-EXPLORATORY-006 OKX|Gate.io estimand.

Producer prerequisite only (docs/exploratory_protocol_v1.md section 4 and the
frozen `research_state/exploratory_run_manifest_2026-11-29.json`): fetch the
free public OKX 1h history-candles and settled funding, plus Gate.io 1h candles
and settled funding, over the verified OKX|Gate.io funding intersection; verify
per-series completeness; then evaluate whether the unchanged FVD053 anchor
prerequisites (both-leg executable 1h prices, prior-90-date 80th-percentile
threshold with the 30-observation minimum and no fallback) are satisfiable.

This script computes NO signal, NO selection, NO ledger and NO outcome. It
records `signal_computed=false`, `backtest_completed=false` and
`performance_metrics_computed=false` in every artifact. Gate.io settled-funding
timestamps carry sub-minute jitter and are used at their actual timestamps.
No credentials, no paid endpoints, no live/paper trading.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from cross_venue_funding_dispersion.signals import (
    dispersion_from_venue_histories,
    normalize_funding_rate,
    prior_daily_threshold,
)

OKX = "https://www.okx.com/api/v5"
GATE_FUTURES = "https://api.gateio.ws/api/v4/futures/usdt"
TIMEOUT_SECONDS = 15
PAGE_DELAY_SECONDS = 0.15
USER_AGENT = "cross-venue-funding-dispersion-research/2.2"

UNDERLYINGS = ("BTC", "ETH", "SOL", "AVAX")
OKX_INST_ID = {u: f"{u}-USDT-SWAP" for u in UNDERLYINGS}
GATE_CONTRACT = {u: f"{u}_USDT" for u in UNDERLYINGS}

# Verified OKX|Gate.io settled-funding intersection (probe 46214988871 +
# gateio_funding_depth_probe_2026-11-28).
INTERSECTION_START_UTC = "2026-08-26T16:00:00Z"
INTERSECTION_END_UTC = "2026-11-28T08:00:00Z"

# Frozen FVD053 prerequisites reused unchanged (never relaxed here).
ANCHOR_PARAMS = {
    "dispersion_lookback_hours": 24,
    "entry_percentile": 80,
    "holding_hours": 24,
    "portfolio_tail_fraction": 0.1,
    "minimum_eligible_venues": 2,
    "threshold_lookback_days": 90,
    "threshold_minimum_observations": 30,
    "daily_cutoff_utc": "23:00",
}
FUNDING_INTERVAL_HOURS = 8.0
GATE_FUNDING_JITTER_TOLERANCE_SECONDS = 90
MAX_OKX_FUNDING_PAGES = 12
MAX_OKX_CANDLE_PAGES = 16
MAX_GATE_CANDLE_PAGES = 8
GATE_CANDLE_PAGE_HOURS = 900


def utc_iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def utc_ms(value: str | datetime) -> int:
    if isinstance(value, datetime):
        parsed = value
    else:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("timestamp must be timezone-aware")
    return int(parsed.astimezone(timezone.utc).timestamp() * 1000)


def fetch_json(url: str, opener=None, timeout: int = TIMEOUT_SECONDS) -> tuple[Any, dict[str, Any]]:
    """One bounded unauthenticated GET; record exact response bytes hash."""
    req = Request(url, headers={"User-Agent": USER_AGENT}, method="GET")
    open_fn = opener or urlopen
    metadata: dict[str, Any] = {
        "url": url,
        "method": "GET",
        "http_status": None,
        "response_bytes_read": None,
        "response_sha256": None,
        "error": None,
    }
    raw = b""
    start = time.monotonic()
    try:
        with open_fn(req, timeout=timeout) as response:
            raw = response.read()
            metadata["http_status"] = response.status
    except HTTPError as exc:
        metadata["http_status"] = exc.code
        metadata["error"] = f"HTTPError {exc.code}"
        try:
            raw = exc.read()
        except Exception:
            raw = b""
    except (URLError, TimeoutError, OSError) as exc:
        metadata["error"] = f"{type(exc).__name__}: {exc}"
        raw = b""
    except Exception as exc:
        metadata["error"] = f"{type(exc).__name__}: {exc}"
        raw = b""
    finally:
        metadata["latency_ms"] = round((time.monotonic() - start) * 1000, 1)
    if raw:
        metadata["response_bytes_read"] = len(raw)
        metadata["response_sha256"] = hashlib.sha256(raw).hexdigest()
        try:
            return json.loads(raw.decode("utf-8")), metadata
        except (UnicodeDecodeError, json.JSONDecodeError):
            metadata["error"] = metadata["error"] or "non-json"
            return None, metadata
    return None, metadata


def fetch_okx_funding(inst_id: str, start_ms: int, end_ms: int, opener=None) -> tuple[list[dict], dict]:
    rows_all: list[dict] = []
    cursor = None
    pages: list[dict] = []
    stop_reason = "max_pages_reached"
    for _ in range(MAX_OKX_FUNDING_PAGES):
        params = {"instId": inst_id, "limit": "400"}
        if cursor is not None:
            params["after"] = str(cursor)
        parsed, meta = fetch_json(OKX + "/public/funding-rate-history?" + urlencode(params), opener=opener)
        meta["page"] = len(pages) + 1
        pages.append(meta)
        data = parsed.get("data", []) if isinstance(parsed, dict) else []
        if not data:
            stop_reason = "no_rows_or_request_failed"
            break
        for row in data:
            try:
                ts = int(row["fundingTime"])
                rate = float(row["fundingRate"])
            except (TypeError, ValueError, KeyError):
                continue
            if start_ms <= ts <= end_ms:
                rows_all.append({"time": ts, "rate": rate})
        try:
            oldest = min(int(r["fundingTime"]) for r in data)
        except (TypeError, ValueError, KeyError):
            stop_reason = "timestamp_missing"
            break
        if oldest <= start_ms:
            stop_reason = "window_start_reached"
            break
        cursor = oldest
        if len(data) < 400:
            stop_reason = "page_not_full"
            break
        time.sleep(PAGE_DELAY_SECONDS)
    return rows_all, {"pages": pages, "pages_received": len(pages), "stop_reason": stop_reason}


def fetch_okx_candles(inst_id: str, start_ms: int, end_ms: int, opener=None) -> tuple[list[dict], dict]:
    rows_all: list[dict] = []
    cursor = None
    pages: list[dict] = []
    stop_reason = "max_pages_reached"
    for _ in range(MAX_OKX_CANDLE_PAGES):
        params = {"instId": inst_id, "bar": "1H", "limit": "300"}
        if cursor is not None:
            params["after"] = str(cursor)
        parsed, meta = fetch_json(OKX + "/market/history-candles?" + urlencode(params), opener=opener)
        meta["page"] = len(pages) + 1
        pages.append(meta)
        data = parsed.get("data", []) if isinstance(parsed, dict) else []
        if not data:
            stop_reason = "no_rows_or_request_failed"
            break
        for row in data:
            try:
                ts = int(row[0])
                opening = float(row[1])
                close = float(row[4])
            except (TypeError, ValueError, IndexError):
                continue
            if start_ms <= ts <= end_ms:
                rows_all.append({"time": ts, "open": opening, "close": close})
        try:
            oldest = min(int(r[0]) for r in data)
        except (TypeError, ValueError, IndexError):
            stop_reason = "timestamp_missing"
            break
        if oldest <= start_ms:
            stop_reason = "window_start_reached"
            break
        cursor = oldest
        if len(data) < 300:
            stop_reason = "page_not_full"
            break
        time.sleep(PAGE_DELAY_SECONDS)
    return rows_all, {"pages": pages, "pages_received": len(pages), "stop_reason": stop_reason}


def fetch_gate_funding(contract: str, start_ms: int, end_ms: int, opener=None) -> tuple[list[dict], dict]:
    url = (f"{GATE_FUTURES}/funding_rate?{urlencode({
        'contract': contract,
        'from': int(start_ms // 1000),
        'to': int(end_ms // 1000) + 1,
        'limit': 1000,
    })}")
    parsed, meta = fetch_json(url, opener=opener)
    rows: list[dict] = []
    malformed = 0
    if isinstance(parsed, list):
        for item in parsed:
            if not isinstance(item, dict):
                malformed += 1
                continue
            try:
                ts = int(round(float(item["t"]) * 1000))
                rate = float(item["r"])
            except (KeyError, TypeError, ValueError):
                malformed += 1
                continue
            if start_ms <= ts <= end_ms:
                rows.append({"time": ts, "rate": rate})
    return rows, {"pages": [meta], "pages_received": 1,
                  "stop_reason": "single_page", "malformed_rows": malformed}


def fetch_gate_candles(contract: str, start_ms: int, end_ms: int, opener=None) -> tuple[list[dict], dict]:
    pages: list[dict] = []
    collected: dict[int, dict] = {}
    cursor_end = end_ms
    stop_reason = "page_cap_reached"
    for _ in range(MAX_GATE_CANDLE_PAGES):
        if cursor_end <= start_ms:
            stop_reason = "window_covered"
            break
        page_from = max(start_ms, cursor_end - GATE_CANDLE_PAGE_HOURS * 3_600_000)
        url = (f"{GATE_FUTURES}/candlesticks?{urlencode({
            'contract': contract,
            'interval': '1h',
            'from': int(page_from // 1000),
            'to': int(cursor_end // 1000),
        })}")
        parsed, meta = fetch_json(url, opener=opener)
        page_rows = parsed if isinstance(parsed, list) else []
        pages.append({"request_meta": meta, "rows": len(page_rows),
                      "from_utc": utc_iso(page_from), "to_utc": utc_iso(cursor_end)})
        added = 0
        for item in page_rows:
            if not isinstance(item, dict):
                continue
            try:
                ts = int(item["t"]) * 1000
                opening = float(item["o"])
                close = float(item["c"])
            except (KeyError, TypeError, ValueError):
                continue
            collected[ts] = {"time": ts, "open": opening, "close": close}
            added += 1
        if added == 0:
            stop_reason = "empty_page"
            break
        cursor_end = min(collected) - 3_600_000
    rows = [collected[t] for t in sorted(collected) if start_ms <= t <= end_ms]
    return rows, {"pages": pages, "pages_received": len(pages), "stop_reason": stop_reason}


def funding_coverage(rows: list[dict], start_ms: int, end_ms: int,
                     interval_hours: float = FUNDING_INTERVAL_HOURS,
                     jitter_tolerance_seconds: int = GATE_FUNDING_JITTER_TOLERANCE_SECONDS) -> dict[str, Any]:
    """Completeness of an 8h settled-funding series over [start_ms, end_ms].

    Missing settlements are counted against the exact expected 8h grid with a
    small documented jitter tolerance (Gate.io stamps settlements a few seconds
    after the boundary). Any row that cannot be matched to a distinct grid slot
    is reported, never silently dropped.
    """
    step = int(interval_hours * 3_600_000)
    tolerance = jitter_tolerance_seconds * 1000
    slots: list[int] = []
    t = start_ms
    while t <= end_ms:
        slots.append(t)
        t += step
    used: set[int] = set()
    duplicates = 0
    unaligned = 0
    for row in sorted(rows, key=lambda r: r["time"]):
        if not (start_ms - tolerance <= row["time"] <= end_ms + tolerance):
            continue
        best = None
        best_delta = None
        for slot in slots:
            delta = abs(row["time"] - slot)
            if delta <= tolerance and (best_delta is None or delta < best_delta):
                best, best_delta = slot, delta
        if best is None:
            unaligned += 1
            continue
        if best in used:
            duplicates += 1
            continue
        used.add(best)
    missing = [utc_iso(slot) for slot in slots if slot not in used]
    return {
        "window_start_utc": utc_iso(start_ms),
        "window_end_utc": utc_iso(end_ms),
        "expected_settlements": len(slots),
        "observed_settlements": len(used),
        "row_count": len(rows),
        "duplicate_rows_for_slot": duplicates,
        "rows_outside_tolerance": unaligned,
        "missing_settlement_count": len(missing),
        "missing_settlements_utc": missing[:50],
        "missing_settlements_truncated": len(missing) > 50,
        "interval_hours": interval_hours,
        "jitter_tolerance_seconds": jitter_tolerance_seconds,
        "first_observed_utc": utc_iso(min(r["time"] for r in rows)) if rows else None,
        "last_observed_utc": utc_iso(max(r["time"] for r in rows)) if rows else None,
    }


def hour_coverage(rows: list[dict], start_ms: int, end_ms: int,
                  max_missing_listed: int = 200) -> dict[str, Any]:
    expected = list(range(start_ms, end_ms + 1, 3_600_000))
    observed_rows = [row for row in rows if start_ms <= row["time"] <= end_ms]
    observed = sorted({row["time"] for row in observed_rows})
    observed_set = set(observed)
    missing = [t for t in expected if t not in observed_set]
    return {
        "window_start_utc": utc_iso(start_ms),
        "window_end_utc": utc_iso(end_ms),
        "expected_hour_slots": len(expected),
        "observed_hour_slots": len(observed),
        "rows_in_window": len(observed_rows),
        "duplicate_rows": len(observed_rows) - len(observed),
        "missing_hour_slots": len(missing),
        "missing_hours_truncated": len(missing) > max_missing_listed,
        "missing_hour_timestamps_utc": [utc_iso(t) for t in missing[:max_missing_listed]],
        "first_observed_utc": utc_iso(observed[0]) if observed else None,
        "last_observed_utc": utc_iso(observed[-1]) if observed else None,
    }


def _funding_observations(rows: list[dict], start_ms: int, end_ms: int,
                          interval_hours: float, venue: str) -> list[dict[str, Any]]:
    return [
        {
            "timestamp": utc_iso(row["time"]),
            "original_rate": row["rate"],
            "interval_hours": interval_hours,
            "venue": venue,
            "rate_8h": normalize_funding_rate(row["rate"], interval_hours),
        }
        for row in rows
        if start_ms <= row["time"] <= end_ms
    ]


def daily_dispersion_series(funding: dict[str, dict[str, list[dict]]], start_utc: str,
                            end_utc: str, lookback_hours: int) -> dict[str, dict[str, float | None]]:
    """Per UTC date, per underlying: 2-venue dispersion of 8h-normalized funding.

    Mirrors the frozen FVD053 daily snapshot: one observation per date at the
    23:00 UTC cutoff, a 24h lookback window, at least two venues and a 24h
    maximum staleness. No value is forward-filled or invented.
    """
    start_ms = utc_ms(start_utc)
    end_ms = utc_ms(end_utc)
    lookback_ms = lookback_hours * 3_600_000
    daily: dict[str, dict[str, float | None]] = {}
    day = datetime.fromisoformat(start_utc.replace("Z", "+00:00")).astimezone(timezone.utc)
    day = day.replace(hour=0, minute=0, second=0, microsecond=0)
    while day <= datetime.fromisoformat(end_utc.replace("Z", "+00:00")):
        signal_time = day.replace(hour=23, minute=0, second=0, microsecond=0)
        st_ms = int(signal_time.timestamp() * 1000)
        if st_ms > end_ms:
            day += timedelta(days=1)
            continue
        ws_ms = st_ms - lookback_ms
        day_str = day.date().isoformat()
        daily[day_str] = {}
        for u in UNDERLYINGS:
            histories = {
                "OKX": _funding_observations(funding[u]["OKX"], ws_ms - lookback_ms, st_ms,
                                             FUNDING_INTERVAL_HOURS, "OKX"),
                "Gate.io": _funding_observations(funding[u]["Gate.io"], ws_ms - lookback_ms, st_ms,
                                                 FUNDING_INTERVAL_HOURS, "Gate.io"),
            }
            if not histories["OKX"] or not histories["Gate.io"]:
                daily[day_str][u] = None
                continue
            dispersion, _means = dispersion_from_venue_histories(
                histories,
                utc_iso(ws_ms),
                utc_iso(st_ms),
                minimum_venues=ANCHOR_PARAMS["minimum_eligible_venues"],
                max_staleness_hours=float(lookback_hours),
            )
            daily[day_str][u] = dispersion
        day += timedelta(days=1)
    return daily


def evaluate_prerequisites(daily: dict[str, dict[str, float | None]],
                           candles: dict[str, dict[str, dict[int, dict]]],
                           start_utc: str, end_utc: str) -> dict[str, Any]:
    """Evaluate, without computing any signal, whether the anchor prerequisites hold."""
    start_ms = utc_ms(start_utc)
    end_ms = utc_ms(end_utc)
    samples_by_u: dict[str, list[dict]] = {u: [] for u in UNDERLYINGS}
    for day_str in sorted(daily):
        for u in UNDERLYINGS:
            disp = daily[day_str].get(u)
            if disp is not None:
                samples_by_u[u].append({"date": day_str, "snapshot_time_utc": "23:00:00",
                                        "dispersion": disp})
    dates_with_dispersion = sum(
        1 for d in daily if any(daily[d].get(u) is not None for u in UNDERLYINGS)
    )
    threshold_eligible_underlying_dates = 0
    threshold_eligible_dates = 0
    executable_dates = 0
    date_detail: list[dict[str, Any]] = []
    for day_str in sorted(daily):
        day_date = datetime.fromisoformat(day_str).date()
        entry_ms = int(datetime(day_date.year, day_date.month, day_date.day, 23, 0,
                                tzinfo=timezone.utc).timestamp() * 1000)
        exit_ms = entry_ms + ANCHOR_PARAMS["holding_hours"] * 3_600_000
        eligible_this_date = 0
        missing_prices: list[dict] = []
        for u in UNDERLYINGS:
            disp = daily[day_str].get(u)
            if disp is None:
                continue
            threshold = prior_daily_threshold(
                samples_by_u[u], day_str, ANCHOR_PARAMS["entry_percentile"],
                lookback_days=ANCHOR_PARAMS["threshold_lookback_days"],
                minimum_observations=ANCHOR_PARAMS["threshold_minimum_observations"],
            )
            if threshold is None:
                continue
            eligible_this_date += 1
            threshold_eligible_underlying_dates += 1
            for venue in ("OKX", "Gate.io"):
                for label, t_ms in (("entry", entry_ms), ("exit", exit_ms)):
                    if candles[u][venue].get(t_ms) is None:
                        missing_prices.append({"underlying": u, "venue": venue,
                                               "leg": label, "timestamp_utc": utc_iso(t_ms)})
        if eligible_this_date:
            threshold_eligible_dates += 1
            if not missing_prices:
                executable_dates += 1
            date_detail.append({
                "date_utc": day_str,
                "threshold_eligible_underlyings": eligible_this_date,
                "both_leg_entry_exit_prices_available": not missing_prices,
                "missing_prices": missing_prices,
            })
    return {
        "dates_evaluated": len(daily),
        "dates_with_dispersion": dates_with_dispersion,
        "threshold_eligible_dates": threshold_eligible_dates,
        "threshold_eligible_underlying_dates": threshold_eligible_underlying_dates,
        "dates_with_both_leg_entry_exit_prices": executable_dates,
        "date_detail": date_detail,
        "threshold_rule": {
            "lookback_days": ANCHOR_PARAMS["threshold_lookback_days"],
            "percentile": ANCHOR_PARAMS["entry_percentile"],
            "minimum_observations": ANCHOR_PARAMS["threshold_minimum_observations"],
            "quantile": "linear/type-7",
            "current_date_excluded": True,
            "fallback_allowed": False,
        },
        "_samples_by_u": samples_by_u,
        "_start_ms": start_ms,
        "_end_ms": end_ms,
    }


def _series_digest(rows: list[dict]) -> dict[str, Any]:
    canonical = [{"time": r["time"], "open": r["open"], "close": r["close"]}
                 for r in sorted(rows, key=lambda r: r["time"])]
    payload = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode()
    return {
        "row_count": len(canonical),
        "first_time_utc": utc_iso(canonical[0]["time"]) if canonical else None,
        "last_time_utc": utc_iso(canonical[-1]["time"]) if canonical else None,
        "sha256": hashlib.sha256(payload).hexdigest(),
    }


def run_gate_check(opener=None, start_utc: str = INTERSECTION_START_UTC,
                   end_utc: str = INTERSECTION_END_UTC) -> dict[str, Any]:
    """Fetch the free public series and evaluate the anchor prerequisites only."""
    start_ms = utc_ms(start_utc)
    end_ms = utc_ms(end_utc)
    fetch_end_ms = end_ms + ANCHOR_PARAMS["holding_hours"] * 3_600_000

    funding: dict[str, dict[str, list[dict]]] = {}
    candles: dict[str, dict[str, list[dict]]] = {}
    fetch_meta: dict[str, Any] = {}
    for u in UNDERLYINGS:
        okx_f, okx_fm = fetch_okx_funding(OKX_INST_ID[u], start_ms, end_ms, opener=opener)
        gate_f, gate_fm = fetch_gate_funding(GATE_CONTRACT[u], start_ms, end_ms, opener=opener)
        okx_c, okx_cm = fetch_okx_candles(OKX_INST_ID[u], start_ms, fetch_end_ms, opener=opener)
        gate_c, gate_cm = fetch_gate_candles(GATE_CONTRACT[u], start_ms, fetch_end_ms, opener=opener)
        funding[u] = {"OKX": okx_f, "Gate.io": gate_f}
        candles[u] = {"OKX": okx_c, "Gate.io": gate_c}
        fetch_meta[u] = {"okx_funding": okx_fm, "gateio_funding": gate_fm,
                         "okx_candles": okx_cm, "gateio_candles": gate_cm}

    funding_cov = {
        u: {venue: funding_coverage(funding[u][venue], start_ms, end_ms)
            for venue in ("OKX", "Gate.io")}
        for u in UNDERLYINGS
    }
    candle_cov = {
        u: {venue: hour_coverage(candles[u][venue], start_ms, fetch_end_ms)
            for venue in ("OKX", "Gate.io")}
        for u in UNDERLYINGS
    }

    daily = daily_dispersion_series(funding, start_utc, end_utc,
                                    ANCHOR_PARAMS["dispersion_lookback_hours"])
    candle_maps = {
        u: {venue: {row["time"]: row for row in candles[u][venue]}
            for venue in ("OKX", "Gate.io")}
        for u in UNDERLYINGS
    }
    prerequisites = evaluate_prerequisites(daily, candle_maps, start_utc, end_utc)
    prerequisites.pop("_samples_by_u", None)
    prerequisites.pop("_start_ms", None)
    prerequisites.pop("_end_ms", None)

    funding_complete = all(
        funding_cov[u][v]["missing_settlement_count"] == 0
        and funding_cov[u][v]["duplicate_rows_for_slot"] == 0
        and funding_cov[u][v]["rows_outside_tolerance"] == 0
        for u in UNDERLYINGS for v in ("OKX", "Gate.io")
    )
    candle_complete = all(
        candle_cov[u][v]["missing_hour_slots"] == 0 and candle_cov[u][v]["duplicate_rows"] == 0
        for u in UNDERLYINGS for v in ("OKX", "Gate.io")
    )
    threshold_ok = prerequisites["threshold_eligible_dates"] > 0
    prices_ok = (prerequisites["dates_with_both_leg_entry_exit_prices"]
                 == prerequisites["threshold_eligible_dates"] > 0)

    gate = {
        "funding_completeness_gate": "PASS" if funding_complete else "FAIL",
        "candle_completeness_gate": "PASS" if candle_complete else "FAIL",
        "threshold_history_gate": "PASS" if threshold_ok else "FAIL",
        "executable_price_gate": "PASS" if prices_ok else "FAIL",
        "contract_identity_gate": "CANDIDATE_NOT_VERIFIED",
    }
    all_pass = all(gate[k] == "PASS" for k in gate if k != "contract_identity_gate")

    return {
        "schema_version": "okx-gateio-overlap-gate-v1",
        "run_type": "fvd_exploratory_006_coverage_gate",
        "experiment_id": "FVD-EXPLORATORY-006",
        "status": "EXPLORATORY_ONLY",
        "confirmatory_status_preserved": "BLOCKED_DATA_GATE",
        "historical_point_in_time_market_cap_gate": "BLOCKED",
        "signal_computed": False,
        "backtest_completed": False,
        "performance_metrics_computed": False,
        "observed_at_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "window_start_utc": start_utc,
        "window_end_utc": end_utc,
        "fetch_end_utc": utc_iso(fetch_end_ms),
        "underlyings": list(UNDERLYINGS),
        "venues": ["OKX", "Gate.io"],
        "contract_identity_evidence_level": "metadata_corroborated_candidate",
        "contract_identity_verified": False,
        "funding_interval_hours": FUNDING_INTERVAL_HOURS,
        "funding_coverage": funding_cov,
        "candle_coverage": candle_cov,
        "candle_series_digests": {
            u: {v: _series_digest(candles[u][v]) for v in ("OKX", "Gate.io")}
            for u in UNDERLYINGS
        },
        "daily_dispersion_series": {
            day: daily[day] for day in sorted(daily)
        },
        "anchor_prerequisites": prerequisites,
        "gate_results": gate,
        "data_gate_result": (
            "PASS_ANCHOR_PREREQUISITES - coverage, threshold history and both-leg "
            "entry/exit prices are satisfied; the frozen anchor still requires a "
            "separate producer run and independent audit"
            if all_pass else
            "FAIL_ANCHOR_PREREQUISITES - at least one prerequisite failed; the anchor "
            "must not be exercised"
        ),
        "anchor_exercised": False,
        "conclusion": (
            "Coverage and prerequisite evaluation only. No signal, selection, ledger, "
            "funding cash flow or performance metric is computed here. Contract identity "
            "remains metadata-corroborated candidate level. The confirmatory "
            "BLOCKED_DATA_GATE status is preserved."
        ),
        "fetch_metadata": fetch_meta,
    }


def write_artifact(result: dict[str, Any], path: str) -> str:
    import os
    directory = os.path.dirname(os.path.abspath(path))
    Path(directory).mkdir(parents=True, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(result, handle, sort_keys=True, indent=2)
        handle.write("\n")
    os.replace(tmp, path)
    with open(path, "rb") as handle:
        return hashlib.sha256(handle.read()).hexdigest()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output",
                        default="research_state/fvd_exploratory_006_coverage_gate_2026-11-29.json")
    parser.add_argument("--window-start-utc", default=INTERSECTION_START_UTC)
    parser.add_argument("--window-end-utc", default=INTERSECTION_END_UTC)
    args = parser.parse_args(argv)
    result = run_gate_check(start_utc=args.window_start_utc, end_utc=args.window_end_utc)
    sha = write_artifact(result, args.output)
    print(json.dumps({
        "status": result["status"],
        "experiment_id": result["experiment_id"],
        "gate_results": result["gate_results"],
        "threshold_eligible_dates": result["anchor_prerequisites"]["threshold_eligible_dates"],
        "dates_with_both_leg_entry_exit_prices":
            result["anchor_prerequisites"]["dates_with_both_leg_entry_exit_prices"],
        "signal_computed": False,
        "backtest_completed": False,
        "performance_metrics_computed": False,
        "output": args.output,
        "sha256": sha,
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
