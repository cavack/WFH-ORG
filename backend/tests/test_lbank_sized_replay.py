"""Sized replay + loss-cap fixture tests (post-mortem hardening).

Has's rule (2026-12-09): capital $150; each entry's notional is 25%
of CURRENT equity, compounding. The executed-size replay stays the
validation (it must reproduce +45.41 / +33.27 / +94.32 gross); the
sized variant asks what the same rules earn on Has's account size.

Acceptance numbers below are the full-capture totals (the fixture
reproduces them exactly: the same positions, the same klines inside
each position window).
"""

from pathlib import Path

import pytest

from waterfallhunter.core.lbank_replay import (
    fifo_positions,
    load_export,
    load_klines,
    replay_sized_all_variants,
    replay_sized_variant,
)

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "lbank-postmortem"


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


EXPECTED_SIZED = {
    "baseline_no_rules": {
        "gross": -13.67, "net": -19.56, "stopped": 0, "time_stopped": 0,
        "suppressed": 0, "equity_end": 130.44, "max_drawdown_usdt": 26.89,
    },
    "stop_2pct": {
        "gross": 17.62, "net": 11.45, "stopped": 35, "time_stopped": 0,
        "suppressed": 0, "equity_end": 161.45, "max_drawdown_usdt": 9.69,
    },
    "stop_3pct": {
        "gross": 19.99, "net": 13.74, "stopped": 21, "time_stopped": 0,
        "suppressed": 0, "equity_end": 163.74, "max_drawdown_usdt": 10.08,
    },
    "all_rules_2pct": {
        "gross": 30.60, "net": 25.51, "stopped": 8, "time_stopped": 26,
        "suppressed": 25, "equity_end": 175.51, "max_drawdown_usdt": 3.10,
    },
    "all_rules_3pct": {
        "gross": 29.15, "net": 23.78, "stopped": 3, "time_stopped": 31,
        "suppressed": 18, "equity_end": 173.78, "max_drawdown_usdt": 2.53,
    },
}


def test_sized_variants_reproduce_acceptance(positions_and_klines):
    positions, klines = positions_and_klines
    results = replay_sized_all_variants(positions, klines)
    assert set(results) == set(EXPECTED_SIZED)
    for name, expected in EXPECTED_SIZED.items():
        result = results[name]
        assert result["total_pnl"] == pytest.approx(expected["gross"], abs=0.01)
        assert result["net_pnl"] == pytest.approx(expected["net"], abs=0.01)
        assert result["stopped"] == expected["stopped"]
        assert result["time_stopped"] == expected["time_stopped"]
        assert result["suppressed"] == expected["suppressed"]
        assert result["equity_end"] == pytest.approx(expected["equity_end"], abs=0.01)
        assert result["max_drawdown_usdt"] == pytest.approx(
            expected["max_drawdown_usdt"], abs=0.01
        )
        assert result["liquidations"] == 0


def test_sized_first_entry_deploys_25pct_of_150(positions_and_klines):
    positions, klines = positions_and_klines
    result = replay_sized_variant(
        positions, klines,
        stop_pct=None, leverage=None, cooldown=False, time_stop=False,
    )
    first = next(o for o in result["outcomes"] if o["event"] != "SUPPRESSED")
    assert first["notional_usdt"] == 37.50
    assert first["equity_at_open_usdt"] == 150.0


@pytest.mark.parametrize("day_cap", [2.0, 5.0, 10.0])
@pytest.mark.parametrize("coin_cap", [1.0, 2.0])
def test_caps_add_nothing_to_all_rules_2pct(
    positions_and_klines, day_cap, coin_cap
):
    # Null result, recorded as such: the stop + cool-down + time stop
    # already keep the worst all-rules day at -$0.93 and the worst
    # coin-day at -$1.33, below even the tightest caps ($3.00 / $1.50
    # at $150). No cap ever fires.
    positions, klines = positions_and_klines
    capped = replay_sized_variant(
        positions, klines,
        stop_pct=2.0, leverage=5.0, cooldown=True, time_stop=True,
        loss_caps=True,
        day_loss_cap_pct=day_cap, coin_day_loss_cap_pct=coin_cap,
    )
    assert capped["caps_suppressed"] == 0
    assert capped["total_pnl"] == pytest.approx(30.60, abs=0.01)
    assert capped["net_pnl"] == pytest.approx(25.51, abs=0.01)
    assert capped["equity_end"] == pytest.approx(175.51, abs=0.01)


def test_caps_turn_sized_baseline_profitable(positions_and_klines):
    positions, klines = positions_and_klines
    capped = replay_sized_variant(
        positions, klines,
        stop_pct=None, leverage=None, cooldown=False, time_stop=False,
        loss_caps=True, day_loss_cap_pct=5.0, coin_day_loss_cap_pct=2.0,
    )
    assert capped["caps_suppressed"] == 15
    assert capped["caps_suppressed_by_reason"] == {"COIN_DAY_LOSS_CAP": 15}
    assert capped["total_pnl"] == pytest.approx(14.71, abs=0.01)
    assert capped["net_pnl"] == pytest.approx(9.33, abs=0.01)
    assert capped["equity_end"] == pytest.approx(159.33, abs=0.01)


def test_coin_cap_does_the_work_on_baseline(positions_and_klines):
    # Attribution: the per-day cap alone recovers less than the
    # per-coin cap alone - losses concentrate in one coin per day
    # (WAL on Oct 14, KAS/4USDT on Sep 18), so the coin cap binds
    # first and the day cap rarely fires.
    positions, klines = positions_and_klines
    day_only = replay_sized_variant(
        positions, klines,
        stop_pct=None, leverage=None, cooldown=False, time_stop=False,
        loss_caps=True, day_loss_cap_pct=5.0, coin_day_loss_cap_pct=100.0,
    )
    coin_only = replay_sized_variant(
        positions, klines,
        stop_pct=None, leverage=None, cooldown=False, time_stop=False,
        loss_caps=True, day_loss_cap_pct=100.0, coin_day_loss_cap_pct=2.0,
    )
    assert day_only["net_pnl"] == pytest.approx(1.25, abs=0.01)
    assert day_only["caps_suppressed_by_reason"] == {"DAY_LOSS_CAP": 9}
    assert coin_only["net_pnl"] == pytest.approx(9.33, abs=0.01)
    assert coin_only["caps_suppressed_by_reason"] == {"COIN_DAY_LOSS_CAP": 15}


def test_caps_add_to_stop_2pct_alone(positions_and_klines):
    positions, klines = positions_and_klines
    capped = replay_sized_variant(
        positions, klines,
        stop_pct=2.0, leverage=5.0, cooldown=False, time_stop=False,
        loss_caps=True, day_loss_cap_pct=5.0, coin_day_loss_cap_pct=2.0,
    )
    assert capped["caps_suppressed"] == 4
    assert capped["caps_suppressed_by_reason"] == {"COIN_DAY_LOSS_CAP": 4}
    assert capped["net_pnl"] == pytest.approx(14.30, abs=0.01)


def test_caps_never_alter_an_open_position(positions_and_klines):
    # No retroactive close: a position that is NOT suppressed keeps
    # exactly the same price event, exit time and return as without
    # caps. Only later positions are removed.
    positions, klines = positions_and_klines
    uncapped = replay_sized_variant(
        positions, klines,
        stop_pct=None, leverage=None, cooldown=False, time_stop=False,
    )
    capped = replay_sized_variant(
        positions, klines,
        stop_pct=None, leverage=None, cooldown=False, time_stop=False,
        loss_caps=True, day_loss_cap_pct=5.0, coin_day_loss_cap_pct=2.0,
    )
    by_index = {
        outcome["position_index"]: outcome
        for outcome in uncapped["outcomes"]
    }
    kept = [
        outcome
        for outcome in capped["outcomes"]
        if outcome["event"] != "SUPPRESSED"
    ]
    assert kept
    for outcome in kept:
        original = by_index[outcome["position_index"]]
        assert outcome["event"] == original["event"]
        assert outcome["exit_time"] == original["exit_time"]
        assert outcome["return_pct"] == original["return_pct"]
