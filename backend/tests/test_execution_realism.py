"""Execution-realism tests: friction, stop confirmation, price noise,
late liquidation, and the pump lookback (Has, 2026-12-09).

Nothing here changes a locked rule. The friction/confirmation knobs
are replay-only sensitivities with defaults equal to the locked model
(no friction, touch trigger); the tests pin both the defaults and the
sensitivity numbers on the fixture.
"""

from pathlib import Path

import pytest

from waterfallhunter.core.execution_realism import (
    exceedance_summary,
    liquidation_threshold_gap,
    shift_klines,
    stop_exceedances,
)
from waterfallhunter.core.lbank_replay import (
    fifo_positions,
    load_export,
    load_klines,
    replay_position,
    replay_variant,
)
from waterfallhunter.core.position_settlement import scan_short_position
from waterfallhunter.core.pump_age import pump_age_at_entry

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "lbank-postmortem"

MINUTE_MS = 60_000


@pytest.fixture(scope="module")
def positions_and_klines():
    positions = fifo_positions(
        load_export(FIXTURE_DIR / "lbank-perps-postmortem-2026-12-08.csv")
    )
    klines = {
        symbol: load_klines(FIXTURE_DIR / "klines", symbol)
        for symbol in {position["symbol"] for position in positions}
        if (FIXTURE_DIR / "klines" / f"perp_klines_{symbol}.json").exists()
    }
    return positions, klines


def _position(*, entry=100.0, qty=10.0, open_time=1_699_999_800, close_time=1_700_000_400):
    # Times are 300s-aligned: _bar_containing snaps to 300s boundaries,
    # and the close bar (open + 600s) must exist in the bar list.
    return {
        "symbol": "TESTUSDT",
        "open_time": open_time,
        "close_time": close_time,
        "entry_price": entry,
        "exit_price": 99.0,
        "quantity": qty,
        "actual_pnl": 10.0,
        "fee": 0.1,
        "forced": False,
    }


def _bars(*, start=1_699_999_800, specs):
    """M5 bars from (high, low, close) specs, one per 300s."""
    out = []
    for index, (high, low, close) in enumerate(specs):
        out.append(((start + index * 300) * 1000, high, low, close))
    return out


# --- Friction math (synthetic) -------------------------------------------


def test_stop_fill_at_stop_price_with_no_friction():
    bars = _bars(specs=[(100.0, 99.0, 100.0), (102.5, 100.0, 101.0), (101.0, 99.0, 100.0)])
    result = replay_position(
        _position(), bars, stop_pct=2.0, leverage=5.0, max_hold_seconds=None
    )
    assert result["event"] == "STOP_FIRST"
    assert result["exit_price"] == 102.0
    assert result["pnl"] == pytest.approx(-20.0)


def test_entry_spread_and_stop_slippage_are_adverse():
    bars = _bars(specs=[(100.0, 99.0, 100.0), (102.5, 100.0, 101.0), (101.0, 99.0, 100.0)])
    # 10 bps spread: entry 100 -> 99.90. 0.5% slip: exit 102 -> 102.51.
    result = replay_position(
        _position(), bars,
        stop_pct=2.0, leverage=5.0, max_hold_seconds=None,
        entry_spread_bps=10.0, stop_slippage_pct=0.5,
    )
    assert result["event"] == "STOP_FIRST"
    assert result["exit_price"] == pytest.approx(102.51)
    assert result["pnl"] == pytest.approx((99.90 - 102.51) * 10.0)


def test_friction_does_not_touch_actual_close_exits():
    # No stop hit: the exit is the real export close, already a real
    # fill, so spread/slip leave the P&L alone.
    bars = _bars(specs=[(100.0, 99.0, 100.0), (101.0, 99.0, 100.0), (101.0, 99.0, 100.0)])
    result = replay_position(
        _position(), bars,
        stop_pct=2.0, leverage=5.0, max_hold_seconds=None,
        entry_spread_bps=20.0, stop_slippage_pct=0.5,
    )
    assert result["event"] == "NO_HIT"
    assert result["pnl"] == pytest.approx(10.0)


# --- Stop confirmation (scan level) ---------------------------------------


def test_close_trigger_ignores_a_wick_touch():
    bars = [
        (1_700_000_000_000, 100.0, 99.0, 100.0),
        (1_700_000_300_000, 102.5, 100.0, 100.5),  # touches 102, closes below
        (1_700_000_600_000, 101.0, 99.0, 100.0),
    ]
    touch = scan_short_position(
        entry_price=100.0, stop_loss=102.0, bars=bars,
        start_ms=1_700_000_300_000, end_ms=1_700_000_900_000,
    )
    close = scan_short_position(
        entry_price=100.0, stop_loss=102.0, bars=bars,
        start_ms=1_700_000_300_000, end_ms=1_700_000_900_000,
        stop_trigger="close",
    )
    assert touch["event"] == "STOP_FIRST"
    assert touch["exit_price"] == 102.0
    assert close["event"] == "NO_HIT"


def test_close_trigger_fills_at_the_confirming_close():
    bars = [
        (1_700_000_000_000, 100.0, 99.0, 100.0),
        (1_700_000_300_000, 103.0, 100.0, 102.8),  # closes beyond 102
    ]
    result = scan_short_position(
        entry_price=100.0, stop_loss=102.0, bars=bars,
        start_ms=1_700_000_300_000, end_ms=1_700_000_600_000,
        stop_trigger="close",
    )
    assert result["event"] == "STOP_FIRST"
    assert result["exit_price"] == 102.8


def test_unknown_stop_trigger_is_rejected():
    with pytest.raises(ValueError):
        scan_short_position(
            entry_price=100.0, stop_loss=102.0, bars=[],
            start_ms=0, end_ms=1, stop_trigger="midnight",
        )


def test_stop_buffer_ignores_a_marginal_touch():
    bars = _bars(specs=[(100.0, 99.0, 100.0), (102.05, 100.0, 101.0), (101.0, 99.0, 100.0)])
    plain = replay_position(
        _position(), bars, stop_pct=2.0, leverage=5.0, max_hold_seconds=None
    )
    buffered = replay_position(
        _position(), bars, stop_pct=2.0, leverage=5.0, max_hold_seconds=None,
        stop_buffer_pct=0.1,
    )
    assert plain["event"] == "STOP_FIRST"
    assert buffered["event"] == "NO_HIT"


# --- Fixture-level pins ----------------------------------------------------


def test_friction_worst_cell_all_rules_still_profitable(positions_and_klines):
    positions, klines = positions_and_klines
    result = replay_variant(
        positions, klines,
        stop_pct=2.0, leverage=5.0, cooldown=True, time_stop=True,
        entry_spread_bps=20.0, stop_slippage_pct=0.5,
    )
    assert result["total_pnl"] == pytest.approx(79.37, abs=0.01)
    assert result["net_pnl"] == pytest.approx(63.66, abs=0.01)


def test_friction_worst_cell_stop_2pct_alone_goes_net_negative(positions_and_klines):
    # Extreme cell (20 bps spread + 0.5% stop slippage): the stop-only
    # variant does NOT survive friction. The all-rules variant does
    # (worst cell +79.37 gross / +63.66 net).
    positions, klines = positions_and_klines
    result = replay_variant(
        positions, klines,
        stop_pct=2.0, leverage=5.0, cooldown=False, time_stop=False,
        entry_spread_bps=20.0, stop_slippage_pct=0.5,
    )
    assert result["total_pnl"] == pytest.approx(11.20, abs=0.01)
    assert result["net_pnl"] == pytest.approx(-8.84, abs=0.01)


def test_stop_hunt_marginal_touches(positions_and_klines):
    positions, klines = positions_and_klines
    base = replay_variant(
        positions, klines,
        stop_pct=2.0, leverage=5.0, cooldown=False, time_stop=False,
    )
    rows = stop_exceedances(positions, klines, base["outcomes"], 2.0)
    summary = exceedance_summary(rows)
    assert summary["stops"] == 35
    assert summary["marginal_lt_0_1pct"] == 11
    assert summary["marginal_lt_0_25pct"] == 18


def test_close_confirmation_stress_on_stop_2pct_alone(positions_and_klines):
    positions, klines = positions_and_klines
    result = replay_variant(
        positions, klines,
        stop_pct=2.0, leverage=5.0, cooldown=False, time_stop=False,
        stop_trigger="close",
    )
    assert result["total_pnl"] == pytest.approx(22.44, abs=0.01)
    assert result["stopped"] == 28


def test_buffer_does_not_add_profit_marginal_stops_were_real_moves(
    positions_and_klines,
):
    # If the marginal touches were hunts that reverse, a 0.1% buffer
    # would ADD profit. It subtracts: the touched stops were real
    # adverse moves that continued.
    positions, klines = positions_and_klines
    result = replay_variant(
        positions, klines,
        stop_pct=2.0, leverage=5.0, cooldown=False, time_stop=False,
        stop_buffer_pct=0.1,
    )
    assert result["total_pnl"] == pytest.approx(43.93, abs=0.01)
    assert result["total_pnl"] < 45.41


def test_price_noise_range_all_rules(positions_and_klines):
    positions, klines = positions_and_klines
    spec = dict(stop_pct=2.0, leverage=5.0, cooldown=True, time_stop=True)
    worst = replay_variant(positions, shift_klines(klines, 0.25), **spec)
    best = replay_variant(positions, shift_klines(klines, -0.25), **spec)
    assert worst["total_pnl"] == pytest.approx(77.85, abs=0.01)
    assert best["total_pnl"] == pytest.approx(100.26, abs=0.01)
    assert worst["total_pnl"] > 0


def test_shift_klines_scales_prices_only():
    shifted = shift_klines({"S": [(1_000, 2.0, 1.0, 1.5)]}, 10.0)
    assert shifted["S"][0][0] == 1_000
    assert shifted["S"][0][1:] == pytest.approx((2.2, 1.1, 1.65))


# --- Late liquidation ------------------------------------------------------


def test_forced_events_match_theoretical_threshold_except_50x(positions_and_klines):
    positions, klines = positions_and_klines
    baseline = replay_variant(
        positions, klines,
        stop_pct=None, leverage=None, cooldown=False, time_stop=False,
    )
    max_adverse = {
        outcome["position_index"]: outcome["max_adverse_pct"]
        for outcome in baseline["outcomes"]
    }
    gap = liquidation_threshold_gap(positions, max_adverse)
    assert len(gap["forced_rows"]) == 6
    by_symbol = {(r["symbol"], r["close_time"]): r for r in gap["forced_rows"]}
    # 5 of 6 events liquidated at 96-101% of position margin: the
    # 100/leverage threshold is calibrated for 8-11x.
    for key, row in by_symbol.items():
        if key[0] == "WALUSDT" and key[1] == 1_792_008_116:
            assert row["stated_leverage"] == 50.0
            assert row["adverse_at_close_pct"] == pytest.approx(6.47, abs=0.01)
            assert row["loss_pct_of_margin"] == pytest.approx(-323.3, abs=0.5)
            assert row["survived_past_threshold"] is True
        else:
            assert abs(row["loss_pct_of_margin"] + 100.0) < 4.0
    assert gap["forced_survived_past_threshold"] == 2
    assert gap["non_forced_survivors_past_threshold"] == {
        "8x": 0, "10x": 0, "11x": 0, "50x": 20,
    }


# --- Pump lookback ---------------------------------------------------------


def test_pump_age_measures_a_known_top():
    # Rise 10% over 2h to a top, then flat; entry 6h after the top.
    bars = []
    base = 1_700_000_000_000
    for index in range(24):
        bars.append((base + index * 300_000, 100.0, 99.0, 100.0))
    # Pump: 100 -> 110 over bars 24-30, top at bar 30.
    price = 100.0
    for index in range(24, 31):
        price += 10.0 / 7.0
        bars.append((base + index * 300_000, price, price - 0.5, price))
    for index in range(31, 43):
        bars.append((base + index * 300_000, 110.0, 109.0, 110.0))
    entry = 1_700_000_000 + 43 * 300
    found = pump_age_at_entry(bars, entry, rise_pct=10.0, rise_window_hours=24.0)
    assert found is not None
    # The top is bar 42 (one bar before the entry); the rise into it
    # from the 99.0 flat base is (110 - 99) / 99 = 11.11%.
    assert found["age_seconds"] == pytest.approx(300, abs=1)
    assert found["rise_pct"] == pytest.approx(11.11, abs=0.5)


def test_pump_age_none_without_a_qualifying_rise():
    bars = _bars(
        start=1_700_000_000,
        specs=[(100.0, 99.0, 100.0)] * 30,
    )
    assert (
        pump_age_at_entry(bars, 1_700_000_000 + 29 * 300, rise_pct=10.0)
        is None
    )


# NOTE: the pump-age DISTRIBUTION over the 143 entries is measured by
# scripts/run_lbank_execution_realism.py on the full klines
# (~/workspace/lbank_hist), not pinned here: the fixture klines are
# trimmed to position windows and carry almost no pre-entry history,
# so a fixture distribution would measure the trimming, not the pumps.
# The script's JSON report is the reproducible artifact.
