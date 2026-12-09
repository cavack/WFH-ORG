"""Per-day and per-coin-per-day loss-cap tests (post-mortem rule).

Has's rule (2026-12-09): capital is $150; each entry deploys 25% of
CURRENT equity, compounding. The caps are percentages of current
equity: per-day 5% ($7.50 at $150) and per-coin-per-day 2% ($3.00).
Losses are attributed to the UTC day of the EXIT; a cap blocks NEW
positions for the rest of that day. It never closes an open position.
"""

from waterfallhunter.core.loss_caps import (
    COIN_DAY_LOSS_CAP_REASON,
    DAY_LOSS_CAP_REASON,
    LOSS_CAP_POLICY_VERSION,
    REFERENCE_EQUITY_USDT,
    caps_suppression_for,
    coin_day_net_pnl,
    day_net_pnl,
    reference_notional_usdt,
    sized_ledger_from_settled,
    sized_position_pnl,
)

SYMBOL = "WALUSDT"
OTHER = "PEPEUSDT"
# 2026-10-14 12:00 UTC.
NOW = 1_791_979_200
DAY_START = 1_791_936_000  # 2026-10-14 00:00 UTC.


def _closed(symbol: str, *, resolved_at: int, net_pnl: float) -> dict:
    return {"symbol": symbol, "resolved_at": resolved_at, "net_pnl": net_pnl}


def test_reference_equity_is_150_not_the_bundle_10000() -> None:
    assert REFERENCE_EQUITY_USDT == 150.0


def test_reference_notional_is_25pct_of_current_equity() -> None:
    assert reference_notional_usdt(150.0) == 37.50
    assert reference_notional_usdt(200.0) == 50.0


def test_sized_position_pnl_splits_gross_fee_net() -> None:
    gross, fee, net = sized_position_pnl(
        return_pct=-2.0, notional_usdt=37.50, fee_rate=0.001
    )
    assert gross == -0.75
    assert fee == 0.0375
    assert net == -0.7875


def test_coin_cap_triggers_at_exactly_the_cap() -> None:
    outcomes = [_closed(SYMBOL, resolved_at=DAY_START + 3_600, net_pnl=-3.00)]
    suppression = caps_suppression_for(
        SYMBOL, NOW, outcomes, equity_usdt=150.0,
    )
    assert suppression is not None
    assert suppression["reason"] == COIN_DAY_LOSS_CAP_REASON
    assert suppression["policy_version"] == LOSS_CAP_POLICY_VERSION
    assert suppression["cap_usdt"] == 3.00
    assert suppression["coin_day_loss_usdt"] == 3.00
    assert suppression["suppressed_until"] == DAY_START + 86_400


def test_below_either_cap_nothing_suppresses() -> None:
    outcomes = [_closed(SYMBOL, resolved_at=DAY_START + 3_600, net_pnl=-2.99)]
    assert (
        caps_suppression_for(SYMBOL, NOW, outcomes, equity_usdt=150.0)
        is None
    )


def test_day_cap_sums_losses_across_symbols() -> None:
    outcomes = [
        _closed(SYMBOL, resolved_at=DAY_START + 3_600, net_pnl=-2.00),
        _closed(OTHER, resolved_at=DAY_START + 7_200, net_pnl=-2.00),
        _closed("TIAUSDT", resolved_at=DAY_START + 10_800, net_pnl=-2.00),
        _closed("KASUSDT", resolved_at=DAY_START + 14_400, net_pnl=-2.00),
    ]
    # No coin lost $3, but the day lost $8.00 > $7.50 day cap.
    suppression = caps_suppression_for(
        "NEWUSDT", NOW, outcomes, equity_usdt=150.0,
    )
    assert suppression is not None
    assert suppression["reason"] == DAY_LOSS_CAP_REASON
    assert suppression["day_loss_usdt"] == 8.00
    assert suppression["cap_usdt"] == 7.50


def test_coin_cap_wins_over_day_cap() -> None:
    outcomes = [_closed(SYMBOL, resolved_at=DAY_START + 3_600, net_pnl=-8.00)]
    suppression = caps_suppression_for(
        SYMBOL, NOW, outcomes, equity_usdt=150.0,
    )
    assert suppression is not None
    assert suppression["reason"] == COIN_DAY_LOSS_CAP_REASON


def test_losses_from_a_previous_day_do_not_count() -> None:
    outcomes = [_closed(SYMBOL, resolved_at=DAY_START - 3_600, net_pnl=-50.00)]
    assert (
        caps_suppression_for(SYMBOL, NOW, outcomes, equity_usdt=150.0)
        is None
    )


def test_wins_offset_losses_within_the_day() -> None:
    outcomes = [
        _closed(SYMBOL, resolved_at=DAY_START + 3_600, net_pnl=-4.00),
        _closed(SYMBOL, resolved_at=DAY_START + 7_200, net_pnl=+5.00),
    ]
    assert day_net_pnl(outcomes, DAY_START) == 1.00
    assert coin_day_net_pnl(outcomes, SYMBOL, DAY_START) == 1.00
    assert (
        caps_suppression_for(SYMBOL, NOW, outcomes, equity_usdt=150.0)
        is None
    )


def test_cap_scales_with_current_equity() -> None:
    outcomes = [_closed(SYMBOL, resolved_at=DAY_START + 3_600, net_pnl=-5.00)]
    # $5.00 is 2.5% of $200: below the 5% day cap ($10) but above the
    # 2% coin cap ($4.00).
    suppression = caps_suppression_for(
        SYMBOL, NOW, outcomes, equity_usdt=200.0,
    )
    assert suppression is not None
    assert suppression["reason"] == COIN_DAY_LOSS_CAP_REASON
    assert suppression["cap_usdt"] == 4.00


def test_sized_ledger_walk_compounds_at_25pct() -> None:
    settled = [
        {
            "symbol": SYMBOL,
            "signal_triggered_at": DAY_START + 100,
            "resolved_at": DAY_START + 3_600,
            "details": {"postmortem_rules": {"realized_return_pct": -2.0}},
        },
        {
            "symbol": OTHER,
            "signal_triggered_at": DAY_START + 7_200,
            "resolved_at": DAY_START + 10_800,
            "details_json": (
                '{"postmortem_rules": {"realized_return_pct": 4.0}}'
            ),
        },
        {
            # Predates the field: skipped, not guessed.
            "symbol": SYMBOL,
            "signal_triggered_at": DAY_START + 11_000,
            "resolved_at": DAY_START + 12_000,
            "details": {"postmortem_rules": {}},
        },
    ]
    ledger = sized_ledger_from_settled(settled)
    assert len(ledger) == 2
    # First: notional 25% of $150 = $37.50, -2% = -$0.75.
    assert ledger[0]["net_pnl"] == -0.75
    # Second: equity at trigger is 150 - 0.75 = $149.25; notional
    # $37.3125, +4% = +$1.4925.
    assert ledger[1]["net_pnl"] == 1.4925
    assert ledger[1]["symbol"] == OTHER
