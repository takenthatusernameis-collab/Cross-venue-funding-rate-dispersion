"""Offline tests for scripts/run_fvd053_anchor_okx_gateio.py.

No network: exercises only the pure ledger primitives and the fail-closed
settlement guard. Proves the producer never accrues partial funding for a pair
and never changes the frozen FVD053 parameters.
"""
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import run_fvd053_anchor_okx_gateio as producer


def _ms(iso):
    return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() * 1000)


def _hourly(start, count):
    base = datetime.fromisoformat(start.replace("Z", "+00:00"))
    return [
        {"time": int((base + timedelta(hours=i)).timestamp() * 1000),
         "open": 100.0 + i, "close": 100.5 + i}
        for i in range(count)
    ]


def _funding_8h(start, count):
    base = datetime.fromisoformat(start.replace("Z", "+00:00"))
    return [
        {"time": int((base + timedelta(hours=8 * i)).timestamp() * 1000), "rate": 0.0001 * i}
        for i in range(count)
    ]


class FrozenParameterTests(unittest.TestCase):
    def test_frozen_anchor_values_unchanged(self):
        self.assertEqual(producer.FROZEN["dispersion_lookback_hours"], 24)
        self.assertEqual(producer.FROZEN["entry_percentile"], 80)
        self.assertEqual(producer.FROZEN["holding_hours"], 24)
        self.assertEqual(producer.FROZEN["portfolio_tail_fraction"], 0.1)
        self.assertEqual(producer.FROZEN["minimum_eligible_venues"], 2)
        self.assertEqual(producer.FROZEN["threshold_lookback_days"], 90)
        self.assertEqual(producer.FROZEN["threshold_minimum_observations"], 30)
        self.assertEqual(producer.VENUE_FUNDING_INTERVAL_HOURS, {"OKX": 8.0, "Gate.io": 8.0})


class SettlementGuardTests(unittest.TestCase):
    def _data(self, funding_end_iso):
        candles = _hourly("2026-09-20T00:00:00Z", 72)
        return {
            "ETH": {
                "OKX": {"funding": _funding_8h("2026-09-20T00:00:00Z", 12), "candles": candles},
                "Gate.io": {"funding": [
                    {"time": t["time"] + 4000, "rate": t["rate"]}
                    for t in _funding_8h("2026-09-20T00:00:00Z", 12)
                    if t["time"] <= _ms(funding_end_iso)
                ], "candles": candles},
            }
        }

    def test_complete_settlements_yield_six_cash_flows(self):
        data = self._data("2026-09-21T23:00:00Z")
        entry = datetime(2026, 9, 20, 23, tzinfo=timezone.utc)
        exit_ = entry + timedelta(hours=24)
        row = producer.simulate_pair("ETH", "OKX", "Gate.io", 5000.0, entry, exit_, data, 5.0, 5.0)
        self.assertFalse(row["skipped"], row)
        self.assertEqual(row["funding_settlements"], 6)
        self.assertEqual(len(row["funding_evidence"]), 6)

    def test_missing_final_settlement_skips_instead_of_partial_accrual(self):
        data = self._data("2026-09-21T08:00:00Z")  # final 16:00 slot unavailable
        entry = datetime(2026, 9, 20, 23, tzinfo=timezone.utc)
        exit_ = entry + timedelta(hours=24)
        row = producer.simulate_pair("ETH", "OKX", "Gate.io", 5000.0, entry, exit_, data, 5.0, 5.0)
        self.assertTrue(row["skipped"])
        self.assertEqual(row["reason"], "incomplete_funding_settlements")
        self.assertNotIn("funding_cash_flow", row)
        self.assertTrue(row["missing_settlements"])

    def test_missing_candle_skips_with_reason(self):
        data = self._data("2026-09-21T23:00:00Z")
        exit_ms = _ms("2026-09-21T23:00:00Z")
        data["ETH"]["Gate.io"]["candles"] = [
            c for c in data["ETH"]["Gate.io"]["candles"] if c["time"] != exit_ms
        ]
        entry = datetime(2026, 9, 20, 23, tzinfo=timezone.utc)
        exit_ = entry + timedelta(hours=24)
        row = producer.simulate_pair("ETH", "OKX", "Gate.io", 5000.0, entry, exit_, data, 5.0, 5.0)
        self.assertTrue(row["skipped"])
        self.assertEqual(row["reason"], "missing_candle_at_entry_or_exit")


class NoOutcomeClaimTests(unittest.TestCase):
    def test_no_signal_or_performance_language_in_module_constants(self):
        self.assertFalse(hasattr(producer, "EXPECTED_RETURN"))
        self.assertEqual(producer.EQUITY, 10000.0)


if __name__ == "__main__":
    unittest.main()
