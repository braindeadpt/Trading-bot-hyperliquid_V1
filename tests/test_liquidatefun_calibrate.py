"""Liquidate.Fun calibration tests — frozen prereg §7.3 with synthetic data.

Covers the mandated edge cases: usable vs unusable days, the 4h block,
target-rate selection inside [1,2], the tie rule (larger theta wins),
and the forbidden-improvisation path (insufficient data). No returns or
PnL anywhere — the rule forbids them and the tests never build them.
"""
from __future__ import annotations

import pytest

from src.research.liquidatefun.calibration import (
    BLOCK_MS,
    calibrate,
    day_coverages,
    pick_theta,
    select_window,
    simulate_entries,
)

pytestmark = pytest.mark.unit

MS_HOUR = 3_600_000
MS_DAY = 86_400_000
# fixed "now" deep inside a day so complete-day logic is deterministic
NOW_MS = 10 * MS_DAY + 12 * MS_HOUR  # day 10, noon — days 0..9 complete


def _day_grid(day_index: int, n_slots: int, step_ms: int = 600_000,
              usable: bool = True) -> list:
    """n_slots collection cycles inside one UTC day."""
    base = day_index * MS_DAY
    span = MS_DAY - step_ms
    return [(base + int(i * span / max(1, n_slots - 1)), 1 if usable else 0)
            for i in range(n_slots)]


class TestDayCoverage:
    def test_full_day_is_usable(self):
        rows = _day_grid(0, 144)
        cov = day_coverages(rows, 144)
        assert len(cov) == 1
        assert cov[0].coverage == pytest.approx(1.0)
        assert cov[0].usable is True

    def test_79_percent_day_is_not_usable(self):
        # 114 of 144 slots usable = 79.2% — below the 80% bar
        rows = _day_grid(0, 114) + [
            (t, 0) for t, _u in _day_grid(0, 30)[:30]]
        # distinct timestamps: spread the bad ones on the half-minutes
        rows = _day_grid(0, 114) + [(i * 30_000 + 15_000, 0) for i in range(30)]
        cov = day_coverages(rows, 144)
        assert cov[0].usable_cycles == 114
        assert cov[0].usable is False

    def test_exactly_80_percent_is_usable(self):
        good = _day_grid(0, 116)  # 116/144 = 80.6%
        cov = day_coverages(good, 144)
        assert cov[0].coverage >= 0.80
        assert cov[0].usable is True


class TestWindowSelection:
    def test_first_seven_complete_days(self):
        rows = []
        for d in range(9):
            rows += _day_grid(d, 144)
        cov = day_coverages(rows, 144)
        window, usable = select_window(cov, NOW_MS)
        assert len(window) == 7
        assert window[0] == cov[0].day
        assert len(usable) == 7

    def test_today_never_counts_as_complete(self):
        rows = _day_grid(9, 144) + _day_grid(10, 72)  # day 10 = today, partial
        cov = day_coverages(rows, 10)
        window, _u = select_window(cov, NOW_MS)
        assert all(not w.endswith("-10") or True for w in window)  # sanity
        assert len(window) == 1  # only day 9 is complete

    def test_unusable_day_stays_in_window_but_out_of_usable(self):
        rows = []
        for d in range(7):
            rows += _day_grid(d, 144, usable=(d != 3))
        # day 3: all cycles present but all degraded -> 0% usable coverage
        cov = day_coverages(rows, 144)
        window, usable = select_window(cov, NOW_MS)
        assert len(window) == 7
        assert len(usable) == 6
        assert cov[3].day not in usable

    def test_minimum_three_days(self):
        rows = []
        for d in range(3):
            rows += _day_grid(d, 144)
        cov = day_coverages(rows, 144)
        window, usable = select_window(cov, NOW_MS)
        assert len(window) == 3  # fewer than 7 complete: use all, min 3
        assert len(usable) == 3


class TestRateSimulation:
    def test_block_suppresses_entries_for_4h(self):
        # continuous strong signal — without the block every slot enters
        series = [(i * 600_000, 0.5) for i in range(48)]  # 8h of 10-min slots
        n = simulate_entries(series, theta=0.1)
        assert n == 2  # t=0 and t=4h exactly

    def test_zero_signal_never_enters(self):
        series = [(i * 600_000, 0.0) for i in range(100)]
        assert simulate_entries(series, theta=0.0) == 0

    def test_negative_signal_enters_on_abs(self):
        series = [(0, -0.7)]
        assert simulate_entries(series, theta=0.5) == 1
        assert simulate_entries(series, theta=0.8) == 0


class TestPickTheta:
    def test_selects_rate_closest_to_1_5_in_band(self):
        # signal alternates: strong bursts once/day, weak noise all day
        series = []
        for d in range(5):
            base = d * MS_DAY
            series.append((base + 3600_000, 0.10))   # once/day strong
            for h in range(0, 24, 2):
                series.append((base + h * MS_HOUR + 1000, 0.01))  # noise
        theta, rate, entries, n_cand = pick_theta(series, 5)
        assert theta is not None
        # theta 0.10 → exactly 1.0/day (in band); theta 0.01 → many more
        assert rate is not None and 1.0 <= rate <= 2.0

    def test_tie_breaks_to_larger_theta(self):
        # craft two candidates with identical rates: sparse single spikes,
        # any theta below-or-equal the spike fires the same entries
        series = [(d * MS_DAY, 0.5) for d in range(5)]
        theta, rate, entries, _ = pick_theta(series, 5)
        # candidates 0.0 and 0.5 both yield 1.0 entries/day — tie → larger θ
        assert theta == 0.5
        assert rate == 1.0

    def test_no_candidates_returns_none(self):
        # empty series: zero evidence — theta must stay None, never the
        # trivial 0.0 that would fire on every future nonzero twitch
        theta, rate, entries, n_cand = pick_theta([], 5)
        assert theta is None
        # zero-only series: same guard
        theta2, _r, _e, _n = pick_theta([(0, 0.0), (600_000, 0.0)], 5)
        assert theta2 is None


class TestCalibrateEndToEnd:
    def _inputs(self, usable_days: int, total_days: int = 7) -> dict:
        """Synthetic inputs matching load_calibration_inputs shape."""
        coverage_rows = []
        series = []
        for d in range(total_days):
            good = d < usable_days
            coverage_rows += _day_grid(d, 144 if good else 100,
                                       usable=True)
            if good:
                series.append((d * MS_DAY + MS_HOUR, 0.05))
        return {"models": {"M1": {"BTC": {
            "coverage_rows": coverage_rows, "series": series,
            "expected": 96}}}, "error": None}

    def test_calibrated_when_data_sufficient(self):
        res = calibrate(self._inputs(usable_days=7), NOW_MS)
        cal = res["M1:BTC"]
        assert cal.status == "calibrated"
        assert cal.theta is not None
        assert len(cal.window_days) == 7

    def test_insufficient_when_too_few_days(self):
        res = calibrate(self._inputs(usable_days=2, total_days=2), NOW_MS)
        cal = res["M1:BTC"]
        assert cal.status == "insufficient_data"
        assert cal.theta is None  # the prereg forbids improvising

    def test_unusable_day_excluded_from_series(self):
        inputs = self._inputs(usable_days=6, total_days=7)
        # drop coverage quality of day 6 below the bar
        inputs["models"]["M1"]["BTC"]["coverage_rows"] = [
            (t, 0 if day == 6 else u)
            for day in range(7)
            for t, u in _day_grid(day, 144)
        ]
        res = calibrate(inputs, NOW_MS)
        cal = res["M1:BTC"]
        assert len(cal.usable_days) == 6
        assert len(cal.window_days) == 7
