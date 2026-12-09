"""Canonical, user-facing entry decision for WaterfallHunter.

The engine is pure and intentionally separates lifecycle context from the
single actionable decision exposed to the dashboard and notifications.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from typing import Any

from waterfallhunter.core.position_calculator import (
    MAX_STOP_DISTANCE_PCT,
    PREFERRED_STOP_DISTANCE_PCT,
)
from waterfallhunter.core.strict_provider_independent import (
    FeatureAvailability,
    FeatureDependency,
    FeatureRequirement,
    coinglass_dependency,
    evaluate_provider_independence,
)


@dataclass(frozen=True, slots=True)
class EntryDecisionPolicy:
    version: str = "entry_policy_v2"
    forming_minimum: float = 55.0
    entry_ready_minimum: float = 78.0
    max_analysis_age_seconds: float = 180.0
    max_reference_age_seconds: float = 60.0
    anti_chase_hard_block_atr: float = 2.0
    maximum_spread_pct: float = 0.30
    maximum_slippage_pct: float = 0.30
    # Post-mortem stop policy (LBank USDT-perp short positions, 2026-09-14..2026-10-14):
    # a 2% stop turned the period to +45.41 USDT and a 3% stop to +33.27 with
    # zero winning closes killed, while 5% and 8% stops still lost money. The
    # structural short stop distance is therefore capped at 3%, with 2% the
    # preferred distance. A setup whose stop sits wider than the cap fails
    # closed (NO_TRADE with STOP_DISTANCE_ABOVE_POLICY_CAP) instead of
    # emitting ENTRY_READY. The values are the shared constants from
    # core.position_calculator, not copies (audit 2026-12-09).
    maximum_stop_distance_pct: float = MAX_STOP_DISTANCE_PCT
    preferred_stop_distance_pct: float = PREFERRED_STOP_DISTANCE_PCT
    # Strict Score V2 AND gate (Phase 5): when enabled, ENTRY READY also
    # requires Strict Score V2 to "show" the symbol. Default OFF.
    score_v2_gate_enabled: bool = False
    # Triggered level of Strict Score V2. Mirrors
    # MultiExchangeValidator.triggered_threshold (85); ARMED (60) alone
    # does not count as "showing".
    score_v2_triggered_threshold: float = 85.0


def _record(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}

def _finite(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _clamp(value: float, lower: float, upper: float) -> float:
    return max(lower, min(float(value), upper))


def _ramp(value: float, lower: float, upper: float, maximum: float) -> float:
    if upper <= lower:
        return 0.0
    return _clamp((value - lower) / (upper - lower), 0.0, 1.0) * maximum


def _has_number(packet: dict[str, Any], key: str) -> bool:
    return _finite(packet.get(key)) is not None


def _structure_points(metrics: dict[str, Any]) -> tuple[float, float, list[str]]:
    candles = _record(metrics.get("candle_features"))
    context = _record(candles.get("4h"))
    if context.get("valid") is not True:
        return 0.0, 0.0, ["STRUCTURE_UNAVAILABLE"]
    score = 0.0
    score += 4.0 if context.get("hype_context") is True else 0.0
    score += 4.0 if context.get("lower_high") is True else 0.0
    score += 5.0 if context.get("setup") == "FAILED_PULLBACK" else 0.0
    score += 3.0 if context.get("bearish_close") is True else 0.0
    score += 2.0 if context.get("volume_acceleration") is True else 0.0
    reasons = ["STRUCTURE_SUPPORTIVE"] if score >= 10.0 else ["STRUCTURE_WEAK"]
    return score, 20.0, reasons


def _timing_points(metrics: dict[str, Any]) -> tuple[float, float, list[str]]:
    candles = _record(metrics.get("candle_features"))
    score = 0.0
    available = 0.0
    for timeframe in ("1h", "15m", "5m"):
        context = _record(candles.get(timeframe))
        if context.get("valid") is not True:
            continue
        available += 5.0
        ready = bool(
            context.get("lower_high") is True
            and (context.get("reclaim") is True or context.get("repump") is True)
            and context.get("rsi_rollover") is True
            and context.get("bearish_close") is True
        )
        if ready:
            score += 5.0
    if available == 0:
        return 0.0, 0.0, ["TIMING_UNAVAILABLE"]
    return score, available, ["TIMING_CONFIRMED" if score >= 10.0 else "TIMING_INCOMPLETE"]


def _taker_ratio_points(taker_ratio: float | None) -> tuple[float, float]:
    if taker_ratio is None:
        return 0.0, 0.0
    if taker_ratio <= 0.8:
        score = 10.0
    elif taker_ratio <= 0.9:
        score = 8.0
    elif taker_ratio < 1.0:
        score = 6.0
    elif taker_ratio <= 1.1:
        score = 3.0
    else:
        score = 0.0
    return score, 10.0


def _flow_imbalance_points(
    sell_flow: float | None, buy_flow: float | None
) -> tuple[float, float]:
    if sell_flow is None or buy_flow is None:
        return 0.0, 0.0
    total = sell_flow + buy_flow
    score = _ramp(sell_flow / total, 0.5, 0.75, 5.0) if total > 0 else 0.0
    return score, 5.0


def _footprint_points(footprint: dict[str, Any]) -> tuple[float, float]:
    aggressive = footprint.get("aggressive_selling")
    if not isinstance(aggressive, bool):
        return 0.0, 0.0
    score = 3.0 if footprint.get("available") is True and aggressive is True else 0.0
    return score, 3.0


def _micro_approval_points(micro: dict[str, Any]) -> tuple[float, float]:
    approved = micro.get("approved")
    if not isinstance(approved, bool):
        return 0.0, 0.0
    score = 2.0 if approved is True and micro.get("spoofing_detected") is not True else 0.0
    return score, 2.0


def _order_flow_points(metrics: dict[str, Any]) -> tuple[float, float, list[str], bool]:
    micro = _record(metrics.get("microstructure"))
    derivatives = _record(metrics.get("derivatives"))
    taker_ratio = _finite(derivatives.get("taker_buy_sell_ratio"))
    sell_flow = _finite(micro.get("sell_flow_usdt"))
    buy_flow = _finite(micro.get("buy_flow_usdt"))
    point_pairs = (
        _taker_ratio_points(taker_ratio),
        _flow_imbalance_points(sell_flow, buy_flow),
        _footprint_points(_record(micro.get("footprint"))),
        _micro_approval_points(micro),
    )
    score = sum(pair[0] for pair in point_pairs)
    available = sum(pair[1] for pair in point_pairs)
    direction_ok = bool(
        (taker_ratio is not None and taker_ratio < 1.0)
        or (sell_flow is not None and buy_flow is not None and sell_flow > buy_flow)
    )
    reason = "SELL_PRESSURE_CONFIRMED" if direction_ok else "BUYERS_ACTIVE"
    return score, available, [reason], direction_ok

def _funding_points(funding: float | None) -> tuple[float, float]:
    if funding is None:
        return 0.0, 0.0
    return (min(2.0, _ramp(funding, 0.0, 0.0005, 2.0)) if funding > 0 else 0.0), 2.0


def _funding_percentile_points(value: float | None) -> tuple[float, float]:
    if value is None:
        return 0.0, 0.0
    return _ramp(value, 0.5, 0.95, 4.0), 4.0


def _oi_points(value: float | None) -> tuple[float, float]:
    if value is None:
        return 0.0, 0.0
    if value >= 0.5:
        score = 4.0
    elif value > 0:
        score = 3.0
    elif value >= -0.25:
        score = 2.0
    elif value >= -0.5:
        score = 1.0
    else:
        score = 0.0
    return score, 4.0


def _top_ratio_points(top_ratio: float | None, taker_ratio: float | None) -> tuple[float, float]:
    if top_ratio is None:
        return 0.0, 0.0
    score = _ramp(top_ratio, 1.2, 2.0, 3.0) if taker_ratio is None or taker_ratio <= 1.5 else 0.0
    return score, 3.0


def _taker_change_points(taker_change: float | None, taker_ratio: float | None) -> tuple[float, float]:
    if taker_change is None:
        return 0.0, 0.0
    score = (
        _ramp(abs(taker_change), 0.1, 0.4, 2.0)
        if taker_ratio is not None and taker_ratio < 1.0 and taker_change < 0
        else 0.0
    )
    return score, 2.0


def _derivative_reasons(
    *, funding: float | None, oi_change: float | None, top_ratio: float | None
) -> list[str]:
    reasons: list[str] = []
    if top_ratio is not None and top_ratio >= 1.5:
        reasons.append("LONG_CROWDING_PRESENT")
    if funding is not None and funding < 0:
        reasons.append("SHORT_SQUEEZE_RISK")
    if oi_change is not None and oi_change <= -0.5:
        reasons.append("OI_UNWINDING")
    return reasons


def _derivative_points(metrics: dict[str, Any]) -> tuple[float, float, list[str]]:
    derivatives = _record(metrics.get("derivatives"))
    if derivatives.get("available") is not True:
        return 0.0, 0.0, ["DERIVATIVES_UNAVAILABLE"]
    funding = _finite(derivatives.get("funding_rate"))
    funding_percentile = _finite(derivatives.get("funding_percentile"))
    oi_change = _finite(derivatives.get("oi_change_1h_pct"))
    taker_change = _finite(derivatives.get("taker_ratio_change_1h"))
    top_ratio = _finite(derivatives.get("top_trader_long_short_ratio"))
    taker_ratio = _finite(derivatives.get("taker_buy_sell_ratio"))
    point_pairs = (
        _funding_points(funding),
        _funding_percentile_points(funding_percentile),
        _oi_points(oi_change),
        _top_ratio_points(top_ratio, taker_ratio),
        _taker_change_points(taker_change, taker_ratio),
    )
    return (
        sum(pair[0] for pair in point_pairs),
        sum(pair[1] for pair in point_pairs),
        _derivative_reasons(funding=funding, oi_change=oi_change, top_ratio=top_ratio),
    )

def _execution_approval_points(micro: dict[str, Any]) -> tuple[float, float]:
    approved = micro.get("approved")
    if not isinstance(approved, bool):
        return 0.0, 0.0
    return (4.0 if approved and micro.get("spoofing_detected") is not True else 0.0), 4.0


def _execution_friction_points(value: float | None, maximum: float) -> tuple[float, float]:
    if value is None:
        return 0.0, 0.0
    if value <= 0.10:
        score = 2.0
    elif value <= maximum:
        score = 1.0
    else:
        score = 0.0
    return score, 2.0


def _execution_depth_points(bid_depth: float | None, ask_depth: float | None) -> tuple[float, float]:
    if bid_depth is None or ask_depth is None:
        return 0.0, 0.0
    return (2.0 if bid_depth > 0 and ask_depth > 0 else 0.0), 2.0


def _execution_points(metrics: dict[str, Any], policy: EntryDecisionPolicy) -> tuple[float, float, list[str], bool]:
    micro = _record(metrics.get("microstructure"))
    approved = micro.get("approved")
    spread = _finite(micro.get("spread_pct"))
    slippage = _finite(micro.get("slippage_pct"))
    bid_depth = _finite(micro.get("bid_depth_usdt"))
    ask_depth = _finite(micro.get("ask_depth_usdt"))
    point_pairs = (
        _execution_approval_points(micro),
        _execution_friction_points(spread, policy.maximum_spread_pct),
        _execution_friction_points(slippage, policy.maximum_slippage_pct),
        _execution_depth_points(bid_depth, ask_depth),
    )
    execution_ok = bool(
        approved is True
        and spread is not None
        and slippage is not None
        and spread <= policy.maximum_spread_pct
        and slippage <= policy.maximum_slippage_pct
    )
    reason = "EXECUTION_OK" if execution_ok else "EXECUTION_DEGRADED"
    return sum(pair[0] for pair in point_pairs), sum(pair[1] for pair in point_pairs), [reason], execution_ok

def _cross_exchange_points(metrics: dict[str, Any]) -> tuple[float, float, list[str], bool]:
    breakdown = _record(metrics.get("breakdown_confirmation"))
    value = breakdown.get("confirmation_exchange_15m")
    if not isinstance(value, bool):
        return 0.0, 0.0, ["CROSS_EXCHANGE_UNAVAILABLE"], False
    return (5.0 if value else 0.0), 5.0, ["CROSS_EXCHANGE_CONFIRMED" if value else "CROSS_EXCHANGE_DISAGREEMENT"], value


def _price_location_points(metrics: dict[str, Any]) -> tuple[float, float, list[str]]:
    location = _record(metrics.get("price_location"))
    below_vwap = location.get("below_vwap")
    if not isinstance(below_vwap, bool):
        return 0.0, 0.0, ["PRICE_LOCATION_UNAVAILABLE"]
    return (5.0 if below_vwap else 0.0), 5.0, ["BELOW_VWAP" if below_vwap else "ABOVE_VWAP"]


def _cascade_points(metrics: dict[str, Any]) -> tuple[float, float, list[str]]:
    cascade = _record(metrics.get("cascade_intelligence"))
    points = _finite(cascade.get("readiness_points"))
    maximum = _finite(cascade.get("maximum_available"))
    status = str(cascade.get("status") or "UNAVAILABLE")
    if points is None or maximum is None or maximum <= 0.0 or status == "UNAVAILABLE":
        return 0.0, 0.0, ["CASCADE_EVIDENCE_UNAVAILABLE"]
    available = _clamp(maximum, 0.0, 10.0)
    return _clamp(points, 0.0, available), available, [f"CASCADE_{status}"]


def _leverage_advisory(metrics: dict[str, Any]) -> dict[str, Any] | None:
    advisory = _record(metrics.get("leverage_advisory"))
    status = str(advisory.get("status") or "")
    if status not in {"AVAILABLE", "UNAVAILABLE", "NOT_RECOMMENDED"}:
        return None
    leverage = _finite(advisory.get("leverage"))
    if status == "AVAILABLE":
        if leverage is None or leverage < 3 or leverage > 5:
            return None
    else:
        leverage = None
    packet = {
        "status": status,
        "leverage": leverage,
        "policy_version": str(advisory.get("policy_version") or ""),
        "reason": advisory.get("reason") if isinstance(advisory.get("reason"), str) else None,
    }
    execution_input = advisory.get("execution_suitability_input")
    if isinstance(execution_input, dict):
        packet["execution_suitability_input"] = dict(execution_input)
    causal_input = advisory.get("causal_input")
    if isinstance(causal_input, dict):
        packet["causal_input"] = {
            key: dict(value) if isinstance(value, dict) else value
            for key, value in causal_input.items()
        }
    return packet


def project_leverage_advisory(metrics: dict[str, Any]) -> dict[str, Any] | None:
    """Return the bounded leverage advisory persisted with a canonical decision."""
    return _leverage_advisory(metrics)


def _stop_distance_pct(entry_price: float, stop_loss: float) -> float | None:
    """Structural short stop distance in percent, or None for invalid inputs.

    Shared with the historical replay: the same distance definition decides
    whether a setup breaches the post-mortem 3% stop cap.
    """
    if entry_price <= 0 or stop_loss <= entry_price:
        return None
    return (stop_loss - entry_price) / entry_price * 100.0


def _trade_plan(metrics: dict[str, Any]) -> dict[str, Any] | None:
    setup = _record(metrics.get("position_setup"))
    required = ("entry_price", "stop_loss", "take_profit_1", "take_profit_2")
    if str(setup.get("status") or "").upper().startswith("REJECTED"):
        return None
    if not all(_has_number(setup, key) for key in required):
        return None
    plan = {
        "entry_price": float(setup["entry_price"]),
        "stop_loss": float(setup["stop_loss"]),
        "take_profit_1": float(setup["take_profit_1"]),
        "take_profit_2": float(setup["take_profit_2"]),
        "take_profit_3": _finite(setup.get("take_profit_3")),
        "reward_to_risk": _finite(setup.get("reward_to_risk")),
        "leverage": _finite(metrics.get("applied_leverage")),
    }
    expires_at = setup.get("expires_at")
    if isinstance(expires_at, int) and not isinstance(expires_at, bool) and expires_at >= 0:
        plan["expires_at"] = expires_at
    return plan


def _score_v2_showing(metrics: dict[str, Any], policy: EntryDecisionPolicy) -> tuple[bool, dict[str, Any]]:
    """Return whether Strict Score V2 "shows" the symbol, plus the evidence.

    "Showing" is defined exactly as:
    - the validator's strict evaluation is valid: metrics["trade_eligible"]
      is True (all seven ScoreV2 gates pass AND the channel stage chain
      holds — see multi_exchange_validator._merge_score_v2), AND
    - the strict score is a finite number at or above the triggered
      threshold (default 85.0, mirroring
      MultiExchangeValidator.triggered_threshold). ARMED (60) alone does
      not count as showing.
    The validator writes trade_eligible/score as flat keys on the metrics
    dict; when a symbol never reached full validation (watch-prefilter
    path) both are absent and the symbol is not showing (fail-closed).
    """
    trade_eligible = metrics.get("trade_eligible") is True
    score = _finite(metrics.get("score"))
    showing = bool(
        trade_eligible
        and score is not None
        and score >= policy.score_v2_triggered_threshold
    )
    return showing, {
        "gate_enabled": bool(policy.score_v2_gate_enabled),
        "showing": showing,
        "trade_eligible": trade_eligible,
        "score": score,
        "triggered_threshold": policy.score_v2_triggered_threshold,
    }

def _anti_chase_extension(metrics: dict[str, Any]) -> float | None:
    anti = _record(metrics.get("anti_chase"))
    cross = _record(anti.get("cross_timeframe"))
    direct = _finite(cross.get("max_post_break_extension_atr"))
    if direct is not None:
        return direct
    candles = _record(metrics.get("candle_features"))
    extensions = [
        value
        for packet in candles.values()
        if isinstance(packet, dict)
        and (value := _finite(packet.get("extension_from_support_atr"))) is not None
    ]
    return max(extensions) if extensions else None


def _evidence_summary(metrics: dict[str, Any]) -> dict[str, Any]:
    derivatives = _record(metrics.get("derivatives"))
    micro = _record(metrics.get("microstructure"))
    cascade = _record(metrics.get("cascade_intelligence"))
    breakdown = _record(metrics.get("breakdown_confirmation"))
    anti = _record(metrics.get("anti_chase"))
    sell_flow = _finite(micro.get("sell_flow_usdt"))
    buy_flow = _finite(micro.get("buy_flow_usdt"))
    sell_share = None
    if sell_flow is not None and buy_flow is not None and sell_flow + buy_flow > 0:
        sell_share = 100.0 * sell_flow / (sell_flow + buy_flow)
    funding_rate = _finite(derivatives.get("funding_rate"))
    return {
        "derivatives": {
            "funding_rate": funding_rate,
            "funding_rate_pct": funding_rate * 100.0 if funding_rate is not None else None,
            "funding_percentile": _finite(derivatives.get("funding_percentile")),
            "oi_change_1h_pct": _finite(derivatives.get("oi_change_1h_pct")),
            "top_trader_long_short_ratio": _finite(derivatives.get("top_trader_long_short_ratio")),
        },
        "order_flow": {
            "taker_buy_sell_ratio": _finite(derivatives.get("taker_buy_sell_ratio")),
            "taker_ratio_change_1h": _finite(derivatives.get("taker_ratio_change_1h")),
            "sell_flow_usdt": sell_flow,
            "buy_flow_usdt": buy_flow,
            "sell_share_pct": round(sell_share, 2) if sell_share is not None else None,
        },
        "execution": {
            "spread_pct": _finite(micro.get("spread_pct")),
            "slippage_pct": _finite(micro.get("slippage_pct")),
            "bid_depth_usdt": _finite(micro.get("bid_depth_usdt")),
            "ask_depth_usdt": _finite(micro.get("ask_depth_usdt")),
        },
        "cascade": {
            "status": cascade.get("status"),
            "readiness_points": _finite(cascade.get("readiness_points")),
            "maximum_available": _finite(cascade.get("maximum_available")),
            "components": cascade.get("components") if isinstance(cascade.get("components"), dict) else {},
        },
        "cross_exchange_confirmed": breakdown.get("confirmation_exchange_15m"),
        "anti_chase_extension_atr": _anti_chase_extension(metrics),
        "deterministic_market_data_veto": {
            "blocked": _record(metrics.get("ai_advisory")).get("deterministic_veto") is True,
            "reason": _record(metrics.get("ai_advisory")).get("deterministic_reason"),
        },
    }


def _mandatory_dependency(
    name: str, *, active: bool, reason: str, reason_code: str
) -> FeatureDependency:
    """A non-derivatives dependency: unavailable evidence blocks alert grade."""
    if active:
        return FeatureDependency(
            name=name,
            requirement=FeatureRequirement.MANDATORY,
            availability=FeatureAvailability.ACTIVE,
        )
    return FeatureDependency(
        name=name,
        requirement=FeatureRequirement.MANDATORY,
        availability=FeatureAvailability.UNAVAILABLE,
        reason=reason,
        reason_code=reason_code,
    )


def provider_independence_from_metrics(metrics: dict[str, Any]) -> dict[str, Any]:
    """Evaluate STRICT_PROVIDER_INDEPENDENT_V1 over a decision's evidence facts.

    Report-only: it never changes scoring, gates, or the terminal decision —
    it makes the eligibility outcome and decision grade explicit on the
    user-facing packet so the dashboard/advisory can show the grade and the
    exact gap that produced it.

    Structure, timing, microstructure, and execution evidence are
    ``MANDATORY`` (their absence forces ``NOT_ALERT_GRADE``); CoinGlass-style
    derivatives evidence is ``OPTIONAL`` via ``coinglass_dependency`` (its
    absence degrades the grade to ``RESEARCH_ONLY`` but never blocks alert
    eligibility). Scoring components that are derived inputs rather than
    providers (order_flow, cross_exchange, price_location, cascade) remain
    visible on the same packet through ``reason_codes`` and
    ``evidence_coverage_pct``; representing them as explicit dependencies is
    tracked as follow-up work in docs/STRICT_PROVIDER_INDEPENDENT_V1.md.
    """
    candles = _record(metrics.get("candle_features"))
    micro = _record(metrics.get("microstructure"))
    derivatives = _record(metrics.get("derivatives"))

    structure_valid = _record(candles.get("4h")).get("valid") is True
    timing_valid = any(
        _record(candles.get(timeframe)).get("valid") is True
        for timeframe in ("1h", "15m", "5m")
    )
    micro_approved = isinstance(micro.get("approved"), bool)
    execution_inputs = bool(
        micro_approved
        and _finite(micro.get("spread_pct")) is not None
        and _finite(micro.get("slippage_pct")) is not None
    )
    dependencies = {
        "structure": _mandatory_dependency(
            "structure",
            active=structure_valid,
            reason="4h structure evidence unavailable",
            reason_code="STRUCTURE_UNAVAILABLE",
        ),
        "timing": _mandatory_dependency(
            "timing",
            active=timing_valid,
            reason="timing evidence unavailable",
            reason_code="TIMING_UNAVAILABLE",
        ),
        "microstructure": _mandatory_dependency(
            "microstructure",
            active=micro_approved,
            reason="microstructure approval evidence unavailable",
            reason_code="MICROSTRUCTURE_UNAVAILABLE",
        ),
        "execution": _mandatory_dependency(
            "execution",
            active=execution_inputs,
            reason="execution cost evidence unavailable",
            reason_code="EXECUTION_UNAVAILABLE",
        ),
        "coinglass_derivatives": coinglass_dependency(
            available=derivatives.get("available") is True,
            reason=str(derivatives.get("reason") or "").strip() or None,
        ),
    }
    return evaluate_provider_independence(dependencies).model_dump(mode="json")


def _terminal_transition_packet(
    previous: dict[str, Any], *, evaluated_at: int, decision: str
) -> dict[str, Any]:
    packet = dict(previous)
    for transient in (
        "event_id",
        "event_at",
        "symbol",
        "previous_decision",
        "ai_advisory",
        "event_persisted",
    ):
        packet.pop(transient, None)
    packet["evaluated_at"] = evaluated_at
    packet["decision"] = decision
    packet["hard_blocked"] = True
    return packet


def build_expired_entry_decision(
    previous_decision: dict[str, Any],
    *,
    evaluated_at: int,
) -> dict[str, Any] | None:
    """Return a durable EXPIRED transition only for an explicit plan expiry."""
    if isinstance(evaluated_at, bool) or not isinstance(evaluated_at, int) or evaluated_at < 0:
        raise ValueError("evaluated_at must be a non-negative integer")
    previous = _record(previous_decision)
    if str(previous.get("decision") or "") not in {"ENTRY_READY", "ACTIVE"}:
        return None
    plan = _record(previous.get("trade_plan"))
    expires_at = plan.get("expires_at")
    if (
        isinstance(expires_at, bool)
        or not isinstance(expires_at, int)
        or expires_at < 0
        or evaluated_at < expires_at
    ):
        return None

    packet = _terminal_transition_packet(previous, evaluated_at=evaluated_at, decision="EXPIRED")
    packet["block_reasons"] = ["TRADE_PLAN_EXPIRED"]
    packet["trade_plan"] = dict(plan)
    return packet


def build_invalidated_entry_decision(
    previous_decision: dict[str, Any],
    *,
    evaluated_at: int,
    block_reason: str,
) -> dict[str, Any] | None:
    """Return a durable INVALIDATED transition for a prior actionable decision."""
    if isinstance(evaluated_at, bool) or not isinstance(evaluated_at, int) or evaluated_at < 0:
        raise ValueError("evaluated_at must be a non-negative integer")
    reason = str(block_reason or "").strip()
    if not reason:
        raise ValueError("block_reason must be non-empty")
    previous = _record(previous_decision)
    if str(previous.get("decision") or "") not in {"ENTRY_READY", "ACTIVE"}:
        return None

    packet = _terminal_transition_packet(previous, evaluated_at=evaluated_at, decision="INVALIDATED")
    packet["block_reasons"] = [reason]
    packet["reason_codes"] = sorted(
        set([*list(packet.get("reason_codes") or []), reason])
    )
    return packet


def _initial_block_reasons(
    metrics: dict[str, Any],
    status: str,
    *,
    analysis_age_seconds: float | None,
    reference_age_seconds: float | None,
    policy: EntryDecisionPolicy,
) -> tuple[list[str], bool]:
    reasons: list[str] = []
    analysis_age = _finite(analysis_age_seconds)
    reference_age = _finite(reference_age_seconds)
    if (
        analysis_age is None
        or analysis_age < 0
        or analysis_age > policy.max_analysis_age_seconds
    ):
        reasons.append("STALE_ANALYSIS")
    if (
        reference_age is None
        or reference_age < 0
        or reference_age > policy.max_reference_age_seconds
    ):
        reasons.append("STALE_REFERENCE")
    if status == "INVALIDATED":
        reasons.append("STRUCTURE_INVALIDATED")
    if _record(metrics.get("ai_advisory")).get("deterministic_veto") is True:
        reasons.append("DETERMINISTIC_MARKET_DATA_VETO")
    extension = _anti_chase_extension(metrics)
    anti_chase_late = bool(
        extension is not None and extension >= policy.anti_chase_hard_block_atr
    )
    return reasons, anti_chase_late


def _record_component(
    components: dict[str, dict[str, float]],
    name: str,
    points: float,
    maximum: float,
) -> None:
    components[name] = {"points": round(points, 2), "maximum": maximum}


def _score_entry_components(
    metrics: dict[str, Any], policy: EntryDecisionPolicy
) -> tuple[dict[str, dict[str, float]], float, float, list[str], bool, float, bool, bool]:
    components: dict[str, dict[str, float]] = {}
    reasons: list[str] = []
    total_points = 0.0
    available_weight = 0.0

    structure, maximum, component_reasons = _structure_points(metrics)
    _record_component(components, "structure", structure, maximum)
    total_points += structure
    available_weight += maximum
    reasons.extend(component_reasons)

    timing, maximum, component_reasons = _timing_points(metrics)
    _record_component(components, "timing", timing, maximum)
    total_points += timing
    available_weight += maximum
    reasons.extend(component_reasons)

    order_flow, maximum, component_reasons, direction_ok = _order_flow_points(metrics)
    _record_component(components, "order_flow", order_flow, maximum)
    total_points += order_flow
    available_weight += maximum
    reasons.extend(component_reasons)

    derivatives, maximum, component_reasons = _derivative_points(metrics)
    _record_component(components, "derivatives", derivatives, maximum)
    total_points += derivatives
    available_weight += maximum
    reasons.extend(component_reasons)

    execution, maximum, component_reasons, execution_ok = _execution_points(metrics, policy)
    _record_component(components, "execution", execution, maximum)
    total_points += execution
    available_weight += maximum
    reasons.extend(component_reasons)

    cross, maximum, component_reasons, cross_ok = _cross_exchange_points(metrics)
    _record_component(components, "cross_exchange", cross, maximum)
    total_points += cross
    available_weight += maximum
    reasons.extend(component_reasons)

    location, maximum, component_reasons = _price_location_points(metrics)
    _record_component(components, "price_location", location, maximum)
    total_points += location
    available_weight += maximum
    reasons.extend(component_reasons)

    cascade, maximum, component_reasons = _cascade_points(metrics)
    _record_component(components, "cascade", cascade, maximum)
    total_points += cascade
    available_weight += maximum
    reasons.extend(component_reasons)
    return components, total_points, available_weight, reasons, direction_ok, timing, execution_ok, cross_ok


def _base_decision(
    *,
    block_reasons: list[str],
    anti_chase_late: bool,
    status: str,
    readiness: float,
    coverage_pct: float,
    direction_ok: bool,
    timing_ok: bool,
    execution_ok: bool,
    trade_plan_ok: bool,
    policy: EntryDecisionPolicy,
) -> str:
    if status == "EXHAUSTED":
        return "LATE"
    if block_reasons:
        if "STRUCTURE_INVALIDATED" in block_reasons:
            return "INVALIDATED"
        return "NO_TRADE"
    gates_pass = (
        readiness >= policy.entry_ready_minimum
        and coverage_pct >= 65.0
        and direction_ok and timing_ok and execution_ok and trade_plan_ok
    )
    if gates_pass:
        decision = "ACTIVE" if status == "TRIGGERED" else "ENTRY_READY"
    else:
        decision = "FORMING" if readiness >= policy.forming_minimum else "NO_TRADE"
    if anti_chase_late and decision in {"FORMING", "ENTRY_READY", "ACTIVE"}:
        return "LATE"
    return decision


def _distinct_lifecycle(
    previous_lifecycle_id: Any,
    lifecycle_id: int | None,
) -> bool:
    return bool(
        isinstance(previous_lifecycle_id, int)
        and not isinstance(previous_lifecycle_id, bool)
        and isinstance(lifecycle_id, int)
        and not isinstance(lifecycle_id, bool)
        and previous_lifecycle_id != lifecycle_id
    )


def _previous_late_origin(previous: dict[str, Any]) -> str | None:
    explicit = str(previous.get("late_origin") or "").upper()
    if explicit in {"ANTI_CHASE", "LIFECYCLE_EXHAUSTED"}:
        return explicit
    if str(previous.get("lifecycle_state") or "").upper() == "EXHAUSTED":
        return "LIFECYCLE_EXHAUSTED"
    if "ANTI_CHASE_HARD_BLOCK" in set(previous.get("block_reasons") or []):
        return "ANTI_CHASE"
    return None


def _legacy_low_readiness_late(
    previous: dict[str, Any],
    *,
    previous_state: str,
    forming_minimum: float,
) -> bool:
    previous_readiness = _finite(previous.get("entry_readiness"))
    return bool(
        previous_state == "LATE"
        and not previous.get("late_origin")
        and str(previous.get("lifecycle_state") or "").upper() != "EXHAUSTED"
        and previous_readiness is not None
        and previous_readiness < forming_minimum
        and set(previous.get("block_reasons") or []) == {"ANTI_CHASE_HARD_BLOCK"}
    )


def _trade_plan_expired(previous: dict[str, Any], evaluated_at: int) -> bool:
    previous_expiry = _record(previous.get("trade_plan")).get("expires_at")
    return bool(
        isinstance(previous_expiry, int)
        and not isinstance(previous_expiry, bool)
        and evaluated_at >= previous_expiry
    )


def _valid_entry_transition(previous_state: str, decision: str) -> bool:
    return bool(
        decision in {"LATE", "INVALIDATED", "EXPIRED"}
        or (previous_state == "ENTRY_READY" and decision in {"ENTRY_READY", "ACTIVE"})
        or (previous_state == "ACTIVE" and decision == "ACTIVE")
    )


def _current_late_origin(
    *,
    decision: str,
    lifecycle_state: str,
    anti_chase_late: bool,
) -> str | None:
    if decision != "LATE":
        return None
    if lifecycle_state == "EXHAUSTED":
        return "LIFECYCLE_EXHAUSTED"
    return "ANTI_CHASE" if anti_chase_late else None



def _retained_terminal_transition(
    previous: dict[str, Any],
    *,
    previous_state: str,
    decision: str,
    block_reasons: list[str],
    late_origin: str | None,
) -> tuple[str, list[str], str | None]:
    current_repeats_terminal = decision == previous_state
    if current_repeats_terminal:
        effective_reasons = block_reasons
    else:
        previous_reasons = previous.get("block_reasons")
        effective_reasons = (
            list(previous_reasons)
            if isinstance(previous_reasons, list)
            else block_reasons
        )

    retained_origin = None
    if previous_state == "LATE":
        if current_repeats_terminal and late_origin is not None:
            retained_origin = late_origin
        else:
            retained_origin = _previous_late_origin(previous)
    return previous_state, effective_reasons, retained_origin

def _apply_previous_transition(
    previous_decision: dict[str, Any] | None,
    *,
    evaluated_at: int,
    decision: str,
    block_reasons: list[str],
    lifecycle_id: int | None,
    forming_minimum: float,
    late_origin: str | None,
) -> tuple[str, list[str], str | None]:
    previous = _record(previous_decision)
    previous_state = str(previous.get("decision") or "")
    distinct_lifecycle = _distinct_lifecycle(previous.get("lifecycle_id"), lifecycle_id)
    recoverable_legacy_late = _legacy_low_readiness_late(
        previous,
        previous_state=previous_state,
        forming_minimum=forming_minimum,
    )
    if (
        previous_state in {"LATE", "INVALIDATED", "EXPIRED"}
        and not distinct_lifecycle
        and not recoverable_legacy_late
    ):
        return _retained_terminal_transition(
            previous,
            previous_state=previous_state,
            decision=decision,
            block_reasons=block_reasons,
            late_origin=late_origin,
        )
    if distinct_lifecycle or previous_state not in {"ENTRY_READY", "ACTIVE"}:
        return decision, block_reasons, late_origin
    if _trade_plan_expired(previous, evaluated_at):
        return "EXPIRED", ["TRADE_PLAN_EXPIRED"], None
    if _valid_entry_transition(previous_state, decision):
        return decision, block_reasons, late_origin
    return "INVALIDATED", [*block_reasons, "ENTRY_CONDITIONS_LOST"], None

def build_entry_decision(
    metrics: dict[str, Any],
    candidate_status: str,
    *,
    evaluated_at: int,
    analysis_age_seconds: float | None,
    reference_age_seconds: float | None,
    policy: EntryDecisionPolicy | None = None,
    lifecycle_id: int | None = None,
    previous_decision: dict[str, Any] | None = None,
    suppressed: bool = False,
    suppression_block_reasons: list[str] | None = None,
) -> dict[str, Any]:
    policy = policy or EntryDecisionPolicy()
    if lifecycle_id is not None and (
        isinstance(lifecycle_id, bool)
        or not isinstance(lifecycle_id, int)
        or lifecycle_id < 1
    ):
        raise ValueError("lifecycle_id must be a positive integer when provided")
    status = str(candidate_status or "WATCH").upper()
    block_reasons, anti_chase_late = _initial_block_reasons(
        metrics, status, analysis_age_seconds=analysis_age_seconds,
        reference_age_seconds=reference_age_seconds, policy=policy,
    )
    (
        components, total_points, available_weight, reasons, direction_ok, timing,
        execution_ok, cross_ok,
    ) = _score_entry_components(metrics, policy)

    execution_packet = _record(metrics.get("microstructure"))
    execution_inputs_available = bool(
        isinstance(execution_packet.get("approved"), bool)
        and _finite(execution_packet.get("spread_pct")) is not None
        and _finite(execution_packet.get("slippage_pct")) is not None
    )
    if not execution_inputs_available:
        block_reasons.append("EXECUTION_UNAVAILABLE")

    readiness = round(_clamp(total_points, 0.0, 100.0), 2)
    coverage_pct = round(_clamp(available_weight, 0.0, 100.0), 2)
    trade_plan = _trade_plan(metrics)
    trade_plan_ok = trade_plan is not None
    stop_distance_pct = None
    if trade_plan_ok:
        stop_distance_pct = _stop_distance_pct(
            float(trade_plan["entry_price"]), float(trade_plan["stop_loss"])
        )
    if not trade_plan_ok:
        reasons.append("TRADE_PLAN_UNAVAILABLE")
    elif stop_distance_pct is not None and stop_distance_pct > policy.maximum_stop_distance_pct + 1e-9:
        # Post-mortem stop cap: a setup whose structural stop sits wider
        # than 3% fails closed instead of emitting ENTRY_READY. The plan is
        # dropped from the packet so no downstream consumer can act on it.
        block_reasons.append("STOP_DISTANCE_ABOVE_POLICY_CAP")
        trade_plan = None
        trade_plan_ok = False
    elif (
        isinstance(trade_plan.get("expires_at"), int)
        and not isinstance(trade_plan.get("expires_at"), bool)
        and evaluated_at >= int(trade_plan["expires_at"])
    ):
        block_reasons.append("TRADE_PLAN_EXPIRED")
    if suppressed:
        # Per-symbol cool-down after a liquidation/loss outcome (see
        # core/symbol_cooldown.py) and per-day / per-coin-per-day loss
        # caps (see core/loss_caps.py): SIGNAL_ONLY suppression of
        # ENTRY_READY. The caller decides suppression from the outcome
        # store; this flag only carries the verdict into the decision
        # packet. The block reasons name the active suppression(s);
        # when the caller does not name them, the cool-down reason is
        # kept so existing callers behave exactly as before.
        block_reasons.extend(
            suppression_block_reasons or ["SYMBOL_COOLDOWN_ACTIVE"]
        )

    decision = _base_decision(
        block_reasons=block_reasons, anti_chase_late=anti_chase_late,
        status=status, readiness=readiness,
        coverage_pct=coverage_pct, direction_ok=direction_ok, timing_ok=timing >= 5.0,
        execution_ok=execution_ok, trade_plan_ok=trade_plan_ok, policy=policy,
    )
    score_v2_showing, score_v2_evidence = _score_v2_showing(metrics, policy)
    if (
        policy.score_v2_gate_enabled
        and decision in {"ENTRY_READY", "ACTIVE"}
        and not score_v2_showing
    ):
        # Phase 5 AND gate: V1 AND Strict Score V2. A symbol the strict
        # model does not show (invalid evaluation, or valid but below the
        # triggered threshold) fails closed to NO_TRADE. The gate can only
        # remove signals, never add them. It vetoes only the actionable
        # transition: FORMING / LATE / NO_TRADE funnel states are preserved
        # so the dashboard stays informative while the gate is on.
        decision = "NO_TRADE"
        block_reasons.append("SCORE_V2_NOT_VALID")
        reasons.append("SCORE_V2_NOT_VALID")
    if decision == "LATE" and anti_chase_late:
        block_reasons.append("ANTI_CHASE_HARD_BLOCK")
    if decision == "ACTIVE":
        previous = _record(previous_decision)
        previous_state = str(previous.get("decision") or "")
        previous_lifecycle_id = previous.get("lifecycle_id")
        lifecycle_matches = (
            previous_lifecycle_id == lifecycle_id
            if lifecycle_id is not None
            else previous_lifecycle_id is None
        )
        if previous_state not in {"ENTRY_READY", "ACTIVE"} or not lifecycle_matches:
            decision = "NO_TRADE"
            block_reasons.append("ENTRY_READY_PREDECESSOR_REQUIRED")
    if decision in {"ENTRY_READY", "ACTIVE"} and not block_reasons:
        reasons.append("ENTRY_GATES_PASS")
    late_origin = _current_late_origin(
        decision=decision, lifecycle_state=status, anti_chase_late=anti_chase_late
    )
    decision, block_reasons, late_origin = _apply_previous_transition(
        previous_decision, evaluated_at=evaluated_at, decision=decision,
        block_reasons=block_reasons, lifecycle_id=lifecycle_id,
        forming_minimum=policy.forming_minimum, late_origin=late_origin,
    )
    packet = {
        "contract_version": "entry_decision_v1",
        "policy_version": policy.version,
        "evaluated_at": int(evaluated_at),
        "decision": decision,
        "lifecycle_state": status,
        "entry_readiness": readiness,
        "evidence_coverage_pct": coverage_pct,
        "hard_blocked": bool(block_reasons),
        "block_reasons": sorted(set(block_reasons)),
        "reason_codes": sorted(set(reasons)),
        "components": components,
        "evidence_summary": _evidence_summary(metrics),
        "provider_independence": provider_independence_from_metrics(metrics),
        "score_v2": score_v2_evidence,
        "trade_plan": trade_plan,
        "stop_distance_pct": stop_distance_pct,
        "stop_distance_cap_pct": policy.maximum_stop_distance_pct,
        "policy": asdict(policy),
    }
    leverage_advisory = _leverage_advisory(metrics)
    if leverage_advisory is not None:
        packet["leverage_advisory"] = leverage_advisory
    if not execution_ok:
        rejection_reason = execution_packet.get("reason")
        if isinstance(rejection_reason, str) and rejection_reason:
            packet["execution_rejection_reason"] = rejection_reason
    if lifecycle_id is not None:
        packet["lifecycle_id"] = lifecycle_id
    if decision == "LATE" and late_origin is not None:
        packet["late_origin"] = late_origin
    return packet
