"""Tests for the formal placebo of the LBank post-mortem rule variants.

The small placebo (20 runs, fixed seed) runs on the in-repo fixture, so
it stays fast and self-contained. It asserts the real variant totals
beat the small-placebo median in both arms. It is a mechanism check,
not a reproduction of the full 500-run report in
backend/tests/fixtures/lbank-postmortem/placebo_2026-12-09.json: that
report was generated from the full klines in ~/workspace/lbank_hist,
while the fixture klines are trimmed to position windows, so on the
fixture some positions cannot shift at all (hold longer than the
covered span) and stay unshifted. The full run is a script
(scripts/run_lbank_placebo.py), not a test.
"""

from __future__ import annotations

from pathlib import Path

from waterfallhunter.core.lbank_placebo import (
    _window_covered,
    percentile_rank,
    random_entry_positions,
    run_placebo,
    summarize,
)
from waterfallhunter.core.lbank_replay import (
    fifo_positions,
    load_export,
    load_klines,
)

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "lbank-postmortem"
CSV_PATH = FIXTURE_DIR / "lbank-perps-postmortem-2026-12-08.csv"
KLINES_DIR = FIXTURE_DIR / "klines"
SEED = 20261209


def _load():
    rows = load_export(CSV_PATH)
    positions = fifo_positions(rows)
    klines = {
        symbol: load_klines(KLINES_DIR, symbol)
        for symbol in {position["symbol"] for position in positions}
        if (KLINES_DIR / f"perp_klines_{symbol}.json").exists()
    }
    return positions, klines


def test_percentile_rank_counts_ties_as_half() -> None:
    assert percentile_rank(5.0, [1.0, 2.0, 3.0]) == 100.0
    assert percentile_rank(0.0, [1.0, 2.0, 3.0]) == 0.0
    assert percentile_rank(2.0, [1.0, 2.0, 3.0]) == 50.0
    assert percentile_rank(2.0, [2.0, 2.0, 2.0]) == 50.0
    assert percentile_rank(2.0, [1.0, 2.0, 2.0, 3.0]) == 50.0


def test_summarize_matches_hand_computation() -> None:
    summary = summarize([1.0, 2.0, 3.0, 4.0])
    assert summary["n"] == 4
    assert summary["mean"] == 2.5
    assert summary["median"] == 2.5
    assert summary["min"] == 1.0
    assert summary["max"] == 4.0
    assert summary["p5"] == 1.15
    assert summary["p95"] == 3.85


def test_random_entry_positions_preserve_structure() -> None:
    import random

    positions, klines = _load()
    rng = random.Random(SEED)
    shifted = random_entry_positions(positions, klines, rng)
    assert len(shifted) == len(positions)
    for original, new in zip(positions, shifted):
        assert new["symbol"] == original["symbol"]
        assert new["quantity"] == original["quantity"]
        assert new["fee"] == original["fee"]
        assert (
            new["close_time"] - new["open_time"]
            == original["close_time"] - original["open_time"]
        )
        # A shifted position is a new random trade: it did not liquidate,
        # so its forced flag must not seed liquidation cool-down history.
        if new["open_time"] != original["open_time"]:
            assert not new["forced"]
    # At least one position actually moved (the fixture spans days).
    assert any(
        new["open_time"] != original["open_time"]
        for original, new in zip(positions, shifted)
    )


def test_entry_time_placebo_has_only_kline_less_untested() -> None:
    """Shifted windows must be covered: only the 6 kline-less positions
    may replay as UNTESTED_ACTUAL (audit 2026-12-09: on trimmed fixture
    klines the old code let ~55 shifted positions per trial fall into
    gaps and bypass the rules)."""
    import random

    from waterfallhunter.core.lbank_placebo import VARIANT_SPECS
    from waterfallhunter.core.lbank_replay import replay_variant

    positions, klines = _load()
    rng = random.Random(SEED)
    shifted = random_entry_positions(positions, klines, rng)
    result = replay_variant(shifted, klines, **VARIANT_SPECS["all_rules_2pct"])
    untested = [
        outcome
        for outcome in result["outcomes"]
        if outcome["event"] == "UNTESTED_ACTUAL"
    ]
    assert len(untested) == 6
    assert {outcome["symbol"] for outcome in untested} == {
        "PUMPUSDT",
        "PTBUSDT",
        "1MBABYDOGEUSDT",
    }


def test_placebo_is_deterministic_for_a_fixed_seed() -> None:
    positions, klines = _load()
    first = run_placebo(
        positions, klines, variant="stop_2pct", runs=5, seed=SEED,
        arm="entry_time",
    )
    second = run_placebo(
        positions, klines, variant="stop_2pct", runs=5, seed=SEED,
        arm="entry_time",
    )
    assert first["gross_samples"] == second["gross_samples"]
    assert first["net_samples"] == second["net_samples"]


def test_window_covered_rejects_interior_gap() -> None:
    # Codex review on PR #58: the old guard checked only the open-
    # and close-containing bars, so a shifted window could cross a
    # missing interval in the middle and the replay would scan sparse
    # bars without seeing the highs or lows that would have stopped
    # or liquidated the position.
    base_s = 1_700_000_100  # on the 5-minute grid
    base_ms = base_s * 1000
    full = {base_ms + index * 300_000 for index in range(13)}
    assert _window_covered(full, base_s, base_s + 3_600) is True
    gappy = set(full)
    gappy.discard(base_ms + 6 * 300_000)
    assert _window_covered(gappy, base_s, base_s + 3_600) is False
    assert _window_covered(set(), base_s, base_s + 3_600) is False


def test_real_beats_small_placebo_median_both_arms() -> None:
    positions, klines = _load()
    for variant, real_gross in (("all_rules_2pct", 56.14), ("stop_2pct", 45.41)):
        for arm in ("entry_time", "random_stop"):
            result = run_placebo(
                positions, klines, variant=variant, runs=20, seed=SEED,
                arm=arm,
            )
            assert result["real_gross"] == real_gross
            assert result["real_gross"] > result["gross"]["median"], (
                variant,
                arm,
            )
            assert result["real_net"] > result["net"]["median"], (
                variant,
                arm,
            )
