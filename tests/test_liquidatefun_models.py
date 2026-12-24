"""Liquidate.Fun Phase 3 tests — models, freshness, units. No network.

The S3 units test uses REAL probe values (tests/fixtures/liquidatefun/carry_rates_2026-12-18.json, extracted from the git-ignored probe2 carry responses): the
frozen threshold 0,00005 is a fraction and the pipeline carries percent —
the conversion is pinned here so a units regression can never silently
make every cycle trigger.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.research.liquidatefun.models import (
    M3_THRESHOLD_PCT,
    decide_m1,
    decide_m2,
    decide_m3,
    entries_open,
    experiment_started,
    experiment_window_end_ms,
    load_thetas,
    theta_for,
)

pytestmark = pytest.mark.unit

CARRY_FIXTURE = Path("tests/fixtures/liquidatefun/carry_rates_2026-12-18.json")


class TestM1Rules:
    def test_long_at_plus_theta(self):
        assert decide_m1(0.02, 0.01) == "long"
        assert decide_m1(0.01, 0.01) == "long"  # >= boundary inclusive

    def test_short_at_minus_theta(self):
        assert decide_m1(-0.02, 0.01) == "short"
        assert decide_m1(-0.01, 0.01) == "short"

    def test_inside_band_no_entry(self):
        assert decide_m1(0.009, 0.01) is None
        assert decide_m1(-0.009, 0.01) is None
        assert decide_m1(0.0, 0.01) is None

    def test_none_inputs_never_enter(self):
        assert decide_m1(None, 0.01) is None
        assert decide_m1(0.05, None) is None
        assert decide_m1(0.05, 0.0) is None  # theta must be positive


class TestM2Rules:
    """M2 is continuation — the inversion is the frozen hypothesis."""

    def test_positive_imbalance_is_short(self):
        assert decide_m2(0.01, 0.005) == "short"

    def test_negative_imbalance_is_long(self):
        assert decide_m2(-0.01, 0.005) == "long"

    def test_inside_band_no_entry(self):
        assert decide_m2(0.004, 0.005) is None
        assert decide_m2(-0.004, 0.005) is None

    def test_none_inputs(self):
        assert decide_m2(None, 0.005) is None
        assert decide_m2(0.01, None) is None


class TestM3Units:
    """The conversion trap: 0,00005 fraction == 0,005 pct."""

    def test_threshold_value_is_percent_spelling(self):
        assert M3_THRESHOLD_PCT == pytest.approx(0.005)
        # and it IS the frozen fraction 0,00005 expressed in percent
        assert M3_THRESHOLD_PCT / 100 == pytest.approx(0.00005)

    def test_positive_dispersion_short(self):
        assert decide_m3(0.006) == "short"
        assert decide_m3(0.005) == "short"  # inclusive boundary

    def test_negative_dispersion_long(self):
        assert decide_m3(-0.006) == "long"
        assert decide_m3(-0.005) == "long"

    def test_inside_band_no_entry(self):
        assert decide_m3(0.0049) is None
        assert decide_m3(-0.0049) is None
        assert decide_m3(0.0) is None
        assert decide_m3(None) is None

    def test_probe_real_values_conversion(self):
        """Real probe2 carry rows: SOL disperses +0,005713 pct — that IS
        fraction 0,00005713, above the frozen 0,00005 → short. BTC/ETH sit
        below. If someone compares pct against the fraction threshold
        (0,00005), BTC at +0,003606 pct would falsely trigger — pinned."""
        def s3_of(coin):
            row = json.loads(CARRY_FIXTURE.read_text(encoding="utf-8"))["coins"][coin]
            others = sorted(row["others_rate_8h_pct"])
            n = len(others)
            med = others[n // 2] if n % 2 else (others[n // 2 - 1] + others[n // 2]) / 2
            return row["hl_rate_8h_pct"] - med

        sol_s3 = s3_of("SOL")
        btc_s3 = s3_of("BTC")
        eth_s3 = s3_of("ETH")
        assert sol_s3 == pytest.approx(0.005713, abs=1e-4)   # pct units
        assert decide_m3(sol_s3) == "short"                   # triggers in pct
        assert decide_m3(btc_s3) is None                      # 0,003606 pct < 0,005
        assert decide_m3(eth_s3) is None
        # the bug being pinned: comparing pct values against the FRACTION
        # threshold would fire almost always — here it would flip BTC too
        assert btc_s3 > 0.00005  # proof the wrong comparison would trigger
        assert decide_m3(btc_s3) is None  # but the correct one does not


class TestThetas:
    def test_missing_file_is_none(self, tmp_path):
        assert load_thetas(tmp_path / "nope.json") is None

    def test_valid_file_per_coin(self, tmp_path):
        p = tmp_path / "thetas.json"
        p.write_text(json.dumps({
            "theta1": {"BTC": 0.01, "ETH": 0.02, "SOL": 0.03},
            "theta2": {"BTC": 0.004, "ETH": 0.005, "SOL": 0.006},
            "amendment": "2026-12-20 commit abc"}), encoding="utf-8")
        th = load_thetas(p)
        assert theta_for(th, "M1", "BTC") == pytest.approx(0.01)
        assert theta_for(th, "M2", "SOL") == pytest.approx(0.006)

    def test_partial_file_leaves_coin_uncalibrated(self, tmp_path):
        p = tmp_path / "thetas.json"
        p.write_text(json.dumps({"theta1": {"BTC": 0.01}, "theta2": {}}),
                     encoding="utf-8")
        th = load_thetas(p)
        assert theta_for(th, "M1", "BTC") == pytest.approx(0.01)
        assert theta_for(th, "M1", "ETH") is None

    def test_non_positive_theta_dropped(self, tmp_path):
        p = tmp_path / "thetas.json"
        p.write_text(json.dumps({"theta1": {"BTC": 0.0, "ETH": -1, "SOL": "x"},
                                 "theta2": {}}), encoding="utf-8")
        th = load_thetas(p)
        assert th["theta1"] == {}

    def test_corrupt_file_is_none_not_crash(self, tmp_path):
        p = tmp_path / "thetas.json"
        p.write_text("{not json", encoding="utf-8")
        assert load_thetas(p) is None


class TestExperimentStartGate:
    def write(self, tmp_path, obj):
        p = tmp_path / "experiment_start.json"
        p.write_text(json.dumps(obj), encoding="utf-8")
        return p

    def test_missing_file_not_started(self, tmp_path):
        assert experiment_started(tmp_path / "nope.json") is False

    def test_valid_file_started(self, tmp_path):
        p = self.write(tmp_path, {"start_date": "2026-12-20",
                                  "amendment_commit": "abc123",
                                  "window_end": "2027-02-07T00:00:00Z"})
        assert experiment_started(p) is True

    def test_missing_window_end_not_started(self, tmp_path):
        """Owner directive 2026-12-19: window_end replaces annual_plan_active —
        a file without it is dry, even with every other key present."""
        p = self.write(tmp_path, {"start_date": "2026-12-20",
                                  "amendment_commit": "abc123"})
        assert experiment_started(p) is False

    def test_legacy_annual_plan_key_alone_not_started(self, tmp_path):
        """The retired key is NOT a fallback — annual_plan_active without
        window_end stays dry (there is no annual plan before the verdict)."""
        p = self.write(tmp_path, {"start_date": "2026-12-20",
                                  "amendment_commit": "abc123",
                                  "annual_plan_active": True})
        assert experiment_started(p) is False

    def test_naive_window_end_not_started(self, tmp_path):
        """A timezone-less datetime never guesses — dry."""
        p = self.write(tmp_path, {"start_date": "2026-12-20",
                                  "amendment_commit": "abc123",
                                  "window_end": "2027-02-07T00:00:00"})
        assert experiment_started(p) is False

    def test_bare_date_window_end_is_midnight_utc(self, tmp_path):
        p = self.write(tmp_path, {"start_date": "2026-12-20",
                                  "amendment_commit": "abc123",
                                  "window_end": "2027-02-07"})
        assert experiment_started(p) is True
        end = experiment_window_end_ms(p)
        from datetime import datetime, timezone
        expect = int(datetime(2027, 2, 7, tzinfo=timezone.utc).timestamp() * 1000)
        assert end == expect

    def test_missing_keys_not_started(self, tmp_path):
        p = self.write(tmp_path, {"window_end": "2027-02-07T00:00:00Z"})
        assert experiment_started(p) is False

    def test_entries_open_requires_now_before_window_end(self, tmp_path):
        p = self.write(tmp_path, {"start_date": "2026-12-20",
                                  "amendment_commit": "abc123",
                                  "window_end": "2027-02-07T00:00:00Z"})
        end = experiment_window_end_ms(p)
        assert entries_open(p, end - 1) is True
        assert entries_open(p, end) is False
        assert entries_open(p, end + 3_600_000) is False

    def test_entries_open_false_without_valid_file(self, tmp_path):
        assert entries_open(tmp_path / "nope.json", 0) is False

    def test_corrupt_not_started(self, tmp_path):
        p = tmp_path / "experiment_start.json"
        p.write_text("garbage", encoding="utf-8")
        assert experiment_started(p) is False
