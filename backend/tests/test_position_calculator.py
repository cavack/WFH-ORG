"""Post-mortem stop-cap tests for the short position calculator.

LBank USDT-perp short positions, 2026-09-14..2026-10-14: a 2% stop turned the
period to +45.41 USDT and a 3% stop to +33.27 with zero winning closes
killed, while 5% and 8% stops still lost money. The structural stop is
therefore capped at 3%, with 2% the preferred default.
"""

from __future__ import annotations

import pytest

from waterfallhunter.core.position_calculator import (
    MAX_STOP_DISTANCE_PCT,
    PREFERRED_STOP_DISTANCE_PCT,
    PositionCalculator,
)

MARKET_INFO = {
    "precision": {"price": 0.01, "amount": 0.001},
    "limits": {"cost": {"min": 1.0}},
}


def _setup(entry: float, recent_high: float | None) -> dict:
    return PositionCalculator(slippage_pct=0.05).calculate_short_position(
        entry, recent_high, mark_price=entry, market_info=MARKET_INFO
    )


def test_default_stop_without_recent_high_is_two_percent() -> None:
    assert PREFERRED_STOP_DISTANCE_PCT == 2.0
    result = _setup(100.0, None)
    assert result["status"] == "READY"
    # The stop is derived from the slippage-adjusted net entry, so assert
    # the ratio rather than an absolute price.
    assert result["stop_loss"] == pytest.approx(result["entry_price"] * 1.02, abs=0.02)


def test_distant_recent_high_is_capped_at_three_percent() -> None:
    assert MAX_STOP_DISTANCE_PCT == 3.0
    # A recent high 10% above entry would previously have widened the stop
    # to ~10%; the cap holds it at entry + 3%.
    result = _setup(100.0, 110.0)
    assert result["status"] == "READY"
    assert result["stop_loss"] == pytest.approx(result["entry_price"] * 1.03, abs=0.02)
    assert result["stop_loss"] < 103.0
    # Risk includes exit slippage and fees on top of the 3% distance.
    assert result["risk_pct"] <= 3.2


def test_recent_high_inside_the_cap_is_unchanged() -> None:
    # recent_high 101.5 -> stop 101.5 * 1.002 = 101.703, inside the cap.
    result = _setup(100.0, 101.5)
    assert result["status"] == "READY"
    assert result["stop_loss"] == 101.7
