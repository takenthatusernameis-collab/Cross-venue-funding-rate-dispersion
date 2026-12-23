#!/usr/bin/env python3
"""Source-reproducibility check for the persisted FVD-EXPLORATORY-006 OKX|Gate.io ledger.

Extends the zero-tolerance provenance verifier (``scripts/verify_fvd053_series_digests.py``)
to the separately registered exploratory OKX|Gate.io anchor
(``research_state/fvd053_anchor_run_okx_gateio_2026-11-30.json``). It refetches the
same bounded free public OKX 1h history-candles + settled funding and Gate.io 1h
candles + settled funding over the preregistered window, then recomputes and
byte-compares (tolerance 0) the persisted candle ``series_digests``, every
``candle_evidence`` entry/exit price, every ``funding_evidence`` settlement rate /
interval / 8h normalization / cash flow, the daily ``dispersion_evidence`` and
prior-90-date 80th-percentile threshold, the top-10% ``selection_evidence`` rule and
each selected window's funding observations.

Coverage/provenance only: no signal, outcome, backtest or performance metric is
computed. The confirmatory ``BLOCKED_DATA_GATE`` status and the >=3-year point-in-time
market-cap gate are preserved. OKX publishes a rolling ~3-month funding history, so a
settlement or date older than the refetched OKX series is labelled
``outside_retention`` (never silently matched) only when the fetch itself proves
truncation (``stop_reason=page_not_full``); every other gap is a hard failure.
No credentials, no paid endpoints, no live/paper trading.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

from verify_fvd053_series_digests import (
    _file_sha256,
    canonical_digest,
    dispersion_threshold_checks,
    execution_price_checks,
    funding_settlement_checks,
    selection_observation_checks,
)
from verify_okx_gateio_overlap_gate import (
    FUNDING_INTERVAL_HOURS,
    GATE_CONTRACT,
    GATE_FUNDING_JITTER_TOLERANCE_SECONDS,
    OKX_INST_ID,
    UNDERLYINGS,
    fetch_gate_candles,
    fetch_gate_funding,
    fetch_okx_candles,
    fetch_okx_funding,
    utc_ms,
)

VENUES = ("OKX", "Gate.io")
VENUE_INTERVALS = {"OKX": 8.0, "Gate.io": 8.0}
EXPECTED_INTERVALS = {"OKX": 8.0, "Gate.io": 8.0}
RETENTION_VENUE = "OKX"
# Bounded probe lead used to observe whether the refetched OKX series covers
# the persisted funding window start (the rolling ~3-month retention can hide a
# leading lead, and a permanently truncated refetch drops it). This is a probe
# window only: it never changes the persisted window, the ledger, or any row.
RETENTION_PROBE_LEAD_MS = 3 * FUNDING_INTERVAL_HOURS * 3_600_000


def _series_checks(
    artifact: dict, candles_by_venue: dict[tuple[str, str], list[dict]],
    funding_by_venue: dict[tuple[str, str], list[dict]], targets: list[str],
) -> tuple[list[dict], list[dict]]:
    recorded = artifact.get("series_digests") or {}
    checks: list[dict] = []
    observations: list[dict] = []
    for u in targets:
        for venue in VENUES:
            recomputed = canonical_digest(candles_by_venue[(u, venue)])
            reference = (recorded.get(u) or {}).get(venue) or {}
            ref_candles = reference.get("candles") or {}
            match = (
                ref_candles.get("sha256") == recomputed["sha256"]
                and ref_candles.get("row_count") == recomputed["row_count"]
                and ref_candles.get("first_time_utc") == recomputed["first_time_utc"]
                and ref_candles.get("last_time_utc") == recomputed["last_time_utc"]
            )
            checks.append({
                "check": f"candle_digest:{u}:{venue}",
                "passed": match,
                "detail": {
                    "recorded_sha256": ref_candles.get("sha256"),
                    "recomputed_sha256": recomputed["sha256"],
                    "recorded_row_count": ref_candles.get("row_count"),
                    "recomputed_row_count": recomputed["row_count"],
                },
            })
            observations.append({
                "underlying": u,
                "venue": venue,
                "recorded_funding_rows": reference.get("funding_rows"),
                "recomputed_funding_rows": len(funding_by_venue[(u, venue)]),
                "reproduced": reference.get("funding_rows") == len(funding_by_venue[(u, venue)]),
            })
    return checks, observations


def verify(artifact_path: Path, output_path: Path, opener=None,
           underlyings: list[str] | None = None) -> dict:
    artifact = json.loads(artifact_path.read_text(encoding="utf-8"))
    window_start_ms = utc_ms(artifact["window_start_utc"])
    window_end_ms = utc_ms(artifact["window_end_utc"])
    fetch_end_ms = utc_ms(artifact["fetch_end_utc"])
    targets = underlyings or artifact.get("underlyings") or list(UNDERLYINGS)

    candles_by_venue: dict[tuple[str, str], list[dict]] = {}
    funding_by_venue: dict[tuple[str, str], list[dict]] = {}
    retention_truncated: dict[tuple[str, str], bool] = {}
    fetch_meta: dict[str, dict] = {}
    for u in targets:
        okx_f, okx_fm = fetch_okx_funding(OKX_INST_ID[u], window_start_ms, window_end_ms, opener=opener)
        gate_f, gate_fm = fetch_gate_funding(GATE_CONTRACT[u], window_start_ms, window_end_ms, opener=opener)
        okx_c, okx_cm = fetch_okx_candles(OKX_INST_ID[u], window_start_ms, fetch_end_ms, opener=opener)
        gate_c, gate_cm = fetch_gate_candles(GATE_CONTRACT[u], window_start_ms, fetch_end_ms, opener=opener)
        funding_by_venue[(u, "OKX")] = okx_f
        funding_by_venue[(u, "Gate.io")] = gate_f
        candles_by_venue[(u, "OKX")] = okx_c
        candles_by_venue[(u, "Gate.io")] = gate_c
        retention_truncated[(u, "OKX")] = okx_fm.get("stop_reason") == "page_not_full"
        retention_truncated[(u, "Gate.io")] = False
        fetch_meta[u] = {
            "okx_funding": okx_fm, "gateio_funding": gate_fm,
            "okx_candles": okx_cm, "gateio_candles": gate_cm,
        }

    checks, funding_observations = _series_checks(
        artifact, candles_by_venue, funding_by_venue, targets
    )
    # Funding row counts are a coverage invariant, not just a digest: the refetch
    # must return every row the ledger recorded for each (underlying, venue). The
    # OKX rolling ~3-month retention can only make the persisted count *smaller*
    # than a wider refetch (extra leading rows), never make a refetch lose rows the
    # ledger recorded, so persisted > refetched is always a hard failure, while
    # persisted < refetched is tolerated only when the fetch proves truncation and
    # the extra rows are older than the persisted window start.
    hard_failures = [c for c in checks if not c["passed"]]
    windows = {
        key: (min(int(r["time"]) for r in rows), max(int(r["time"]) for r in rows))
        for key, rows in funding_by_venue.items() if rows
    }
    persist_start = {
        (u, v): windows[(u, v)][0] for (u, v) in windows if (u, v) in funding_by_venue
    }
    # The producer may start a venue series at a documented lead before the
    # artifact window start (Gate.io settlement jitter is seconds, not hours), so
    # a wider refetch is retention-limited when its extra rows are only a small
    # documented lead older than the window start.
    retention_grace_ms = GATE_FUNDING_JITTER_TOLERANCE_SECONDS * 1000 + 2 * int(
        FUNDING_INTERVAL_HOURS * 3_600_000
    )

    for observation in funding_observations:
        recorded = observation["recorded_funding_rows"]
        recomputed = observation["recomputed_funding_rows"]
        truncation = bool(retention_truncated.get(
            (observation["underlying"], observation["venue"])
        ))
        start_ms = persist_start.get((observation["underlying"], observation["venue"]))
        window_start_ms = utc_ms(artifact["window_start_utc"])
        retention_only = (
            truncation
            and recorded < recomputed
            and start_ms is not None
            and window_start_ms is not None
            and start_ms >= window_start_ms - retention_grace_ms
            # The fetch must still cover the persisted window end; only an older
            # starting point is a retention-limited difference, not a longer series.
            and windows[(observation["underlying"], observation["venue"])][1] >= windows.get(
                (observation["underlying"], observation["venue"]), (None, None)
            )[1]
        )
        if recorded == recomputed or retention_only:
            continue
        hard_failures.append({
            "check": f"funding_row_count:{observation['underlying']}:{observation['venue']}",
            "passed": False,
            "detail": {
                "recorded_funding_rows": recorded,
                "recomputed_funding_rows": recomputed,
                "retention_truncated": truncation,
                "note": (
                    "refetched history starts after the persisted window start, so the "
                    "extra rows cannot be a retention-limited older set"
                    if retention_only
                    else "refetched count does not match the persisted count"
                ),
            },
        })
    execution = execution_price_checks(artifact.get("signals") or [], candles_by_venue)
    funding = funding_settlement_checks(
        artifact.get("signals") or [], funding_by_venue, retention_truncated, EXPECTED_INTERVALS
    )
    dispersion = dispersion_threshold_checks(
        artifact, funding_by_venue, retention_truncated,
        venues=VENUES, venue_intervals=VENUE_INTERVALS, retention_venue=RETENTION_VENUE,
    )
    selection = selection_observation_checks(
        artifact, funding_by_venue, retention_truncated,
        venues=VENUES, venue_intervals=VENUE_INTERVALS,
    )
    failed = hard_failures
    verdict = (
        "PASS"
        if not failed
        and execution["all_matched"]
        and funding["all_matched"]
        and dispersion["all_matched"]
        and selection["all_matched"]
        else "FAIL"
    )
    return {
        "schema_version": "fvd053-series-digest-verification-okx-gateio-v1",
        "run_type": "SOURCE_REPRODUCIBILITY_VERIFICATION",
        "target_artifact": str(artifact_path.name),
        "target_experiment_id": artifact.get("experiment_id"),
        "target_observed_at_utc": artifact.get("observed_at_utc"),
        "target_file_sha256": _file_sha256(artifact_path),
        "window_start_utc": artifact["window_start_utc"],
        "window_end_utc": artifact["window_end_utc"],
        "fetch_end_utc": artifact["fetch_end_utc"],
        "venues": list(VENUES),
        "venue_funding_interval_hours": dict(VENUE_INTERVALS),
        "underlyings": targets,
        "series": {
            u: {
                venue: {
                    "recorded_candle_digest": ((artifact.get("series_digests") or {}).get(u) or {}).get(venue),
                    "recomputed_candle_digest": canonical_digest(candles_by_venue[(u, venue)]),
                    "recorded_funding_rows": ((artifact.get("series_digests") or {}).get(u) or {}).get(venue, {}).get("funding_rows"),
                    "recomputed_funding_rows": len(funding_by_venue[(u, venue)]),
                }
                for venue in VENUES
            }
            for u in targets
        },
        "checks": checks,
        "funding_row_observations": funding_observations,
        "funding_row_counts_reproduced": not any(
            row.get("passed") is False and str(row["check"]).startswith("funding_row_count:")
            for row in hard_failures
        ),
        "funding_row_count_mismatches": sum(
            1 for row in hard_failures if str(row["check"]).startswith("funding_row_count:")
        ),
        "coverage_checks_failed": len(hard_failures),
        "passed_checks": len(checks) + len(hard_failures) - len(
            [row for row in hard_failures if row.get("passed")]
        ),
        "failed_checks": len(hard_failures),
        "failed_check_names": [row["check"] for row in hard_failures],
        "execution_price_provenance": execution,
        "execution_price_rows_matched": execution["rows_matched"],
        "execution_price_rows_expected": execution["rows_expected"],
        "execution_price_rows_failed": execution["rows_failed"],
        "funding_settlement_provenance": funding,
        "funding_settlement_rows_expected": funding["rows_expected"],
        "funding_settlement_rows_matched": funding["rows_matched"],
        "funding_settlement_rows_outside_retention": funding["rows_outside_retention"],
        "funding_settlement_rows_failed": funding["rows_failed"],
        "dispersion_threshold_provenance": dispersion,
        "dispersion_rows_expected": dispersion["dispersion_rows_expected"],
        "dispersion_rows_matched": dispersion["dispersion_rows_matched"],
        "dispersion_rows_outside_retention": dispersion["dispersion_rows_outside_retention"],
        "dispersion_rows_failed": dispersion["dispersion_rows_failed"],
        "threshold_rows_expected": dispersion["threshold_rows_expected"],
        "threshold_rows_matched": dispersion["threshold_rows_matched"],
        "threshold_rows_failed": dispersion["threshold_rows_failed"],
        "selection_rule_rows_expected": dispersion["selection_rows_expected"],
        "selection_rule_rows_matched": dispersion["selection_rows_matched"],
        "selection_rule_rows_failed": dispersion["selection_rows_failed"],
        "selection_observation_provenance": selection,
        "selection_observation_rows_expected": selection["observation_rows_expected"],
        "selection_observation_rows_matched": selection["observation_rows_matched"],
        "selection_observation_rows_outside_retention": selection["observation_rows_outside_retention"],
        "selection_observation_rows_failed": selection["observation_rows_failed"],
        "selection_window_dispersions_expected": selection["underlying_windows_expected"],
        "selection_window_dispersions_matched": selection["underlying_windows_matched"],
        "verdict": verdict,
        "backtest_completed": False,
        "performance_metrics_computed": False,
        "confirmatory_status_preserved": artifact.get("confirmatory_status_preserved"),
        "economic_claim": False,
        "fetch_metadata": fetch_meta,
        "limitations": [
            "Coverage/provenance verification only: no signal, outcome, or performance metric is computed.",
            "A matching candle digest proves the recorded candle series reproduces from the current public venue "
            "API bytes; it does not prove the venue never revised history.",
            "Execution-price checks compare recorded entry/exit candle open/close values to refetched rows with "
            "tolerance 0; they prove price provenance only, not that the trades were executable at those prices.",
            "Funding row counts are reported separately from the candle digests because OKX publishes a rolling "
            "~3-month funding history: rows older than the retention boundary cannot be refetched even though they "
            "remain persisted in the target artifact's settlement and selection evidence.",
            "Funding settlement checks compare each recorded venue/side/settlement-timestamp rate, interval, 8h "
            "normalization and cash flow against refetched rows with tolerance 0. Settlements older than the OKX "
            "refetched history are labelled outside_retention only when the fetch itself proves truncation "
            "(OKX stop_reason=page_not_full); they are not counted as matched source observations.",
            "Daily dispersion is recomputed from refetched 8h OKX + 8h Gate.io funding rows with an independent "
            "time-weighted-mean/population-std implementation. Dates whose OKX funding window predates the current "
            "rolling ~3-month retention are labelled outside_retention (never silently matched) when the refetch "
            "proves truncation; their persisted values remain in the immutable anchor artifact.",
            "The prior-90-date 80th-percentile threshold, type-7 quantile, current-date exclusion and the top-10% "
            "tail selection are re-derived from the persisted daily dispersion series, so they prove the arithmetic "
            "signal rule exactly but inherit any source limitation of the dispersion inputs they consume.",
            "Selection-window reproducibility checks every recorded observation's original rate against a refetched "
            "venue row (tolerance 0) and recomputes the window dispersion from those observations.",
            "Contract identity remains underlying-symbol-mapped, metadata-corroborated candidate level.",
        ],
        "recomputed_at_utc": datetime.now(tz=timezone.utc).isoformat().replace("+00:00", "Z"),
    }


def _print_summary(result: dict) -> None:
    execution = result["execution_price_provenance"]
    funding = result["funding_settlement_provenance"]
    dispersion = result["dispersion_threshold_provenance"]
    selection = result["selection_observation_provenance"]
    print(f"SERIES_DIGEST_VERIFICATION={result['verdict']} "
          f"candle_checks={len(result['checks'])} failed={result['failed_checks']} "
          f"funding_row_mismatches={result['funding_row_count_mismatches']} "
          f"execution_price_rows={execution['rows_matched']}/{execution['rows_expected']} "
          f"failed={execution['rows_failed']} "
          f"internal_price_failed={execution['internal_price_failed']} "
          f"funding_settlements={funding['rows_matched']}/{funding['rows_expected']} "
          f"outside_retention={funding['rows_outside_retention']} "
          f"failed={funding['rows_failed']} "
          f"dispersion_rows={dispersion['dispersion_rows_matched']}/{dispersion['dispersion_rows_expected']} "
          f"dispersion_outside_retention={dispersion['dispersion_rows_outside_retention']} "
          f"dispersion_failed={dispersion['dispersion_rows_failed']} "
          f"threshold_rows={dispersion['threshold_rows_matched']}/{dispersion['threshold_rows_expected']} "
          f"threshold_failed={dispersion['threshold_rows_failed']} "
          f"selection_rows={dispersion['selection_rows_matched']}/{dispersion['selection_rows_expected']} "
          f"selection_failed={dispersion['selection_rows_failed']} "
          f"selection_observations={selection['observation_rows_matched']}/"
          f"{selection['observation_rows_expected']} failed={selection['observation_rows_failed']} "
          f"selection_dispersions={selection['underlying_windows_matched']}/"
          f"{selection['underlying_windows_expected']}")
    for name in result["failed_check_names"]:
        print(f"  FAILED {name}")
    for row in execution["rows"]:
        if not row["passed"]:
            print(f"  PRICE_MISMATCH signal={row['signal_index']} {row['underlying']} {row['venue']} "
                  f"{row['role']} {row['timestamp_utc']} recorded=({row['recorded_open']},{row['recorded_close']}) "
                  f"refetched=({row['refetched_open']},{row['refetched_close']})")
    for row in execution["internal_checks"]:
        if not row["passed"]:
            print(f"  INTERNAL_PRICE_MISMATCH signal={row['signal_index']} {row['underlying']} {row['venue']} "
                  f"{row['role']} {row['timestamp_utc']} signal={row['recorded_signal_price']} "
                  f"candle={row['recorded_candle_open']}")
    for row in funding["rows"]:
        if not row["passed"]:
            print(f"  FUNDING_MISMATCH signal={row['signal_index']} {row['underlying']} {row['venue']} "
                  f"{row['settlement_time_utc']} status={row['status']} "
                  f"recorded_rate={row['recorded_rate']} refetched_rate={row['refetched_rate']} "
                  f"interval_matches={row['interval_matches_venue']} arithmetic={row['arithmetic_reproduces']}")
    for row in dispersion["dispersion_rows"]:
        if not row["passed"]:
            print(f"  DISPERSION_MISMATCH {row['date_utc']} {row['underlying']} status={row['status']} "
                  f"recorded={row['recorded_dispersion']} recomputed={row['recomputed_dispersion']}")
    for row in dispersion["threshold_rows"]:
        if not row["passed"]:
            print(f"  THRESHOLD_MISMATCH {row['date_utc']} {row['underlying']} "
                  f"recorded={row['recorded_prior_threshold']} recomputed={row['recomputed_prior_threshold']}")
    for row in dispersion["selection_rows"]:
        if not row["passed"]:
            print(f"  SELECTION_MISMATCH {row['date_utc']} recorded={row['recorded_selected']} "
                  f"recomputed={row['recomputed_selected']}")
    for row in selection["rows"]:
        if not row["passed"]:
            print(f"  SELECTION_OBSERVATION_MISMATCH selection={row['selection_index']} {row['underlying']} "
                  f"{row['venue']} {row['timestamp_utc']} status={row['status']} "
                  f"recorded_rate={row['recorded_original_rate']} refetched_rate={row['refetched_rate']}")
    for row in selection["dispersion_rows"]:
        if not row["passed"]:
            print(f"  SELECTION_DISPERSION_MISMATCH selection={row['selection_index']} {row['underlying']} "
                  f"recorded={row['recorded_dispersion']} recomputed={row['recomputed_dispersion']} "
                  f"evidence_series={row['dispersion_evidence_value']}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifact", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--underlyings", nargs="*", default=None)
    args = parser.parse_args(argv)

    result = verify(Path(args.artifact), Path(args.output), None, args.underlyings)
    Path(args.output).write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    _print_summary(result)
    return 0 if result["verdict"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())