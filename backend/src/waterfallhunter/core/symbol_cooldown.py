"""Per-symbol cool-down after a liquidation/loss outcome (post-mortem rule).

Post-mortem evidence (LBank USDT-perp short positions, 2026-09-14..2026-10-14):
WAL was liquidated at 19:31, re-opened at 19:34 (three minutes later),
liquidated at 20:40, re-opened again, and liquidated at 23:01 - three
liquidations, one coin, one evening, with size and leverage escalating to
the 741-notional 50x position. The scanner that generated the signals only
blocked a CONCURRENT position on the same symbol (its in-trade guard); once
a position closed, re-entry was immediate. There was no per-day loss limit,
no cool-down, and no liquidation handling at all.

Fix (ranked third in the post-mortem, after the hard stop and the leverage
cap): one loss per coin per day, plus a cool-down after a liquidation. The
post-mortem estimates the per-day rule alone would have saved -92.44 USDT
on 2026-10-14.

SIGNAL_ONLY: suppression blocks ENTRY_READY in the decision packet; it
never places, cancels, or modifies an order.

Two triggers, one shared module - both the live forward-test and the
historical replay call this code, never a re-implementation:
- PER_DAY_LOSS_LIMIT: after a STOP_FIRST outcome on a symbol, no new
  ENTRY_READY for that symbol for the rest of the UTC day. A stopped-out
  signal is a cheap, capped loss (2-3% stop), so the day rule is the
  proportionate response.
- LIQUIDATION_COOLDOWN: after a LIQUIDATION outcome (emitted by the
  historical replay, which knows liquidations from the export, and by
  the live outcome evaluator when its exit-aware adverse move crossed
  the 100/leverage threshold at settlement — decision 2026-12-09,
  F4b), no new ENTRY_READY for that symbol for
  DEFAULT_COOLDOWN_SECONDS. Four hours covers the observed 3.5-hour
  revenge-re-entry cluster on WAL, 2026-10-14.
"""

from __future__ import annotations

import datetime

COOLDOWN_POLICY_VERSION = "symbol_cooldown_v1"

# Four hours: covers the observed WAL revenge cluster (19:31 -> 23:01,
# three liquidations in ~3.5 hours) with margin, without banning a symbol
# for a whole day after a single liquidation.
DEFAULT_COOLDOWN_SECONDS = 4 * 3_600

# One loss per symbol per UTC day.
PER_DAY_LOSS_LIMIT = 1

# Outcome statuses that consume the per-day loss budget. TP1_THEN_STOP
# banked TP1 first, so it is not a loss. A LIQUIDATION is a loss too
# (decision 2026-12-09, F4b): after its 4h cool-down expires, the
# per-day rule still blocks the symbol for the rest of the UTC day, so
# a liquidation cannot be followed by a fresh entry later the same day
# once the cool-down lapses. A TIME_STOP / TP1_ONLY_TIME_STOP is a loss
# only when its realized return is negative (Codex review on PR #58):
# the scan exits a time stop at the last bar's close, which can be
# above entry — the old "flat exit" reading let a losing time stop be
# followed by a fresh same-symbol entry the same day. Those statuses
# are counted in `suppression_for` below, not in this set, because
# they need the return to decide.
LOSS_OUTCOME_STATUSES = frozenset({"STOP_FIRST", "LIQUIDATION"})

# Time-stop statuses that consume the per-day loss budget when their
# realized return is negative (Codex review on PR #58).
LOSING_TIME_STOP_STATUSES = frozenset({"TIME_STOP", "TP1_ONLY_TIME_STOP"})

# Liquidation status: emitted by the historical replay (the export records
# forced closes) and by the live outcome evaluator when its exit-aware
# adverse move crossed the 100/leverage threshold at settlement
# (core/lbank_signal_outcome.py). The live recorder observes price levels,
# not the exchange's liquidation event, so a live LIQUIDATION means the
# threshold was breached on 1m bars — the evidence is
# details.postmortem_rules.would_liquidate.
LIQUIDATION_OUTCOME_STATUSES = frozenset({"LIQUIDATION"})


def utc_day_start(epoch_seconds: int) -> int:
    """Epoch seconds of the start of the UTC calendar day containing `now`."""
    moment = datetime.datetime.fromtimestamp(
        int(epoch_seconds), tz=datetime.timezone.utc
    )
    return int(moment.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())


def _row_realized_return(row: dict) -> float | None:
    """Signed realized return of an outcome row, or None if unknown.

    The live store carries `realized_return_pct` (percent, from the
    evaluator's `details.postmortem_rules`); the replay history carries
    `pnl` (USDT). Either sign decides a loss; a row with neither keeps
    the old behaviour (not counted as a loss).
    """
    for key in ("realized_return_pct", "pnl"):
        value = row.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
    return None


def _is_loss_row(row: dict) -> bool:
    """Whether an outcome row consumes the per-day loss budget."""
    status = str(row.get("outcome_status") or "")
    if status in LOSS_OUTCOME_STATUSES:
        return True
    if status in LOSING_TIME_STOP_STATUSES:
        realized = _row_realized_return(row)
        return realized is not None and realized < 0
    return False


def suppression_for(
    symbol: str,
    now: int,
    outcomes: list[dict],
    *,
    cooldown_seconds: int = DEFAULT_COOLDOWN_SECONDS,
    per_day_loss_limit: int = PER_DAY_LOSS_LIMIT,
) -> dict | None:
    """Return the active cool-down suppression for `symbol`, or None.

    `outcomes` are recent outcome rows for any symbol (the caller bounds the
    query by resolved time); each row carries `symbol`, `outcome_status`,
    `signal_triggered_at`, and `resolved_at` as epoch seconds. The first
    matching rule wins; a liquidation cool-down is reported before a
    per-day loss limit because it is the longer, more specific block.
    """
    now = int(now)
    day_start = utc_day_start(now)
    symbol_outcomes = [
        row for row in outcomes or [] if str(row.get("symbol") or "") == symbol
    ]
    # An outcome resolved after `now` has not happened yet at the
    # candidate time. The historical replay appends a completed
    # position's outcome to history before its resolved_at, so an
    # overlapping position opened earlier would otherwise be
    # suppressed by a loss that was still in the future when it opened
    # (Codex review on PR #58). Only rows proven to be in the future
    # are excluded; rows without a usable resolved_at keep the
    # existing behaviour (the liquidation check already skips them).
    symbol_outcomes = [
        row
        for row in symbol_outcomes
        if not (
            isinstance(row.get("resolved_at"), int)
            and not isinstance(row.get("resolved_at"), bool)
            and int(row["resolved_at"]) > now
        )
    ]

    for row in symbol_outcomes:
        if str(row.get("outcome_status") or "") in LIQUIDATION_OUTCOME_STATUSES:
            resolved_at = row.get("resolved_at")
            if isinstance(resolved_at, int) and not isinstance(resolved_at, bool):
                until = int(resolved_at) + int(cooldown_seconds)
                if now < until:
                    return {
                        "policy_version": COOLDOWN_POLICY_VERSION,
                        "reason": "LIQUIDATION_COOLDOWN",
                        "symbol": symbol,
                        "suppressed_until": until,
                        "trigger_outcome_status": str(row.get("outcome_status")),
                        "trigger_resolved_at": int(resolved_at),
                    }

    losses_today_rows = [
        row
        for row in symbol_outcomes
        if _is_loss_row(row)
        and isinstance(row.get("signal_triggered_at"), int)
        and not isinstance(row.get("signal_triggered_at"), bool)
        and int(row["signal_triggered_at"]) >= day_start
    ]
    if len(losses_today_rows) >= per_day_loss_limit:
        trigger_row = min(
            losses_today_rows,
            key=lambda row: int(row["signal_triggered_at"]),
        )
        return {
            "policy_version": COOLDOWN_POLICY_VERSION,
            "reason": "PER_DAY_LOSS_LIMIT",
            "symbol": symbol,
            "suppressed_until": day_start + 86_400,
            "trigger_outcome_status": str(
                trigger_row.get("outcome_status")
            ),
            "losses_today": len(losses_today_rows),
        }
    return None
