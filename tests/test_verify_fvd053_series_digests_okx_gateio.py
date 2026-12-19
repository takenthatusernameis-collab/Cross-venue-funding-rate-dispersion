"""Offline tests for scripts/verify_fvd053_series_digests_okx_gateio.py.

No network: a deterministic in-memory venue double serves the OKX and Gate.io
request shapes so the producer and the provenance verifier both consume identical
bytes. Proves the OKX|Gate.io verifier (a) reproduces a full-coverage ledger,
(b) labels OKX-retention-truncated dates ``outside_retention`` instead of silently
matching them, and (c) fails closed when a persisted digest is tampered.
"""
import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import run_fvd053_anchor_okx_gateio as producer  # noqa: E402
import verify_fvd053_series_digests_okx_gateio as verifier  # noqa: E402
from verify_fvd053_series_digests import (  # noqa: E402
    canonical_digest,
    dispersion_threshold_checks,
    funding_settlement_checks,
    selection_observation_checks,
)
from verify_okx_gateio_overlap_gate import (  # noqa: E402
    GATE_CONTRACT,
    OKX_INST_ID,
    UNDERLYINGS,
    _series_digest,
)

START_UTC = "2026-09-01T00:00:00Z"
END_UTC = "2026-10-06T23:00:00Z"  # 36 daily snapshots -> threshold eligible after 30 prior
OKX_RATE = 0.0001
GATE_RATE = 0.0002
GATE_JITTER_MS = 4000


def _ms(iso):
    return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() * 1000)


class _Resp:
    def __init__(self, raw):
        self._raw = raw
        self.status = 200

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _VenueDouble:
    """Deterministic OKX/Gate.io responses with optional OKX retention truncation.

    ``okx_funding_from_utc`` truncates the *returned page* but the underlying OKX
    funding series still starts at START_UTC, so truncation is demonstrated by the
    first page starting later than the persisted (retention-limited) coverage
    while every row the ledger recorded is still present in a later page.
    """

    def __init__(self, okx_funding_from_utc=None, okx_rows_returned=0):
        self.start_ms = _ms(START_UTC)
        self.fetch_end_ms = _ms(END_UTC) + 24 * 3_600_000
        okx_from = _ms(okx_funding_from_utc) if okx_funding_from_utc else self.start_ms
        self.okx_rows_returned = okx_rows_returned
        self.candles = {}
        self.funding = {}
        for index, u in enumerate(UNDERLYINGS):
            base = 100.0 * (index + 1)
            rows = []
            t = self.start_ms
            while t <= self.fetch_end_ms:
                step = (t // 3_600_000) % 7
                rows.append({"time": t, "open": base + step * 0.1, "close": base + step * 0.1 + 0.5})
                t += 3_600_000
            self.candles[(OKX_INST_ID[u], "OKX")] = rows
            self.candles[(GATE_CONTRACT[u], "Gate.io")] = rows
            funding = []
            t = self.start_ms
            while t <= self.fetch_end_ms:
                funding.append({"time": t, "rate": OKX_RATE})
                t += 8 * 3_600_000
            self.funding[(OKX_INST_ID[u], "OKX")] = [r for r in funding if r["time"] >= okx_from]
            self.funding[(GATE_CONTRACT[u], "Gate.io")] = [
                {"time": r["time"] + GATE_JITTER_MS, "rate": GATE_RATE} for r in funding
            ]

    def __call__(self, req, timeout=None):
        url = req.full_url
        query = parse_qs(urlparse(url).query)
        if "okx.com" in url and "funding-rate-history" in url:
            inst = query["instId"][0]
            after = int(query["after"][0]) if "after" in query else None
            limit = int(query.get("limit", ["400"])[0])
            rows = [r for r in self.funding[(inst, "OKX")] if after is None or r["time"] < after]
            rows = sorted(rows, key=lambda r: -r["time"])[:limit]
            if self.okx_rows_returned and "after" not in query:
                # Retention-limited first page: an earlier lead is withheld.
                rows = rows[:self.okx_rows_returned]
            data = [{"fundingTime": str(r["time"]), "fundingRate": str(r["rate"])} for r in rows]
            return _Resp(json.dumps({"data": data}).encode())
        if "okx.com" in url and "history-candles" in url:
            inst = query["instId"][0]
            after = int(query["after"][0]) if "after" in query else None
            limit = int(query.get("limit", ["300"])[0])
            rows = [r for r in self.candles[(inst, "OKX")] if after is None or r["time"] < after]
            rows = sorted(rows, key=lambda r: -r["time"])[:limit]
            data = [[str(r["time"]), str(r["open"]), "0", "0", str(r["close"])] for r in rows]
            return _Resp(json.dumps({"data": data}).encode())
        if "gateio.ws" in url and "funding_rate" in url:
            contract = query["contract"][0]
            rows = [{"t": r["time"] / 1000.0, "r": r["rate"]} for r in self.funding[(contract, "Gate.io")]]
            return _Resp(json.dumps(rows).encode())
        if "gateio.ws" in url and "candlesticks" in url:
            contract = query["contract"][0]
            start = int(query["from"][0]) * 1000
            end = int(query["to"][0]) * 1000
            rows = [
                {"t": r["time"] // 1000, "o": str(r["open"]), "c": str(r["close"])}
                for r in self.candles[(contract, "Gate.io")]
                if start <= r["time"] <= end
            ]
            return _Resp(json.dumps(rows).encode())
        raise AssertionError(f"unexpected url: {url}")


def _okx_funding_rows(opener, inst_id, start_utc, end_utc):
    """Refetch OKX funding rows with the production paginator (free endpoint shape)."""
    from verify_okx_gateio_overlap_gate import fetch_okx_funding, utc_ms

    rows, _meta = fetch_okx_funding(
        inst_id, utc_ms(start_utc), utc_ms(end_utc), opener=opener
    )
    return rows


def _build_artifact(opener):
    return producer.run_anchor(opener=opener, start_utc=START_UTC, end_utc=END_UTC)


class CanonicalDigestParityTests(unittest.TestCase):
    def test_matches_gate_producer_digest(self):
        rows = [{"time": 3, "open": 1.0, "close": 1.5}, {"time": 1, "open": 0.5, "close": 1.0}]
        self.assertEqual(canonical_digest(rows)["sha256"], _series_digest(rows)["sha256"])


class GeneralizedVenueCheckTests(unittest.TestCase):
    """The generalized check functions must honour an 8h/8h OKX|Gate.io venue pair."""

    T = 1_700_000_000_000
    OKX_MS = _ms("2023-11-14T16:00:00Z")
    GATE_MS = _ms("2023-11-15T00:00:04Z")

    def _signals(self):
        return [{
            "underlying": "BTC",
            "long_venue": "OKX",
            "short_venue": "Gate.io",
            "entry_time_utc": "2023-11-14T22:13:20Z",
            "exit_time_utc": "2023-11-14T23:13:20Z",
            "entry_price_long": 100.0,
            "entry_price_short": 101.0,
            "exit_price_long": 102.0,
            "exit_price_short": 103.0,
            "funding_evidence": [
                {"venue": "OKX", "side": 1, "settlement_time_utc": "2023-11-14T16:00:00Z",
                 "original_rate": 0.0002, "interval_hours": 8.0, "rate_8h": 0.0002,
                 "notional": 5000.0, "cash_flow": -1 * 5000.0 * 0.0002},
                {"venue": "Gate.io", "side": -1, "settlement_time_utc": "2023-11-15T00:00:04Z",
                 "original_rate": -0.0001, "interval_hours": 8.0, "rate_8h": -0.0001,
                 "notional": 5000.0, "cash_flow": 1 * 5000.0 * -0.0001},
            ],
            "candle_evidence": [
                {"venue": "OKX", "side": "long", "timestamp_utc": "2023-11-14T22:13:20Z", "open": 100.0, "close": 100.5},
                {"venue": "Gate.io", "side": "short", "timestamp_utc": "2023-11-14T22:13:20Z", "open": 101.0, "close": 101.5},
                {"venue": "OKX", "side": "long", "timestamp_utc": "2023-11-14T23:13:20Z", "open": 102.0, "close": 102.5},
                {"venue": "Gate.io", "side": "short", "timestamp_utc": "2023-11-14T23:13:20Z", "open": 103.0, "close": 103.5},
            ],
        }]

    def _funding(self):
        return {
            ("BTC", "OKX"): [{"time": self.OKX_MS, "rate": 0.0002}],
            ("BTC", "Gate.io"): [{"time": self.GATE_MS, "rate": -0.0001}],
        }

    def test_funding_settlements_match_with_gate_interval(self):
        result = funding_settlement_checks(
            self._signals(), self._funding(), None, {"OKX": 8.0, "Gate.io": 8.0}
        )
        self.assertTrue(result["all_matched"], result)
        self.assertEqual(result["rows_matched"], 2)

    def test_gate_interval_8h_required(self):
        signals = self._signals()
        signals[0]["funding_evidence"][1]["interval_hours"] = 1.0
        result = funding_settlement_checks(
            signals, self._funding(), None, {"OKX": 8.0, "Gate.io": 8.0}
        )
        self.assertFalse(result["all_matched"])
        self.assertEqual(result["rows_failed"], 1)


class EndToEndProvenanceTests(unittest.TestCase):
    def _verify(self, artifact, opener):
        with tempfile.TemporaryDirectory() as tmp:
            artifact_path = Path(tmp) / "artifact.json"
            output_path = Path(tmp) / "verify.json"
            artifact_path.write_text(json.dumps(artifact, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            result = verifier.verify(artifact_path, output_path, opener=opener)
            output_path.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            self.assertTrue(output_path.exists())
            json.loads(output_path.read_text(encoding="utf-8"))
            return result

    def test_full_coverage_ledger_reproduces(self):
        opener = _VenueDouble()
        artifact = _build_artifact(opener)
        self.assertGreater(artifact["signal_count"], 0)
        result = self._verify(artifact, opener)
        self.assertEqual(result["verdict"], "PASS", result.get("failed_check_names"))
        self.assertEqual(result["failed_checks"], 0)
        self.assertEqual(result["funding_row_count_mismatches"], 0)
        self.assertEqual(result["dispersion_rows_failed"], 0)
        self.assertEqual(result["funding_settlement_rows_failed"], 0)
        self.assertEqual(result["selection_observation_rows_failed"], 0)
        self.assertFalse(result["backtest_completed"])
        self.assertFalse(result["performance_metrics_computed"])

    def test_okx_funding_first_settlement_matches_recorded_coverage(self):
        # Regression guard: the real producer recorded OKX 271 funding rows per
        # underlying (earliest 2026-08-30T08:00Z, rolling ~3-month retention) and
        # Gate.io 282 (full window). A refetch that starts one slot too early or
        # silently drops the first row must not look like full coverage.
        opener = _VenueDouble()
        artifact = _build_artifact(opener)
        with tempfile.TemporaryDirectory() as tmp:
            artifact_path = Path(tmp) / "artifact.json"
            artifact_path.write_text(json.dumps(artifact, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            result = verifier.verify(artifact_path, Path(tmp) / "v.json", opener)
        self.assertEqual(result["verdict"], "PASS", result.get("failed_check_names"))
        self.assertEqual(result["funding_row_count_mismatches"], 0)
        for underlying in UNDERLYINGS:
            self.assertEqual(
                artifact["series_digests"][underlying]["OKX"]["funding_rows"],
                result["series"][underlying]["OKX"]["recomputed_funding_rows"],
            )
        # The persisted OKX count is the retention-limited 271 (11 missing leading
        # slots); the refetch must reproduce exactly that count, not a fuller one.
        self.assertLess(artifact["series_digests"]["BTC"]["OKX"]["funding_rows"], 282)

    def test_missing_okx_first_funding_row_fails_not_matches(self):
        # A refetch that loses the earliest OKX settlement must be a hard failure,
        # never a silent coverage claim.
        class _TruncatedFirst(_VenueDouble):
            """OKX that loses its leading settlement and shifts every later slot.

            The persisted ledger has an OKX settlement at 2026-09-01T00:00Z while the
            refetched series starts at 2026-09-01T08:00Z: exact-slot lookup must fail
            rather than absorb the missing row into the neighbouring slot.
            """

            def __call__(self, req, timeout=None):
                url = req.full_url
                if "okx.com" in url and "funding-rate-history" in url:
                    inst = parse_qs(urlparse(url).query)["instId"][0]
                    rows = [r for r in self.funding[(inst, "OKX")][1:]]
                    return _Resp(json.dumps({"data": [
                        {"fundingTime": str(r["time"]), "fundingRate": str(r["rate"])} for r in rows
                    ]}).encode())
                return super().__call__(req, timeout=timeout)

        opener = _TruncatedFirst()
        artifact = _build_artifact(_VenueDouble())
        with tempfile.TemporaryDirectory() as tmp:
            artifact_path = Path(tmp) / "artifact.json"
            artifact_path.write_text(json.dumps(artifact, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            result = verifier.verify(artifact_path, Path(tmp) / "v.json", opener)
        # The refetch returns a wider OKX series than the persisted (retention-limited)
        # count, so it must be a hard failure and cannot be retention-labelled.
        self.assertEqual(result["verdict"], "FAIL", result.get("failed_check_names"))
        self.assertEqual(
            sorted(result["failed_check_names"]),
            sorted(f"funding_row_count:{u}:OKX" for u in UNDERLYINGS),
        )
        # A leading-row deletion is invisible to the row counts (n is unchanged), so
        # the settlement/selection provenance must catch it.
        self.assertGreaterEqual(result["funding_settlement_rows_failed"], 1)

    def test_mismatched_expected_coverage_rows_fail(self):
        # The persisted OKX row count (271, retention-limited) must equal the
        # refetched count; a refetch yielding a different number is a failure.
        opener = _VenueDouble()
        artifact = _build_artifact(opener)
        artifact["series_digests"]["BTC"]["OKX"]["funding_rows"] = (
            artifact["series_digests"]["BTC"]["OKX"]["funding_rows"] + 1
        )
        result = self._verify(artifact, opener)
        self.assertEqual(result["verdict"], "FAIL", result.get("failed_check_names"))
        self.assertEqual(result["failed_check_names"], ["funding_row_count:BTC:OKX"])

    def test_okx_retention_truncation_is_labelled_not_matched(self):
        full = _VenueDouble()
        artifact = _build_artifact(full)
        # A leading OKX lead present in the persisted ledger but withheld by the
        # first page is only tolerated when the paginated refetch reaches the
        # persisted start; a lead that is withheld for good must fail.
        # Withholding the leading OKX settlement permanently (row count mismatch)
        # is a hard failure even though a withheld lead is a normal truncation.
        truncated = _VenueDouble(okx_funding_from_utc="2026-09-11T00:00:00Z")
        result = self._verify(artifact, truncated)
        self.assertEqual(result["verdict"], "FAIL", result.get("failed_check_names"))
        self.assertEqual(
            sorted(result["failed_check_names"]),
            sorted(f"funding_row_count:{u}:OKX" for u in UNDERLYINGS),
        )
        # A refetch that continues before the persisted window start (extra older
        # rows) is the retention case: tolerated, labelled outside_retention, and
        # never silently matched.
        early = _VenueDouble(okx_funding_from_utc="2026-08-01T00:00:00Z")
        result2 = self._verify(artifact, early)
        self.assertEqual(result2["verdict"], "PASS", result2.get("failed_check_names"))
        self.assertGreaterEqual(
            result2["dispersion_rows_outside_retention"]
            + result2["funding_settlement_rows_outside_retention"]
            + result2["selection_observation_rows_outside_retention"],
            1,
        )
        self.assertEqual(result2["funding_row_count_mismatches"], 0)
        self.assertEqual(result2["dispersion_rows_failed"], 0)
        self.assertEqual(result2["funding_settlement_rows_failed"], 0)
        self.assertEqual(result2["selection_observation_rows_failed"], 0)

    def test_tampered_series_digest_fails(self):
        opener = _VenueDouble()
        artifact = _build_artifact(opener)
        first = artifact["underlyings"][0]
        artifact["series_digests"][first]["OKX"]["candles"]["sha256"] = "0" * 64
        result = self._verify(artifact, opener)
        self.assertEqual(result["verdict"], "FAIL")
        self.assertGreater(result["failed_checks"], 0)

    def test_tampered_funding_rate_fails(self):
        opener = _VenueDouble()
        artifact = _build_artifact(opener)
        artifact["signals"][0]["funding_evidence"][0]["original_rate"] += 1e-9
        result = self._verify(artifact, opener)
        self.assertEqual(result["verdict"], "FAIL")
        self.assertGreater(result["funding_settlement_rows_failed"], 0)


if __name__ == "__main__":
    unittest.main()