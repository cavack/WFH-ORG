"""Shared short-position settlement scan: one rule engine, two modes.

Both the live outcome evaluator (1m bars, via
``LBankSignalOutcomeEvaluator``) and the historical replay (M5 bars, via
the Backtest Lab bundle replay) settle short positions through this scan:
stop-first ordering inside a bar, TP tracking, and the post-mortem time
stop. The scan returns a normalized event; each caller maps the event to
its own status vocabulary. No caller re-implements the scan.

Conventions (shared by both modes):
- Bars are ``(timestamp_ms, high, low, close)`` tuples, ascending. Only
  bars with ``start_ms <= timestamp < end_ms`` are scanned.
- A bar that touches both the stop and TP1 is AMBIGUOUS: the intrabar
  order is unknowable from OHLC, so the outcome is reported as ambiguous
  rather than guessed. A stop on its own always wins over a target on a
  later bar; a target hit on an earlier bar is recorded first.
- Stop and target fills are at the level price (no slippage in the scan;
  slippage is a cost-model input of the caller, never hidden here).
- The time stop closes the position at ``time_stop_ms`` at the close of
  the last scanned bar; it does not wait for the horizon.
"""

from __future__ import annotations

# Events returned by scan_short_position. The live evaluator maps these to
# its outcome statuses (STOP_FIRST, TP1_THEN_STOP, TP2_FIRST,
# TP2_AFTER_TP1, AMBIGUOUS_INTRACANDLE_PATH, TP1_ONLY_24H,
# NO_LEVEL_HIT_24H, TIME_STOP, TP1_ONLY_TIME_STOP); the historical replay
# maps them to its per-position outcomes.
STOP_FIRST = "STOP_FIRST"
TP1_THEN_STOP = "TP1_THEN_STOP"
TP2_FIRST = "TP2_FIRST"
TP2_AFTER_TP1 = "TP2_AFTER_TP1"
TP1_ONLY = "TP1_ONLY"
NO_HIT = "NO_HIT"
AMBIGUOUS = "AMBIGUOUS"
TIME_STOP = "TIME_STOP"
TP1_ONLY_TIME_STOP = "TP1_ONLY_TIME_STOP"


def scan_short_position(
    *,
    entry_price: float,
    stop_loss: float,
    take_profit_1: float | None = None,
    take_profit_2: float | None = None,
    bars: list,
    start_ms: int,
    end_ms: int,
    time_stop_ms: int | None = None,
    stop_trigger: str = "touch",
    bar_ms: int | None = None,
) -> dict:
    """Scan closed bars for the first decisive short-side event.

    `time_stop_ms`, when set inside the window, ends the scan at the time
    stop: a position with no decisive event by then exits at the time stop
    (TIME_STOP, or TP1_ONLY_TIME_STOP when TP1 was banked first).

    `stop_trigger` is a replay-only sensitivity knob and defaults to the
    live rule: "touch" fires the stop when a bar's high reaches the stop
    (fill at the stop level). "close" fires only when a bar CLOSES beyond
    the stop (fill at that bar's close) - a confirmation rule for
    stop-hunt analysis. The live evaluator never passes it.

    `bar_ms`, when given, is the width of one bar: a bar is scanned only
    when it is fully covered by the window (its end at or before the
    window end). Without it, a bar is admitted by its start, so a bar
    that starts before the cutoff but ends after it is scanned whole —
    its post-cutoff high/low/close can create a stop or liquidation, or
    alter the time-stop P&L (Codex review on PR #58, P1). The replay
    passes its 5-minute bar width because its time stop (open + 2h, with
    a second-precision open) falls inside a bar; the live evaluator's
    cutoffs are minute-aligned, so it passes its 1-minute width and the
    rule changes nothing there. Callers that omit it keep the legacy
    start-admission behaviour.
    """
    if stop_trigger not in {"touch", "close"}:
        raise ValueError(f"unknown stop_trigger: {stop_trigger!r}")
    first_tp1_at: int | None = None
    first_tp2_at: int | None = None
    first_stop_at: int | None = None
    last_close: float | None = None
    last_bar_ms: int | None = None
    event = NO_HIT
    exit_at: int | None = None
    exit_price: float | None = None

    # The time stop shortens the window; a decisive event before it still
    # wins, and a position with no decisive event by then exits at the
    # time stop instead of waiting for the horizon.
    window_end_ms = end_ms
    time_stopped = False
    if time_stop_ms is not None and time_stop_ms <= end_ms:
        window_end_ms = time_stop_ms
        time_stopped = True

    for row in bars or []:
        timestamp, high, low, close = int(row[0]), float(row[1]), float(row[2]), float(row[3])
        if timestamp < start_ms or timestamp >= window_end_ms:
            continue
        if bar_ms is not None and timestamp + int(bar_ms) > window_end_ms:
            # Full-bar coverage (Codex review on PR #58, P1): a bar
            # that straddles the cutoff is not scanned at all — its
            # post-cutoff values are not yet known at the cutoff.
            continue
        last_close = close
        last_bar_ms = timestamp
        hit_stop = (
            close >= stop_loss if stop_trigger == "close" else high >= stop_loss
        )
        # The stop fill: the stop level on a touch, the confirming
        # bar's close on a close-confirmation.
        stop_fill = close if stop_trigger == "close" else stop_loss
        hit_tp1 = take_profit_1 is not None and low <= take_profit_1
        hit_tp2 = take_profit_2 is not None and low <= take_profit_2
        if hit_tp1 and first_tp1_at is None:
            first_tp1_at = timestamp // 1000
        if hit_tp2 and first_tp2_at is None:
            first_tp2_at = timestamp // 1000
        if hit_stop and first_stop_at is None:
            first_stop_at = timestamp // 1000
        if hit_stop and hit_tp1:
            event = AMBIGUOUS
            exit_at = timestamp // 1000
            exit_price = stop_fill
            break
        if hit_stop:
            event = TP1_THEN_STOP if first_tp1_at is not None else STOP_FIRST
            exit_at = timestamp // 1000
            exit_price = stop_fill
            break
        if hit_tp2:
            event = (
                TP2_AFTER_TP1
                if first_tp1_at is not None and first_tp1_at < timestamp // 1000
                else TP2_FIRST
            )
            exit_at = timestamp // 1000
            exit_price = take_profit_2
            break

    else:
        # No decisive event in the scanned window.
        if time_stopped:
            event = TP1_ONLY_TIME_STOP if first_tp1_at is not None else TIME_STOP
            exit_at = time_stop_ms // 1000
            exit_price = last_close
        elif first_tp1_at is not None:
            event = TP1_ONLY
            exit_at = end_ms // 1000
            exit_price = last_close
        else:
            event = NO_HIT
            exit_at = end_ms // 1000
            exit_price = last_close

    return {
        "event": event,
        "entry_price": float(entry_price),
        "stop_loss": float(stop_loss),
        "first_tp1_at": first_tp1_at,
        "first_tp2_at": first_tp2_at,
        "first_stop_at": first_stop_at,
        "time_stop_at": (time_stop_ms // 1000 if event in {TIME_STOP, TP1_ONLY_TIME_STOP} else None),
        "exit_at": exit_at,
        "exit_price": exit_price,
        "last_bar_ms": last_bar_ms,
    }
