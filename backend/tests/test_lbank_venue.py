"""LBank venue calibration tests (Has, 2026-12-09).

The locked replay fills stops at the stop price with zero slippage
and no spread, on MEXC proxy klines, and charges the export's actual
fees. That model is the validation baseline and is unchanged. These
tests pin the LBank calibration layer on top of it
(`core/lbank_venue.py`): measured per-symbol spreads, 20-level ask
books, price ticks, min order cost/volume, max leverage, and funding
rates — all measured live from LBank on 2026-12-09 (fixture
`lbank_venue_2026-12-09.json`, snapshot 2026-12-08T23:41:19Z), plus
the export's measured fees (taker 6.0 bps, maker 2.0 bps).

The calibration does NOT change the verdict: all-rules 2% stays
profitable in both sizings, and the generic worst cell (20 bps +
0.5%) stays below the LBank central case. What it does change is
the margin: stop-2% alone executed falls from +45.41/+25.36 to
+30.83/+10.91, and the sized 2%-vs-3% ranking now favours 3%
(all-rules 2% +12.98/+7.66 vs all-rules 3% +21.25/+15.87) after
the Codex cool-down future-leak fix (PR #58) removed the lookahead
that had flattered the tighter 2% stop's re-entries.
"""

from pathlib import Path

import pytest

from waterfallhunter.core.lbank_replay import (
    MAX_LEVERAGE,
    fifo_positions,
    load_export,
    load_klines,
    replay_position,
    replay_sized_variant,
    replay_variant,
)
from waterfallhunter.core.lbank_venue import (
    FALLBACK_SPREAD_BPS,
    TAKER_FEE_BPS,
    ask_walk_bps,
    full_book_walk_bps,
    funding_cost_usdt,
    funding_crossings,
    load_venue,
    price_tick,
    round_to_tick,
    spread_bps,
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


@pytest.fixture(scope="module")
def venue():
    return load_venue(FIXTURE_DIR / "lbank_venue_2026-12-09.json")


# --- Fixture facts ---------------------------------------------------------


def test_venue_fixture_lists_46_of_48_historical_symbols(venue):
    listed = [s for s, e in venue["symbols"].items() if e.get("listed")]
    assert venue["symbols"]["1MBABYDOGEUSDT"]["listed"] is False
    assert venue["symbols"]["PTBUSDT"]["listed"] is False
    assert venue["symbols"]["PUMPUSDT"]["listed"] is True
    historical = [
        s
        for s in venue["symbols"]
        if s not in {"EDENUSDT", "RIVERUSDT", "DOGEUSDT"}
    ]
    assert len(historical) == 48
    assert sum(1 for s in historical if venue["symbols"][s]["listed"]) == 46
    # Cross-check symbols (live-signal universe) are merged in.
    assert venue["symbols"]["EDENUSDT"]["listed"] is True
    assert venue["symbols"]["RIVERUSDT"]["listed"] is True
    assert venue["symbols"]["DOGEUSDT"]["listed"] is True


def test_venue_snapshot_spread_and_cost_facts(venue):
    listed = [e for e in venue["symbols"].values() if e.get("listed")]
    spreads = sorted(e["spread_bps"] for e in listed)
    # Snapshot 2026-12-08T23:41:19Z. Thin-coin spreads move between
    # snapshots (EDEN 2.44 -> 9.66 bps in two minutes); the median is
    # the stable number.
    assert spreads[0] == pytest.approx(0.27, abs=0.01)  # PEPE
    assert spreads[len(spreads) // 2] == pytest.approx(3.93, abs=0.01)
    assert spreads[-1] == pytest.approx(175.44, abs=0.01)  # CASHCAT
    assert {e["min_order_cost_usdt"] for e in listed} == {5.0}
    max_levs = sorted(e["max_leverage"] for e in listed)
    assert max_levs[0] == 10.0  # TAKEUSDT
    assert max_levs[-1] == 75.0
    # The 5x cap is inside every symbol's max leverage: no symbol is
    # leverage-constrained at 5x.
    assert all(e["max_leverage"] >= 5 for e in listed)
    assert TAKER_FEE_BPS == 6.0
    assert FALLBACK_SPREAD_BPS == pytest.approx(3.93, abs=0.01)


def test_venue_funding_snapshot(venue):
    rates = {
        s: e["funding_rate_per_4h"]
        for s, e in venue["symbols"].items()
        if e.get("listed")
    }
    assert rates["ZETAUSDT"] == pytest.approx(-0.004775, abs=1e-6)
    assert rates["VANAUSDT"] == pytest.approx(-0.00090173, abs=1e-6)
    assert rates["PLAYUSDT"] == pytest.approx(0.000744, abs=1e-6)
    median = sorted(rates.values())[len(rates) // 2]
    assert median == pytest.approx(0.00005, abs=1e-6)


# --- Venue math (synthetic) -------------------------------------------------


def test_round_to_tick_nearest():
    assert round_to_tick(0.511836, 1e-04) == pytest.approx(0.5118)
    assert round_to_tick(100.005, 0.01) == pytest.approx(100.01)
    assert round_to_tick(100.004, 0.01) == pytest.approx(100.0)
    assert round_to_tick(0.0847, None) == 0.0847
    assert round_to_tick(0.0847, 0) == 0.0847


def test_ask_walk_bps_synthetic_book():
    book = [[100.0, 10.0], [101.0, 10.0], [102.0, 10.0]]
    assert ask_walk_bps(book, 500.0) == 0.0  # fits the top level
    # $1,500: 10 coins at 100 + 500/101 coins at 101 -> VWAP 100.3311,
    # walk 33.11 bps above the best ask.
    assert ask_walk_bps(book, 1500.0) == pytest.approx(33.11, abs=0.01)
    # $3,000: 10 coins at 100 + 10 at 101 + 990/102 at 102 -> VWAP
    # 100.9901, walk 99.01 bps.
    assert ask_walk_bps(book, 3000.0) == pytest.approx(99.01, abs=0.01)
    # The book totals $3,030; $3,031 cannot be filled.
    assert ask_walk_bps(book, 3031.0) is None
    # The whole book (30 coins, $3,030) VWAPs at 101.0 -> 100 bps.
    assert full_book_walk_bps(book) == pytest.approx(100.0, abs=0.01)


def test_spread_fallback_for_unknown_symbol(venue):
    assert spread_bps(venue, "NOPEUSDT") == pytest.approx(3.93, abs=0.01)
    assert price_tick(venue, "NOPEUSDT") is None


def test_funding_crossings_on_the_4h_grid():
    # Boundaries at 00:00/04:00/08:00/12:00/16:00/20:00 UTC.
    # 2026-09-13 14:20-16:20 UTC crosses 16:00 once; 16:20-18:20 none.
    assert funding_crossings(1789309200, 1789316400) == 1
    assert funding_crossings(1789316400, 1789323600) == 0
    assert funding_crossings(1789309200, 1789309200) == 0


def test_funding_cost_sign_for_a_short(venue):
    # ZETA rate -0.004775: a short PAYS. 2h window crossing 16:00 UTC.
    cost = funding_cost_usdt(venue, "ZETAUSDT", 1789309200, 1789316400, 212.14)
    assert cost == pytest.approx(-1.013, abs=0.01)
    # PLAY rate +0.000744: a short RECEIVES.
    assert (
        funding_cost_usdt(venue, "PLAYUSDT", 1789309200, 1789316400, 100.0)
        == pytest.approx(0.0744, abs=0.001)
    )


# --- Venue-mode replay -------------------------------------------------------


def test_venue_mode_rejects_stacked_friction(positions_and_klines, venue):
    positions, klines = positions_and_klines
    position = next(p for p in positions if p["symbol"] == "WALUSDT")
    with pytest.raises(ValueError):
        replay_position(
            position, klines["WALUSDT"],
            stop_pct=2.0, leverage=5.0, max_hold_seconds=7200,
            venue=venue, entry_spread_bps=10.0,
        )
    with pytest.raises(ValueError):
        replay_position(
            position, klines["WALUSDT"],
            stop_pct=2.0, leverage=5.0, max_hold_seconds=7200,
            venue=venue, stop_slippage_pct=0.5,
        )


def test_venue_mode_stop_fill_and_exit_fee(positions_and_klines, venue):
    positions, klines = positions_and_klines
    position = next(p for p in positions if p["symbol"] == "WALUSDT")
    locked = replay_position(
        position, klines["WALUSDT"],
        stop_pct=2.0, leverage=5.0, max_hold_seconds=7200,
    )
    calibrated = replay_position(
        position, klines["WALUSDT"],
        stop_pct=2.0, leverage=5.0, max_hold_seconds=7200, venue=venue,
    )
    assert locked["event"] == "STOP_FIRST"
    assert calibrated["event"] == "STOP_FIRST"
    # The venue fill is worse than the locked fill by the measured
    # spread (WAL 5.02 bps) plus the ask-book walk.
    assert calibrated["stop_fill_cost_bps"] == pytest.approx(8.06, abs=0.01)
    assert calibrated["exit_price"] > locked["exit_price"]
    assert calibrated["pnl"] < locked["pnl"]
    # The modeled exit is a taker fill: 6 bps on the exit notional.
    assert calibrated["exit_fee_usd"] == pytest.approx(
        0.0006 * calibrated["exit_price"] * position["quantity"], abs=0.001
    )
    # WAL tick is 1e-05 and the stop is already on tick.
    assert abs(calibrated["stop_rounding_bps"] or 0.0) < 0.01


def test_venue_mode_leaves_the_locked_totals_alone(positions_and_klines, venue):
    # venue=None reproduces the locked pins exactly.
    positions, klines = positions_and_klines
    result = replay_variant(
        positions, klines,
        stop_pct=2.0, leverage=MAX_LEVERAGE, cooldown=False, time_stop=False,
    )
    assert result["total_pnl"] == pytest.approx(45.41, abs=0.01)
    assert result["net_pnl"] == pytest.approx(25.36, abs=0.005)


# --- LBank-calibrated acceptance pins (fixture klines) -----------------------


def test_lbank_calibrated_executed_acceptance(positions_and_klines, venue):
    positions, klines = positions_and_klines
    expected = {
        "baseline": (-156.69, -176.74),
        "stop_2pct": (30.83, 10.91),
        "stop_3pct": (27.94, 8.01),
        "all_rules_2pct": (42.11, 25.24),
        "all_rules_3pct": (55.03, 38.17),
    }
    specs = {
        "baseline": dict(stop_pct=None, leverage=None, cooldown=False, time_stop=False),
        "stop_2pct": dict(stop_pct=2.0, leverage=MAX_LEVERAGE, cooldown=False, time_stop=False),
        "stop_3pct": dict(stop_pct=3.0, leverage=MAX_LEVERAGE, cooldown=False, time_stop=False),
        "all_rules_2pct": dict(stop_pct=2.0, leverage=MAX_LEVERAGE, cooldown=True, time_stop=True),
        "all_rules_3pct": dict(stop_pct=3.0, leverage=MAX_LEVERAGE, cooldown=True, time_stop=True),
    }
    for label, spec in specs.items():
        result = replay_variant(positions, klines, venue=venue, **spec)
        gross, net = expected[label]
        assert result["total_pnl"] == pytest.approx(gross, abs=0.01)
        assert result["net_pnl"] == pytest.approx(net, abs=0.01)
        assert result["liquidations"] == 0
        assert result["min_cost_violations"] == []
        assert result["min_volume_violations"] == []
        assert result["depth_unfilled"] == 0


def test_lbank_calibrated_sized_acceptance(positions_and_klines, venue):
    positions, klines = positions_and_klines
    expected = {
        # gross, net, equity_end
        "baseline": (-13.67, -19.56, 130.44),
        "stop_2pct": (11.85, 5.80, 155.80),
        "stop_3pct": (18.98, 12.77, 162.77),
        "all_rules_2pct": (12.98, 7.66, 157.66),
        "all_rules_3pct": (21.25, 15.87, 165.87),
    }
    specs = {
        "baseline": dict(stop_pct=None, leverage=None, cooldown=False, time_stop=False),
        "stop_2pct": dict(stop_pct=2.0, leverage=MAX_LEVERAGE, cooldown=False, time_stop=False),
        "stop_3pct": dict(stop_pct=3.0, leverage=MAX_LEVERAGE, cooldown=False, time_stop=False),
        "all_rules_2pct": dict(stop_pct=2.0, leverage=MAX_LEVERAGE, cooldown=True, time_stop=True),
        "all_rules_3pct": dict(stop_pct=3.0, leverage=MAX_LEVERAGE, cooldown=True, time_stop=True),
    }
    for label, spec in specs.items():
        result = replay_sized_variant(positions, klines, venue=venue, **spec)
        gross, net, equity_end = expected[label]
        assert result["total_pnl"] == pytest.approx(gross, abs=0.01)
        assert result["net_pnl"] == pytest.approx(net, abs=0.01)
        assert result["equity_end"] == pytest.approx(equity_end, abs=0.01)
        assert result["liquidations"] == 0
        assert result["min_cost_violations"] == []
        assert result["min_volume_violations"] == []
        assert result["depth_unfilled"] == 0


def test_lbank_calibrated_3pct_leads_2pct_after_cooldown_fix(
    positions_and_klines, venue
):
    # The old dead heat is gone: after the Codex cool-down
    # future-leak fix (PR #58) the 3% stop leads 2% on the $150 sized
    # account by $8.27 gross / $8.21 net, and on executed size by
    # $12.92 gross. The lookahead had flattered the tighter 2% stop
    # by suppressing its losing re-entries with future information;
    # with the leak removed, 2% falls further than 3% in both sizings.
    # The second Codex round (full-bar coverage, PR #58) moved both
    # totals down again but the ranking holds.
    positions, klines = positions_and_klines
    sized_2 = replay_sized_variant(
        positions, klines,
        stop_pct=2.0, leverage=MAX_LEVERAGE, cooldown=True, time_stop=True,
        venue=venue,
    )
    sized_3 = replay_sized_variant(
        positions, klines,
        stop_pct=3.0, leverage=MAX_LEVERAGE, cooldown=True, time_stop=True,
        venue=venue,
    )
    assert sized_3["total_pnl"] - sized_2["total_pnl"] == pytest.approx(
        8.27, abs=0.01
    )
    assert sized_3["net_pnl"] - sized_2["net_pnl"] == pytest.approx(
        8.21, abs=0.01
    )
    executed_2 = replay_variant(
        positions, klines,
        stop_pct=2.0, leverage=MAX_LEVERAGE, cooldown=True, time_stop=True,
        venue=venue,
    )
    executed_3 = replay_variant(
        positions, klines,
        stop_pct=3.0, leverage=MAX_LEVERAGE, cooldown=True, time_stop=True,
        venue=venue,
    )
    assert executed_3["total_pnl"] - executed_2["total_pnl"] == pytest.approx(
        12.92, abs=0.01
    )


def test_lbank_calibrated_beats_the_generic_worst_cell(
    positions_and_klines, venue
):
    # The old 20 bps + 0.5% range was too harsh as a central case: the
    # LBank central case sits above it in every variant.
    positions, klines = positions_and_klines
    spec = dict(
        stop_pct=2.0, leverage=MAX_LEVERAGE, cooldown=True, time_stop=True
    )
    calibrated = replay_variant(positions, klines, venue=venue, **spec)
    stress = replay_variant(
        positions, klines,
        entry_spread_bps=20.0, stop_slippage_pct=0.5, **spec
    )
    assert calibrated["total_pnl"] == pytest.approx(42.11, abs=0.01)
    assert stress["total_pnl"] == pytest.approx(34.70, abs=0.01)
    assert calibrated["total_pnl"] > stress["total_pnl"]


def test_lbank_calibrated_tick_rounding_and_fee_delta(
    positions_and_klines, venue
):
    positions, klines = positions_and_klines
    result = replay_variant(
        positions, klines,
        stop_pct=2.0, leverage=MAX_LEVERAGE, cooldown=False, time_stop=False,
        venue=venue,
    )
    # Max stop-level rounding is 2.49 bps (ARK position 48); the
    # modeled-exit fees come out $0.12 BELOW the historical close
    # fees (stops exit below the historical close prices).
    assert result["tick_rounding_max_abs_bps"] == pytest.approx(2.4872, abs=0.01)
    assert result["exit_fee_delta_usdt"] == pytest.approx(-0.12, abs=0.01)


def test_lbank_calibrated_depth_notes(venue):
    # A $37.50 sized order exceeds the top ask level on 5 symbols in
    # this snapshot, but the walk is at most 1.22 bps (CYS) — depth
    # is not the binding cost. At max executed notional the worst
    # walk is 9.69 bps (CASHCAT); the 20-level book fills every
    # historical position.
    notes = venue["symbols"]
    exceeds = [
        s
        for s, e in notes.items()
        if e.get("listed") and e["top_ask_depth_usd"] < 37.50
    ]
    assert len(exceeds) == 5
    walks = [
        ask_walk_bps(e["ask_levels"], 37.50)
        for e in notes.values()
        if e.get("listed") and e.get("ask_levels")
    ]
    assert max(walks) == pytest.approx(1.22, abs=0.05)
