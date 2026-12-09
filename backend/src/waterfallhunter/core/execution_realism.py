"""Execution-realism helpers: replay-only sensitivities (no live rules).

The locked backtest fills stops at the stop price with zero slippage
and no spread, on MEXC proxy klines. These helpers quantify how much
that optimism matters:

- `shift_klines`: perturb all bar prices by a fixed percent (the MEXC
  proxy differs from the LBank mark by this much). The entry price is
  NOT shifted: it is the real LBank fill.
- `stop_exceedances`: for each STOP_FIRST outcome, how far the
  triggering bar's high ran past the stop - the stop-hunt margin.
- `liquidation_threshold_gap`: for each forced (liquidated) position,
  the theoretical 100/leverage threshold against the adverse move at
  the actual close; plus how many non-liquidated positions survived
  adverse moves past the thresholds of the stated typical leverages.
  The export carries no leverage column, so the forced positions'
  leverages are the post-mortem's stated values (see the report).
"""

from __future__ import annotations

from waterfallhunter.core.risk_manager import (
    liquidation_threshold_pct,
    would_liquidate,
)

# Post-mortem stated leverages for the 6 forced-liquidation EVENTS,
# keyed by (symbol, close_time). Source: MEMORY.md / post-mortem
# leverage analysis (WAL 23:01 at 50x confirmed by -323.36% =
# 50 x 6.47%). One forced row closes several FIFO positions; the
# leverage is an attribute of the event, not of each split position.
FORCED_LEVERAGE: dict[tuple[str, int], float] = {
    ("KASUSDT", 1_789_727_685): 11.0,
    ("4USDT", 1_789_755_813): 11.0,
    ("TIAUSDT", 1_791_485_583): 8.0,
    ("WALUSDT", 1_791_995_472): 8.0,
    ("WALUSDT", 1_791_999_603): 10.0,
    ("WALUSDT", 1_792_008_116): 50.0,
}


def shift_klines(
    klines: dict[str, list[tuple[int, float, float, float]]],
    delta_pct: float,
) -> dict[str, list[tuple[int, float, float, float]]]:
    """All bar prices scaled by (1 + delta_pct/100); timestamps kept."""
    factor = 1.0 + delta_pct / 100.0
    return {
        symbol: [
            (timestamp_ms, high * factor, low * factor, close * factor)
            for timestamp_ms, high, low, close in bars
        ]
        for symbol, bars in klines.items()
    }


def stop_exceedances(
    positions: list[dict],
    klines: dict[str, list[tuple[int, float, float, float]]],
    outcomes: list[dict],
    stop_pct: float,
) -> list[dict]:
    """Trigger-bar exceedance for each STOP_FIRST outcome.

    Exceedance = (trigger-bar high - stop) / stop, in percent. A
    marginal touch is an exceedance under 0.1%: the stop fired on a
    wick that barely reached the level.
    """
    by_index = {o["position_index"]: o for o in outcomes}
    rows: list[dict] = []
    for position_index, position in enumerate(positions):
        outcome = by_index.get(position_index)
        if outcome is None or outcome["event"] != "STOP_FIRST":
            continue
        bars = klines.get(position["symbol"])
        if bars is None:
            continue
        stop = position["entry_price"] * (1 + stop_pct / 100.0)
        trigger_ms = outcome["exit_time"] * 1000
        bar = next((b for b in bars if b[0] == trigger_ms), None)
        if bar is None:
            continue
        rows.append(
            {
                "position_index": position_index,
                "symbol": position["symbol"],
                "exceedance_pct": round((bar[1] - stop) / stop * 100.0, 4),
            }
        )
    return rows


def exceedance_summary(rows: list[dict]) -> dict:
    """Counts of marginal vs confirmed stop touches."""
    exceedances = sorted(row["exceedance_pct"] for row in rows)
    return {
        "stops": len(exceedances),
        "marginal_lt_0_05pct": sum(1 for e in exceedances if e < 0.05),
        "marginal_lt_0_1pct": sum(1 for e in exceedances if e < 0.1),
        "marginal_lt_0_25pct": sum(1 for e in exceedances if e < 0.25),
        "median_exceedance_pct": (
            round(
                exceedances[len(exceedances) // 2]
                if len(exceedances) % 2 == 1
                else (exceedances[len(exceedances) // 2 - 1] + exceedances[len(exceedances) // 2]) / 2,
                4,
            )
            if exceedances
            else None
        ),
        "max_exceedance_pct": round(max(exceedances), 4) if exceedances else None,
    }


def liquidation_threshold_gap(
    positions: list[dict],
    max_adverse_by_index: dict[int, float | None],
) -> dict:
    """Theory vs practice for the 6 forced liquidations.

    One forced row closes several FIFO positions, so the unit is the
    EVENT (symbol + close_time): quantity-weighted entry, adverse at
    the close, theoretical threshold (100/leverage), loss as a percent
    of position margin, and whether the close came AFTER the
    theoretical threshold. Plus, across all non-forced positions, how
    many survived a max adverse excursion past the thresholds of the
    stated typical leverages (8x, 10x, 11x, 50x).
    """
    events: dict[tuple[str, int], list[dict]] = {}
    for position in positions:
        if position.get("forced"):
            events.setdefault(
                (position["symbol"], position["close_time"]), []
            ).append(position)
    forced_rows: list[dict] = []
    for (symbol, close_time), group in sorted(events.items()):
        total_qty = sum(p["quantity"] for p in group)
        weighted_entry = (
            sum(p["entry_price"] * p["quantity"] for p in group) / total_qty
            if total_qty
            else 0.0
        )
        exit_price = group[0]["exit_price"]
        notional = sum(p["entry_price"] * p["quantity"] for p in group)
        loss = sum(p["actual_pnl"] for p in group)
        leverage = FORCED_LEVERAGE.get((symbol, close_time))
        adverse_at_close = (exit_price - weighted_entry) / weighted_entry * 100.0
        threshold = (
            liquidation_threshold_pct(leverage) if leverage else None
        )
        forced_rows.append(
            {
                "symbol": symbol,
                "close_time": close_time,
                "positions": len(group),
                "stated_leverage": leverage,
                "theoretical_threshold_pct": (
                    round(threshold, 2) if threshold is not None else None
                ),
                "adverse_at_close_pct": round(adverse_at_close, 2),
                "loss_pct_of_margin": (
                    round(loss / (notional / leverage) * 100.0, 1)
                    if leverage and notional
                    else None
                ),
                "survived_past_threshold": bool(
                    threshold is not None and adverse_at_close > threshold
                ),
            }
        )
    survivors: dict[str, int] = {}
    for leverage in (8.0, 10.0, 11.0, 50.0):
        threshold = liquidation_threshold_pct(leverage)
        survivors[f"{leverage:g}x"] = sum(
            1
            for index, position in enumerate(positions)
            if not position.get("forced")
            and max_adverse_by_index.get(index) is not None
            and would_liquidate(max_adverse_by_index[index], leverage)
        )
    return {
        "forced_rows": forced_rows,
        "forced_survived_past_threshold": sum(
            1 for row in forced_rows if row["survived_past_threshold"]
        ),
        "non_forced_survivors_past_threshold": survivors,
    }
