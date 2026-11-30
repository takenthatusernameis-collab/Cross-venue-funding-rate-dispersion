#!/usr/bin/env python3
"""Run the single frozen FVD053 anchor on the verified OKX | Gate.io overlap.

Exploratory-only (FVD-EXPLORATORY-006). Describes one frozen-anchor ledger over
the preregistered OKX|Gate.io USDT-perpetual estimand; it makes no performance
claim and completes no confirmatory backtest.

Reuses the already verified, bounded free-source fetchers from
``scripts/verify_okx_gateio_overlap_gate.py`` (no credentials, no paid routes)
and the frozen signal primitives in ``cross_venue_funding_dispersion.signals``.
The FVD053 parameters, the 90-date lookback, the 30-observation minimum and the
no-fallback rule are used unchanged.

Timing: one signal per UTC date at the 23:00 snapshot; entry at that hour's open
and exit one 24h holding period later (same convention as the frozen -002/-005
producer). Funding is applied only at each venue's actual settlement timestamps
inside (entry, exit]. Gate.io settlement jitter is preserved, never rounded.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from cross_venue_funding_dispersion.accounting import (
    execution_cost,
    funding_cash_flow,
    price_pnl,
)
from cross_venue_funding_dispersion.signals import (
    dispersion_from_venue_histories,
    normalize_funding_rate,
    prior_daily_threshold,
)
from verify_okx_gateio_overlap_gate import (
    ANCHOR_PARAMS,
    FUNDING_INTERVAL_HOURS,
    GATE_CONTRACT,
    OKX_INST_ID,
    UNDERLYINGS,
    _funding_observations,
    _series_digest,
    hour_coverage as candle_coverage_hour,
    daily_dispersion_series,
    fetch_gate_candles,
    fetch_gate_funding,
    fetch_okx_candles,
    fetch_okx_funding,
    funding_coverage,
    utc_iso,
    utc_ms,
)

INTERSECTION_START_UTC = "2026-08-26T16:00:00Z"
INTERSECTION_END_UTC = "2026-11-28T08:00:00Z"
EQUITY = 10000.0
FILLS_PER_LEG = 2
VENUE_FUNDING_INTERVAL_HOURS = {"OKX": FUNDING_INTERVAL_HOURS, "Gate.io": FUNDING_INTERVAL_HOURS}
VENUES = ("OKX", "Gate.io")
GATE_FUNDING_JITTER_TOLERANCE_SECONDS = 90
FROZEN = {
    "dispersion_lookback_hours": 24,
    "entry_percentile": 80,
    "holding_hours": 24,
    "portfolio_tail_fraction": 0.1,
    "minimum_eligible_venues": 2,
    "threshold_lookback_days": 90,
    "threshold_minimum_observations": 30,
    "daily_cutoff_utc": "23:00",
    "fee_bps_per_side": 5.0,
    "slippage_bps_per_side": 5.0,
    "gross_multiple": 1.0,
}


def _candle_map(rows: list[dict]) -> dict[int, tuple[float, float]]:
    return {row["time"]: (row["open"], row["close"]) for row in rows}


def _latest_at_or_before(rows: list[dict], t_ms: int) -> float | None:
    best = None
    for row in sorted(rows, key=lambda r: r["time"]):
        if row["time"] <= t_ms:
            best = row["rate"]
        else:
            break
    return best


def _samples_by_underlying(daily: dict[str, dict[str, float | None]]) -> dict[str, list[dict]]:
    samples: dict[str, list[dict]] = {u: [] for u in UNDERLYINGS}
    for day_str in sorted(daily):
        for u in UNDERLYINGS:
            disp = daily[day_str].get(u)
            if disp is not None:
                samples[u].append({"date": day_str, "snapshot_time_utc": "23:00:00", "dispersion": disp})
    return samples


def _threshold_eligible_underlyings(daily, samples_by_u, date_str) -> int:
    count = 0
    for u in UNDERLYINGS:
        if daily.get(date_str, {}).get(u) is None:
            continue
        if prior_daily_threshold(
            samples_by_u[u], date_str, FROZEN["entry_percentile"],
            lookback_days=FROZEN["threshold_lookback_days"],
            minimum_observations=FROZEN["threshold_minimum_observations"],
        ) is not None:
            count += 1
    return count


def _select(daily, samples_by_u, date_str) -> list[tuple[str, float]]:
    eligible: list[tuple[str, float]] = []
    for u in UNDERLYINGS:
        disp = daily.get(date_str, {}).get(u)
        if disp is None:
            continue
        threshold = prior_daily_threshold(
            samples_by_u[u], date_str, FROZEN["entry_percentile"],
            lookback_days=FROZEN["threshold_lookback_days"],
            minimum_observations=FROZEN["threshold_minimum_observations"],
        )
        if threshold is None:
            continue
        if disp >= threshold:
            eligible.append((u, disp))
    if not eligible:
        return []
    eligible.sort(key=lambda pair: (-pair[1], pair[0]))
    count = max(1, math.ceil(len(eligible) * FROZEN["portfolio_tail_fraction"]))
    return eligible[:count]


def simulate_pair(u: str, long_venue: str, short_venue: str, notional: float,
                  entry_time: datetime, exit_time: datetime,
                  data: dict[str, dict], fee_bps: float, slip_bps: float) -> dict[str, Any]:
    """One equal-notional pair with separated attribution and explicit evidence."""
    entry_ms = utc_ms(entry_time)
    exit_ms = utc_ms(exit_time)
    d = data[u]
    candle_maps = {v: _candle_map(d[v]["candles"]) for v in VENUES}
    row_maps = {v: {row["time"]: row for row in d[v]["candles"]} for v in VENUES}

    def open_price(venue: str, t_ms: int) -> float | None:
        candle = candle_maps[venue].get(t_ms)
        return None if candle is None else candle[0]

    entry_long = open_price(long_venue, entry_ms)
    entry_short = open_price(short_venue, entry_ms)
    exit_long = open_price(long_venue, exit_ms)
    exit_short = open_price(short_venue, exit_ms)
    if any(p is None for p in (entry_long, entry_short, exit_long, exit_short)):
        missing = [
            {"venue": venue, "side": side, "timestamp_utc": utc_iso(t_ms)}
            for venue, side, t_ms in (
                (long_venue, "long", entry_ms),
                (short_venue, "short", entry_ms),
                (long_venue, "long", exit_ms),
                (short_venue, "short", exit_ms),
            )
            if candle_maps[venue].get(t_ms) is None
        ]
        return {
            "skipped": True,
            "reason": "missing_candle_at_entry_or_exit",
            "underlying": u,
            "entry_time_utc": utc_iso(entry_ms),
            "exit_time_utc": utc_iso(exit_ms),
            "missing_candles": missing,
        }

    long_price_pnl = price_pnl(1, notional, entry_long, exit_long)
    short_price_pnl = price_pnl(-1, notional, entry_short, exit_short)
    net_price_basis_pnl = long_price_pnl + short_price_pnl

    funding = 0.0
    settlements = 0
    funding_evidence: list[dict[str, Any]] = []
    missing_settlements: list[dict[str, Any]] = []
    for venue, side in ((long_venue, 1), (short_venue, -1)):
        interval_hours = VENUE_FUNDING_INTERVAL_HOURS[venue]
        step_ms = int(interval_hours * 3_600_000)
        rates = d[venue]["funding"]
        by_time = {row["time"]: row["rate"] for row in rates}
        # Every venue settles on its documented UTC cadence; fail closed if the
        # verified funding series does not reach a slot inside the holding window.
        first_slot = (entry_ms // step_ms + 1) * step_ms
        slots = list(range(first_slot, exit_ms + 1, step_ms))
        tolerance_ms = GATE_FUNDING_JITTER_TOLERANCE_SECONDS * 1000
        for slot in slots:
            matched = [t for t in by_time if abs(t - slot) <= tolerance_ms]
            if not matched:
                missing_settlements.append({
                    "venue": venue,
                    "side": side,
                    "expected_settlement_utc": utc_iso(slot),
                })
                continue
            t = min(matched, key=lambda candidate: abs(candidate - slot))
            rate = by_time[t]
            cash = funding_cash_flow(side, notional, rate)
            funding += cash
            settlements += 1
            funding_evidence.append({
                "venue": venue,
                "side": side,
                "settlement_time_utc": utc_iso(t),
                "original_rate": rate,
                "interval_hours": interval_hours,
                "rate_8h": normalize_funding_rate(rate, interval_hours),
                "notional": notional,
                "cash_flow": cash,
            })
    if missing_settlements:
        return {
            "skipped": True,
            "reason": "incomplete_funding_settlements",
            "underlying": u,
            "entry_time_utc": utc_iso(entry_ms),
            "exit_time_utc": utc_iso(exit_ms),
            "missing_settlements": missing_settlements,
        }

    fills = 2 * FILLS_PER_LEG
    fees = execution_cost(notional, fee_bps, 0.0) * fills
    slippage = execution_cost(notional, 0.0, slip_bps) * fills
    total_net_pnl = net_price_basis_pnl + funding - fees - slippage
    return {
        "skipped": False,
        "underlying": u,
        "long_venue": long_venue,
        "short_venue": short_venue,
        "entry_time_utc": utc_iso(entry_ms),
        "exit_time_utc": utc_iso(exit_ms),
        "entry_price_long": entry_long,
        "entry_price_short": entry_short,
        "exit_price_long": exit_long,
        "exit_price_short": exit_short,
        "notional_per_leg": notional,
        "gross_exposure": 2.0 * notional,
        "price_basis_pnl": net_price_basis_pnl,
        "funding_cash_flow": funding,
        "fees": fees,
        "slippage": slippage,
        "net_pnl": total_net_pnl,
        "net_return": total_net_pnl / EQUITY,
        "funding_settlements": settlements,
        "funding_evidence": funding_evidence,
        "candle_evidence": [
            {
                "venue": venue,
                "side": side,
                "timestamp_utc": utc_iso(t_ms),
                "open": row_maps[venue][t_ms]["open"],
                "close": row_maps[venue][t_ms]["close"],
            }
            for venue, side, t_ms in (
                (long_venue, "long", entry_ms),
                (short_venue, "short", entry_ms),
                (long_venue, "long", exit_ms),
                (short_venue, "short", exit_ms),
            )
        ],
    }


def _evidence_payload(daily, samples_by_u, selected_by_date, data, start_utc, end_utc) -> dict:
    dispersion_evidence = []
    selection_evidence = []
    for day_str in sorted(daily):
        selected_names = {name for name, _ in selected_by_date.get(day_str, [])}
        per_underlying = {}
        for u in UNDERLYINGS:
            threshold = prior_daily_threshold(
                samples_by_u[u], day_str, FROZEN["entry_percentile"],
                lookback_days=FROZEN["threshold_lookback_days"],
                minimum_observations=FROZEN["threshold_minimum_observations"],
            )
            per_underlying[u] = {
                "dispersion": daily[day_str].get(u),
                "prior_threshold": threshold,
                "threshold_eligible": threshold is not None,
                "selected": u in selected_names,
            }
        dispersion_evidence.append({"date_utc": day_str, "underlyings": per_underlying})
        if not selected_names:
            continue
        signal_time = f"{day_str}T{FROZEN['daily_cutoff_utc']}:00Z"
        window_start = (
            datetime.fromisoformat(signal_time.replace("Z", "+00:00"))
            - timedelta(hours=FROZEN["dispersion_lookback_hours"])
        ).isoformat().replace("+00:00", "Z")
        ws_ms, st_ms = utc_ms(window_start), utc_ms(signal_time)
        staleness_ms = int(FROZEN["dispersion_lookback_hours"] * 3_600_000)
        entry = {
            "date_utc": day_str,
            "signal_time_utc": signal_time,
            "window_start_utc": window_start,
            "underlyings": {},
        }
        for u in sorted(selected_names):
            entry["underlyings"][u] = {
                "dispersion": daily[day_str][u],
                "observations": {
                    venue: _funding_observations(
                        data[u][venue]["funding"], ws_ms - staleness_ms, st_ms,
                        FUNDING_INTERVAL_HOURS, venue,
                    )
                    for venue in VENUES
                },
            }
        selection_evidence.append(entry)
    series_digests = {
        u: {
            venue: {
                "candles": _series_digest(data[u][venue]["candles"]),
                "funding_rows": len(data[u][venue]["funding"]),
            }
            for venue in VENUES
        }
        for u in UNDERLYINGS
    }
    return {
        "dispersion_evidence": dispersion_evidence,
        "selection_evidence": selection_evidence,
        "series_digests": series_digests,
        "evidence_window_utc": [start_utc, end_utc],
        "evidence_detail": True,
    }


def run_anchor(opener=None, start_utc: str = INTERSECTION_START_UTC,
               end_utc: str = INTERSECTION_END_UTC,
               run_id: str | None = None) -> dict[str, Any]:
    start_ms, end_ms = utc_ms(start_utc), utc_ms(end_utc)
    fetch_end_ms = end_ms + int(FROZEN["holding_hours"] * 3_600_000)

    data: dict[str, dict] = {}
    fetch_meta: dict[str, Any] = {}
    for u in UNDERLYINGS:
        okx_f, okx_fm = fetch_okx_funding(OKX_INST_ID[u], start_ms, end_ms, opener=opener)
        gate_f, gate_fm = fetch_gate_funding(GATE_CONTRACT[u], start_ms, end_ms, opener=opener)
        okx_c, okx_cm = fetch_okx_candles(OKX_INST_ID[u], start_ms, fetch_end_ms, opener=opener)
        gate_c, gate_cm = fetch_gate_candles(GATE_CONTRACT[u], start_ms, fetch_end_ms, opener=opener)
        data[u] = {
            "OKX": {"funding": okx_f, "candles": okx_c},
            "Gate.io": {"funding": gate_f, "candles": gate_c},
        }
        fetch_meta[u] = {
            "okx_funding": okx_fm,
            "gateio_funding": gate_fm,
            "okx_candles": okx_cm,
            "gateio_candles": gate_cm,
        }

    funding_cov = {
        u: {v: funding_coverage(data[u][v]["funding"], start_ms, end_ms) for v in VENUES}
        for u in UNDERLYINGS
    }
    candle_cov = {
        u: {v: candle_coverage_hour(data[u][v]["candles"], start_ms, fetch_end_ms) for v in VENUES}
        for u in UNDERLYINGS
    }

    funding_hist = {
        u: {v: data[u][v]["funding"] for v in VENUES} for u in UNDERLYINGS
    }
    daily = daily_dispersion_series(funding_hist, start_utc, end_utc,
                                    FROZEN["dispersion_lookback_hours"])
    samples_by_u = _samples_by_underlying(daily)

    signals: list[dict] = []
    skipped_missing_candles = 0
    skipped_missing_funding = 0
    candle_skip_details: list[dict] = []
    date_detail: list[dict] = []
    counts = {
        "dates_total": 0,
        "dates_with_signal": 0,
        "dates_with_no_signal": 0,
        "dates_threshold_ineligible": 0,
        "dates_threshold_eligible_no_signal": 0,
        "dates_with_no_dispersion": 0,
        "underlying_dates_threshold_eligible": 0,
    }

    for day_str in sorted(daily):
        counts["dates_total"] += 1
        if all(daily[day_str].get(u) is None for u in UNDERLYINGS):
            counts["dates_with_no_dispersion"] += 1
        eligible_count = _threshold_eligible_underlyings(daily, samples_by_u, day_str)
        counts["underlying_dates_threshold_eligible"] += eligible_count
        selected = _select(daily, samples_by_u, day_str)
        date_detail.append({
            "date_utc": day_str,
            "underlyings_with_dispersion": sum(1 for u in UNDERLYINGS if daily[day_str].get(u) is not None),
            "threshold_eligible_underlyings": eligible_count,
            "selected": [u for u, _ in selected],
        })
        if not selected:
            counts["dates_with_no_signal"] += 1
            if eligible_count == 0:
                counts["dates_threshold_ineligible"] += 1
            else:
                counts["dates_threshold_eligible_no_signal"] += 1
            continue
        counts["dates_with_signal"] += 1

        day_date = datetime.fromisoformat(day_str).date()
        signal_time = datetime(day_date.year, day_date.month, day_date.day, 23, 0, tzinfo=timezone.utc)
        entry_time = signal_time
        exit_time = signal_time + timedelta(hours=FROZEN["holding_hours"])
        notional = EQUITY * FROZEN["gross_multiple"] / (2.0 * len(selected))
        for u, _disp in selected:
            rates = {v: _latest_at_or_before(data[u][v]["funding"], utc_ms(entry_time)) for v in VENUES}
            if any(r is None for r in rates.values()):
                skipped_missing_funding += 1
                continue
            norm = {v: normalize_funding_rate(rates[v], VENUE_FUNDING_INTERVAL_HOURS[v]) for v in VENUES}
            if norm["OKX"] <= norm["Gate.io"]:
                long_venue, short_venue = "OKX", "Gate.io"
            else:
                long_venue, short_venue = "Gate.io", "OKX"
            result = simulate_pair(u, long_venue, short_venue, notional, entry_time, exit_time,
                                   data, FROZEN["fee_bps_per_side"], FROZEN["slippage_bps_per_side"])
            if result.get("skipped"):
                if result.get("reason") == "incomplete_funding_settlements":
                    skipped_missing_funding += 1
                else:
                    skipped_missing_candles += 1
                candle_skip_details.append(result)
                continue
            signals.append(result)

    returns = [s["net_return"] for s in signals]
    total_net = sum(s["net_pnl"] for s in signals)
    total_price = sum(s["price_basis_pnl"] for s in signals)
    total_funding = sum(s["funding_cash_flow"] for s in signals)
    total_fees = sum(s["fees"] for s in signals)
    total_slippage = sum(s["slippage"] for s in signals)
    venue_pairs = sorted({(s["underlying"], s["long_venue"], s["short_venue"]) for s in signals})

    def _std(values):
        if len(values) < 2:
            return None
        m = sum(values) / len(values)
        return math.sqrt(sum((v - m) ** 2 for v in values) / (len(values) - 1))

    def _cost_net(fee, slip):
        return sum(
            s["price_basis_pnl"] + s["funding_cash_flow"]
            - execution_cost(s["notional_per_leg"], fee, 0.0) * (2 * FILLS_PER_LEG)
            - execution_cost(s["notional_per_leg"], 0.0, slip) * (2 * FILLS_PER_LEG)
            for s in signals
        ) / EQUITY if signals else None

    cumulative = peak = worst = 0.0
    for r in returns:
        cumulative += r
        peak = max(peak, cumulative)
        worst = max(worst, peak - cumulative)

    return {
        "schema_version": "1.0",
        "run_type": "fvd053_anchor_exploratory",
        "experiment_id": "FVD-EXPLORATORY-006",
        "run_id": run_id or f"FVD-EXPLORATORY-006-run-{datetime.now(timezone.utc).date().isoformat()}",
        "anchor": "FVD053",
        "status": "EXPLORATORY_ONLY",
        "inconclusive": True,
        "backtest_completed": False,
        "performance_metrics_computed": False,
        "confirmatory_status_preserved": "BLOCKED_DATA_GATE",
        "historical_point_in_time_market_cap_gate": "BLOCKED",
        "anchor_params": dict(FROZEN),
        "equity": EQUITY,
        "gross_exposure_cap": "1.0x equity",
        "window_start_utc": start_utc,
        "window_end_utc": end_utc,
        "fetch_end_utc": utc_iso(fetch_end_ms),
        "data_cutoff_utc": end_utc,
        "underlyings": list(UNDERLYINGS),
        "venues": list(VENUES),
        "venue_funding_interval_hours": dict(VENUE_FUNDING_INTERVAL_HOURS),
        "contract_identity_evidence_level": "metadata_corroborated_candidate",
        "contract_identity_verified": False,
        "observed_at_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "sample_construction": (
            "Verified historical intersection of 4 underlyings with settled funding + 1h price "
            "history on OKX and Gate.io USDT-margined perpetuals; availability-selected and "
            "survivorship-limited; no market-cap rank; shorter history than the >=3-year "
            "confirmatory requirement; contract identity metadata-corroborated candidate only."
        ),
        "signal_count": len(signals),
        "selected_underlying_dates": sum(len(d["selected"]) for d in date_detail),
        "dates_total": counts["dates_total"],
        "dates_with_signal": counts["dates_with_signal"],
        "dates_with_no_signal": counts["dates_with_no_signal"],
        "dates_with_no_dispersion": counts["dates_with_no_dispersion"],
        "dates_threshold_ineligible": counts["dates_threshold_ineligible"],
        "dates_threshold_eligible_no_signal": counts["dates_threshold_eligible_no_signal"],
        "underlying_dates_threshold_eligible": counts["underlying_dates_threshold_eligible"],
        "skipped_missing_candles": skipped_missing_candles,
        "skipped_missing_funding": skipped_missing_funding,
        "skip_details": candle_skip_details,
        "date_detail": date_detail,
        "funding_coverage": funding_cov,
        "candle_coverage": candle_cov,
        "total_funding_settlements": sum(s["funding_settlements"] for s in signals),
        "venue_pair_count": len(venue_pairs),
        "venue_pairs": venue_pairs,
        "total_executions": 4 * len(signals),
        "turnover_notional": sum(4 * s["notional_per_leg"] for s in signals),
        "average_gross_exposure": signals[0]["gross_exposure"] if signals else 0.0,
        "average_gross_exposure_multiple": (signals[0]["gross_exposure"] / EQUITY) if signals else None,
        "attribution": {
            "total_price_basis_pnl": total_price,
            "total_funding_cash_flow": total_funding,
            "total_fees": total_fees,
            "total_slippage": total_slippage,
            "total_net_pnl": total_net,
        },
        "net_return": total_net / EQUITY,
        "gross_price_return": total_price / EQUITY,
        "volatility_per_signal_return": _std(returns),
        "peak_to_trough_decline": worst,
        "peak_to_trough_decline_fraction_of_equity": worst / EQUITY,
        "peak_to_trough_decline_pct_of_equity": 100.0 * worst / EQUITY,
        "cost_sensitivity": {
            "base_fee_slippage_bps": [FROZEN["fee_bps_per_side"], FROZEN["slippage_bps_per_side"]],
            "base_net_return": total_net / EQUITY,
            "stress_fee_slippage_bps": [10.0, 10.0],
            "stress_net_return": _cost_net(10.0, 10.0),
            "optimistic_fee_slippage_bps": [2.0, 2.0],
            "optimistic_net_return": _cost_net(2.0, 2.0),
        },
        "uncertainty": (
            "Not estimable: signal episodes overlap within a 24-hour holding window and are not "
            "independent; the observed window is <100 days vs the >=3-year confirmatory "
            "requirement. No confidence interval is reported; descriptive attribution only."
        ),
        "signals": signals,
        "fetch_metadata": fetch_meta,
        "series_digests": {
            u: {v: {"candles": _series_digest(data[u][v]["candles"]),
                    "funding_rows": len(data[u][v]["funding"])} for v in VENUES}
            for u in UNDERLYINGS
        },
        **_evidence_payload(daily, samples_by_u,
                            {d: _select(daily, samples_by_u, d) for d in daily},
                            data, start_utc, end_utc),
    }


def write_artifact(result: dict[str, Any], path: str) -> str:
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
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", default="research_state/fvd053_anchor_run_okx_gateio_2026-11-30.json")
    parser.add_argument("--window-start-utc", default=INTERSECTION_START_UTC)
    parser.add_argument("--window-end-utc", default=INTERSECTION_END_UTC)
    args = parser.parse_args(argv)
    result = run_anchor(start_utc=args.window_start_utc, end_utc=args.window_end_utc)
    sha = write_artifact(result, args.output)
    print(json.dumps({
        "status": result["status"],
        "experiment_id": result["experiment_id"],
        "run_id": result["run_id"],
        "anchor": result["anchor"],
        "signal_count": result["signal_count"],
        "dates_total": result["dates_total"],
        "dates_with_signal": result["dates_with_signal"],
        "dates_threshold_ineligible": result["dates_threshold_ineligible"],
        "skipped_missing_candles": result["skipped_missing_candles"],
        "skipped_missing_funding": result["skipped_missing_funding"],
        "output": args.output,
        "sha256": sha,
        "backtest_completed": False,
        "performance_metrics_computed": False,
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
