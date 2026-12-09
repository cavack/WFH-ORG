"""Phase 5 — Strict Score V2 AND gate in build_entry_decision.

"Showing" is defined exactly as: the validator's strict evaluation is valid
(metrics["trade_eligible"] is True — all seven ScoreV2 gates pass AND the
channel stage chain holds) AND the strict score is a finite number at or
above the triggered threshold (default 85.0, mirroring
MultiExchangeValidator.triggered_threshold). ARMED (60) alone does not
count as showing.
"""

import pytest

from waterfallhunter.core.entry_decision import (
    EntryDecisionPolicy,
    build_entry_decision,
)


def strong_metrics() -> dict:
    return {
        "candle_features": {
            "4h": {"valid": True, "hype_context": True, "lower_high": True, "setup": "FAILED_PULLBACK", "bearish_close": True, "support_broken": False, "volume_acceleration": True},
            "1h": {"valid": True, "lower_high": True, "reclaim": True, "repump": False, "rsi_rollover": True, "bearish_close": True, "volume_acceleration": True},
            "15m": {"valid": True, "lower_high": True, "reclaim": True, "repump": False, "rsi_rollover": True, "bearish_close": True, "volume_acceleration": True},
            "5m": {"valid": True, "lower_high": True, "reclaim": True, "repump": False, "rsi_rollover": True, "bearish_close": True, "volume_acceleration": True},
        },
        "microstructure": {"approved": True, "spoofing_detected": False, "sell_flow_usdt": 180000.0, "buy_flow_usdt": 70000.0, "bid_depth_usdt": 220000.0, "ask_depth_usdt": 180000.0, "spread_pct": 0.04, "slippage_pct": 0.06, "footprint": {"available": True, "aggressive_selling": True}},
        "derivatives": {"available": True, "funding_rate": 0.0002, "funding_percentile": 0.91, "oi_change_1h_pct": 0.7, "taker_buy_sell_ratio": 0.72, "taker_ratio_change_1h": -0.35, "top_trader_long_short_ratio": 2.1},
        "breakdown_confirmation": {"confirmation_exchange_15m": True},
        "price_location": {"below_vwap": True},
        "position_setup": {"status": "READY", "entry_price": 0.1, "stop_loss": 0.103, "take_profit_1": 0.097, "take_profit_2": 0.094, "reward_to_risk": 1.8},
        "applied_leverage": 3,
    }


def decide(
    metrics: dict,
    status: str = "PRE-TRIGGER",
    *,
    policy: EntryDecisionPolicy | None = None,
    analysis_age: float = 10.0,
    reference_age: float = 3.0,
):
    return build_entry_decision(
        metrics,
        status,
        evaluated_at=1_788_000_000,
        analysis_age_seconds=analysis_age,
        reference_age_seconds=reference_age,
        policy=policy or EntryDecisionPolicy(),
    )


def gate_on_policy() -> EntryDecisionPolicy:
    return EntryDecisionPolicy(score_v2_gate_enabled=True)


def test_gate_default_off_strong_setup_stays_entry_ready() -> None:
    packet = decide(strong_metrics())
    assert packet["decision"] == "ENTRY_READY"
    assert packet["hard_blocked"] is False
    assert "SCORE_V2_NOT_VALID" not in packet["block_reasons"]
    assert "SCORE_V2_NOT_VALID" not in packet["reason_codes"]
    assert packet["score_v2"]["gate_enabled"] is False
    assert packet["score_v2"]["showing"] is False
    assert packet["score_v2"]["triggered_threshold"] == 85.0
    assert packet["policy"]["score_v2_gate_enabled"] is False


def test_gate_on_blocks_when_score_v2_absent() -> None:
    packet = decide(strong_metrics(), policy=gate_on_policy())
    assert packet["decision"] == "NO_TRADE"
    assert packet["hard_blocked"] is True
    assert "SCORE_V2_NOT_VALID" in packet["block_reasons"]
    assert "SCORE_V2_NOT_VALID" in packet["reason_codes"]
    assert packet["score_v2"]["gate_enabled"] is True
    assert packet["score_v2"]["showing"] is False
    assert packet["score_v2"]["trade_eligible"] is False
    assert packet["score_v2"]["score"] is None


def test_gate_on_blocks_when_trade_not_eligible_even_with_high_score() -> None:
    metrics = strong_metrics()
    metrics["trade_eligible"] = False
    metrics["score"] = 92.0
    packet = decide(metrics, policy=gate_on_policy())
    assert packet["decision"] == "NO_TRADE"
    assert "SCORE_V2_NOT_VALID" in packet["block_reasons"]
    assert packet["score_v2"]["showing"] is False


def test_gate_on_blocks_when_score_below_triggered_threshold() -> None:
    metrics = strong_metrics()
    metrics["trade_eligible"] = True
    metrics["score"] = 84.99
    packet = decide(metrics, policy=gate_on_policy())
    assert packet["decision"] == "NO_TRADE"
    assert "SCORE_V2_NOT_VALID" in packet["block_reasons"]
    assert packet["score_v2"]["showing"] is False


def test_gate_on_passes_when_score_at_triggered_threshold() -> None:
    metrics = strong_metrics()
    metrics["trade_eligible"] = True
    metrics["score"] = 85.0
    packet = decide(metrics, policy=gate_on_policy())
    assert packet["decision"] == "ENTRY_READY"
    assert packet["hard_blocked"] is False
    assert "SCORE_V2_NOT_VALID" not in packet["block_reasons"]
    assert packet["score_v2"]["showing"] is True
    assert packet["score_v2"]["score"] == 85.0


def test_gate_on_passes_when_score_above_triggered_threshold() -> None:
    metrics = strong_metrics()
    metrics["trade_eligible"] = True
    metrics["score"] = 92.5
    packet = decide(metrics, policy=gate_on_policy())
    assert packet["decision"] == "ENTRY_READY"
    assert packet["score_v2"]["showing"] is True


def test_gate_on_blocks_when_score_missing_but_eligible() -> None:
    metrics = strong_metrics()
    metrics["trade_eligible"] = True
    metrics["score"] = None
    packet = decide(metrics, policy=gate_on_policy())
    assert packet["decision"] == "NO_TRADE"
    assert "SCORE_V2_NOT_VALID" in packet["block_reasons"]


def test_gate_does_not_mask_other_block_reasons() -> None:
    metrics = strong_metrics()
    metrics["trade_eligible"] = True
    metrics["score"] = 90.0
    packet = decide(metrics, policy=gate_on_policy(), analysis_age=181.0)
    assert packet["decision"] == "NO_TRADE"
    assert "STALE_ANALYSIS" in packet["block_reasons"]
    assert "SCORE_V2_NOT_VALID" not in packet["block_reasons"]


def test_gate_preserves_forming_state() -> None:
    metrics = strong_metrics()
    metrics["breakdown_confirmation"] = {}
    metrics["derivatives"]["funding_percentile"] = 0.55
    metrics["derivatives"]["oi_change_1h_pct"] = -0.1
    metrics["candle_features"]["5m"]["rsi_rollover"] = False
    packet = decide(metrics, policy=gate_on_policy())
    assert packet["decision"] == "FORMING"
    assert "SCORE_V2_NOT_VALID" not in packet["block_reasons"]


def test_gate_preserves_late_state() -> None:
    metrics = strong_metrics()
    metrics["anti_chase"] = {
        "available": True,
        "cross_timeframe": {"max_post_break_extension_atr": 1.35},
    }
    packet = decide(metrics, status="TRIGGERED", policy=gate_on_policy())
    assert packet["decision"] == "LATE"
    assert "ANTI_CHASE_HARD_BLOCK" in packet["block_reasons"]
    assert "SCORE_V2_NOT_VALID" not in packet["block_reasons"]


def test_gate_vetoes_active_transition_when_not_showing() -> None:
    previous = decide(strong_metrics(), status="PRE-TRIGGER")
    assert previous["decision"] == "ENTRY_READY"
    packet = build_entry_decision(
        strong_metrics(),
        "TRIGGERED",
        evaluated_at=1_788_000_001,
        analysis_age_seconds=10.0,
        reference_age_seconds=3.0,
        policy=gate_on_policy(),
        previous_decision=previous,
    )
    # A live ENTRY READY that loses its conditions becomes INVALIDATED
    # (same as the trade-plan-disappears case), with the gate named.
    assert packet["decision"] == "INVALIDATED"
    assert "SCORE_V2_NOT_VALID" in packet["block_reasons"]
    assert "ENTRY_CONDITIONS_LOST" in packet["block_reasons"]


def test_gate_allows_active_transition_when_showing() -> None:
    previous = decide(strong_metrics(), status="PRE-TRIGGER")
    assert previous["decision"] == "ENTRY_READY"
    metrics = strong_metrics()
    metrics["trade_eligible"] = True
    metrics["score"] = 91.0
    packet = build_entry_decision(
        metrics,
        "TRIGGERED",
        evaluated_at=1_788_000_001,
        analysis_age_seconds=10.0,
        reference_age_seconds=3.0,
        policy=gate_on_policy(),
        previous_decision=previous,
    )
    assert packet["decision"] == "ACTIVE"
    assert "SCORE_V2_NOT_VALID" not in packet["block_reasons"]
