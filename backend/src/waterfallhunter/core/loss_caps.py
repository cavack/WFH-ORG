"""Per-day and per-coin-per-day loss caps (post-mortem rule).

Post-mortem evidence (LBank USDT-perp short positions, 2026-09-14..2026-10-14):
one day, 2026-10-14, lost -148.92 USDT - about 95% of the month's total
loss - and one coin, WAL, lost -165.83 USDT on that day alone, in three
liquidations. The worst single position lost -49.51 USDT. The cool-down
(one loss per coin per day + 4h after a liquidation) blocks the
revenge-re-entry *sequence*, but it does not bound how much money a day
or a coin can lose: a day of many small stopped-out positions, or one
large losing position, can still bleed past any count-based rule.

Fix: money caps against an equity reference.

Equity reference (Has's rule, 2026-12-09): capital is $150; each entry
deploys 25% of CURRENT equity, compounding - P&L updates the equity and
the next entry sizes off the new equity. The caps are therefore defined
against the $150 starting equity, as percentages of current equity at
check time:

- per-day loss cap: cumulative realized net P&L of the UTC day.
- per-coin-per-day loss cap: the same, restricted to one symbol.

This is deliberately NOT the bundle's 10,000 USDT initial equity: that
figure exists only to size executed-size plans in the Backtest Lab
bundle (`core/lbank_bundle.py::INITIAL_EQUITY`) and has no relation to
the account the caps protect. The $150 / 25% rule is the account.

Sizing interpretation, stated explicitly because the phrase admits two
readings: "deploys 25% of equity" is read as POSITION SIZE (notional) =
25% of current equity. At the 5x leverage cap the posted margin is
therefore 5% of equity per position. The alternative reading (margin =
25% of equity, notional = 125% at 5x) would scale every dollar figure
in the sized variant by exactly 5x; the percentages, the verdicts, and
the cap levels as % of equity are unchanged under it, but the dollar
totals are not. If Has meant margin, only the sizing constant changes.

Semantics (shared by both modes - the historical sized replay and the
live forward-test call this code, never a re-implementation):

- Losses are attributed to the UTC day of the EXIT (resolved_at). A
  cap blocks NEW positions for the rest of that UTC day once the day's
  realized net loss reaches the cap. It never closes an open position
  and never changes an outcome already recorded.
- P&L basis is NET realized P&L (gross price P&L minus fees) of
  positions resolved that day. Live, fees per signal are unknown, so
  the live walk counts price P&L only (documented in
  `sized_ledger_from_settled`); the replay counts export fees.
- Precedence: the per-coin cap is checked first (more specific), then
  the per-day cap.
- The cap is a percentage of CURRENT equity at check time, so it
  scales with the compounding account. Dollar figures in docs are
  quoted at the $150 starting equity.

SIGNAL_ONLY: suppression blocks ENTRY_READY in the decision packet; it
never places, cancels, or modifies an order.

Terminology: in crypto the unit is a POSITION, never a lot.
"""

from __future__ import annotations

import datetime
import json

from waterfallhunter.core.symbol_cooldown import utc_day_start

LOSS_CAP_POLICY_VERSION = "loss_caps_v1"

# Has's rule (2026-12-09): capital is $150, each entry deploys 25% of
# current equity, compounding. This is the equity reference for the caps
# and for the sized replay variant. It is NOT the bundle's 10,000 USDT
# initial equity (core/lbank_bundle.py::INITIAL_EQUITY).
REFERENCE_EQUITY_USDT = 150.0

# Each entry's notional is this fraction of current equity.
DEFAULT_DEPLOY_FRACTION = 0.25

# Headline cap levels (% of current equity). The sensitivity grid
# (scripts/run_lbank_caps.py) tests per-day 2/5/10% and per-coin 1/2%;
# 5% / 2% is the middle of the grid. At $150 starting equity: $7.50 day,
# $3.00 per coin per day. Justification from the sized data is in
# docs/backtest-two-mode-design.md §2.5.
DEFAULT_DAY_LOSS_CAP_PCT = 5.0
DEFAULT_COIN_DAY_LOSS_CAP_PCT = 2.0

DAY_LOSS_CAP_REASON = "DAY_LOSS_CAP"
COIN_DAY_LOSS_CAP_REASON = "COIN_DAY_LOSS_CAP"


def reference_notional_usdt(
    equity_usdt: float, *, deploy_fraction: float = DEFAULT_DEPLOY_FRACTION
) -> float:
    """Notional deployed for one entry at `equity_usdt` (25% by default)."""
    return float(equity_usdt) * float(deploy_fraction)


def sized_position_pnl(
    *, return_pct: float, notional_usdt: float, fee_rate: float
) -> tuple[float, float, float]:
    """(gross, fee, net) USDT for a sized position.

    `return_pct` is the price return in percent (negative for a loss);
    `fee_rate` is the fee per unit notional (export fee / executed
    notional). A liquidation at the leverage cap loses the threshold
    return; callers pass that as `return_pct`.
    """
    gross = float(notional_usdt) * float(return_pct) / 100.0
    fee = float(fee_rate) * float(notional_usdt)
    return gross, fee, gross - fee


def _day_rows(outcomes: list[dict], day_start: int) -> list[dict]:
    """Outcome rows resolved inside the UTC day starting at `day_start`."""
    day_end = int(day_start) + 86_400
    rows = []
    for row in outcomes or []:
        resolved_at = row.get("resolved_at")
        net_pnl = row.get("net_pnl")
        if (
            isinstance(resolved_at, int)
            and not isinstance(resolved_at, bool)
            and isinstance(net_pnl, (int, float))
            and not isinstance(net_pnl, bool)
            and int(day_start) <= int(resolved_at) < day_end
        ):
            rows.append(row)
    return rows


def day_net_pnl(outcomes: list[dict], day_start: int) -> float:
    """Net realized P&L of all positions resolved in the UTC day."""
    return sum(float(row["net_pnl"]) for row in _day_rows(outcomes, day_start))


def coin_day_net_pnl(outcomes: list[dict], symbol: str, day_start: int) -> float:
    """Net realized P&L of `symbol` positions resolved in the UTC day."""
    return sum(
        float(row["net_pnl"])
        for row in _day_rows(outcomes, day_start)
        if str(row.get("symbol") or "") == symbol
    )


def caps_suppression_for(
    symbol: str,
    now: int,
    outcomes: list[dict],
    *,
    day_loss_cap_pct: float = DEFAULT_DAY_LOSS_CAP_PCT,
    coin_day_loss_cap_pct: float = DEFAULT_COIN_DAY_LOSS_CAP_PCT,
    equity_usdt: float = REFERENCE_EQUITY_USDT,
) -> dict | None:
    """Return the active loss-cap suppression for `symbol`, or None.

    `outcomes` are realized positions (each with `symbol`, `resolved_at`
    epoch seconds, `net_pnl` USDT). Losses are attributed to the UTC day
    of the exit; once the day's realized net loss reaches the cap, no new
    position opens for the rest of that UTC day. The per-coin cap is
    checked first (more specific), then the per-day cap.
    """
    now = int(now)
    day_start = utc_day_start(now)
    equity = float(equity_usdt)
    day_cap_usdt = float(day_loss_cap_pct) / 100.0 * equity
    coin_cap_usdt = float(coin_day_loss_cap_pct) / 100.0 * equity
    day = datetime.datetime.fromtimestamp(day_start, tz=datetime.timezone.utc).date().isoformat()

    coin_loss = -coin_day_net_pnl(outcomes, symbol, day_start)
    if coin_loss >= coin_cap_usdt - 1e-9:
        return {
            "policy_version": LOSS_CAP_POLICY_VERSION,
            "reason": COIN_DAY_LOSS_CAP_REASON,
            "symbol": symbol,
            "trigger_day": day,
            "coin_day_loss_usdt": round(coin_loss, 6),
            "cap_usdt": round(coin_cap_usdt, 6),
            "suppressed_until": day_start + 86_400,
        }
    total_loss = -day_net_pnl(outcomes, day_start)
    if total_loss >= day_cap_usdt - 1e-9:
        return {
            "policy_version": LOSS_CAP_POLICY_VERSION,
            "reason": DAY_LOSS_CAP_REASON,
            "symbol": symbol,
            "trigger_day": day,
            "day_loss_usdt": round(total_loss, 6),
            "cap_usdt": round(day_cap_usdt, 6),
            "suppressed_until": day_start + 86_400,
        }
    return None


def sized_ledger_from_settled(
    settled: list[dict],
    *,
    initial_equity: float = REFERENCE_EQUITY_USDT,
    deploy_fraction: float = DEFAULT_DEPLOY_FRACTION,
) -> list[dict]:
    """Reconstruct the sized realized-P&L ledger from settled live outcomes.

    Each settled outcome needs `symbol`, `signal_triggered_at`,
    `resolved_at`, and `details.postmortem_rules.realized_return_pct`
    (added by the evaluator; outcomes predating the field are skipped).
    Walked in resolved order: each outcome's notional is 25% of the
    equity at its TRIGGER time (equity = initial + net P&L of outcomes
    resolved before the trigger). Net P&L is price P&L only: live
    signals carry no per-signal fee, so fees are 0 here and the live cap
    counts price losses only - a stated limitation, not a hidden one.
    Returns ledger rows {symbol, resolved_at, net_pnl} in resolved order.
    """
    ordered = sorted(
        (
            row
            for row in settled or []
            if isinstance(row.get("resolved_at"), int)
            and not isinstance(row.get("resolved_at"), bool)
            and isinstance(row.get("signal_triggered_at"), int)
            and not isinstance(row.get("signal_triggered_at"), bool)
        ),
        key=lambda row: (int(row["resolved_at"]), str(row.get("symbol") or "")),
    )
    ledger: list[dict] = []
    for row in ordered:
        # Store rows carry details_json (a JSON string); evaluator outputs
        # carry details (a dict). Accept either; a row with neither is
        # skipped like a row predating the field.
        details = row.get("details")
        if details is None and isinstance(row.get("details_json"), str):
            try:
                details = json.loads(row["details_json"])
            except (TypeError, ValueError, json.JSONDecodeError):
                details = None
        if not isinstance(details, dict):
            continue
        rules = details.get("postmortem_rules") or {}
        if not isinstance(rules, dict):
            continue
        return_pct = rules.get("realized_return_pct")
        if not isinstance(return_pct, (int, float)) or isinstance(return_pct, bool):
            continue
        triggered_at = int(row["signal_triggered_at"])
        equity_at_trigger = float(initial_equity) + sum(
            float(entry["net_pnl"])
            for entry in ledger
            if int(entry["resolved_at"]) <= triggered_at
        )
        notional = reference_notional_usdt(
            equity_at_trigger, deploy_fraction=deploy_fraction
        )
        _gross, _fee, net = sized_position_pnl(
            return_pct=float(return_pct),
            notional_usdt=notional,
            fee_rate=0.0,
        )
        ledger.append(
            {
                "symbol": str(row.get("symbol") or ""),
                "resolved_at": int(row["resolved_at"]),
                "net_pnl": net,
            }
        )
    return ledger
