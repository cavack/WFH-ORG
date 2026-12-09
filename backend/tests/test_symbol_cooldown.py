"""Per-symbol cool-down tests (post-mortem rule).

LBank USDT-perp short positions, 2026-09-14..2026-10-14: WAL was
liquidated at 19:31, re-opened at 19:34, liquidated at 20:40, re-opened
again, and liquidated at 23:01. The scanner only blocked a concurrent
position on the same symbol; once a position closed, re-entry was
immediate. The fix is one loss per coin per day plus a cool-down after a
liquidation.
"""

from waterfallhunter.core.symbol_cooldown import (
    COOLDOWN_POLICY_VERSION,
    DEFAULT_COOLDOWN_SECONDS,
    suppression_for,
    utc_day_start,
)

SYMBOL = "WAL/USDT:USDT"
# 2026-10-14 12:00 UTC.
NOW = 1_791_979_200


def _outcome(status: str, *, triggered_at: int, resolved_at: int, symbol: str = SYMBOL, **extra) -> dict:
    row = {
        "symbol": symbol,
        "outcome_status": status,
        "signal_triggered_at": triggered_at,
        "resolved_at": resolved_at,
    }
    row.update(extra)
    return row


def test_per_day_loss_limit_suppresses_until_utc_midnight() -> None:
    suppression = suppression_for(
        SYMBOL,
        NOW,
        [_outcome("STOP_FIRST", triggered_at=NOW - 3_600, resolved_at=NOW - 3_500)],
    )

    assert suppression is not None
    assert suppression["reason"] == "PER_DAY_LOSS_LIMIT"
    assert suppression["policy_version"] == COOLDOWN_POLICY_VERSION
    assert suppression["suppressed_until"] == utc_day_start(NOW) + 86_400


def test_loss_from_a_previous_day_does_not_suppress() -> None:
    suppression = suppression_for(
        SYMBOL,
        NOW,
        [_outcome("STOP_FIRST", triggered_at=NOW - 86_400, resolved_at=NOW - 86_300)],
    )

    assert suppression is None


def test_loss_on_another_symbol_does_not_suppress() -> None:
    suppression = suppression_for(
        SYMBOL,
        NOW,
        [_outcome("STOP_FIRST", triggered_at=NOW - 3_600, resolved_at=NOW - 3_500, symbol="TIA/USDT:USDT")],
    )

    assert suppression is None


def test_tp1_then_stop_is_not_a_loss_for_the_day_rule() -> None:
    suppression = suppression_for(
        SYMBOL,
        NOW,
        [_outcome("TP1_THEN_STOP", triggered_at=NOW - 3_600, resolved_at=NOW - 3_500)],
    )

    assert suppression is None


def test_liquidation_cooldown_blocks_for_four_hours() -> None:
    assert DEFAULT_COOLDOWN_SECONDS == 4 * 3_600
    suppression = suppression_for(
        SYMBOL,
        NOW,
        [_outcome("LIQUIDATION", triggered_at=NOW - 3_600, resolved_at=NOW - 3_600)],
    )

    assert suppression is not None
    assert suppression["reason"] == "LIQUIDATION_COOLDOWN"
    assert suppression["suppressed_until"] == NOW - 3_600 + DEFAULT_COOLDOWN_SECONDS


def test_liquidation_cooldown_expires_but_per_day_loss_limit_holds() -> None:
    # Decision 2026-12-09 (F4b): a liquidation also counts as a loss for
    # the per-day rule. Five hours after the liquidation the 4h
    # cool-down has expired, but the symbol stays blocked for the rest
    # of the UTC day on the per-day loss limit.
    suppression = suppression_for(
        SYMBOL,
        NOW,
        [_outcome("LIQUIDATION", triggered_at=NOW - 5 * 3_600, resolved_at=NOW - 5 * 3_600)],
    )

    assert suppression is not None
    assert suppression["reason"] == "PER_DAY_LOSS_LIMIT"
    assert suppression["trigger_outcome_status"] == "LIQUIDATION"
    assert suppression["suppressed_until"] == utc_day_start(NOW) + 86_400


def test_liquidation_from_a_previous_day_does_not_suppress() -> None:
    suppression = suppression_for(
        SYMBOL,
        NOW,
        [_outcome("LIQUIDATION", triggered_at=NOW - 86_400, resolved_at=NOW - 86_300)],
    )

    assert suppression is None


def test_liquidation_cooldown_wins_over_per_day_limit() -> None:
    suppression = suppression_for(
        SYMBOL,
        NOW,
        [
            _outcome("STOP_FIRST", triggered_at=NOW - 3_600, resolved_at=NOW - 3_500),
            _outcome("LIQUIDATION", triggered_at=NOW - 1_800, resolved_at=NOW - 1_800),
        ],
    )

    assert suppression is not None
    assert suppression["reason"] == "LIQUIDATION_COOLDOWN"


def test_future_resolved_stop_does_not_suppress() -> None:
    # Codex review on PR #58: the replay appends a completed
    # position's outcome to history before its resolved_at, so an
    # overlapping position opened earlier would be suppressed by a
    # loss that had not happened yet. Outcomes resolved after the
    # candidate time are not visible to the cool-down.
    suppression = suppression_for(
        SYMBOL,
        NOW,
        [_outcome("STOP_FIRST", triggered_at=NOW - 3_600, resolved_at=NOW + 3_600)],
    )

    assert suppression is None


def test_future_resolved_liquidation_does_not_suppress() -> None:
    suppression = suppression_for(
        SYMBOL,
        NOW,
        [_outcome("LIQUIDATION", triggered_at=NOW - 3_600, resolved_at=NOW + 3_600)],
    )

    assert suppression is None


def test_wal_october_14_revenge_sequence_would_be_blocked() -> None:
    # Liquidated 19:31, re-opened 19:34, liquidated 20:40, re-opened,
    # liquidated 23:01 (UTC times on 2026-10-14). After the first
    # liquidation, the 4h cool-down covers every later re-entry that
    # evening, and the per-day rule covers the rest of the day.
    first_liquidation = 1_792_006_260  # 2026-10-14 19:31 UTC
    outcomes = [_outcome("LIQUIDATION", triggered_at=first_liquidation, resolved_at=first_liquidation)]
    for reentry in (
        first_liquidation + 3 * 60,  # 19:34
        first_liquidation + 69 * 60,  # 20:40
        first_liquidation + 3 * 3_600 + 30 * 60,  # 23:01
    ):
        assert suppression_for(SYMBOL, reentry, outcomes) is not None


def test_losing_time_stop_consumes_the_day_loss_budget() -> None:
    # Codex review on PR #58: a TIME_STOP that exits above entry is a
    # loss (the scan exits at the last bar's close), so it consumes the
    # per-day loss budget. The replay history carries its pnl.
    suppression = suppression_for(
        SYMBOL,
        NOW,
        [
            _outcome(
                "TIME_STOP",
                triggered_at=NOW - 3_600,
                resolved_at=NOW - 3_500,
                pnl=-1.25,
            )
        ],
    )

    assert suppression is not None
    assert suppression["reason"] == "PER_DAY_LOSS_LIMIT"
    assert suppression["trigger_outcome_status"] == "TIME_STOP"


def test_losing_tp1_only_time_stop_consumes_the_day_loss_budget() -> None:
    suppression = suppression_for(
        SYMBOL,
        NOW,
        [
            _outcome(
                "TP1_ONLY_TIME_STOP",
                triggered_at=NOW - 3_600,
                resolved_at=NOW - 3_500,
                pnl=-0.40,
            )
        ],
    )

    assert suppression is not None
    assert suppression["reason"] == "PER_DAY_LOSS_LIMIT"


def test_winning_time_stop_does_not_consume_the_day_loss_budget() -> None:
    suppression = suppression_for(
        SYMBOL,
        NOW,
        [
            _outcome(
                "TIME_STOP",
                triggered_at=NOW - 3_600,
                resolved_at=NOW - 3_500,
                pnl=+0.75,
            )
        ],
    )

    assert suppression is None


def test_time_stop_without_a_return_does_not_consume_the_day_loss_budget() -> None:
    # Rows predating the return field keep the old behaviour: an
    # unprovable time stop is not counted as a loss.
    suppression = suppression_for(
        SYMBOL,
        NOW,
        [_outcome("TIME_STOP", triggered_at=NOW - 3_600, resolved_at=NOW - 3_500)],
    )

    assert suppression is None


def test_losing_time_stop_counts_by_realized_return_pct() -> None:
    # The live store carries realized_return_pct (percent), not pnl.
    suppression = suppression_for(
        SYMBOL,
        NOW,
        [
            _outcome(
                "TIME_STOP",
                triggered_at=NOW - 3_600,
                resolved_at=NOW - 3_500,
                realized_return_pct=-0.5,
            )
        ],
    )

    assert suppression is not None
    assert suppression["reason"] == "PER_DAY_LOSS_LIMIT"
