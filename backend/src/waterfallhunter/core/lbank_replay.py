"""LBank post-mortem replay core: FIFO positions and rule variants.

Replays the executed LBank USDT-perp short positions (2026-09-14..2026-10-14,
209 export rows, 143 FIFO positions, 48 symbols) under the post-mortem
rules, using the SHARED rule engine in core/ (never a re-implementation):
- stop: ``core.position_settlement.scan_short_position`` with the
  post-mortem stop cap (``core.position_calculator.MAX_STOP_DISTANCE_PCT``);
- leverage: ``core.risk_manager.would_liquidate`` /
  ``liquidation_threshold_pct``;
- cool-down: ``core.symbol_cooldown.suppression_for``;
- time stop: ``core.lbank_signal_outcome.DEFAULT_MAX_HOLD_SECONDS``.

Prices are MEXC USDT-perp M5 klines (LBank publishes no futures klines),
loaded from operator-supplied JSON files. The three symbols with no MEXC
perp (1MBABYDOGE, PTB, PUMP) are counted at their actual export P&L,
exactly as in the original counterfactual test.

Terminology: in crypto the unit is a POSITION, never a lot.
"""

from __future__ import annotations

import csv
import json
import math
from datetime import datetime, timezone
from pathlib import Path

from waterfallhunter.core.lbank_signal_outcome import DEFAULT_MAX_HOLD_SECONDS
from waterfallhunter.core.lbank_venue import (
    TAKER_FEE_BPS,
    full_book_walk_bps,
    min_order_cost_usdt,
    min_order_volume_coins,
    price_tick,
    round_to_tick,
    spread_bps,
    stop_fill_cost_bps,
    venue_for,
)
from waterfallhunter.core.loss_caps import (
    DEFAULT_COIN_DAY_LOSS_CAP_PCT,
    DEFAULT_DAY_LOSS_CAP_PCT,
    DEFAULT_DEPLOY_FRACTION,
    REFERENCE_EQUITY_USDT,
    caps_suppression_for as loss_caps_suppression_for,
    reference_notional_usdt,
    sized_position_pnl,
)
from waterfallhunter.core.position_settlement import scan_short_position
from waterfallhunter.core.risk_manager import (
    MAX_LEVERAGE,
    liquidation_threshold_pct,
    would_liquidate,
)
from waterfallhunter.core.symbol_cooldown import suppression_for as cooldown_suppression_for

BAR_MS = 300_000
UNTESTED_SYMBOLS = frozenset({"1MBABYDOGEUSDT", "PTBUSDT", "PUMPUSDT"})


def parse_export_time(value: str) -> int:
    """Parse an LBank export timestamp ("2026-09-14 20:00:20(UTC+3)") to UTC epoch."""
    text = value.strip()
    if text.endswith("(UTC+3)"):
        text = text[: -len("(UTC+3)")]
    moment = datetime.strptime(text.strip(), "%Y-%m-%d %H:%M:%S")
    moment = moment.replace(tzinfo=timezone.utc)
    return int(moment.timestamp()) - 3 * 3_600


def load_export(csv_path: str | Path) -> list[dict]:
    """Load the LBank futures export rows in file order."""
    with open(csv_path, newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    out = []
    for row in rows:
        out.append(
            {
                "time": parse_export_time(row["Time"]),
                "symbol": row["Symbol"].strip(),
                "direction": row["Direction"].strip(),
                "type": row["Type"].strip(),
                "price": float(row["Price"]),
                "volume": float(row["Filled Volume(Coins)"]),
                "fee": float(row["Fee"]),
                "realized_pnl": float(row["Realized P&L"]),
                "order_id": row["OrderID"].strip(),
            }
        )
    return out


def fifo_positions(rows: list[dict]) -> list[dict]:
    """Reconstruct FIFO positions from export rows.

    Each open fragment matched to a close is one position: entry from the
    open row, exit from the close row. A close row may split an open row
    (one open matched to several closes) and a close row may consume
    several opens. Fees are split pro-rata by volume; P&L is computed
    from prices (the export's Realized P&L is kept as a cross-check).
    """
    queues: dict[str, list[dict]] = {}
    positions: list[dict] = []
    for row in sorted(rows, key=lambda item: item["time"]):
        symbol = row["symbol"]
        if row["direction"] == "Open Short":
            queues.setdefault(symbol, []).append(
                {
                    "symbol": symbol,
                    "open_time": row["time"],
                    "entry_price": row["price"],
                    "remaining": row["volume"],
                    "open_fee": row["fee"],
                    "open_volume": row["volume"],
                }
            )
            continue
        if row["direction"] not in {"Close Short", "Forced Short"}:
            continue
        remaining_close = row["volume"]
        queue = queues.get(symbol, [])
        while remaining_close > 1e-9 and queue:
            head = queue[0]
            # Quantities carry at most 2 significant decimals in the export;
            # round the split so float noise (415.89999999999998) never
            # survives into a fragment quantity.
            take = round(min(head["remaining"], remaining_close), 2)
            open_fee_share = head["open_fee"] * take / head["open_volume"]
            close_fee_share = row["fee"] * take / row["volume"]
            positions.append(
                {
                    "symbol": symbol,
                    "open_time": head["open_time"],
                    "close_time": row["time"],
                    "entry_price": head["entry_price"],
                    "exit_price": row["price"],
                    "quantity": take,
                    "open_fee": open_fee_share,
                    "close_fee": close_fee_share,
                    "fee": open_fee_share + close_fee_share,
                    "forced": row["direction"] == "Forced Short",
                    "actual_pnl": (head["entry_price"] - row["price"]) * take,
                    "export_realized_pnl": row["realized_pnl"] * take / row["volume"],
                    "close_order_id": row["order_id"],
                }
            )
            head["remaining"] = round(head["remaining"] - take, 2)
            remaining_close = round(remaining_close - take, 2)
            if head["remaining"] <= 1e-9:
                queue.pop(0)
    return positions


def load_klines(klines_dir: str | Path, symbol: str) -> list[tuple[int, float, float, float]]:
    """Load MEXC M5 klines for a symbol as (timestamp_ms, high, low, close)."""
    path = Path(klines_dir) / f"perp_klines_{symbol}.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    return [
        (int(ts) * 1000, float(high), float(low), float(close))
        for ts, high, low, close in zip(
            data["time"], data["high"], data["low"], data["close"], strict=True
        )
    ]


def _bar_containing(bars: list, epoch_seconds: int) -> int | None:
    """Index of the M5 bar containing `epoch_seconds`, or None."""
    target = (epoch_seconds // 300) * 300
    lo, hi = 0, len(bars) - 1
    while lo <= hi:
        mid = (lo + hi) // 2
        ts = bars[mid][0] // 1000
        if ts == target:
            return mid
        if ts < target:
            lo = mid + 1
        else:
            hi = mid - 1
    return None


def replay_position(
    position: dict,
    bars: list[tuple[int, float, float, float]] | None,
    *,
    stop_pct: float | None,
    leverage: float | None,
    max_hold_seconds: int | None,
    entry_spread_bps: float = 0.0,
    stop_slippage_pct: float = 0.0,
    stop_buffer_pct: float = 0.0,
    stop_trigger: str = "touch",
    venue: dict | None = None,
    fill_notional_usd: float | None = None,
    taker_fee_bps: float = TAKER_FEE_BPS,
) -> dict:
    """Replay one position under the given rules; returns its outcome.

    - `stop_pct=None` means no stop (actual close stands).
    - `leverage=None` means no leverage check; otherwise a price
      liquidation is recorded when the worst adverse excursion reaches
      the liquidation threshold before any stop exit.
    - `max_hold_seconds=None` means no time stop.
    - Execution realism (replay-only sensitivities; all default to 0 /
      the live rule, so the locked totals are unchanged unless a
      sensitivity is explicitly requested):
      - `entry_spread_bps`: the entry fill is worse by this many basis
        points (a short sells lower). Entries are real LBank fills, so
        this leg is a conservative extra cost, not the historical
        spread - it answers what a live re-entry would pay on top of
        the historical fill quality.
      - `stop_slippage_pct`: a STOP_FIRST fill is worse by this percent
        (a short covers higher). Time-stop fills are at the bar close
        with no added slippage; actual closes are real export fills.
      - `stop_buffer_pct`: the stop triggers only when the high exceeds
        the stop by this percent (stop-hunt buffer); the fill is at the
        buffered level.
      - `stop_trigger="close"`: the stop fires only when a bar closes
        beyond the stop (fill at that bar's close).
    - LBank venue calibration (`venue`, measured per-symbol parameters
      from `core.lbank_venue`; opt-in, defaults to None so the locked
      totals are unchanged): the entry spread is the symbol's measured
      spread (else the measured median 3.93 bps), the stop level is
      rounded to the symbol's price tick, a modeled exit (stop or
      time stop) fills at the stop/bar-close price plus the measured
      spread plus the ask-book depth walk for the position's notional
      (`fill_notional_usd`, default the executed notional), and a
      modeled exit is charged the taker fee (6 bps, from the export)
      on the exit notional. `entry_spread_bps` / `stop_slippage_pct`
      must be 0 when `venue` is given, so the two friction models
      are never stacked. A time-stop exit pays the same ask-side
      fill cost in venue mode (the generic grid charged it 0).
    Positions with no klines (`bars=None`) are counted at actual P&L.
    """
    entry = position["entry_price"]
    qty = position["quantity"]
    symbol = position["symbol"]
    untested = {
        "event": "UNTESTED_ACTUAL",
        "exit_price": position["exit_price"],
        "exit_time": position["close_time"],
        "pnl": position["actual_pnl"],
        "liquidated": False,
        "max_adverse_pct": None,
        "stop_rounding_bps": None,
        "stop_fill_cost_bps": None,
        "depth_filled": None,
        "modeled_exit": False,
        "exit_fee_usd": None,
    }
    if venue is not None and (entry_spread_bps != 0.0 or stop_slippage_pct != 0.0):
        raise ValueError(
            "venue mode prices friction from measured LBank parameters; "
            "do not also pass entry_spread_bps / stop_slippage_pct"
        )
    if bars is None:
        return dict(untested)
    open_idx = _bar_containing(bars, position["open_time"])
    close_idx = _bar_containing(bars, position["close_time"])
    if open_idx is None or close_idx is None:
        return dict(untested)
    start_ms = bars[open_idx][0] + BAR_MS  # exclude the open bar
    end_ms = bars[close_idx][0] + BAR_MS  # include the close bar
    stop_loss = entry * (1 + stop_pct / 100.0) if stop_pct is not None else None
    stop_rounding_bps = None
    if venue is not None and stop_loss is not None:
        # The exchange requires prices on tick: round the stop to the
        # nearest tick multiple and record the delta (signed, bps).
        tick = price_tick(venue, symbol)
        rounded = round_to_tick(stop_loss, tick)
        stop_rounding_bps = (rounded - stop_loss) / entry * 10_000.0
        stop_loss = rounded
    scan_stop = (
        stop_loss * (1 + stop_buffer_pct / 100.0)
        if stop_loss is not None
        else None
    )
    time_stop_ms = (
        (position["open_time"] + max_hold_seconds) * 1000
        if max_hold_seconds is not None
        else None
    )
    scan = scan_short_position(
        entry_price=entry,
        stop_loss=scan_stop if scan_stop is not None else math.inf,
        bars=bars,
        start_ms=start_ms,
        end_ms=end_ms,
        time_stop_ms=time_stop_ms,
        stop_trigger=stop_trigger,
        # Full-bar coverage (Codex review on PR #58, P1): the time stop
        # (open + 2h, second-precision open) falls inside a 5-minute
        # bar, and the straddling bar's post-cutoff values must not
        # create a stop/liquidation or set the time-stop exit price.
        bar_ms=BAR_MS,
    )
    event = scan["event"]
    # Friction-adjusted entry: the fill is worse by the spread.
    entry_spread = (
        spread_bps(venue, symbol) if venue is not None else entry_spread_bps
    )
    entry_eff = entry * (1 - entry_spread / 10_000.0)
    # Venue-mode modeled-exit fill cost: measured spread plus the
    # ask-book depth walk for this position's notional.
    stop_fill_cost = None
    depth_filled = None
    if venue is not None and event in {"STOP_FIRST", "TIME_STOP", "TP1_ONLY_TIME_STOP"}:
        fill_notional = (
            fill_notional_usd if fill_notional_usd is not None else entry * qty
        )
        cost = stop_fill_cost_bps(venue, symbol, fill_notional)
        walk = cost["walk_bps"]
        if walk is None:
            # The measured 20-level book cannot fill the notional:
            # price the walk over the whole book (a lower bound) and
            # flag it so the caller reports the depth breach.
            entry_venue = venue_for(venue, symbol)
            levels = entry_venue.get("ask_levels") if entry_venue else None
            walk = full_book_walk_bps(levels) if levels else 0.0
            depth_filled = False
        else:
            depth_filled = True
        stop_fill_cost = float(cost["spread_bps"]) + float(walk)
    if stop_loss is not None and event == "STOP_FIRST":
        if venue is not None:
            exit_price = scan["exit_price"] * (1 + stop_fill_cost / 10_000.0)
        else:
            exit_price = scan["exit_price"] * (1 + stop_slippage_pct / 100.0)
        exit_time = scan["exit_at"]
        pnl = (entry_eff - exit_price) * qty
    elif event in {"TIME_STOP", "TP1_ONLY_TIME_STOP"}:
        exit_price = scan["exit_price"]
        if venue is not None and exit_price is not None:
            exit_price = exit_price * (1 + stop_fill_cost / 10_000.0)
        exit_time = scan["exit_at"]
        pnl = (entry_eff - exit_price) * qty if exit_price is not None else position["actual_pnl"]
    else:
        exit_price = position["exit_price"]
        exit_time = position["close_time"]
        pnl = position["actual_pnl"]
    # A modeled exit is a taker fill: 6 bps on the exit notional.
    modeled_exit = event in {"STOP_FIRST", "TIME_STOP", "TP1_ONLY_TIME_STOP"}
    exit_fee_usd = None
    if venue is not None and modeled_exit and exit_price is not None:
        exit_fee_usd = taker_fee_bps / 10_000.0 * exit_price * qty
    # Worst adverse excursion only up to the exit: bars after the exit
    # cannot liquidate a closed position. A triggered stop always fills
    # at the stop price in this model (same assumption as the original
    # counterfactual test: fill at the stop price, no slippage), so a
    # STOP_FIRST exit can never liquidate, even if the stop bar's high
    # ran past the liquidation threshold.
    if event == "STOP_FIRST":
        adverse_end_ms = (scan["exit_at"] * 1000) + BAR_MS
    elif event in {"TIME_STOP", "TP1_ONLY_TIME_STOP"}:
        adverse_end_ms = time_stop_ms
    else:
        adverse_end_ms = end_ms
    window_bars = [
        bar
        for bar in bars
        if start_ms <= bar[0] and bar[0] + BAR_MS <= adverse_end_ms
    ]
    max_high = max((bar[1] for bar in window_bars), default=entry)
    max_adverse_pct = (max_high - entry) / entry * 100.0
    liquidated = bool(
        leverage is not None
        and event != "STOP_FIRST"
        and would_liquidate(max_adverse_pct, leverage)
    )
    return {
        "event": event,
        "exit_price": exit_price,
        "exit_time": exit_time,
        "pnl": pnl,
        "liquidated": liquidated,
        "max_adverse_pct": max_adverse_pct,
        "stop_rounding_bps": stop_rounding_bps,
        "stop_fill_cost_bps": stop_fill_cost,
        "depth_filled": depth_filled,
        "modeled_exit": modeled_exit,
        "exit_fee_usd": exit_fee_usd,
    }


def replay_variant(
    positions: list[dict],
    klines: dict[str, list[tuple[int, float, float, float]]],
    *,
    stop_pct: float | None,
    leverage: float | None,
    cooldown: bool,
    time_stop: bool,
    stop_pct_map: dict[int, float] | None = None,
    entry_spread_bps: float = 0.0,
    stop_slippage_pct: float = 0.0,
    stop_buffer_pct: float = 0.0,
    stop_trigger: str = "touch",
    venue: dict | None = None,
    taker_fee_bps: float = TAKER_FEE_BPS,
    max_hold_seconds: int | None = DEFAULT_MAX_HOLD_SECONDS,
) -> dict:
    """Replay all positions under one rule variant.

    Positions are processed in open-time order so the cool-down sees
    outcomes in the order they happened. A suppressed position is never
    opened (pnl 0) and produces no outcome. `stop_pct_map`, when given,
    overrides `stop_pct` per position (keys are the position indices in
    open-time order); it exists for the placebo's random-stop arm and
    defaults to None, which keeps the uniform stop. `max_hold_seconds`
    overrides the 2h time stop (default `DEFAULT_MAX_HOLD_SECONDS`); it
    exists so the ±25% perturbation table is a committed test, not a
    monkeypatch — it is a replay parameter, not a live-rule change. The execution
    realism knobs (`entry_spread_bps`, `stop_slippage_pct`,
    `stop_buffer_pct`, `stop_trigger`) are replay-only sensitivities;
    they default to the locked model (no friction, touch trigger).

    With `venue` (measured LBank parameters, `core.lbank_venue`), the
    friction comes from the venue instead: per-symbol spread, tick-
    rounded stop, spread-plus-walk modeled-exit fills, and a 6 bps
    taker fee on modeled exits (the open leg keeps its actual export
    fee). The result then also carries `min_cost_violations` /
    `min_volume_violations` (position indexes whose executed notional
    or quantity is below the symbol's min order cost/volume),
    `tick_rounding_max_abs_bps`, `depth_unfilled` (positions whose
    notional the measured 20-level book could not fill), and the fee
    delta versus the export fees (`exit_fee_delta_usdt`).
    """
    outcomes: list[dict] = []
    history: list[dict] = []
    total_pnl = 0.0
    total_fees = 0.0
    actual_fees_total = 0.0
    liquidations = 0
    stopped = 0
    time_stopped = 0
    suppressed = 0
    min_cost_violations: list[int] = []
    min_volume_violations: list[int] = []
    tick_rounding_max_abs_bps = 0.0
    depth_unfilled = 0
    indexed = sorted(
        enumerate(positions), key=lambda pair: pair[1]["open_time"]
    )
    for position_index, position in indexed:
        if cooldown:
            suppression = cooldown_suppression_for(
                position["symbol"], position["open_time"], history
            )
            if suppression is not None:
                suppressed += 1
                outcomes.append(
                    {
                        "position_index": position_index,
                        "symbol": position["symbol"],
                        "open_time": position["open_time"],
                        "event": "SUPPRESSED",
                        "suppression": suppression["reason"],
                        "pnl": 0.0,
                        "fee": 0.0,
                        "liquidated": False,
                    }
                )
                continue
        bars = klines.get(position["symbol"])
        effective_stop = (
            stop_pct_map.get(position_index, stop_pct)
            if stop_pct_map is not None
            else stop_pct
        )
        result = replay_position(
            position,
            bars,
            stop_pct=effective_stop,
            leverage=leverage,
            max_hold_seconds=max_hold_seconds if time_stop else None,
            entry_spread_bps=entry_spread_bps,
            stop_slippage_pct=stop_slippage_pct,
            stop_buffer_pct=stop_buffer_pct,
            stop_trigger=stop_trigger,
            venue=venue,
            taker_fee_bps=taker_fee_bps,
        )
        total_pnl += result["pnl"]
        actual_fees_total += position["fee"]
        if venue is not None and result["exit_fee_usd"] is not None:
            # Modeled exit: open leg keeps its actual export fee, the
            # exit leg is charged the measured taker fee on the exit
            # notional instead of the historical close-leg fee.
            fee = position["open_fee"] + result["exit_fee_usd"]
        else:
            fee = position["fee"]
        total_fees += fee
        if venue is not None:
            executed_notional = float(position["entry_price"]) * float(
                position["quantity"]
            )
            min_cost = min_order_cost_usdt(venue, position["symbol"])
            if min_cost is not None and executed_notional < min_cost:
                min_cost_violations.append(position_index)
            min_volume = min_order_volume_coins(venue, position["symbol"])
            if min_volume is not None and float(position["quantity"]) < min_volume:
                min_volume_violations.append(position_index)
            if result["stop_rounding_bps"] is not None:
                tick_rounding_max_abs_bps = max(
                    tick_rounding_max_abs_bps, abs(result["stop_rounding_bps"])
                )
            if result["depth_filled"] is False:
                depth_unfilled += 1
        if result["liquidated"]:
            liquidations += 1
        if result["event"] == "STOP_FIRST":
            stopped += 1
        if result["event"] in {"TIME_STOP", "TP1_ONLY_TIME_STOP"}:
            time_stopped += 1
        outcomes.append(
            {
                "position_index": position_index,
                "symbol": position["symbol"],
                "open_time": position["open_time"],
                "close_time": position["close_time"],
                "event": result["event"],
                "exit_price": result["exit_price"],
                "exit_time": result["exit_time"],
                "pnl": result["pnl"],
                "fee": fee,
                "liquidated": result["liquidated"],
                "max_adverse_pct": result["max_adverse_pct"],
                "stop_rounding_bps": result["stop_rounding_bps"],
                "stop_fill_cost_bps": result["stop_fill_cost_bps"],
                "depth_filled": result["depth_filled"],
            }
        )
        # Outcomes feed the cool-down: a stopped position is a STOP_FIRST
        # loss for its symbol-day; a price liquidation is a LIQUIDATION;
        # a LOSING time stop also consumes the per-day loss budget
        # (Codex review on PR #58) — the scan exits at the last bar's
        # close, which can be above entry. The row carries its pnl so
        # the cool-down can tell a losing time stop from a winning one.
        if result["event"] == "STOP_FIRST":
            history.append(
                {
                    "symbol": position["symbol"],
                    "outcome_status": "STOP_FIRST",
                    "signal_triggered_at": position["open_time"],
                    "resolved_at": result["exit_time"],
                }
            )
        elif result["liquidated"] or position["forced"]:
            history.append(
                {
                    "symbol": position["symbol"],
                    "outcome_status": "LIQUIDATION",
                    "signal_triggered_at": position["open_time"],
                    "resolved_at": result["exit_time"],
                }
            )
        elif result["event"] in {"TIME_STOP", "TP1_ONLY_TIME_STOP"} and isinstance(
            result["pnl"], (int, float)
        ) and not isinstance(result["pnl"], bool) and result["pnl"] < 0:
            history.append(
                {
                    "symbol": position["symbol"],
                    "outcome_status": result["event"],
                    "signal_triggered_at": position["open_time"],
                    "resolved_at": result["exit_time"],
                    "pnl": result["pnl"],
                }
            )
    return {
        "stop_pct": stop_pct,
        "leverage": leverage,
        "cooldown": cooldown,
        "time_stop": time_stop,
        "venue": venue is not None,
        "positions": len(positions),
        "total_pnl": total_pnl,
        "total_fees": total_fees,
        "net_pnl": total_pnl - total_fees,
        "exit_fee_delta_usdt": total_fees - actual_fees_total,
        "min_cost_violations": min_cost_violations,
        "min_volume_violations": min_volume_violations,
        "tick_rounding_max_abs_bps": tick_rounding_max_abs_bps,
        "depth_unfilled": depth_unfilled,
        "liquidations": liquidations,
        "stopped": stopped,
        "time_stopped": time_stopped,
        "suppressed": suppressed,
        "outcomes": outcomes,
    }


def replay_sized_variant(
    positions: list[dict],
    klines: dict[str, list[tuple[int, float, float, float]]],
    *,
    stop_pct: float | None,
    leverage: float | None,
    cooldown: bool,
    time_stop: bool,
    loss_caps: bool = False,
    day_loss_cap_pct: float = DEFAULT_DAY_LOSS_CAP_PCT,
    coin_day_loss_cap_pct: float = DEFAULT_COIN_DAY_LOSS_CAP_PCT,
    initial_equity: float = REFERENCE_EQUITY_USDT,
    deploy_fraction: float = DEFAULT_DEPLOY_FRACTION,
    stop_pct_map: dict[int, float] | None = None,
    entry_spread_bps: float = 0.0,
    stop_slippage_pct: float = 0.0,
    stop_buffer_pct: float = 0.0,
    stop_trigger: str = "touch",
    venue: dict | None = None,
    taker_fee_bps: float = TAKER_FEE_BPS,
    max_hold_seconds: int | None = DEFAULT_MAX_HOLD_SECONDS,
) -> dict:
    """Replay all positions with Has's sizing rule (sized variant).

    Each entry's NOTIONAL is 25% of CURRENT equity, starting from $150
    (Has's rule, 2026-12-09): P&L updates the equity and the next entry
    sizes off the new equity, so entries grow after wins and shrink after
    losses. Equity at an open is the initial equity plus the sized net
    P&L of positions resolved (exited) before that open; positions still
    open do not count yet. Fees scale with the sized notional at the
    export's fee rate (export fee / executed notional).

    The price path (stop / time stop / actual close) is the same shared
    scan as the executed-size replay; only the money is re-sized. A
    position that liquidates at the leverage cap loses the threshold
    return (-20% of notional at 5x); the baseline (leverage=None) never
    liquidates and runs to its actual close, as in the executed replay.

    With `venue` (measured LBank parameters), the depth walk is priced
    for the SIZED notional (not the executed one), the stop is tick-
    rounded, and the fee rate splits: the open leg keeps its actual
    export rate, a modeled exit is charged the taker fee rate (6 bps)
    instead of the historical close-leg rate. Min-order-cost/volume
    violations are checked against the sized notional/quantity.

    Loss caps (`loss_caps=True`) use the shared `core/loss_caps.py`
    policy against current equity at check time. A cap suppresses NEW
    positions for the rest of the UTC day; it never closes an open
    position and never changes a recorded outcome. Precedence:
    cool-down, then per-coin cap, then per-day cap.
    """
    outcomes: list[dict] = []
    history: list[dict] = []
    ledger: list[dict] = []
    total_pnl = 0.0
    total_fees = 0.0
    liquidations = 0
    stopped = 0
    time_stopped = 0
    suppressed = 0
    caps_suppressed = 0
    caps_suppressed_by_reason: dict[str, int] = {}
    min_cost_violations: list[int] = []
    min_volume_violations: list[int] = []
    tick_rounding_max_abs_bps = 0.0
    depth_unfilled = 0
    indexed = sorted(enumerate(positions), key=lambda pair: pair[1]["open_time"])
    for position_index, position in indexed:
        open_time = int(position["open_time"])
        equity_at_open = float(initial_equity) + sum(
            float(entry["net_pnl"])
            for entry in ledger
            if int(entry["resolved_at"]) <= open_time
        )
        if cooldown:
            suppression = cooldown_suppression_for(
                position["symbol"], open_time, history
            )
            if suppression is not None:
                suppressed += 1
                outcomes.append(
                    {
                        "position_index": position_index,
                        "symbol": position["symbol"],
                        "open_time": open_time,
                        "event": "SUPPRESSED",
                        "suppression": suppression["reason"],
                        "pnl": 0.0,
                        "fee": 0.0,
                        "liquidated": False,
                    }
                )
                continue
        if loss_caps:
            # Cap-check ledger (Codex review on PR #58, Bht1m): only
            # outcomes resolved by this position's open time may
            # suppress it. The ledger is appended in open order, so an
            # overlapping earlier position can already sit in it with
            # a resolved_at after open_time; counting that future loss
            # toward today's cap is lookahead. Same filter as the
            # equity_at_open walk above.
            ledger_visible = [
                entry
                for entry in ledger
                if int(entry["resolved_at"]) <= open_time
            ]
            cap_suppression = loss_caps_suppression_for(
                position["symbol"],
                open_time,
                ledger_visible,
                day_loss_cap_pct=day_loss_cap_pct,
                coin_day_loss_cap_pct=coin_day_loss_cap_pct,
                equity_usdt=equity_at_open,
            )
            if cap_suppression is not None:
                suppressed += 1
                caps_suppressed += 1
                reason = str(cap_suppression["reason"])
                caps_suppressed_by_reason[reason] = (
                    caps_suppressed_by_reason.get(reason, 0) + 1
                )
                outcomes.append(
                    {
                        "position_index": position_index,
                        "symbol": position["symbol"],
                        "open_time": open_time,
                        "event": "SUPPRESSED",
                        "suppression": reason,
                        "suppression_detail": cap_suppression,
                        "pnl": 0.0,
                        "fee": 0.0,
                        "liquidated": False,
                    }
                )
                continue
        bars = klines.get(position["symbol"])
        effective_stop = (
            stop_pct_map.get(position_index, stop_pct)
            if stop_pct_map is not None
            else stop_pct
        )
        # The sized notional is known before the replay: the venue
        # depth walk must be priced for the order that would actually
        # be sent ($37.50), not for the historical executed size.
        notional = reference_notional_usdt(
            equity_at_open, deploy_fraction=deploy_fraction
        )
        result = replay_position(
            position,
            bars,
            stop_pct=effective_stop,
            leverage=leverage,
            max_hold_seconds=max_hold_seconds if time_stop else None,
            entry_spread_bps=entry_spread_bps,
            stop_slippage_pct=stop_slippage_pct,
            stop_buffer_pct=stop_buffer_pct,
            stop_trigger=stop_trigger,
            venue=venue,
            fill_notional_usd=notional,
            taker_fee_bps=taker_fee_bps,
        )
        executed_notional = float(position["entry_price"]) * float(
            position["quantity"]
        )
        if result["liquidated"] and leverage is not None:
            # At the leverage cap a liquidation loses the threshold
            # return (the posted margin): -20% of notional at 5x. The
            # executed-size replay instead carries the export's actual
            # liquidation P&L, which reflects the real (uncapped)
            # leverage; the sized variant runs at the cap, so the
            # threshold return is the correct model here.
            return_pct = -liquidation_threshold_pct(float(leverage))
        else:
            return_pct = (
                float(result["pnl"]) / executed_notional * 100.0
                if executed_notional > 0
                else 0.0
            )
        if venue is not None and result["exit_fee_usd"] is not None:
            # Modeled exit: open leg keeps its actual export rate, the
            # exit leg is the measured taker fee rate on the sized
            # notional instead of the historical close-leg rate.
            fee_rate = (
                float(position["open_fee"]) / executed_notional
                + taker_fee_bps / 10_000.0
                if executed_notional > 0
                else 0.0
            )
        else:
            fee_rate = (
                float(position["fee"]) / executed_notional
                if executed_notional > 0
                else 0.0
            )
        gross, fee, net = sized_position_pnl(
            return_pct=return_pct,
            notional_usdt=notional,
            fee_rate=fee_rate,
        )
        total_pnl += gross
        total_fees += fee
        if venue is not None:
            min_cost = min_order_cost_usdt(venue, position["symbol"])
            if min_cost is not None and notional < min_cost:
                min_cost_violations.append(position_index)
            min_volume = min_order_volume_coins(venue, position["symbol"])
            sized_qty = notional / float(position["entry_price"])
            if min_volume is not None and sized_qty < min_volume:
                min_volume_violations.append(position_index)
            if result["stop_rounding_bps"] is not None:
                tick_rounding_max_abs_bps = max(
                    tick_rounding_max_abs_bps, abs(result["stop_rounding_bps"])
                )
            if result["depth_filled"] is False:
                depth_unfilled += 1
        if result["liquidated"]:
            liquidations += 1
        if result["event"] == "STOP_FIRST":
            stopped += 1
        if result["event"] in {"TIME_STOP", "TP1_ONLY_TIME_STOP"}:
            time_stopped += 1
        outcomes.append(
            {
                "position_index": position_index,
                "symbol": position["symbol"],
                "open_time": open_time,
                "close_time": position["close_time"],
                "event": result["event"],
                "exit_price": result["exit_price"],
                "exit_time": result["exit_time"],
                "pnl": gross,
                "fee": fee,
                "net_pnl": net,
                "liquidated": result["liquidated"],
                "max_adverse_pct": result["max_adverse_pct"],
                "notional_usdt": notional,
                "equity_at_open_usdt": equity_at_open,
                "return_pct": return_pct,
                "stop_rounding_bps": result["stop_rounding_bps"],
                "stop_fill_cost_bps": result["stop_fill_cost_bps"],
                "depth_filled": result["depth_filled"],
            }
        )
        ledger.append(
            {
                "symbol": position["symbol"],
                "resolved_at": int(result["exit_time"]),
                "net_pnl": net,
            }
        )
        if result["event"] == "STOP_FIRST":
            history.append(
                {
                    "symbol": position["symbol"],
                    "outcome_status": "STOP_FIRST",
                    "signal_triggered_at": open_time,
                    "resolved_at": result["exit_time"],
                }
            )
        elif result["liquidated"] or position["forced"]:
            history.append(
                {
                    "symbol": position["symbol"],
                    "outcome_status": "LIQUIDATION",
                    "signal_triggered_at": open_time,
                    "resolved_at": result["exit_time"],
                }
            )
        elif result["event"] in {"TIME_STOP", "TP1_ONLY_TIME_STOP"} and isinstance(
            result["pnl"], (int, float)
        ) and not isinstance(result["pnl"], bool) and result["pnl"] < 0:
            # A losing time stop consumes the per-day loss budget
            # (Codex review on PR #58); the row carries its pnl so
            # the cool-down can tell a losing time stop from a
            # winning one.
            history.append(
                {
                    "symbol": position["symbol"],
                    "outcome_status": result["event"],
                    "signal_triggered_at": open_time,
                    "resolved_at": result["exit_time"],
                    "pnl": result["pnl"],
                }
            )
    equity_end = float(initial_equity) + sum(
        float(entry["net_pnl"]) for entry in ledger
    )
    peak = float(initial_equity)
    running = float(initial_equity)
    max_drawdown_usdt = 0.0
    max_drawdown_pct = 0.0
    for entry in sorted(ledger, key=lambda item: int(item["resolved_at"])):
        running += float(entry["net_pnl"])
        if running > peak:
            peak = running
        drawdown = peak - running
        if drawdown > max_drawdown_usdt:
            max_drawdown_usdt = drawdown
            max_drawdown_pct = drawdown / peak * 100.0 if peak > 0 else 0.0
    return {
        "sizing": "sized_25pct_compounding",
        "initial_equity": float(initial_equity),
        "deploy_fraction": float(deploy_fraction),
        "stop_pct": stop_pct,
        "leverage": leverage,
        "cooldown": cooldown,
        "time_stop": time_stop,
        "loss_caps": loss_caps,
        "day_loss_cap_pct": day_loss_cap_pct if loss_caps else None,
        "coin_day_loss_cap_pct": coin_day_loss_cap_pct if loss_caps else None,
        "venue": venue is not None,
        "min_cost_violations": min_cost_violations,
        "min_volume_violations": min_volume_violations,
        "tick_rounding_max_abs_bps": tick_rounding_max_abs_bps,
        "depth_unfilled": depth_unfilled,
        "positions": len(positions),
        "total_pnl": total_pnl,
        "total_fees": total_fees,
        "net_pnl": total_pnl - total_fees,
        "liquidations": liquidations,
        "stopped": stopped,
        "time_stopped": time_stopped,
        "suppressed": suppressed,
        "caps_suppressed": caps_suppressed,
        "caps_suppressed_by_reason": caps_suppressed_by_reason,
        "equity_end": equity_end,
        "max_drawdown_usdt": max_drawdown_usdt,
        "max_drawdown_pct": max_drawdown_pct,
        "outcomes": outcomes,
    }


def replay_sized_all_variants(
    positions: list[dict],
    klines: dict[str, list[tuple[int, float, float, float]]],
) -> dict[str, dict]:
    """The sized variant set: same rule variants, $150 / 25% sizing."""
    return {
        "baseline_no_rules": replay_sized_variant(
            positions,
            klines,
            stop_pct=None,
            leverage=None,
            cooldown=False,
            time_stop=False,
        ),
        "stop_2pct": replay_sized_variant(
            positions,
            klines,
            stop_pct=2.0,
            leverage=MAX_LEVERAGE,
            cooldown=False,
            time_stop=False,
        ),
        "stop_3pct": replay_sized_variant(
            positions,
            klines,
            stop_pct=3.0,
            leverage=MAX_LEVERAGE,
            cooldown=False,
            time_stop=False,
        ),
        "all_rules_2pct": replay_sized_variant(
            positions,
            klines,
            stop_pct=2.0,
            leverage=MAX_LEVERAGE,
            cooldown=True,
            time_stop=True,
        ),
        "all_rules_3pct": replay_sized_variant(
            positions,
            klines,
            stop_pct=3.0,
            leverage=MAX_LEVERAGE,
            cooldown=True,
            time_stop=True,
        ),
    }


def replay_all_variants(
    positions: list[dict],
    klines: dict[str, list[tuple[int, float, float, float]]],
) -> dict[str, dict]:
    """The full variant set: baseline plus each rule alone and combined."""
    return {
        "baseline_no_rules": replay_variant(
            positions, klines, stop_pct=None, leverage=None, cooldown=False, time_stop=False
        ),
        "stop_1pct": replay_variant(
            positions, klines, stop_pct=1.0, leverage=MAX_LEVERAGE, cooldown=False, time_stop=False
        ),
        "stop_2pct": replay_variant(
            positions, klines, stop_pct=2.0, leverage=MAX_LEVERAGE, cooldown=False, time_stop=False
        ),
        "stop_3pct": replay_variant(
            positions, klines, stop_pct=3.0, leverage=MAX_LEVERAGE, cooldown=False, time_stop=False
        ),
        "stop_5pct": replay_variant(
            positions, klines, stop_pct=5.0, leverage=MAX_LEVERAGE, cooldown=False, time_stop=False
        ),
        "stop_8pct": replay_variant(
            positions, klines, stop_pct=8.0, leverage=MAX_LEVERAGE, cooldown=False, time_stop=False
        ),
        "stop_2pct_cooldown": replay_variant(
            positions, klines, stop_pct=2.0, leverage=MAX_LEVERAGE, cooldown=True, time_stop=False
        ),
        "stop_2pct_time_stop": replay_variant(
            positions, klines, stop_pct=2.0, leverage=MAX_LEVERAGE, cooldown=False, time_stop=True
        ),
        "all_rules_2pct": replay_variant(
            positions, klines, stop_pct=2.0, leverage=MAX_LEVERAGE, cooldown=True, time_stop=True
        ),
        "all_rules_3pct": replay_variant(
            positions, klines, stop_pct=3.0, leverage=MAX_LEVERAGE, cooldown=True, time_stop=True
        ),
    }
