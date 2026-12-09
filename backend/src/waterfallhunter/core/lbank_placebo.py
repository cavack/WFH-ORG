"""Formal placebo for the LBank post-mortem rule variants.

Asks whether the real variant totals could have arisen by chance from
the same exit machinery applied to random inputs. Two arms, both using
the SHARED rule engine (``core.lbank_replay.replay_variant`` and, under
it, ``core.position_settlement.scan_short_position``) — never a
re-implementation:

- ``entry_time`` (primary; the skill's "random entries, identical
  exits/costs"): every position keeps its symbol, quantity, fees and
  hold duration, but its entry is moved to a uniform random time inside
  the symbol's kline span, at the then-current price (close of the entry
  bar). The exit is mark-to-market at the end of the shifted window
  when no rule fires. The same variant rules (stop, 5x cap, cool-down,
  2h time stop) are applied identically.
- ``random_stop`` (design doc §7's "random stops"): entries,
  quantities, fees and the rest of the machinery are unchanged, but each
  position's stop distance is drawn i.i.d. uniform from the tested stop
  levels {1, 2, 3, 5, 8}%. Tests stop-level specificity: is the 2%
  choice special, or would any stop in the tested range do as well?

A pure permutation of per-position outcome P&Ls is NOT run: the sum is
invariant under permutation, so it cannot test anything. The entry-time
arm is the permutation placebo that preserves the structure while
breaking the entry-to-price-path link.

Positions with no MEXC klines (1MBABYDOGE, PTB, PUMP: 6 positions,
+4.53 USDT) are kept at actual P&L in every run, exactly as in the real
variants, so they are a constant across the null distribution.

Determinism: all randomness comes from ``random.Random(seed)``
(default 20261209); the same seed reproduces the same samples.

Terminology: in crypto the unit is a POSITION.
"""

from __future__ import annotations

import bisect
import bisect
import math
import random
import statistics

from waterfallhunter.core.lbank_replay import replay_variant
from waterfallhunter.core.risk_manager import MAX_LEVERAGE

DEFAULT_SEED = 20261209
DEFAULT_RUNS = 500
TESTED_STOPS = (1.0, 2.0, 3.0, 5.0, 8.0)

# Variant specs: same kwargs replay_variant takes for the real runs.
VARIANT_SPECS: dict[str, dict] = {
    "all_rules_2pct": {
        "stop_pct": 2.0,
        "leverage": float(MAX_LEVERAGE),
        "cooldown": True,
        "time_stop": True,
    },
    "stop_2pct": {
        "stop_pct": 2.0,
        "leverage": float(MAX_LEVERAGE),
        "cooldown": False,
        "time_stop": False,
    },
}


def percentile_rank(value: float, samples: list[float]) -> float:
    """Percentile rank of `value` in `samples` (0-100; ties count half)."""
    if not samples:
        raise ValueError("percentile_rank needs at least one sample")
    below = sum(1 for sample in samples if sample < value)
    equal = sum(1 for sample in samples if sample == value)
    return (below + 0.5 * equal) / len(samples) * 100.0


def _quantile(sorted_samples: list[float], q: float) -> float:
    """Linear-interpolation quantile of an already-sorted sample list."""
    if not sorted_samples:
        raise ValueError("quantile needs at least one sample")
    if len(sorted_samples) == 1:
        return sorted_samples[0]
    position = q * (len(sorted_samples) - 1)
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return sorted_samples[int(position)]
    weight = position - lower
    return sorted_samples[lower] * (1.0 - weight) + sorted_samples[upper] * weight


def summarize(samples: list[float]) -> dict:
    """Distribution summary: n, mean, median, stdev, min, max, p5, p95."""
    ordered = sorted(samples)
    return {
        "n": len(samples),
        "mean": round(statistics.fmean(samples), 2),
        "median": round(statistics.median(samples), 2),
        "stdev": round(statistics.stdev(samples), 2) if len(samples) > 1 else 0.0,
        "min": round(ordered[0], 2),
        "max": round(ordered[-1], 2),
        "p5": round(_quantile(ordered, 0.05), 2),
        "p95": round(_quantile(ordered, 0.95), 2),
    }


def _bar_close_at(bars: list, timestamps_ms: list[int], epoch_seconds: int) -> float:
    """Close of the bar containing `epoch_seconds` (bars are M5, ascending)."""
    index = bisect.bisect_right(timestamps_ms, epoch_seconds * 1000) - 1
    if index < 0:
        index = 0
    return float(bars[index][3])


def _bar_ms_for(epoch_seconds: int) -> int:
    """M5 bar timestamp (ms) containing `epoch_seconds`."""
    return (epoch_seconds // 300) * 300 * 1000


def _window_covered(bar_ms_set: set[int], open_time: int, close_time: int) -> bool:
    """Every M5 bar across the window exists in the kline set.

    Trimmed fixture klines have gaps; a shifted window landing in a
    gap would make replay_position return UNTESTED_ACTUAL and bypass
    the rules entirely. Checking only the open- and close-containing
    bars is not enough: a window can have both endpoints present
    while crossing a missing interval in the middle, and the replay
    then scans the sparse bars without seeing the highs or lows that
    would have stopped or liquidated the position (Codex review on
    PR #58). The check mirrors core.lbank_replay._bar_containing
    (bar timestamp == 5-minute grid).
    """
    first_ms = _bar_ms_for(open_time)
    last_ms = _bar_ms_for(close_time)
    if last_ms < first_ms:
        return False
    return all(
        timestamp in bar_ms_set
        for timestamp in range(first_ms, last_ms + 1, 300_000)
    )


def random_entry_positions(
    positions: list[dict],
    klines: dict[str, list],
    rng: random.Random,
    spans: dict[str, tuple[list[int], int, int]] | None = None,
) -> list[dict]:
    """Shift every position to a uniform random entry time on its symbol.

    Symbol, quantity, fees and hold duration are kept; the entry price
    becomes the close of the entry bar and the exit price the close of
    the bar containing the shifted close time (mark-to-market when no
    rule fires). Positions with no klines, or whose hold is longer than
    the symbol's kline span, are kept unchanged.

    Two guards keep the null honest (audit 2026-12-09):
    - the shifted window is redrawn (bounded tries) until both the
      open- and close-containing bars exist; a window landing in a
      trimmed-kline gap would otherwise replay as UNTESTED_ACTUAL and
      bypass stop / time-stop / cool-down / liquidation entirely.
    - the shifted copy's `forced` flag is reset: a shifted position is
      a new random trade, not the real liquidation it was copied from,
      so it must not seed liquidation cool-down history it never earned.
    On trimmed fixture klines some positions cannot shift at all (hold
    longer than the covered span) and stay unshifted; the authoritative
    500-run report uses the full klines in ~/workspace/lbank_hist.
    """
    if spans is None:
        spans = {
            symbol: (
                [bar[0] for bar in bars],
                bars[0][0] // 1000,
                bars[-1][0] // 1000,
            )
            for symbol, bars in klines.items()
        }
    bar_ms_sets = {
        symbol: set(timestamps_ms)
        for symbol, (timestamps_ms, _first_ts, _last_ts) in spans.items()
    }
    shifted: list[dict] = []
    for position in positions:
        bars = klines.get(position["symbol"])
        if bars is None:
            shifted.append(dict(position))
            continue
        timestamps_ms, first_ts, last_ts = spans[position["symbol"]]
        duration = position["close_time"] - position["open_time"]
        if duration > last_ts - first_ts:
            shifted.append(dict(position))
            continue
        open_time = None
        for _ in range(50):
            candidate = int(rng.uniform(first_ts, last_ts - duration))
            if _window_covered(
                bar_ms_sets[position["symbol"]], candidate, candidate + duration
            ):
                open_time = candidate
                break
        if open_time is None:
            # No covered window on this kline set: keep the position
            # unshifted rather than shifting it into a gap.
            shifted.append(dict(position))
            continue
        close_time = open_time + duration
        entry_price = _bar_close_at(bars, timestamps_ms, open_time)
        exit_price = _bar_close_at(bars, timestamps_ms, close_time)
        copy = dict(position)
        copy["open_time"] = open_time
        copy["close_time"] = close_time
        copy["entry_price"] = entry_price
        copy["exit_price"] = exit_price
        copy["actual_pnl"] = (entry_price - exit_price) * position["quantity"]
        # A shifted position is a new random trade: it did not liquidate.
        copy["forced"] = False
        shifted.append(copy)
    return shifted


def run_placebo(
    positions: list[dict],
    klines: dict[str, list],
    *,
    variant: str,
    runs: int = DEFAULT_RUNS,
    seed: int = DEFAULT_SEED,
    arm: str = "entry_time",
) -> dict:
    """Run one placebo arm for one variant; returns real vs null stats.

    `variant` is a key of VARIANT_SPECS. `arm` is "entry_time" (random
    entry times, identical rules) or "random_stop" (random stop level
    per position, identical everything else).
    """
    if variant not in VARIANT_SPECS:
        raise ValueError(f"unknown variant: {variant}")
    if arm not in {"entry_time", "random_stop"}:
        raise ValueError(f"unknown arm: {arm}")
    if runs < 1:
        raise ValueError("runs must be at least 1")
    spec = VARIANT_SPECS[variant]
    real = replay_variant(positions, klines, **spec)
    rng = random.Random(seed)
    spans = {
        symbol: (
            [bar[0] for bar in bars],
            bars[0][0] // 1000,
            bars[-1][0] // 1000,
        )
        for symbol, bars in klines.items()
    }
    gross_samples: list[float] = []
    net_samples: list[float] = []
    for _ in range(runs):
        if arm == "entry_time":
            trial_positions = random_entry_positions(
                positions, klines, rng, spans
            )
            trial = replay_variant(trial_positions, klines, **spec)
        else:
            stop_map = {
                index: rng.choice(TESTED_STOPS)
                for index in range(len(positions))
            }
            trial = replay_variant(
                positions, klines, stop_pct_map=stop_map, **spec
            )
        gross_samples.append(trial["total_pnl"])
        net_samples.append(trial["net_pnl"])
    return {
        "variant": variant,
        "arm": arm,
        "runs": runs,
        "seed": seed,
        "real_gross": round(real["total_pnl"], 2),
        "real_net": round(real["net_pnl"], 2),
        "real_stopped": real["stopped"],
        "real_suppressed": real["suppressed"],
        "real_liquidations": real["liquidations"],
        "gross": summarize(gross_samples),
        "net": summarize(net_samples),
        "real_percentile_gross": round(
            percentile_rank(real["total_pnl"], gross_samples), 1
        ),
        "real_percentile_net": round(
            percentile_rank(real["net_pnl"], net_samples), 1
        ),
        "gross_samples": [round(sample, 2) for sample in gross_samples],
        "net_samples": [round(sample, 2) for sample in net_samples],
    }
