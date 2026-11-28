#!/usr/bin/env python3
"""Bounded, no-cost depth probe of Gate.io USDT perpetual funding + price history.

Purpose (exploratory source discovery): Gate.io was not part of the tested free
source families. This probe measures, for BTC/ETH/SOL/AVAX:

  * contract metadata (contract type, funding interval, settlement namespace,
    quanto multiplier, listing/delisting state), and
  * up to ~180 days of settled funding history (Gate.io documents a 180-day
    ``from`` limit), and
  * paginated 1h candlestick coverage over the funding intersection window,

then reports the honest OKX x Gate funding intersection in days against the
newest committed OKX probe. It does NOT run a backtest, compute a performance
metric, exercise the FVD053 anchor, relax any gate, or modify frozen artifacts.

Every request is a single bounded anonymous HTTPS GET whose exact response bytes
are hashed. Missing/truncated data is recorded, never silently skipped.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

from probe_historical_overlap import request_json  # noqa: E402

GATE_FUTURES = "https://api.gateio.ws/api/v4/futures/usdt"
UNDERLYINGS = ("BTC", "ETH", "SOL", "AVAX")
CONTRACT_OF = {u: f"{u}_USDT" for u in UNDERLYINGS}
FUNDING_LOOKBACK_DAYS = 179
CANDLE_PAGE_HOURS = 1500
MAX_CANDLE_PAGES = 6
EXPECTED_FUNDING_INTERVAL_SECONDS = 28800
FUNDING_TIMESTAMP_JITTER_TOLERANCE_SECONDS = 600
EXPLORATORY_MIN_OBSERVATION_DAYS = 90

CONTRACT_FIELDS = (
    "name", "type", "funding_interval", "funding_next_apply", "quanto_multiplier",
    "leverage_min", "leverage_max", "in_delisting", "order_price_round",
    "mark_price_round", "position_size", "maintenance_rate", "funding_rate",
    "funding_rate_indicative", "index_price", "last_price", "create_time",
)


def _iso_from_ms(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_utc(value: str | None) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None


def normalize_gate_funding_rows(payload: Any) -> tuple[list[dict], list[str]]:
    """Normalise Gate.io funding rows to {time_utc, rate}; report malformed rows."""
    rows: list[dict] = []
    problems: list[str] = []
    if not isinstance(payload, list):
        return rows, ["funding payload is not a list"]
    for index, item in enumerate(payload):
        if not isinstance(item, dict):
            problems.append(f"row {index}: not an object")
            continue
        raw_time = item.get("t")
        raw_rate = item.get("r")
        if not isinstance(raw_time, (int, float)) or isinstance(raw_time, bool):
            problems.append(f"row {index}: non-numeric timestamp {raw_time!r}")
            continue
        try:
            rate = float(raw_rate)
        except (TypeError, ValueError):
            problems.append(f"row {index}: non-numeric rate {raw_rate!r}")
            continue
        if rate != rate or rate in (float("inf"), float("-inf")):
            problems.append(f"row {index}: non-finite rate {raw_rate!r}")
            continue
        rows.append({"time_utc": _iso_from_ms(int(raw_time) * 1000), "rate": rate,
                     "epoch_seconds": int(raw_time)})
    rows.sort(key=lambda row: row["epoch_seconds"])
    return rows, problems


def funding_coverage(rows: list[dict]) -> dict:
    if not rows:
        return {"row_count": 0, "earliest_utc": None, "latest_utc": None,
                "duplicate_timestamps": 0, "interval_histogram_seconds": {},
                "maximum_gap_seconds": None, "gap_count": 0,
                "unexpected_interval_count": 0}
    epochs = [row["epoch_seconds"] for row in rows]
    unique = sorted(set(epochs))
    intervals: dict[str, int] = {}
    gaps = 0
    max_gap = 0
    unexpected = 0
    for left, right in zip(unique, unique[1:]):
        delta = right - left
        intervals[str(delta)] = intervals.get(str(delta), 0) + 1
        max_gap = max(max_gap, delta)
        # Gate.io publishes settlement timestamps with a few seconds of jitter
        # around the 8h boundary; a real missing settlement is >= 2 intervals.
        if delta >= 2 * EXPECTED_FUNDING_INTERVAL_SECONDS:
            gaps += 1
        if abs(delta - EXPECTED_FUNDING_INTERVAL_SECONDS) > FUNDING_TIMESTAMP_JITTER_TOLERANCE_SECONDS:
            unexpected += 1
    return {
        "row_count": len(rows),
        "earliest_utc": _iso_from_ms(unique[0] * 1000),
        "latest_utc": _iso_from_ms(unique[-1] * 1000),
        "duplicate_timestamps": len(epochs) - len(unique),
        "interval_histogram_seconds": dict(sorted(intervals.items(), key=lambda kv: int(kv[0]))),
        "maximum_gap_seconds": max_gap or None,
        "gap_count": gaps,
        "unexpected_interval_count": unexpected,
        "interval_jitter_tolerance_seconds": FUNDING_TIMESTAMP_JITTER_TOLERANCE_SECONDS,
    }


def classify_contract(record: dict) -> dict:
    """Classify settlement/contract evidence from a Gate.io contract-metadata row.

    Gate.io serves USDT-margined linear perpetuals under /futures/usdt, so the
    settlement asset is USDT by endpoint namespace. A ``settle`` field is present
    only for quanto (coin-margined) contracts, where it names the settle coin.
    """
    funding_interval = record.get("funding_interval")
    settle_field = record.get("settle")
    return {
        "endpoint_namespace": "futures/usdt",
        "settlement_asset": "USDT" if not settle_field else settle_field,
        "settlement_basis": "endpoint namespace (/futures/usdt) implies USDT margin/settlement",
        "settle_field_present": settle_field is not None,
        "contract_type_field": record.get("type"),
        "funding_interval_seconds": funding_interval,
        "funding_interval_matches_8h": funding_interval == EXPECTED_FUNDING_INTERVAL_SECONDS,
        "quanto_multiplier": record.get("quanto_multiplier"),
        "in_delisting": record.get("in_delisting"),
        "listing_state_known": record.get("in_delisting") is not None,
    }


def intersect_windows(left: tuple[datetime, datetime] | None,
                      right: tuple[datetime, datetime] | None) -> dict:
    if not left or not right:
        return {"start_utc": None, "end_utc": None, "days": None}
    start = max(left[0], right[0])
    end = min(left[1], right[1])
    days = (end - start).total_seconds() / 86400.0 if end > start else 0.0
    return {
        "start_utc": start.isoformat().replace("+00:00", "Z"),
        "end_utc": end.isoformat().replace("+00:00", "Z"),
        "days": round(days, 4),
    }


def fetch_funding_history(contract: str, now: datetime) -> dict:
    start = now - timedelta(days=FUNDING_LOOKBACK_DAYS)
    url = (f"{GATE_FUTURES}/funding_rate?contract={contract}"
           f"&from={int(start.timestamp())}&to={int(now.timestamp())}&limit=1000")
    meta, payload = request_json(url)
    rows, problems = normalize_gate_funding_rows(payload)
    return {
        "field": "settled funding rate history",
        "url": url,
        "request_meta": meta,
        "requested_from_utc": start.isoformat().replace("+00:00", "Z"),
        "requested_to_utc": now.isoformat().replace("+00:00", "Z"),
        "coverage": funding_coverage(rows),
        "malformed_rows": problems,
        "rows": [{"time_utc": row["time_utc"], "rate": row["rate"]} for row in rows],
    }


def fetch_contract_metadata(contract: str) -> dict:
    url = f"{GATE_FUTURES}/contracts/{contract}"
    meta, payload = request_json(url)
    record = payload if isinstance(payload, dict) else {}
    return {
        "field": "contract metadata",
        "url": url,
        "request_meta": meta,
        "fields": {name: record.get(name) for name in CONTRACT_FIELDS},
        "classification": classify_contract(record),
    }


def fetch_candles_paginated(contract: str, start: datetime, end: datetime) -> dict:
    """Walk backwards from ``end`` in bounded pages until ``start`` is covered."""
    pages: list[dict] = []
    collected: dict[int, dict] = {}
    cursor_end = end
    stop_reason = "page_cap_reached"
    for _ in range(MAX_CANDLE_PAGES):
        if cursor_end <= start:
            stop_reason = "window_covered"
            break
        page_from = max(start, cursor_end - timedelta(hours=CANDLE_PAGE_HOURS))
        url = (f"{GATE_FUTURES}/candlesticks?contract={contract}&interval=1h"
               f"&from={int(page_from.timestamp())}&to={int(cursor_end.timestamp())}")
        meta, payload = request_json(url)
        page_rows = payload if isinstance(payload, list) else []
        pages.append({"request_meta": meta, "rows": len(page_rows),
                      "from_utc": page_from.isoformat().replace("+00:00", "Z"),
                      "to_utc": cursor_end.isoformat().replace("+00:00", "Z")})
        added = 0
        for item in page_rows:
            if not isinstance(item, dict) or not isinstance(item.get("t"), (int, float)):
                continue
            collected[int(item["t"])] = {
                "time_utc": _iso_from_ms(int(item["t"]) * 1000),
                "open": float(item.get("o")),
                "close": float(item.get("c")),
            }
            added += 1
        if added == 0:
            stop_reason = "empty_page"
            break
        earliest = min(collected) if collected else None
        if earliest is None:
            stop_reason = "empty_page"
            break
        cursor_end = datetime.fromtimestamp(earliest, tz=timezone.utc) - timedelta(seconds=1)
    epochs = sorted(collected)
    if epochs:
        gaps = sum(1 for left, right in zip(epochs, epochs[1:]) if right - left > 3600)
        coverage = {
            "row_count": len(epochs),
            "earliest_utc": _iso_from_ms(epochs[0] * 1000),
            "latest_utc": _iso_from_ms(epochs[-1] * 1000),
            "duplicate_timestamps": 0,
            "missing_hour_gap_count": gaps,
            "maximum_gap_seconds": max(
                (right - left for left, right in zip(epochs, epochs[1:])), default=None),
        }
    else:
        coverage = {"row_count": 0, "earliest_utc": None, "latest_utc": None,
                    "duplicate_timestamps": 0, "missing_hour_gap_count": None,
                    "maximum_gap_seconds": None}
    return {
        "field": "1h candle coverage",
        "requested_from_utc": start.isoformat().replace("+00:00", "Z"),
        "requested_to_utc": end.isoformat().replace("+00:00", "Z"),
        "pages": pages,
        "pages_used": len(pages),
        "stop_reason": stop_reason,
        "coverage": coverage,
        "series_sha256": hashlib.sha256(
            json.dumps(sorted(collected.items()), separators=(",", ":")).encode()
        ).hexdigest() if collected else None,
    }


def newest_okx_probe(state_dir: Path) -> dict | None:
    best: tuple[str, dict] | None = None
    for path in state_dir.glob("historical_overlap_probe_*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict) or data.get("source_responses_with_http_status", 0) <= 0:
            continue
        observed = data.get("observed_at_utc") or ""
        if best is None or observed > best[0]:
            best = (observed, data)
    return best[1] if best else None


def okx_funding_window(probe: dict | None) -> dict:
    if not probe:
        return {"probe": None, "earliest_utc": None, "latest_utc": None, "window": None}
    items = (probe.get("routes") or {}).get("okx_funding") or []
    if isinstance(items, dict):
        items = [items]
    starts, ends = [], []
    for item in items:
        cov = item.get("coverage") or {}
        start = _parse_utc(cov.get("earliest_utc"))
        end = _parse_utc(cov.get("latest_utc"))
        if start:
            starts.append(start)
        if end:
            ends.append(end)
    window = (min(starts), max(ends)) if starts and ends else None
    return {
        "probe": probe.get("observed_at_utc"),
        "earliest_utc": min(starts).isoformat().replace("+00:00", "Z") if starts else None,
        "latest_utc": max(ends).isoformat().replace("+00:00", "Z") if ends else None,
        "window": window,
    }


def run_probe(state_dir: Path, now: datetime | None = None) -> dict:
    now = now or datetime.now(tz=timezone.utc)
    okx = okx_funding_window(newest_okx_probe(state_dir))
    per_underlying: dict[str, dict] = {}
    gate_windows: list[tuple[datetime, datetime]] = []
    response_statuses: list[int | None] = []
    for underlying in UNDERLYINGS:
        contract = CONTRACT_OF[underlying]
        meta = fetch_contract_metadata(contract)
        funding = fetch_funding_history(contract, now)
        cov = funding["coverage"]
        start = _parse_utc(cov.get("earliest_utc"))
        end = _parse_utc(cov.get("latest_utc"))
        if start and end:
            gate_windows.append((start, end))
        candle_start = okx["window"][0] if okx["window"] else start
        candles = (fetch_candles_paginated(contract, candle_start, end)
                   if candle_start and end else {"coverage": {"row_count": 0}, "stop_reason": "no_window"})
        per_underlying[underlying] = {
            "contract": contract,
            "contract_metadata": meta,
            "funding": funding,
            "candles": candles,
        }
        response_statuses.append(meta["request_meta"].get("http_status"))
        response_statuses.append(funding["request_meta"].get("http_status"))
        response_statuses.extend(
            page["request_meta"].get("http_status") for page in candles.get("pages", [])
        )
    gate_window = (min(w[0] for w in gate_windows), max(w[1] for w in gate_windows)) if gate_windows else None
    intersection = intersect_windows(okx["window"], gate_window)
    days = intersection["days"]
    gate_ok = bool(days is not None and days >= EXPLORATORY_MIN_OBSERVATION_DAYS)
    return {
        "schema_version": "gateio-funding-depth-probe-v1",
        "run_type": "bounded_free_source_depth_probe",
        "venue": "Gate.io",
        "venue_namespace": GATE_FUTURES,
        "underlyings": list(UNDERLYINGS),
        "observed_at_utc": now.isoformat().replace("+00:00", "Z"),
        "funding_lookback_days_requested": FUNDING_LOOKBACK_DAYS,
        "okx_reference": {k: v for k, v in okx.items() if k != "window"},
        "gate_funding_window_utc": {
            "start_utc": gate_window[0].isoformat().replace("+00:00", "Z") if gate_window else None,
            "end_utc": gate_window[1].isoformat().replace("+00:00", "Z") if gate_window else None,
        },
        "okx_gate_funding_intersection": intersection,
        "exploratory_min_observation_days": EXPLORATORY_MIN_OBSERVATION_DAYS,
        "exploratory_90day_gate_satisfied_by_intersection": gate_ok,
        "estimated_dates_with_90_completed_prior_observations": (
            max(0, int(days) - EXPLORATORY_MIN_OBSERVATION_DAYS + 1)
            if days is not None else None
        ),
        "per_underlying": per_underlying,
        "source_responses_with_http_status": sum(1 for status in response_statuses if status is not None),
        "source_responses_http_200": sum(1 for status in response_statuses if status == 200),
        "source_requests_attempted": len(response_statuses),
        "contract_identity_evidence_level": "metadata_corroborated_candidate",
        "contract_identity_verified": False,
        "historical_coverage_gate": "PASSES_90D_FUNDING_INTERSECTION" if gate_ok else "NOT_PASSED_BY_COVERAGE_PROBE",
        "original_confirmatory_gate": "BLOCKED_DATA_GATE",
        "backtest_completed": False,
        "performance_metrics_computed": False,
        "candidate_asset_count": len(UNDERLYINGS),
        "limitations": [
            "This is a bounded source probe, not a strategy backtest, and no performance metric is computed.",
            "Gate.io documents a 180-day limit on the funding_rate `from` parameter, so deeper funding history was not requested.",
            "Gate.io contract metadata maps venue symbols to underlyings; it does not prove lifecycle equivalence with OKX contracts.",
            "A funding intersection >= 90 days does not by itself authorize an anchor run; a new exploratory version must be frozen first.",
            "Candlestick coverage is requested only over the funding intersection window and is truncated to bounded backward pages.",
            "Cross-venue settlement equivalence relies on both venues' endpoint namespaces exposing USDT-margined linear perpetuals.",
        ],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, default=Path("research_state"))
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    result = run_probe(args.state_dir)
    output = args.output or (args.state_dir /
                             f"gateio_funding_depth_probe_{result['observed_at_utc'][:10]}.json")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps({
        "output": str(output),
        "sha256": hashlib.sha256(output.read_bytes()).hexdigest(),
        "okx_gate_funding_intersection": result["okx_gate_funding_intersection"],
        "exploratory_90day_gate_satisfied_by_intersection": result["exploratory_90day_gate_satisfied_by_intersection"],
        "historical_coverage_gate": result["historical_coverage_gate"],
        "backtest_completed": False,
        "performance_metrics_computed": False,
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
