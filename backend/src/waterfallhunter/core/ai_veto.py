import asyncio
import json
import logging
import math
import re
from typing import Any, Dict, Tuple

import httpx

from waterfallhunter.config import settings

logger = logging.getLogger("WaterfallHunter.AIVeto")

CANONICAL_ADVISORY_TIMEOUT_SECONDS = 8
CANONICAL_ADVISORY_DELIVERY_GRACE_SECONDS = CANONICAL_ADVISORY_TIMEOUT_SECONDS + 2


class AIVetoEngine:
    """Deterministic veto plus optional AI advisory (Gemini or local Ollama).

    Deterministic market-data checks may participate in the critical decision
    path. AI output is observational only and must not be required before
    signal persistence. The local Ollama model is a fallback advisory
    provider, not a decision input: it can fill the advisory slot when no
    Gemini key is configured, and it never changes a decision.
    """

    def __init__(self, *args, **kwargs):
        self.api_key = settings.gemini_api_key
        self.model = settings.gemini_model
        self.ai_provider = settings.ai_provider
        self.ollama_base_url = settings.ollama_base_url
        self.ollama_model = settings.ollama_model
        self.max_bid_ask_ratio = 3.0

        if self.ai_provider == "gemini" and not self.api_key:
            logger.warning(
                "GEMINI_API_KEY is missing. AI advisory will be bypassed; "
                "deterministic logic will continue."
            )

    def _resolve_provider(self) -> str:
        """Return the advisory provider for the current configuration.

        "gemini" forces Gemini, "ollama" forces the local Ollama model, and
        "auto" (default) prefers Gemini when a key is set and otherwise uses
        Ollama. An unrecognized value is treated as "auto".
        """
        provider = str(self.ai_provider or "auto").strip().lower()
        if provider == "gemini":
            return "gemini"
        if provider == "ollama":
            return "ollama"
        if provider != "auto":
            logger.warning(
                "Unknown AI_PROVIDER %r; treating it as 'auto'.",
                self.ai_provider,
            )
        return "gemini" if self.api_key else "ollama"

    @staticmethod
    def _unavailable_advisory(reason: str) -> Dict[str, Any]:
        return {
            "advice": "UNAVAILABLE",
            "confidence": 0,
            "reasoning": reason,
            "provider": "none",
        }

    @classmethod
    def _validated_advisory_opinion(cls, opinion: Dict[str, Any]) -> Dict[str, Any]:
        provider = str(opinion.get("provider") or "none")
        if provider not in {"gemini", "ollama"}:
            return opinion
        advice = opinion.get("advice")
        confidence = opinion.get("confidence")
        reasoning = opinion.get("reasoning")
        valid_confidence = (
            isinstance(confidence, (int, float))
            and not isinstance(confidence, bool)
            and math.isfinite(float(confidence))
            and 0.0 <= float(confidence) <= 100.0
        )
        if advice not in {"SHORT", "NEUTRAL", "AVOID"} or not valid_confidence:
            return cls._unavailable_advisory(f"Invalid {provider} advisory payload.")
        if not isinstance(reasoning, str) or not reasoning.strip():
            return cls._unavailable_advisory(f"Invalid {provider} advisory payload.")
        normalized_confidence = float(confidence)
        return {
            "advice": str(advice),
            "confidence": int(normalized_confidence) if normalized_confidence.is_integer() else normalized_confidence,
            "reasoning": reasoning.strip(),
            "provider": provider,
        }

    @staticmethod
    def _canonical_prompt(symbol: str, metrics: Dict[str, Any], decision: Dict[str, Any]) -> str:
        derivatives = metrics.get("derivatives") if isinstance(metrics.get("derivatives"), dict) else {}
        micro = metrics.get("microstructure") if isinstance(metrics.get("microstructure"), dict) else {}
        cascade = metrics.get("cascade_intelligence") if isinstance(metrics.get("cascade_intelligence"), dict) else {}
        breakdown = metrics.get("breakdown_confirmation") if isinstance(metrics.get("breakdown_confirmation"), dict) else {}
        return (
            "You are a crypto waterfall SHORT advisory model. You are advisory only and must not change the deterministic decision.\n"
            f"Symbol: {symbol}\n"
            f"Canonical decision: {decision.get('decision')}\n"
            f"Entry readiness: {decision.get('entry_readiness')}\n"
            f"Open interest 1h: {derivatives.get('oi_change_1h_pct')}%\n"
            f"Funding: {derivatives.get('funding_rate')}\n"
            f"Funding percentile: {derivatives.get('funding_percentile')}\n"
            f"Taker buy/sell: {derivatives.get('taker_buy_sell_ratio')}\n"
            f"Top trader long/short: {derivatives.get('top_trader_long_short_ratio')}\n"
            f"Sell flow: {micro.get('sell_flow_usdt')} USD\n"
            f"Buy flow: {micro.get('buy_flow_usdt')} USD\n"
            f"Spread: {micro.get('spread_pct')}%\n"
            f"Slippage: {micro.get('slippage_pct')}%\n"
            f"Cascade: {cascade.get('status')} {cascade.get('readiness_points')}/10\n"
            f"Cross-exchange: {breakdown.get('confirmation_exchange_15m')}\n"
            "Return strict JSON: {\"advice\":\"SHORT|NEUTRAL|AVOID\",\"confidence\":0-100,\"reasoning\":\"brief evidence-based reason\"}."
        )

    async def _request_canonical_advisory(self, prompt: str) -> Dict[str, Any]:
        """Route the canonical advisory to the resolved provider.

        Gemini is used when a key is configured (or forced); otherwise the
        local Ollama model is tried. A provider failure returns the
        unavailable advisory instead of raising, so the decision is never
        blocked by the advisory.
        """
        if self._resolve_provider() == "ollama":
            return await self._request_ollama_advisory(prompt)
        return await self._request_gemini_canonical_advisory(prompt)

    async def _request_gemini_canonical_advisory(self, prompt: str) -> Dict[str, Any]:
        if not self.api_key:
            return self._unavailable_advisory("Missing Gemini API key.")
        url = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"{self.model}:generateContent"
        )
        headers = {"Content-Type": "application/json", "x-goog-api-key": self.api_key}
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.1, "response_mime_type": "application/json"},
        }
        async with httpx.AsyncClient(timeout=12.0) as client:
            response = await client.post(url, json=payload, headers=headers)
        if response.status_code != 200:
            return self._unavailable_advisory(f"Gemini API HTTP error {response.status_code}.")
        data = response.json()
        text = data["candidates"][0]["content"]["parts"][0]["text"]
        text = re.sub(r"^```json", "", text).strip()
        text = re.sub(r"```$", "", text).strip()
        parsed = json.loads(text)
        return {
            "advice": str(parsed.get("advice", "UNKNOWN")),
            "confidence": int(parsed.get("confidence", 0)),
            "reasoning": str(parsed.get("reasoning", "No reasoning provided.")),
            "provider": "gemini",
        }

    async def _request_ollama_advisory(self, prompt: str) -> Dict[str, Any]:
        """Ask the local Ollama model for the same advisory JSON as Gemini.

        Uses the OpenAI-compatible chat-completions endpoint with a JSON
        response format. Any failure (connection, timeout, non-200 status, or
        an unparseable payload) returns the unavailable advisory; the caller
        validates the shape before it can reach the dashboard.
        """
        url = f"{str(self.ollama_base_url).rstrip('/')}/v1/chat/completions"
        payload = {
            "model": self.ollama_model,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.1,
            "response_format": {"type": "json_object"},
        }
        try:
            async with httpx.AsyncClient(timeout=12.0) as client:
                response = await client.post(url, json=payload)
        except Exception as exc:
            return self._unavailable_advisory(
                f"Ollama unavailable ({type(exc).__name__})."
            )
        if response.status_code != 200:
            return self._unavailable_advisory(
                f"Ollama API HTTP error {response.status_code}."
            )
        try:
            data = response.json()
            text = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError, ValueError):
            return self._unavailable_advisory("Invalid Ollama advisory payload.")
        text = re.sub(r"^```json", "", str(text)).strip()
        text = re.sub(r"```$", "", text).strip()
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            return self._unavailable_advisory("Invalid Ollama advisory payload.")
        if not isinstance(parsed, dict):
            return self._unavailable_advisory("Invalid Ollama advisory payload.")
        return {
            "advice": str(parsed.get("advice", "UNKNOWN")),
            "confidence": parsed.get("confidence", 0),
            "reasoning": str(parsed.get("reasoning", "No reasoning provided.")),
            "provider": "ollama",
        }

    async def advisory_for_decision(
        self, symbol: str, metrics: Dict[str, Any], decision: Dict[str, Any]
    ) -> Dict[str, Any]:
        prompt = self._canonical_prompt(symbol, metrics, decision)
        try:
            opinion = await asyncio.wait_for(
                self._request_canonical_advisory(prompt),
                timeout=CANONICAL_ADVISORY_TIMEOUT_SECONDS,
            )
            opinion = self._validated_advisory_opinion(opinion)
        except Exception as exc:
            logger.warning("Canonical AI advisory unavailable for %s: %s", symbol, type(exc).__name__)
            provider_label = (
                "Gemini" if self._resolve_provider() == "gemini" else "Ollama"
            )
            opinion = self._unavailable_advisory(
                f"{provider_label} unavailable ({type(exc).__name__})."
            )
        provider = opinion.get("provider", "none")
        return {
            "observational_only": True,
            "decision_mutated": False,
            "ai_advice": opinion.get("advice", "UNAVAILABLE"),
            "ai_confidence": opinion.get("confidence", 0),
            "ai_reasoning": opinion.get("reasoning", "No advisory available"),
            "ai_provider": provider,
            "ai_model": (
                self.model
                if provider == "gemini"
                else self.ollama_model
                if provider == "ollama"
                else "none"
            ),
            "ai_status": "AVAILABLE" if provider in {"gemini", "ollama"} else "UNAVAILABLE",
        }

    @staticmethod
    def _orderbook_prompt(symbol: str, orderbook: Dict, ticker: Dict) -> str:
        """Shared orderbook/ticker prompt for the observational advisory."""
        bids = orderbook.get("bids", [])[:10]
        asks = orderbook.get("asks", [])[:10]
        bid_vol = sum(row[1] for row in bids) if bids else 0
        ask_vol = sum(row[1] for row in asks) if asks else 0
        last_price = ticker.get("last", 0)
        return f"""
            You are an elite quantitative crypto trading AI. Analyze {symbol} for a SHORT position.
            Real-time Market Data:
            - Last Price: {last_price}
            - Top 10 Bids Volume: {bid_vol}
            - Top 10 Asks Volume: {ask_vol}

            Respond strictly in JSON format without any markdown wrappers.
            You MUST return exactly this structure:
            {{"advice": "SHORT" or "NEUTRAL" or "AVOID", "confidence": <number 0-100>, "reasoning": "<short precise explanation>"}}
            """

    async def _get_ollama_opinion(
        self,
        symbol: str,
        orderbook: Dict,
        ticker: Dict,
    ) -> Dict[str, Any]:
        prompt = self._orderbook_prompt(symbol, orderbook, ticker)
        return await self._request_ollama_advisory(prompt)

    async def _get_gemini_opinion(
        self,
        symbol: str,
        orderbook: Dict,
        ticker: Dict,
    ) -> Dict[str, Any]:
        if not self.api_key:
            return self._unavailable_advisory("Missing Gemini API key.")

        try:
            prompt = self._orderbook_prompt(symbol, orderbook, ticker)

            url = (
                "https://generativelanguage.googleapis.com/v1beta/models/"
                f"{self.model}:generateContent"
            )
            headers = {
                "Content-Type": "application/json",
                "x-goog-api-key": self.api_key,
            }
            payload = {
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {
                    "temperature": 0.1,
                    "response_mime_type": "application/json",
                },
            }

            async with httpx.AsyncClient() as client:
                response = await client.post(
                    url,
                    json=payload,
                    headers=headers,
                    timeout=15.0,
                )

            if response.status_code != 200:
                logger.error(
                    "Gemini API error for model %s (HTTP %s): %s",
                    self.model,
                    response.status_code,
                    response.text,
                )
                if response.status_code == 404:
                    reason = (
                        f"Gemini model '{self.model}' is unavailable to the "
                        "configured API project."
                    )
                else:
                    reason = f"Gemini API HTTP error {response.status_code}."
                return self._unavailable_advisory(reason)

            data = response.json()
            result_text = data["candidates"][0]["content"]["parts"][0]["text"]
            result_text = re.sub(r"^```json", "", result_text).strip()
            result_text = re.sub(r"```$", "", result_text).strip()
            parsed = json.loads(result_text)

            return {
                "advice": parsed.get("advice", "UNKNOWN"),
                "confidence": int(parsed.get("confidence", 0)),
                "reasoning": parsed.get("reasoning", "No reasoning provided."),
                "provider": "gemini",
            }
        except Exception as exc:
            logger.error("Gemini request failed: %s", exc)
            return self._unavailable_advisory(
                f"Gemini unavailable ({type(exc).__name__})."
            )

    def evaluate_deterministic(
        self,
        symbol: str,
        orderbook: Dict,
        ticker: Dict,
    ) -> Tuple[bool, Dict[str, Any]]:
        """Return provider-free veto state plus observational-AI placeholder."""

        if not orderbook or not ticker:
            logger.warning("HARD VETO [%s]: Missing real market data.", symbol)
            return True, {
                "deterministic_veto": True,
                "deterministic_reason": "Missing real data",
                "ai_advice": "ERROR",
                "ai_confidence": 0,
                "ai_reasoning": "Insufficient data",
                "ai_provider": "none",
                "ai_observational_only": True,
                "ai_decision_critical": False,
            }

        bids = orderbook.get("bids", [])[:10]
        asks = orderbook.get("asks", [])[:10]
        bid_vol = sum(row[1] for row in bids) if bids else 0
        ask_vol = sum(row[1] for row in asks) if asks else 0

        deterministic_veto = False
        veto_reason = "Approved by Deterministic Math"

        if ask_vol == 0:
            deterministic_veto = True
            veto_reason = "No Ask liquidity available."
        elif (bid_vol / ask_vol) > self.max_bid_ask_ratio:
            deterministic_veto = True
            veto_reason = (
                f"Bid wall is {(bid_vol / ask_vol):.1f}x larger than Ask wall. "
                "Long squeeze risk."
            )

        if deterministic_veto:
            logger.warning("HARD VETO APPLIED for %s: %s", symbol, veto_reason)

        provider = self._resolve_provider()
        if provider == "gemini":
            ai_advice = "PENDING"
            ai_reasoning = (
                "Gemini advisory runs asynchronously after immutable trigger "
                "persistence and is not decision-critical."
            )
        elif provider == "ollama":
            ai_advice = "PENDING"
            ai_reasoning = (
                "Ollama advisory runs asynchronously after immutable trigger "
                "persistence and is not decision-critical."
            )
        else:
            ai_advice = "UNAVAILABLE"
            ai_reasoning = "No AI advisory provider is configured."

        return deterministic_veto, {
            "deterministic_veto": deterministic_veto,
            "deterministic_reason": veto_reason,
            "ai_advice": ai_advice,
            "ai_confidence": 0,
            "ai_reasoning": ai_reasoning,
            "ai_provider": "none",
            "ai_observational_only": True,
            "ai_decision_critical": False,
        }

    async def get_observational_advisory(
        self,
        symbol: str,
        orderbook: Dict,
        ticker: Dict,
    ) -> Dict[str, Any]:
        """Fetch optional AI output without granting it veto authority."""

        if self._resolve_provider() == "ollama":
            opinion = self._validated_advisory_opinion(
                await self._get_ollama_opinion(symbol, orderbook, ticker)
            )
        else:
            opinion = self._validated_advisory_opinion(
                await self._get_gemini_opinion(symbol, orderbook, ticker)
            )
        advisory = {
            "ai_advice": opinion.get("advice", "UNKNOWN"),
            "ai_confidence": opinion.get("confidence", 0),
            "ai_reasoning": opinion.get("reasoning", "None"),
            "ai_provider": opinion.get("provider", "none"),
            "ai_observational_only": True,
            "ai_decision_critical": False,
        }
        logger.info(
            "%s Advisory [%s]: %s (Conf: %s%%) | Reason: %s",
            str(opinion.get("provider", "none")).capitalize(),
            symbol,
            advisory["ai_advice"],
            advisory["ai_confidence"],
            advisory["ai_reasoning"],
        )
        return advisory

    async def evaluate_symbol(
        self,
        symbol: str,
        orderbook: Dict,
        ticker: Dict,
    ) -> Tuple[bool, Dict[str, Any]]:
        """Compatibility API for non-critical callers that want full advisory."""

        deterministic_veto, advisory_data = self.evaluate_deterministic(
            symbol,
            orderbook,
            ticker,
        )
        if not orderbook or not ticker:
            return deterministic_veto, advisory_data

        advisory_data.update(
            await self.get_observational_advisory(
                symbol,
                orderbook,
                ticker,
            )
        )
        return deterministic_veto, advisory_data
