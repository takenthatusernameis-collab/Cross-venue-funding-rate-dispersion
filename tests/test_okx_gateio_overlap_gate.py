"""Offline tests for the FVD-EXPLORATORY-006 OKX|Gate.io coverage/gate producer.

Fixtures only: no network access. These tests assert the arithmetic of coverage
and prerequisite evaluation and that the producer never computes an outcome.
"""
from __future__ import annotations

import json
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import verify_okx_gateio_overlap_gate as gate  # noqa: E402


def _ms(iso: str) -> int:
    return gate.utc_ms(iso)


def _hourly(start_iso: str, hours: int) -> list[dict]:
    base = _ms(start_iso)
    return [{"time": base + i * 3_600_000, "open": 100.0 + i, "close": 101.0 + i}
            for i in range(hours)]


def _funding_8h(start_iso: str, count: int, rate: float) -> list[dict]:
    base = _ms(start_iso)
    return [{"time": base + i * 28_800_000, "rate": rate} for i in range(count)]


class HourCoverageTests(unittest.TestCase):
    def test_complete_series_has_no_missing_slots(self):
        rows = _hourly("2026-09-01T00:00:00Z", 24)
        cov = gate.hour_coverage(rows, _ms("2026-09-01T00:00:00Z"), _ms("2026-09-01T23:00:00Z"))
        self.assertEqual(cov["missing_hour_slots"], 0)
        self.assertEqual(cov["expected_hour_slots"], 24)
        self.assertEqual(cov["duplicate_rows"], 0)

    def test_gap_is_reported_with_exact_timestamp(self):
        rows = _hourly("2026-09-01T00:00:00Z", 24)
        rows = [r for r in rows if r["time"] != _ms("2026-09-01T05:00:00Z")]
        cov = gate.hour_coverage(rows, _ms("2026-09-01T00:00:00Z"), _ms("2026-09-01T23:00:00Z"))
        self.assertEqual(cov["missing_hour_slots"], 1)
        self.assertEqual(cov["missing_hour_timestamps_utc"], ["2026-09-01T05:00:00Z"])

    def test_duplicate_candle_rows_are_not_silently_merged(self):
        rows = _hourly("2026-09-01T00:00:00Z", 3)
        rows.append(dict(rows[1]))
        cov = gate.hour_coverage(rows, _ms("2026-09-01T00:00:00Z"), _ms("2026-09-01T02:00:00Z"))
        self.assertEqual(cov["duplicate_rows"], 1)
        self.assertEqual(cov["missing_hour_slots"], 0)


class FundingCoverageTests(unittest.TestCase):
    def test_aligned_series_is_complete(self):
        rows = _funding_8h("2026-09-01T00:00:00Z", 6, 0.0001)
        cov = gate.funding_coverage(rows, _ms("2026-09-01T00:00:00Z"), _ms("2026-09-02T16:00:00Z"))
        self.assertEqual(cov["missing_settlement_count"], 0)
        self.assertEqual(cov["observed_settlements"], 6)

    def test_jittered_timestamps_are_accepted_within_tolerance(self):
        rows = _funding_8h("2026-09-01T00:00:00Z", 3, 0.0001)
        for row in rows:
            row["time"] += 4_000
        cov = gate.funding_coverage(rows, _ms("2026-09-01T00:00:00Z"), _ms("2026-09-01T16:00:00Z"))
        self.assertEqual(cov["missing_settlement_count"], 0)
        self.assertEqual(cov["rows_outside_tolerance"], 0)

    def test_missing_settlement_is_counted_never_forward_filled(self):
        rows = _funding_8h("2026-09-01T00:00:00Z", 3, 0.0001)
        rows = [r for r in rows if r["time"] != _ms("2026-09-01T08:00:00Z")]
        cov = gate.funding_coverage(rows, _ms("2026-09-01T00:00:00Z"), _ms("2026-09-01T16:00:00Z"))
        self.assertEqual(cov["missing_settlement_count"], 1)
        self.assertEqual(cov["missing_settlements_utc"], ["2026-09-01T08:00:00Z"])

    def test_unaligned_row_is_labelled_not_dropped(self):
        rows = _funding_8h("2026-09-01T00:00:00Z", 2, 0.0001)
        rows.append({"time": _ms("2026-09-01T03:00:00Z"), "rate": 0.0001})
        cov = gate.funding_coverage(rows, _ms("2026-09-01T00:00:00Z"), _ms("2026-09-01T08:00:00Z"))
        self.assertEqual(cov["rows_outside_tolerance"], 1)


class DailyDispersionTests(unittest.TestCase):
    def test_two_venue_dispersion_matches_population_std(self):
        start, end = "2026-09-01T00:00:00Z", "2026-09-01T23:00:00Z"
        funding = {}
        for u in gate.UNDERLYINGS:
            funding[u] = {
                "OKX": _funding_8h("2026-08-31T00:00:00Z", 20, 0.0001),
                "Gate.io": _funding_8h("2026-08-31T00:00:00Z", 20, 0.0003),
            }
        daily = gate.daily_dispersion_series(funding, start, end, 24)
        value = daily["2026-09-01"]["BTC"]
        # pstdev of [0.0001, 0.0003] = 0.0001 exactly.
        self.assertAlmostEqual(value, 0.0001, places=12)

    def test_single_venue_history_yields_none_not_a_guess(self):
        funding = {
            u: {"OKX": _funding_8h("2026-08-31T00:00:00Z", 20, 0.0001), "Gate.io": []}
            for u in gate.UNDERLYINGS
        }
        daily = gate.daily_dispersion_series(funding, "2026-09-01T00:00:00Z",
                                            "2026-09-01T23:00:00Z", 24)
        self.assertIsNone(daily["2026-09-01"]["BTC"])


class PrerequisiteTests(unittest.TestCase):
    def _candles(self, days: int, start_iso: str = "2026-08-31T00:00:00Z") -> dict:
        out = {}
        for u in gate.UNDERLYINGS:
            series = _hourly(start_iso, days * 24 + 48)
            out[u] = {"OKX": {r["time"]: r for r in series},
                      "Gate.io": {r["time"]: r for r in series}}
        return out

    def test_threshold_ineligible_when_history_too_short(self):
        funding = {u: {"OKX": _funding_8h("2026-08-31T00:00:00Z", 20, 0.0001),
                       "Gate.io": _funding_8h("2026-08-31T00:00:00Z", 20, 0.0002)}
                   for u in gate.UNDERLYINGS}
        daily = gate.daily_dispersion_series(funding, "2026-09-01T00:00:00Z",
                                            "2026-09-05T23:00:00Z", 24)
        prereq = gate.evaluate_prerequisites(daily, self._candles(30),
                                             "2026-09-01T00:00:00Z", "2026-09-05T23:00:00Z")
        self.assertEqual(prereq["threshold_eligible_dates"], 0)
        self.assertEqual(prereq["threshold_rule"]["minimum_observations"], 30)
        self.assertFalse(prereq["threshold_rule"]["fallback_allowed"])

    def test_missing_exit_candle_fails_executable_price_gate(self):
        funding = {u: {"OKX": _funding_8h("2026-08-01T00:00:00Z", 130, 0.0001),
                       "Gate.io": _funding_8h("2026-08-01T00:00:00Z", 130, 0.0002)}
                   for u in gate.UNDERLYINGS}
        start, end = "2026-09-01T00:00:00Z", "2026-10-05T23:00:00Z"
        daily = gate.daily_dispersion_series(funding, start, end, 24)
        candles = self._candles(40, "2026-08-01T00:00:00Z")
        # Remove the exit candle of the 2026-10-05 signal on one leg.
        exit_ms = _ms("2026-10-06T23:00:00Z")
        candles["BTC"]["Gate.io"].pop(exit_ms, None)
        prereq = gate.evaluate_prerequisites(daily, candles, start, end)
        self.assertGreater(prereq["threshold_eligible_dates"], 0)
        self.assertLess(prereq["dates_with_both_leg_entry_exit_prices"],
                        prereq["threshold_eligible_dates"])
        flagged = [d for d in prereq["date_detail"] if d["missing_prices"]]
        self.assertTrue(flagged)


class NoOutcomeTests(unittest.TestCase):
    def test_failure_path_computes_no_signal_and_no_metrics(self):
        class _EmptyOpener:
            def __call__(self, req, timeout=None):
                raise AssertionError("offline test must not open a socket")

        result = gate.run_gate_check(opener=_EmptyOpener())
        self.assertFalse(result["signal_computed"])
        self.assertFalse(result["backtest_completed"])
        self.assertFalse(result["performance_metrics_computed"])
        self.assertFalse(result["anchor_exercised"])
        self.assertEqual(result["status"], "EXPLORATORY_ONLY")
        self.assertEqual(result["confirmatory_status_preserved"], "BLOCKED_DATA_GATE")
        self.assertEqual(result["gate_results"]["funding_completeness_gate"], "FAIL")
        self.assertEqual(result["gate_results"]["contract_identity_gate"],
                         "CANDIDATE_NOT_VERIFIED")
        for forbidden in ("signals", "net_pnl", "net_return", "attribution"):
            self.assertNotIn(forbidden, result)


class ArtifactContractTests(unittest.TestCase):
    PATH = REPO_ROOT / "research_state" / "fvd_exploratory_006_coverage_gate_2026-11-29.json"

    def test_committed_artifact_if_present_makes_no_claim(self):
        if not self.PATH.is_file():
            self.skipTest("coverage-gate artifact not produced in this checkout")
        data = json.loads(self.PATH.read_text())
        self.assertEqual(data["status"], "EXPLORATORY_ONLY")
        self.assertEqual(data["confirmatory_status_preserved"], "BLOCKED_DATA_GATE")
        self.assertFalse(data["signal_computed"])
        self.assertFalse(data["backtest_completed"])
        self.assertFalse(data["performance_metrics_computed"])
        self.assertFalse(data["anchor_exercised"])
        self.assertEqual(data["contract_identity_evidence_level"],
                         "metadata_corroborated_candidate")
        self.assertIn(data["gate_results"]["contract_identity_gate"],
                      {"CANDIDATE_NOT_VERIFIED"})


if __name__ == "__main__":
    unittest.main()
