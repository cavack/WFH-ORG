"""Direct-exchange public REST derivatives fallback (no key, no signup).

Live-verified 2026-12-09 from the production host (wfh-prod), where the
backend runs. See ``hidden_files/phase1-findings/free-derivatives-sources.md``.

Fallback order (first complete packet wins; a venue is only a fallback when
the earlier venue cannot produce a complete packet):

1. Binance Futures public API (``fapi.binance.com``) — primary. Full 5m
   coverage of every field the derivatives packet needs.
2. OKX public API (``www.okx.com``) — per-contract OI history, taker volume
   and top-trader long/short ratio (all 5m, all scoped to the one SWAP
   instrument), funding history, plus the only public REST liquidations
   of the three.
3. Bybit public API (``api.bybit.com``) — OI 5min, funding history,
   account-ratio 5min. Bybit has NO public taker buy/sell volume endpoint,
   so a Bybit-only packet can never satisfy the taker-ratio field and is
   recorded as incomplete; Bybit is kept as a partial fallback whose OI /
   funding / ratio rows are still fetched and reported.

Venue rule (Phase 1 finding #5): never mix venues inside one series. Each
venue builds its own complete packet from its own rows; the stored packet
records which venue it came from in ``source_exchange`` (``direct:<venue>``).

Rate limits: Binance allows 2,400 request-weight/min. Polling 4 endpoints x
~53 symbols every 5 min is ~43 req/min, far inside the budget. OKX
per-contract rubik endpoints are limited per (IP, instrument): 5 requests
per 2 seconds for taker volume and top-trader ratio, 10 per 2 seconds for
OI history. Requests to one OKX endpoint are additionally paced >= 0.25s
apart (see ``_pace_okx``) so a burst of concurrent symbol evaluations
cannot trip a 429; the semaphore caps in-flight requests but does not pace
them. Rows are sliced client-side by timestamp. Requests are read-only
public GETs; no key, secret, or signup is involved anywhere in this module.
"""

import asyncio
import math
import time
from typing import Any

import httpx

# Rows per 5m series: 13 rows span 60 minutes, satisfying the analyzer's
# 55-minute minimum OI/taker span with the latest row still fresh.
_HISTORY_ROWS = 13
_FUNDING_HISTORY_LIMIT = 90

# Minimum gap between two requests to the same OKX endpoint. OKX rubik
# endpoints allow 5 requests per 2 seconds per bucket; 0.25s spacing keeps
# every endpoint under 4 requests per second even in a full burst.
_OKX_MIN_INTERVAL_SECONDS = 0.25

# Binance lists some contracts with a notional multiplier prefix that OKX
# does not use (Binance 1000PEPEUSDT vs OKX PEPE-USDT-SWAP). A generic
# numeric strip would also mangle 1INCH, so the map is explicit.
_OKX_BASE_ALIASES = {
    "1000PEPE": "PEPE",
    "1000SHIB": "SHIB",
    "1000FLOKI": "FLOKI",
    "10000BONK": "BONK",
    "1MBABYDOGE": "BABYDOGE",
    "1000SATS": "SATS",
}


class DirectDerivativesClient:
    """Fetch complete derivatives packets from public exchange REST APIs."""

    # Total deadline for one fallback sweep (data-speed fix 2026-12-09):
    # serial Binance -> OKX -> Bybit with a 10s per-request timeout could
    # take ~30s when venues hang. A venue that failed for this symbol
    # recently is skipped for 5 minutes; a success clears the cache.
    # Serial priority order is unchanged.
    TOTAL_DEADLINE_SECONDS = 8.0
    VENUE_FAILURE_CACHE_TTL_SECONDS = 300.0

    BINANCE_BASE_URL = "https://fapi.binance.com"
    OKX_BASE_URL = "https://www.okx.com"
    BYBIT_BASE_URL = "https://api.bybit.com"

    def __init__(self, timeout_seconds: float = 10.0, transport: Any = None):
        self._timeout_seconds = timeout_seconds
        self._transport = transport
        self._semaphore = asyncio.Semaphore(4)
        self._okx_pacing: dict[str, float] = {}
        self._okx_pacing_lock = asyncio.Lock()
        self._venue_failure_cache: dict[tuple[str, str], float] = {}

    async def _pace_okx(self, endpoint: str) -> None:
        """Space requests to one OKX endpoint at least 0.25s apart.

        The semaphore caps in-flight requests but does not pace them, so a
        burst of concurrent symbol evaluations could otherwise trip an
        endpoint's 5-requests-per-2-seconds bucket. The next slot is
        reserved under the lock and the sleep happens outside it, so
        different endpoints are paced independently.
        """
        async with self._okx_pacing_lock:
            now = time.monotonic()
            scheduled = max(
                now,
                self._okx_pacing.get(endpoint, 0.0) + _OKX_MIN_INTERVAL_SECONDS,
            )
            self._okx_pacing[endpoint] = scheduled
            wait = scheduled - now
        if wait > 0:
            await asyncio.sleep(wait)

    # -- shared helpers -------------------------------------------------

    @staticmethod
    def _finite(value: Any) -> float | None:
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            return None
        return parsed if math.isfinite(parsed) else None

    async def _get_json(
        self,
        client: httpx.AsyncClient,
        url: str,
        params: dict[str, Any],
    ) -> Any | None:
        try:
            if url.startswith(self.OKX_BASE_URL):
                await self._pace_okx(httpx.URL(url).path)
            async with self._semaphore:
                response = await client.get(url, params=params)
            if response.status_code != 200:
                return None
            return response.json()
        except (httpx.HTTPError, ValueError):
            return None

    @staticmethod
    def _okx_parts(market_id: str) -> tuple[str, str] | None:
        """Return (OKX base coin, OKX SWAP instId) for a Binance-style USDT perp id."""
        if not isinstance(market_id, str) or not market_id.endswith("USDT"):
            return None
        base = market_id[: -len("USDT")]
        if not base:
            return None
        okx_base = _OKX_BASE_ALIASES.get(base, base)
        return okx_base, f"{okx_base}-USDT-SWAP"

    @staticmethod
    def _unified_symbol(market_id: str) -> str | None:
        """Return the unified ``BASE/USDT:USDT`` symbol for a USDT perp id."""
        if not isinstance(market_id, str) or not market_id.endswith("USDT"):
            return None
        base = market_id[: -len("USDT")]
        return f"{base}/USDT:USDT" if base else None

    # -- Binance (primary) ----------------------------------------------

    async def _fetch_binance(
        self, client: httpx.AsyncClient, market_id: str
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Return Binance-shaped rows, or (None, reason) when incomplete."""
        base = self.BINANCE_BASE_URL
        funding, taker, top_trader, oi = await asyncio.gather(
            self._get_json(
                client,
                f"{base}/fapi/v1/fundingRate",
                {"symbol": market_id, "limit": _FUNDING_HISTORY_LIMIT},
            ),
            self._get_json(
                client,
                f"{base}/futures/data/takerlongshortRatio",
                {"symbol": market_id, "period": "5m", "limit": _HISTORY_ROWS},
            ),
            self._get_json(
                client,
                f"{base}/futures/data/topLongShortAccountRatio",
                {"symbol": market_id, "period": "5m", "limit": 1},
            ),
            self._get_json(
                client,
                f"{base}/futures/data/openInterestHist",
                {"symbol": market_id, "period": "5m", "limit": _HISTORY_ROWS},
            ),
        )
        # /futures/data/takerBuySellVol 404s; takerlongshortRatio already
        # returns buyVol/sellVol per 5m candle, so it is not needed.
        rows = {
            "funding_rows": funding,
            "taker_rows": taker,
            "top_trader_rows": top_trader,
            "open_interest_rows": oi,
        }
        missing = [name for name, payload in rows.items() if not isinstance(payload, list)]
        if missing:
            return None, f"binance response missing or malformed: {', '.join(missing)}"
        return rows, None

    # -- OKX (fallback #1) ----------------------------------------------

    @staticmethod
    def _okx_code_ok(payload: Any) -> bool:
        return isinstance(payload, dict) and str(payload.get("code")) == "0"

    @classmethod
    def _okx_rubik_rows(cls, payload: Any) -> list[list[Any]] | None:
        """Return rubik ``[[ts, ...], ...]`` rows sorted ascending by timestamp."""
        if not cls._okx_code_ok(payload):
            return None
        data = payload.get("data")
        if not isinstance(data, list):
            return None
        rows: list[list[Any]] = []
        for row in data:
            if not isinstance(row, list) or len(row) < 2:
                return None
            timestamp = cls._finite(row[0])
            if timestamp is None or timestamp <= 0:
                return None
            rows.append(row)
        rows.sort(key=lambda row: float(row[0]))
        # Per-contract endpoints honor `limit`; slice defensively anyway.
        return rows[-_HISTORY_ROWS:]

    async def _fetch_okx(
        self, client: httpx.AsyncClient, market_id: str
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Return Binance-shaped rows built from OKX public endpoints.

        Every rubik fetch is scoped to the one SWAP instrument (``instId``):
        the ``ccy``-scoped rubik series aggregate expiry futures and
        perpetuals for the whole currency and must not be stamped with a
        single swap's market id. The long/short series is the genuine
        top-trader endpoint (top 5% by open position value), not the
        all-user account ratio.
        """
        parts = self._okx_parts(market_id)
        if parts is None:
            return None, f"okx cannot map non-USDT market id: {market_id}"
        _, inst_id = parts
        base = self.OKX_BASE_URL
        oi_history, taker_volume, top_trader, funding_history = await asyncio.gather(
            self._get_json(
                client,
                f"{base}/api/v5/rubik/stat/contracts/open-interest-history",
                {"instId": inst_id, "period": "5m", "limit": _HISTORY_ROWS},
            ),
            self._get_json(
                client,
                f"{base}/api/v5/rubik/stat/taker-volume-contract",
                {"instId": inst_id, "period": "5m", "limit": _HISTORY_ROWS},
            ),
            self._get_json(
                client,
                f"{base}/api/v5/rubik/stat/contracts/long-short-account-ratio-contract-top-trader",
                {"instId": inst_id, "period": "5m", "limit": 1},
            ),
            self._get_json(
                client,
                f"{base}/api/v5/public/funding-rate-history",
                {"instId": inst_id, "limit": _FUNDING_HISTORY_LIMIT},
            ),
        )
        oi_rows = self._okx_rubik_rows(oi_history)
        taker_rows_raw = self._okx_rubik_rows(taker_volume)
        ls_rows_raw = self._okx_rubik_rows(top_trader)
        if oi_rows is None or taker_rows_raw is None or ls_rows_raw is None:
            return None, "okx rubik response missing or malformed"
        if not self._okx_code_ok(funding_history) or not isinstance(
            funding_history.get("data"), list
        ):
            return None, "okx funding-rate-history response missing or malformed"
        # Per-contract OI history rows are [ts, oi, oiCcy, oiUsd]: OI in
        # contracts and in USD for the one SWAP. The analyzer uses the USD
        # value for the packet and the contract count as a positivity check;
        # raw rows stay in source_capture for provenance.
        open_interest_rows = []
        for row in oi_rows:
            oi = self._finite(row[1]) if len(row) > 1 else None
            oi_usd = self._finite(row[3]) if len(row) > 3 else None
            if oi is None or oi_usd is None or oi <= 0 or oi_usd <= 0:
                return None, "okx open-interest-history rows missing positive OI"
            open_interest_rows.append(
                {
                    "symbol": market_id,
                    "timestamp": int(float(row[0])),
                    "sumOpenInterest": oi,
                    "sumOpenInterestValue": oi_usd,
                }
            )
        taker_rows: list[dict[str, Any]] | None = []
        for row in taker_rows_raw:
            # Rubik taker-volume rows are [ts, sellVol, buyVol] — sell first.
            buy = self._finite(row[2])
            sell = self._finite(row[1])
            if buy is None or sell is None or buy <= 0 or sell <= 0:
                taker_rows = None
                break
            taker_rows.append(
                {
                    "symbol": market_id,
                    "timestamp": int(float(row[0])),
                    "buySellRatio": buy / sell,
                }
            )
        if taker_rows is None:
            return None, "okx taker-volume rows missing positive buy/sell volumes"
        top_trader_rows = [
            {
                "symbol": market_id,
                "timestamp": int(float(row[0])),
                "longShortRatio": self._finite(row[1]),
            }
            for row in ls_rows_raw[-1:]
        ]
        funding_rows: list[dict[str, Any]] = []
        for row in funding_history["data"]:
            if not isinstance(row, dict):
                return None, "okx funding-rate-history row malformed"
            funding_rows.append(
                {
                    "symbol": market_id,
                    "fundingTime": row.get("fundingTime"),
                    "fundingRate": row.get("fundingRate"),
                }
            )
        funding_rows.sort(key=lambda row: float(row.get("fundingTime") or 0))
        return (
            {
                "funding_rows": funding_rows,
                "taker_rows": taker_rows,
                "top_trader_rows": top_trader_rows,
                "open_interest_rows": open_interest_rows,
            },
            None,
        )

    # -- Bybit (fallback #2, partial: no taker volume endpoint) ---------

    @staticmethod
    def _bybit_list(payload: Any) -> list[dict[str, Any]] | None:
        if not isinstance(payload, dict) or payload.get("retCode") != 0:
            return None
        result = payload.get("result")
        if not isinstance(result, dict):
            return None
        rows = result.get("list")
        return rows if isinstance(rows, list) else None

    async def _fetch_bybit(
        self, client: httpx.AsyncClient, market_id: str
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Return Binance-shaped rows from Bybit public endpoints.

        Bybit exposes no public taker buy/sell volume endpoint, so
        ``taker_rows`` is always empty and the packet stays incomplete on
        the taker field. OI, funding and account-ratio rows are still
        fetched so the failure reason names the exact missing field.
        """
        base = self.BYBIT_BASE_URL
        tickers, oi_history, funding_history, account_ratio = await asyncio.gather(
            self._get_json(
                client,
                f"{base}/v5/market/tickers",
                {"category": "linear", "symbol": market_id},
            ),
            self._get_json(
                client,
                f"{base}/v5/market/open-interest",
                {
                    "category": "linear",
                    "symbol": market_id,
                    "intervalTime": "5min",
                    "limit": 200,
                },
            ),
            self._get_json(
                client,
                f"{base}/v5/market/funding/history",
                {"category": "linear", "symbol": market_id, "limit": _FUNDING_HISTORY_LIMIT},
            ),
            self._get_json(
                client,
                f"{base}/v5/market/account-ratio",
                {
                    "category": "linear",
                    "symbol": market_id,
                    "period": "5min",
                    "limit": 3,
                },
            ),
        )
        ticker_rows = self._bybit_list(tickers)
        oi_rows_raw = self._bybit_list(oi_history)
        funding_rows_raw = self._bybit_list(funding_history)
        ratio_rows_raw = self._bybit_list(account_ratio)
        if (
            ticker_rows is None
            or not ticker_rows
            or oi_rows_raw is None
            or funding_rows_raw is None
            or ratio_rows_raw is None
        ):
            return None, "bybit response missing or malformed"
        mark_price = self._finite(ticker_rows[0].get("markPrice"))
        if mark_price is None or mark_price <= 0:
            return None, "bybit ticker missing positive mark price"
        oi_rows: list[dict[str, Any]] = []
        for row in oi_rows_raw:
            timestamp = self._finite(row.get("timestamp"))
            contracts = self._finite(row.get("openInterest"))
            if timestamp is None or contracts is None or contracts <= 0:
                return None, "bybit open-interest row malformed"
            oi_rows.append(
                {
                    "symbol": market_id,
                    "timestamp": int(timestamp),
                    "sumOpenInterest": contracts,
                    "sumOpenInterestValue": contracts * mark_price,
                }
            )
        oi_rows.sort(key=lambda row: row["timestamp"])
        oi_rows = oi_rows[-_HISTORY_ROWS:]
        funding_rows = [
            {
                "symbol": market_id,
                "fundingTime": row.get("fundingRateTimestamp"),
                "fundingRate": row.get("fundingRate"),
            }
            for row in funding_rows_raw
            if isinstance(row, dict)
        ]
        funding_rows.sort(key=lambda row: float(row.get("fundingTime") or 0))
        top_trader_rows: list[dict[str, Any]] = []
        for row in ratio_rows_raw:
            if not isinstance(row, dict):
                continue
            timestamp = self._finite(row.get("timestamp"))
            buy = self._finite(row.get("buyRatio"))
            sell = self._finite(row.get("sellRatio"))
            if timestamp is None or buy is None or sell is None or sell <= 0:
                continue
            top_trader_rows.append(
                {
                    "symbol": market_id,
                    "timestamp": int(timestamp),
                    "longShortRatio": buy / sell,
                }
            )
        top_trader_rows.sort(key=lambda row: row["timestamp"])
        return (
            {
                "funding_rows": funding_rows,
                # No public Bybit taker buy/sell volume endpoint exists.
                "taker_rows": [],
                "top_trader_rows": top_trader_rows[-1:],
                "open_interest_rows": oi_rows,
            },
            None,
        )

    # -- packet assembly --------------------------------------------------

    async def fetch_packet(
        self,
        *,
        market_id: str,
        analyzer: Any,
        retrieved_at: float | None = None,
    ) -> dict[str, Any]:
        """Try Binance, then OKX, then Bybit; return the first complete packet.

        The returned packet follows the ``DerivativesAnalyzer`` contract.
        ``source_exchange`` is ``direct:<venue>`` and ``fallback_attempts``
        lists every venue tried before the winning one (or all of them when
        no venue produced a complete packet).

        The sweep is bounded by ``TOTAL_DEADLINE_SECONDS``: a hung venue
        cannot stall one evaluation for ~30s. A venue that failed for this
        symbol recently is skipped for ``VENUE_FAILURE_CACHE_TTL_SECONDS``
        (a success clears the cache for the symbol); the serial priority
        order is unchanged.
        """
        started_at = time.time() if retrieved_at is None else float(retrieved_at)
        fetchers = (
            ("binance", self._fetch_binance),
            ("okx", self._fetch_okx),
            ("bybit", self._fetch_bybit),
        )
        attempted: list[dict[str, Any]] = []
        timeout = httpx.Timeout(self._timeout_seconds)
        async with httpx.AsyncClient(timeout=timeout, transport=self._transport) as client:

            async def _attempt_all() -> dict[str, Any] | None:
                for venue, fetcher in fetchers:
                    failure_key = (market_id, venue)
                    cached_failed_at = self._venue_failure_cache.get(failure_key)
                    if (
                        cached_failed_at is not None
                        and time.monotonic() - cached_failed_at
                        < self.VENUE_FAILURE_CACHE_TTL_SECONDS
                    ):
                        attempted.append(
                            {
                                "exchange": f"direct:{venue}",
                                "mapped_symbol": market_id,
                                "market_id": market_id,
                                "retrieved_at": time.time(),
                                "reason": (
                                    f"direct {venue} skipped: "
                                    "failed recently (cached)"
                                ),
                            }
                        )
                        continue
                    rows, fetch_reason = await fetcher(client, market_id)
                    if rows is None:
                        self._venue_failure_cache[failure_key] = time.monotonic()
                        attempted.append(
                            {
                                "exchange": f"direct:{venue}",
                                "mapped_symbol": market_id,
                                "market_id": market_id,
                                "retrieved_at": time.time(),
                                "reason": fetch_reason
                                or f"direct {venue} fetch failed",
                            }
                        )
                        continue
                    evaluated_at = time.time()
                    result = analyzer.evaluate_binance_rows(
                        mapped_symbol=market_id,
                        market_id=market_id,
                        funding_rows=rows["funding_rows"],
                        taker_rows=rows["taker_rows"],
                        top_trader_rows=rows["top_trader_rows"],
                        open_interest_rows=rows["open_interest_rows"],
                        retrieved_at=evaluated_at,
                    )
                    if result.get("available"):
                        # Only the winning venue's own stale failure is
                        # forgotten: a success here says nothing about the
                        # venues that failed earlier in this sweep.
                        self._venue_failure_cache.pop((market_id, venue), None)
                        # evaluate_binance_rows labels every packet "binance";
                        # record the venue that actually produced these rows.
                        result["source_exchange"] = f"direct:{venue}"
                        result["fallback_attempts"] = list(attempted)
                        result["source_capture"] = {
                            "provider": f"direct:{venue}",
                            "mapped_symbol": market_id,
                            "market_id": market_id,
                            "retrieved_at": evaluated_at,
                            "funding_rows": rows["funding_rows"],
                            "taker_rows": rows["taker_rows"],
                            "top_trader_rows": rows["top_trader_rows"],
                            "open_interest_rows": rows["open_interest_rows"],
                        }
                        return result
                    self._venue_failure_cache[failure_key] = time.monotonic()
                    attempted.append(
                        {
                            "exchange": f"direct:{venue}",
                            "mapped_symbol": market_id,
                            "market_id": market_id,
                            "retrieved_at": evaluated_at,
                            "reason": str(
                                result.get("reason", "incomplete direct packet")
                            ),
                        }
                    )
                return None

            try:
                packet = await asyncio.wait_for(
                    _attempt_all(), timeout=self.TOTAL_DEADLINE_SECONDS
                )
            except asyncio.TimeoutError:
                attempted.append(
                    {
                        "exchange": "direct:deadline",
                        "mapped_symbol": market_id,
                        "market_id": market_id,
                        "retrieved_at": time.time(),
                        "reason": (
                            "direct-exchange derivatives fetch exceeded "
                            f"{self.TOTAL_DEADLINE_SECONDS}s total deadline"
                        ),
                    }
                )
                packet = None
            if packet is not None:
                return packet
        return {
            "available": False,
            "reason": "no complete live direct-exchange derivatives source",
            "source_exchange": None,
            "mapped_symbol": market_id,
            "market_id": market_id,
            "retrieved_at": started_at,
            "fallback_attempts": attempted,
        }

    async def fetch_okx_liquidations(
        self,
        *,
        market_id: str,
        limit: int = 100,
        retrieved_at: float | None = None,
    ) -> dict[str, Any]:
        """Return recent filled OKX SWAP liquidation orders for a USDT perp.

        Binance ``forceOrders`` needs an API key and Bybit has no public
        REST liquidations, so OKX is the only public REST source. Notional
        uses the instrument contract value (``ctVal``) so ``sz * ctVal *
        bkPx`` is USD, not contracts. Returns normalized rows shaped for
        ``WebSocketManager.ingest_rest_liquidations`` plus the unified
        symbol the live liquidation store keys on.
        """
        parts = self._okx_parts(market_id)
        unified = self._unified_symbol(market_id)
        observed_at = time.time() if retrieved_at is None else float(retrieved_at)
        context = {
            "source_exchange": "okx",
            "mapped_symbol": market_id,
            "market_id": market_id,
            "retrieved_at": observed_at,
        }
        if parts is None or unified is None:
            return {"available": False, "reason": "okx cannot map non-USDT market id", **context}
        base_coin, inst_id = parts
        timeout = httpx.Timeout(self._timeout_seconds)
        async with httpx.AsyncClient(timeout=timeout, transport=self._transport) as client:
            instruments, orders = await asyncio.gather(
                self._get_json(
                    client,
                    f"{self.OKX_BASE_URL}/api/v5/public/instruments",
                    {"instType": "SWAP", "instId": inst_id},
                ),
                self._get_json(
                    client,
                    f"{self.OKX_BASE_URL}/api/v5/public/liquidation-orders",
                    {
                        "instType": "SWAP",
                        "state": "filled",
                        "uly": f"{base_coin}-USDT",
                        "limit": max(1, min(int(limit), 100)),
                    },
                ),
            )
        if not self._okx_code_ok(instruments) or not isinstance(instruments.get("data"), list):
            return {"available": False, "reason": "okx instruments response missing or malformed", **context}
        contract_value: float | None = None
        for row in instruments["data"]:
            if isinstance(row, dict) and row.get("instId") == inst_id:
                contract_value = self._finite(row.get("ctVal"))
        if contract_value is None or contract_value <= 0:
            return {"available": False, "reason": "okx instrument missing positive ctVal", **context}
        if not self._okx_code_ok(orders) or not isinstance(orders.get("data"), list):
            return {"available": False, "reason": "okx liquidation-orders response missing or malformed", **context}
        events: list[dict[str, Any]] = []
        for order in orders["data"]:
            if not isinstance(order, dict):
                continue
            details = order.get("details")
            if not isinstance(details, list):
                continue
            for detail in details:
                if not isinstance(detail, dict):
                    continue
                timestamp = self._finite(detail.get("ts"))
                size = self._finite(detail.get("sz"))
                bankruptcy_price = self._finite(detail.get("bkPx"))
                side = str(detail.get("side") or "").lower()
                if (
                    timestamp is None
                    or size is None
                    or bankruptcy_price is None
                    or size <= 0
                    or bankruptcy_price <= 0
                    or side not in {"buy", "sell"}
                ):
                    continue
                events.append(
                    {
                        "timestamp": int(timestamp),
                        "side": side,
                        "notional_usd": size * contract_value * bankruptcy_price,
                        "symbol": unified,
                        "market_id": market_id,
                    }
                )
        events.sort(key=lambda event: event["timestamp"])
        return {"available": True, "events": events, "unified_symbol": unified, **context}
