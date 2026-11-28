"""Offline tests for the bounded Gate.io funding-depth probe.

Fixtures only: no network access. The committed artifact test skips when the
artifact is absent (fresh checkout before the probe ran).
"""
from __future__ import annotations

import json
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import probe_gateio_funding_depth as probe  # noqa: E402

STATE_DIR = REPO_ROOT / "research_state"
ARTIFACT = STATE_DIR / "gateio_funding_depth_probe_2026-11-28.json"


class NormalisationTests(unittest.TestCase):
    def test_normalizes_and_sorts_rows(self):
        rows, problems = probe.normalize_gate_funding_rows([
            {"t": 1782864000 + 28800, "r": "0.00002"},
            {"t": 1782864000, "r": "0.00001"},
        ])
        self.assertEqual(problems, [])
        self.assertEqual([row["rate"] for row in rows], [0.00001, 0.00002])
        self.assertEqual(rows[0]["time_utc"], "2026-07-01T00:00:00Z")

    def test_malformed_rows_are_reported_not_dropped_silently(self):
        rows, problems = probe.normalize_gate_funding_rows([
            {"t": 1782864000, "r": "0.00001"},
            {"t": "not-a-time", "r": "0.00002"},
            {"t": 1782892800, "r": "nope"},
            "not-an-object",
        ])
        self.assertEqual(len(rows), 1)
        self.assertEqual(len(problems), 3)

    def test_non_list_payload_is_a_problem(self):
        rows, problems = probe.normalize_gate_funding_rows({"error": "x"})
        self.assertEqual(rows, [])
        self.assertEqual(problems, ["funding payload is not a list"])

    def test_coverage_ignores_timestamp_jitter_but_counts_real_gaps(self):
        base = 1782864000
        rows = [
            {"epoch_seconds": base},
            {"epoch_seconds": base + 28799},
            # one settlement skipped: next observed row is two intervals later
            {"epoch_seconds": base + 2 * 28800 + 28801},
        ]
        cov = probe.funding_coverage(rows)
        self.assertEqual(cov["row_count"], 3)
        self.assertEqual(cov["duplicate_timestamps"], 0)
        self.assertEqual(cov["gap_count"], 1)
        # a genuine two-interval gap is also not an expected 8h interval
        self.assertEqual(cov["unexpected_interval_count"], 1)

    def test_coverage_flags_duplicate_timestamps(self):
        base = 1782864000
        cov = probe.funding_coverage([{"epoch_seconds": base}, {"epoch_seconds": base}])
        self.assertEqual(cov["row_count"], 2)
        self.assertEqual(cov["duplicate_timestamps"], 1)
        self.assertIsNone(cov["maximum_gap_seconds"])

    def test_empty_coverage_is_explicit(self):
        cov = probe.funding_coverage([])
        self.assertEqual(cov["row_count"], 0)
        self.assertIsNone(cov["earliest_utc"])


class ContractClassificationTests(unittest.TestCase):
    def test_usdt_namespace_classification(self):
        result = probe.classify_contract({
            "type": "direct", "funding_interval": 28800, "quanto_multiplier": "0.001",
            "in_delisting": False,
        })
        self.assertEqual(result["settlement_asset"], "USDT")
        self.assertFalse(result["settle_field_present"])
        self.assertTrue(result["funding_interval_matches_8h"])
        self.assertTrue(result["listing_state_known"])

    def test_quanto_settle_field_overrides_namespace(self):
        result = probe.classify_contract({
            "type": "quanto", "settle": "BTC", "funding_interval": 28800,
        })
        self.assertEqual(result["settlement_asset"], "BTC")
        self.assertTrue(result["settle_field_present"])

    def test_non_8h_interval_is_flagged(self):
        result = probe.classify_contract({"type": "direct", "funding_interval": 3600})
        self.assertFalse(result["funding_interval_matches_8h"])

    def test_missing_delisting_field_is_not_treated_as_listed(self):
        result = probe.classify_contract({"type": "direct", "funding_interval": 28800})
        self.assertFalse(result["listing_state_known"])
        self.assertIsNone(result["in_delisting"])


class IntersectionTests(unittest.TestCase):
    def test_intersection_uses_latest_start_and_earliest_end(self):
        left = (datetime(2026, 8, 26, 16, tzinfo=timezone.utc),
                datetime(2026, 11, 28, 8, tzinfo=timezone.utc))
        right = (datetime(2026, 6, 3, tzinfo=timezone.utc),
                 datetime(2026, 11, 28, 16, tzinfo=timezone.utc))
        result = probe.intersect_windows(left, right)
        self.assertEqual(result["start_utc"], "2026-08-26T16:00:00Z")
        self.assertEqual(result["end_utc"], "2026-11-28T08:00:00Z")
        self.assertGreater(result["days"], 90)

    def test_disjoint_windows_report_zero_days(self):
        left = (datetime(2026, 1, 1, tzinfo=timezone.utc),
                datetime(2026, 2, 1, tzinfo=timezone.utc))
        right = (datetime(2026, 3, 1, tzinfo=timezone.utc),
                 datetime(2026, 4, 1, tzinfo=timezone.utc))
        result = probe.intersect_windows(left, right)
        self.assertEqual(result["days"], 0.0)

    def test_missing_window_returns_none(self):
        self.assertIsNone(probe.intersect_windows(None, None)["days"])


class CommittedArtifactTests(unittest.TestCase):
    def setUp(self):
        if not ARTIFACT.exists():
            self.skipTest("Gate.io depth probe artifact not committed yet")
        self.data = json.loads(ARTIFACT.read_text(encoding="utf-8"))

    def test_is_probe_not_backtest(self):
        self.assertFalse(self.data["backtest_completed"])
        self.assertFalse(self.data["performance_metrics_computed"])
        self.assertEqual(self.data["original_confirmatory_gate"], "BLOCKED_DATA_GATE")
        self.assertFalse(self.data["contract_identity_verified"])
        self.assertNotEqual(self.data["contract_identity_evidence_level"], "verified")

    def test_covers_all_underlyings_with_complete_8h_settlements(self):
        for underlying in probe.UNDERLYINGS:
            item = self.data["per_underlying"][underlying]
            cov = item["funding"]["coverage"]
            self.assertEqual(cov["duplicate_timestamps"], 0, underlying)
            self.assertEqual(cov["unexpected_interval_count"], 0, underlying)
            self.assertGreaterEqual(cov["row_count"], 3 * 90, underlying)
            self.assertTrue(item["funding"]["malformed_rows"] == [], underlying)
            self.assertEqual(item["contract_metadata"]["request_meta"]["http_status"], 200)
            self.assertTrue(item["candles"]["coverage"]["row_count"] > 0, underlying)
            self.assertEqual(item["candles"]["coverage"]["missing_hour_gap_count"], 0, underlying)

    def test_declared_intersection_matches_own_windows(self):
        start = datetime.fromisoformat(
            self.data["okx_gate_funding_intersection"]["start_utc"].replace("Z", "+00:00"))
        end = datetime.fromisoformat(
            self.data["okx_gate_funding_intersection"]["end_utc"].replace("Z", "+00:00"))
        days = (end - start).total_seconds() / 86400.0
        self.assertAlmostEqual(days, self.data["okx_gate_funding_intersection"]["days"], places=3)
        self.assertEqual(
            self.data["exploratory_90day_gate_satisfied_by_intersection"],
            days >= probe.EXPLORATORY_MIN_OBSERVATION_DAYS,
        )

    def test_prior_observation_estimate_is_conservative(self):
        days = self.data["okx_gate_funding_intersection"]["days"]
        expected = max(0, int(days) - probe.EXPLORATORY_MIN_OBSERVATION_DAYS + 1)
        self.assertEqual(
            self.data["estimated_dates_with_90_completed_prior_observations"], expected)
        self.assertLessEqual(expected, int(days))

    def test_all_requests_are_http_200_and_hashed(self):
        self.assertEqual(
            self.data["source_requests_attempted"], self.data["source_responses_http_200"])
        for underlying, item in self.data["per_underlying"].items():
            for meta in [item["contract_metadata"]["request_meta"],
                         item["funding"]["request_meta"]]:
                self.assertTrue(meta["response_hash_complete"], underlying)
                self.assertEqual(len(meta["response_sha256"]), 64, underlying)
            for page in item["candles"]["pages"]:
                self.assertTrue(page["request_meta"]["response_hash_complete"], underlying)


if __name__ == "__main__":
    unittest.main()
