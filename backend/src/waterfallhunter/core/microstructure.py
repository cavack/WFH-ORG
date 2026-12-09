import asyncio
import copy
import logging
import time
from typing import Any, Dict, List, Optional

logger = logging.getLogger("WaterfallHunter.Microstructure")


# CCXT's LBank client has no swap/futures trades endpoint: fetch_trades
# only calls spotPublicGetTrades, which rejects every swap market id with
# BadSymbol ("Invalid Trading Pair", verified 2026-12-09). A REST trades
# fetch for an LBank swap can therefore never succeed. LBank
# microstructure is served from WS-preloaded trades only; without usable
# preloaded trades the venue is skipped immediately so the waterfall falls
# through to the next venue instead of burning a doomed fetch. The 60s /
# >=20-trade freshness rule itself is unchanged.
EXCHANGES_WITHOUT_SWAP_TRADES = frozenset({"lbank"})


def _exchange_has_no_swap_trades(exchange: Any) -> bool:
    return getattr(exchange, "id", None) in EXCHANGES_WITHOUT_SWAP_TRADES


class MicrostructureAnalyzer:
    def __init__(self, executable_notional: float = 50.0, snapshot_delay_seconds: float = 0.25):
        self.executable_notional = executable_notional
        self.snapshot_delay_seconds = max(0.0, float(snapshot_delay_seconds))
        self.snapshot_ttl_seconds = 5.0
        self.trade_ttl_seconds = 60.0

    @staticmethod
    def _vwap(levels: List[List[float]], notional: float, contract_size: float = 1.0) -> Optional[float]:
        remaining, quantity, value = notional, 0.0, 0.0
        for price, amount, *_ in levels:
            price, amount = float(price), float(amount)
            take = min(remaining, price * amount * contract_size)
            if take > 0:
                quantity += take / price
                value += take
                remaining -= take
            if remaining <= 0:
                break
        return value / quantity if remaining <= 0 and quantity else None

    @staticmethod
    def _depth(levels: List[List[float]], contract_size: float = 1.0) -> float:
        return sum(float(price) * float(amount) * contract_size for price, amount, *_ in levels)

    @staticmethod
    def _change_pct(current: float, previous: float) -> float | None:
        if previous <= 0:
            return None
        return (current - previous) / previous * 100.0

    def _snapshot_is_usable(self, snapshot: Any, *, now: float) -> bool:
        if not isinstance(snapshot, dict) or not snapshot.get("bids") or not snapshot.get("asks"):
            return False
        timestamp = snapshot.get("timestamp")
        # A future-dated (or non-positive) exchange timestamp is never
        # fresh, whichever clock judges the snapshot's age.
        if isinstance(timestamp, (int, float)) and not isinstance(timestamp, bool):
            now_ms = int(now * 1000)
            timestamp_ms = int(timestamp)
            if timestamp_ms <= 0 or timestamp_ms > now_ms:
                return False
        received_at = snapshot.get("_received_at")
        if isinstance(received_at, (int, float)) and not isinstance(received_at, bool):
            # Age is judged by our receipt stamp when one exists. The
            # first orderbook keeps its ORIGINAL receipt stamp throughout
            # evidence collection: re-stamping it at collection start
            # would launder a book that was already near its TTL.
            # (The exchange timestamp is only a future-dated sanity guard
            # here, not a second age clock.)
            return bool(
                float(received_at) <= now
                and now - float(received_at) <= self.snapshot_ttl_seconds
            )
        if isinstance(timestamp, (int, float)) and not isinstance(timestamp, bool):
            # No receipt stamp: the exchange timestamp is the only clock.
            now_ms = int(now * 1000)
            timestamp_ms = int(timestamp)
            return bool(
                0 < timestamp_ms <= now_ms
                and now_ms - timestamp_ms <= int(self.snapshot_ttl_seconds * 1000)
            )
        return False

    def _fresh_trades(self, trades: Any, *, now: float) -> list[Dict[str, Any]]:
        if not isinstance(trades, list):
            return []
        now_ms = int(now * 1000)
        ttl_ms = int(self.trade_ttl_seconds * 1000)
        return [
            trade
            for trade in trades
            if isinstance(trade, dict)
            and isinstance(trade.get("timestamp"), (int, float))
            and not isinstance(trade.get("timestamp"), bool)
            and 0 < int(trade["timestamp"]) <= now_ms
            and now_ms - int(trade["timestamp"]) <= ttl_ms
        ]

    def _preloaded_snapshots_are_usable(
        self, snapshots: Any, *, now: float
    ) -> bool:
        if not isinstance(snapshots, list) or len(snapshots) != 3:
            return False
        if not all(self._snapshot_is_usable(snapshot, now=now) for snapshot in snapshots):
            return False
        # The span check needs a receipt clock per snapshot. A snapshot
        # with no _received_at is still usable by its exchange timestamp
        # (the fallback clock in _snapshot_is_usable), so the span falls
        # back to that timestamp instead of indexing the missing stamp —
        # indexing it used to raise KeyError before
        # _collect_evidence's handler. A snapshot with no clock at all
        # contributes 0.0, which can never prove the required span.
        received: list[float] = []
        for snapshot in snapshots:
            stamp = snapshot.get("_received_at")
            if not isinstance(stamp, (int, float)) or isinstance(stamp, bool):
                stamp = snapshot.get("timestamp")
                if not isinstance(stamp, (int, float)) or isinstance(stamp, bool):
                    return False
                stamp = float(stamp) / 1000.0
            received.append(float(stamp))
        return received[-1] - received[0] >= 2.0 * self.snapshot_delay_seconds

    def _preloaded_trades_are_usable(self, trades: Any, *, now: float) -> bool:
        return isinstance(trades, list) and len(self._fresh_trades(trades, now=now)) >= 20

    def _preloaded_evidence_is_usable(
        self,
        snapshots: Any,
        trades: Any,
        *,
        now: float,
    ) -> bool:
        return self._preloaded_snapshots_are_usable(
            snapshots, now=now
        ) and self._preloaded_trades_are_usable(trades, now=now)

    @staticmethod
    def _contract_size(market: Dict[str, Any]) -> float | None:
        try:
            contract_size = float(market.get("contractSize"))
        except (TypeError, ValueError):
            return None
        return contract_size if contract_size > 0 else None

    async def _fetch_orderbook_snapshot_series(
        self,
        exchange: Any,
        symbol: str,
        *,
        initial: Dict[str, Any] | None = None,
    ) -> list[Dict[str, Any]]:
        snapshots: list[Dict[str, Any]] = []
        if initial is not None:
            first = copy.deepcopy(initial)
            if not (
                isinstance(first.get("timestamp"), (int, float))
                and not isinstance(first.get("timestamp"), bool)
            ) and not (
                isinstance(first.get("_received_at"), (int, float))
                and not isinstance(first.get("_received_at"), bool)
            ):
                # No clock at all: stamp receipt at collection start
                # (previous behaviour for unstamped books). A book that
                # carries any stamp keeps its original receipt time —
                # re-stamping it would launder a near-TTL book fresh.
                first["_received_at"] = time.time()
            snapshots.append(first)
        while len(snapshots) < 3:
            if snapshots:
                await asyncio.sleep(self.snapshot_delay_seconds)
            snapshot = await exchange.fetch_order_book(symbol, limit=20)
            snapshot["_received_at"] = time.time()
            snapshots.append(snapshot)
        return snapshots

    @staticmethod
    async def _settle_fetch_task(task: asyncio.Task | None) -> None:
        if task is None:
            return
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def _fetch_trades_with_receipt_freshness(
        self, exchange: Any, symbol: str
    ) -> tuple[list[Dict[str, Any]], bool]:
        if _exchange_has_no_swap_trades(exchange):
            raise ValueError(
                "lbank has no CCXT swap trades endpoint "
                "(fetch_trades always raises BadSymbol); "
                "WS-preloaded trades only"
            )
        trades = await exchange.fetch_trades(symbol, limit=100)
        return trades, self._preloaded_trades_are_usable(trades, now=time.time())

    async def _refresh_expired_evidence(
        self,
        exchange: Any,
        symbol: str,
        snapshots: list[Dict[str, Any]],
        trades: list[Dict[str, Any]],
        *,
        allow_snapshot_refresh: bool = True,
        allow_trade_refresh: bool = True,
    ) -> tuple[list[Dict[str, Any]], list[Dict[str, Any]]]:
        # Evidence can age while the other half is being fetched. Revalidate both
        # sides after collection and refresh only the stale half. Bound the loop
        # so a slow provider cannot turn freshness repair into an unbounded retry.
        for _ in range(3):
            now = time.time()
            snapshots_fresh = (
                not allow_snapshot_refresh
                or self._preloaded_snapshots_are_usable(snapshots, now=now)
            )
            trades_fresh = self._preloaded_trades_are_usable(trades, now=now)
            if snapshots_fresh and trades_fresh:
                break
            snapshot_task = (
                asyncio.create_task(self._fetch_orderbook_snapshot_series(exchange, symbol))
                if not snapshots_fresh
                else None
            )
            trades_task = (
                asyncio.create_task(self._fetch_trades_with_receipt_freshness(exchange, symbol))
                if not trades_fresh and allow_trade_refresh
                else None
            )
            if snapshot_task is None and trades_task is None:
                break
            try:
                if snapshot_task is not None:
                    snapshots = await snapshot_task
                if trades_task is not None:
                    trades, allow_trade_refresh = await trades_task
                    # An immediately underfilled REST batch cannot become sufficient
                    # by refetching it again in the same evaluation. Only batches
                    # that were usable when received may be refreshed later if they
                    # age while the other half of evidence is collected.
            except asyncio.CancelledError:
                await self._settle_fetch_task(snapshot_task)
                await self._settle_fetch_task(trades_task)
                raise
            except Exception:
                await self._settle_fetch_task(snapshot_task)
                await self._settle_fetch_task(trades_task)
                raise
        return snapshots, trades

    async def _collect_evidence(
        self,
        exchange: Any,
        symbol: str,
        first: Dict[str, Any],
        preloaded_snapshots: list[Dict[str, Any]] | None,
        preloaded_trades: list[Dict[str, Any]] | None,
    ) -> tuple[list[Dict[str, Any]] | None, list[Dict[str, Any]] | None, str | None]:
        preload_now = time.time()
        snapshots_preloaded = self._preloaded_snapshots_are_usable(
            preloaded_snapshots, now=preload_now
        )
        trades_preloaded = self._preloaded_trades_are_usable(
            preloaded_trades, now=preload_now
        )
        if snapshots_preloaded and trades_preloaded:
            return (
                copy.deepcopy(preloaded_snapshots),
                copy.deepcopy(preloaded_trades),
                None,
            )

        snapshots = copy.deepcopy(preloaded_snapshots) if snapshots_preloaded else None
        trades = copy.deepcopy(preloaded_trades) if trades_preloaded else None
        # Judge the loop's first orderbook by its ORIGINAL stamps: a
        # receipt stamp must never be invented here, and a book that was
        # already near its TTL must never be re-stamped fresh — if it
        # ages out during the trades fetch, _refresh_expired_evidence
        # discards it and fetches a fresh series instead.
        initial_for_validation = copy.deepcopy(first)
        first_fresh_at_receipt = (
            self._snapshot_validation_reason(
                [initial_for_validation], now=preload_now
            )
            is None
        )
        allow_snapshot_refresh = bool(
            snapshots_preloaded or first_fresh_at_receipt
        )
        trades_task = (
            None
            if trades_preloaded
            else asyncio.create_task(self._fetch_trades_with_receipt_freshness(exchange, symbol))
        )
        allow_trade_refresh = bool(trades_preloaded)
        try:
            if snapshots is None:
                snapshots = await self._fetch_orderbook_snapshot_series(
                    exchange, symbol, initial=first
                )
            if trades_task is not None:
                trades, allow_trade_refresh = await trades_task
            snapshots, trades = await self._refresh_expired_evidence(
                exchange,
                symbol,
                snapshots,
                trades,
                allow_snapshot_refresh=allow_snapshot_refresh,
                allow_trade_refresh=allow_trade_refresh,
            )
            return snapshots, trades, None
        except asyncio.CancelledError:
            await self._settle_fetch_task(trades_task)
            raise
        except Exception as exc:
            await self._settle_fetch_task(trades_task)
            logger.warning(
                "Microstructure evidence collection failed for %s %s: %s: %s",
                getattr(exchange, "id", "unknown"),
                symbol,
                type(exc).__name__,
                exc,
            )
            return None, None, "missing live orderbook snapshots or trades"

    def _snapshot_validation_reason(
        self,
        snapshots: list[Dict[str, Any]],
        *,
        now: float,
    ) -> str | None:
        if any(not item.get("bids") or not item.get("asks") for item in snapshots):
            return "empty live orderbook"
        now_ms = int(now * 1000)
        ttl_ms = int(self.snapshot_ttl_seconds * 1000)
        for snapshot in snapshots:
            timestamp = snapshot.get("timestamp")
            received_at = snapshot.get("_received_at")
            # A future-dated (or non-positive) exchange timestamp is never
            # fresh, whichever clock judges the snapshot's age.
            if isinstance(timestamp, (int, float)) and not isinstance(timestamp, bool):
                timestamp_ms = int(timestamp)
                if timestamp_ms <= 0 or timestamp_ms > now_ms:
                    return "stale orderbook snapshot"
            # Age is judged by our receipt stamp when one exists. The
            # loop's first orderbook keeps its ORIGINAL receipt stamp
            # throughout evidence collection — re-stamping it would
            # launder a book that was already near its TTL. The exchange
            # timestamp is the fallback clock only for books that never
            # passed through our receipt stamping.
            if isinstance(received_at, (int, float)) and not isinstance(received_at, bool):
                if float(received_at) > now or now - float(received_at) > self.snapshot_ttl_seconds:
                    return "stale orderbook snapshot"
                continue
            if isinstance(timestamp, (int, float)) and not isinstance(timestamp, bool):
                if now_ms - int(timestamp) > ttl_ms:
                    return "stale orderbook snapshot"
                continue
            return "orderbook receipt timestamp unavailable"
        return None

    def _orderbook_geometry(
        self,
        snapshots: list[Dict[str, Any]],
        *,
        contract_size: float,
    ) -> tuple[dict[str, Any] | None, str | None]:
        bids = snapshots[-1]["bids"]
        asks = snapshots[-1]["asks"]
        best_bid = float(bids[0][0])
        best_ask = float(asks[0][0])
        if best_bid <= 0 or best_ask <= best_bid:
            return None, "invalid spread"
        sell_vwap = self._vwap(bids, self.executable_notional, contract_size)
        buy_vwap = self._vwap(asks, self.executable_notional, contract_size)
        bid_depth = self._depth(bids, contract_size)
        ask_depth = self._depth(asks, contract_size)
        initial_bid_depth = self._depth(snapshots[0]["bids"], contract_size)
        initial_ask_depth = self._depth(snapshots[0]["asks"], contract_size)
        churn = sum(
            abs(self._depth(item["bids"], contract_size) - initial_bid_depth)
            for item in snapshots[1:]
        ) / max(bid_depth, 1.0)
        # observed_at is the receipt stamp of the last snapshot; a
        # timestamp-only snapshot (e.g. a WS-preloaded book that never
        # passed through our receipt stamping) falls back to its
        # exchange timestamp instead of raising KeyError here.
        last = snapshots[-1]
        last_received = last.get("_received_at")
        if isinstance(last_received, (int, float)) and not isinstance(last_received, bool):
            observed_at = float(last_received)
        else:
            observed_at = float(last["timestamp"]) / 1000.0
        return {
            "bids": bids,
            "asks": asks,
            "observed_at": observed_at,
            "best_bid": best_bid,
            "best_ask": best_ask,
            "sell_vwap": sell_vwap,
            "buy_vwap": buy_vwap,
            "bid_depth": bid_depth,
            "ask_depth": ask_depth,
            "initial_bid_depth": initial_bid_depth,
            "initial_ask_depth": initial_ask_depth,
            "churn": churn,
            "spoofing": churn > 1.5,
            "spread_pct": (best_ask - best_bid) / best_ask * 100,
            "entry_slippage_pct": (
                (best_bid - sell_vwap) / best_bid * 100 if sell_vwap is not None else None
            ),
            "exit_slippage_pct": (
                (buy_vwap - best_ask) / best_ask * 100 if buy_vwap is not None else None
            ),
        }, None

    @staticmethod
    def _trade_flow_metrics(
        trades: list[Dict[str, Any]],
        *,
        contract_size: float,
    ) -> dict[str, Any]:
        sell_flow = sum(
            float(trade.get("amount", 0)) * float(trade.get("price", 0)) * contract_size
            for trade in trades
            if trade.get("side") == "sell"
        )
        buy_flow = sum(
            float(trade.get("amount", 0)) * float(trade.get("price", 0)) * contract_size
            for trade in trades
            if trade.get("side") == "buy"
        )
        sell_by_price: Dict[float, float] = {}
        buy_by_price: Dict[float, float] = {}
        for trade in trades:
            try:
                price = float(trade.get("price"))
                notional = price * float(trade.get("amount")) * contract_size
            except (TypeError, ValueError):
                continue
            side = trade.get("side")
            bucket = sell_by_price if side == "sell" else buy_by_price if side == "buy" else None
            if bucket is not None and price > 0 and notional > 0:
                bucket[price] = bucket.get(price, 0.0) + notional
        flow_total = sell_flow + buy_flow
        sell_imbalances = sum(
            value >= 2.0 * buy_by_price.get(price, 0.0) and value > 0
            for price, value in sell_by_price.items()
        )
        return {
            "sell_flow": sell_flow,
            "buy_flow": buy_flow,
            "flow_total": flow_total,
            "sell_flow_ratio": sell_flow / flow_total if flow_total > 0 else None,
            "sell_imbalances": sell_imbalances,
            "footprint_available": len(trades) >= 20 and flow_total > 0,
        }

    def _exchange_filter_metrics(
        self,
        market: Dict[str, Any],
        *,
        best_bid: float,
        sell_vwap: float | None,
        buy_vwap: float | None,
        contract_size: float,
    ) -> tuple[dict[str, Any] | None, str | None]:
        limits = market.get("limits", {})
        try:
            min_amount = float(limits.get("amount", {}).get("min"))
        except (TypeError, ValueError):
            min_amount = None
        try:
            explicit_min_cost = float(limits.get("cost", {}).get("min"))
        except (TypeError, ValueError):
            explicit_min_cost = None
        if min_amount is None or min_amount <= 0:
            return None, "invalid exchange filters: minimum amount unavailable"
        minimum_notional = max(explicit_min_cost or 0.0, min_amount * contract_size * best_bid)
        contracts = self.executable_notional / (sell_vwap * contract_size) if sell_vwap is not None else None
        executable = bool(
            contracts is not None
            and buy_vwap is not None
            and self.executable_notional >= minimum_notional
            and contracts >= min_amount
        )
        return {
            "min_amount": min_amount,
            "minimum_notional": minimum_notional,
            "contracts": contracts,
            "executable": executable,
        }, None

    @staticmethod
    def _source_capture(
        trades: list[Dict[str, Any]],
        snapshots: list[Dict[str, Any]],
        market: Dict[str, Any],
        *,
        trade_ttl_seconds: float,
    ) -> dict[str, Any]:
        source_trades = [
            {
                key: trade.get(key)
                for key in (
                    "id", "timestamp", "datetime", "symbol",
                    "side", "price", "amount", "cost", "takerOrMaker",
                )
                if key in trade
            }
            for trade in trades[:100]
        ]
        source_orderbook_snapshots = [
            {
                "timestamp": snapshot.get("timestamp"),
                "received_at": snapshot.get("_received_at"),
                "bids": [list(level[:3]) for level in (snapshot.get("bids") or [])],
                "asks": [list(level[:3]) for level in (snapshot.get("asks") or [])],
            }
            for snapshot in snapshots
        ]
        source_market = {
            "contractSize": market.get("contractSize"),
            "limits": market.get("limits"),
            "precision": market.get("precision"),
        }
        return {
            "fresh_trades": source_trades,
            "raw_trades_captured": len(source_trades) >= 20,
            "trade_ttl_seconds": trade_ttl_seconds,
            "orderbook_snapshots": source_orderbook_snapshots,
            "orderbook_snapshots_captured": bool(
                len(source_orderbook_snapshots) == 3
                and all(item.get("bids") and item.get("asks") for item in source_orderbook_snapshots)
            ),
            "market": source_market,
            "market_filters_captured": bool(
                source_market.get("contractSize") is not None
                and isinstance(source_market.get("limits"), dict)
            ),
        }

    def _result_packet(
        self,
        *,
        geometry: dict[str, Any],
        flow: dict[str, Any],
        filters: dict[str, Any],
        market: Dict[str, Any],
        trades: list[Dict[str, Any]],
        snapshots: list[Dict[str, Any]],
        contract_size: float,
    ) -> Dict[str, Any]:
        entry_slippage = geometry["entry_slippage_pct"]
        exit_slippage = geometry["exit_slippage_pct"]
        approved = bool(
            filters["executable"]
            and not geometry["spoofing"]
            and flow["sell_flow"] > flow["buy_flow"]
            and geometry["spread_pct"] <= 0.5
            and entry_slippage is not None
            and entry_slippage <= 0.3
            and exit_slippage is not None
            and exit_slippage <= 0.3
        )
        # The spread reason uses the decision execution gate's canonical
        # cap (EntryDecisionPolicy.maximum_spread_pct = 0.30%), which is
        # stricter than this analyzer's own 0.5% approval bound: a spread
        # in (0.30, 0.50] leaves approved True but still fails the gate,
        # so the reason must name it for the decision packet to surface.
        reason = (
            "insufficient executable bid depth" if geometry["sell_vwap"] is None
            else "insufficient executable ask depth" if geometry["buy_vwap"] is None
            else "market not executable" if not filters["executable"]
            else "spoofing detected" if geometry["spoofing"]
            else "sell flow not above buy flow" if not flow["sell_flow"] > flow["buy_flow"]
            else "spread above 0.3%" if geometry["spread_pct"] > 0.3
            else "entry slippage missing" if entry_slippage is None
            else "entry slippage above 0.3%" if entry_slippage > 0.3
            else "exit slippage missing" if exit_slippage is None
            else "exit slippage above 0.3%" if exit_slippage > 0.3
            else None
        )
        bid_change = self._change_pct(geometry["bid_depth"], geometry["initial_bid_depth"])
        ask_change = self._change_pct(geometry["ask_depth"], geometry["initial_ask_depth"])
        footprint_available = flow["footprint_available"]
        return {
            "approved": approved,
            "reason": reason,
            "observed_at": geometry["observed_at"],
            "spread_pct": round(geometry["spread_pct"], 4),
            "best_bid": geometry["best_bid"],
            "best_ask": geometry["best_ask"],
            "sell_vwap": geometry["sell_vwap"],
            "buy_vwap": geometry["buy_vwap"],
            "slippage_pct": round(entry_slippage, 4) if entry_slippage is not None else None,
            "entry_slippage_pct": round(entry_slippage, 4) if entry_slippage is not None else None,
            "exit_slippage_pct": round(exit_slippage, 4) if exit_slippage is not None else None,
            "round_trip_slippage_pct": (
                round(entry_slippage + exit_slippage, 4)
                if entry_slippage is not None and exit_slippage is not None
                else None
            ),
            "bid_depth_usdt": geometry["bid_depth"],
            "ask_depth_usdt": geometry["ask_depth"],
            "sell_flow_usdt": flow["sell_flow"],
            "buy_flow_usdt": flow["buy_flow"],
            "churn": round(geometry["churn"], 4),
            "sell_flow_ratio": (
                round(flow["sell_flow_ratio"], 4)
                if flow["sell_flow_ratio"] is not None
                else None
            ),
            "footprint": {
                "available": footprint_available,
                "trade_count": len(trades),
                "sell_delta_usdt": round(flow["sell_flow"] - flow["buy_flow"], 4),
                "sell_imbalance_levels": flow["sell_imbalances"],
                "aggressive_selling": bool(
                    footprint_available
                    and flow["sell_flow"] > flow["buy_flow"]
                    and flow["sell_imbalances"] > 0
                ),
            },
            "spoofing_detected": geometry["spoofing"],
            "executable_notional": self.executable_notional,
            "executable": filters["executable"],
            "minimum_notional": filters["minimum_notional"],
            "contracts": filters["contracts"],
            "exchange_filters": {
                "precision": market.get("precision"),
                "minimum_amount": filters["min_amount"],
                "contract_size": contract_size,
            },
            "precrash_observations": {
                "contract_version": "precrash_orderbook_observation_v1",
                "observational_only": True,
                "hard_gating_allowed": False,
                "promotion_allowed": False,
                "bid_depth_change_pct": round(bid_change, 4) if bid_change is not None else None,
                "ask_depth_change_pct": round(ask_change, 4) if ask_change is not None else None,
                "depth_churn_ratio": round(geometry["churn"], 4),
            },
            "source_capture": self._source_capture(
                trades,
                snapshots,
                market,
                trade_ttl_seconds=self.trade_ttl_seconds,
            ),
        }

    async def analyze(
        self,
        exchange: Any,
        symbol: str,
        first: Dict[str, Any],
        market: Dict[str, Any],
        *,
        preloaded_snapshots: list[Dict[str, Any]] | None = None,
        preloaded_trades: list[Dict[str, Any]] | None = None,
    ) -> Dict[str, Any]:
        """Analyze a causally fresh microstructure packet with REST fallback."""
        if not first:
            return {"approved": False, "reason": "missing live orderbook"}
        contract_size = self._contract_size(market)
        if contract_size is None:
            return {"approved": False, "reason": "invalid exchange filters: contract size unavailable"}
        if _exchange_has_no_swap_trades(exchange) and not self._preloaded_trades_are_usable(
            preloaded_trades, now=time.time()
        ):
            # CCXT fetch_trades can never serve this venue's swaps
            # (spot-only endpoint, always BadSymbol). Skip the doomed
            # REST fetch entirely and fall through to the next venue;
            # usable WS-preloaded trades still take the normal path.
            logger.warning(
                "Skipping REST microstructure for %s %s: no CCXT swap trades "
                "endpoint; WS-preloaded trades only",
                getattr(exchange, "id", "unknown"),
                symbol,
            )
            return {"approved": False, "reason": "missing live orderbook snapshots or trades"}

        snapshots, trades, error = await self._collect_evidence(
            exchange,
            symbol,
            first,
            preloaded_snapshots,
            preloaded_trades,
        )
        if error is not None or snapshots is None or trades is None:
            return {"approved": False, "reason": error or "missing live orderbook snapshots or trades"}

        now = time.time()
        snapshot_error = self._snapshot_validation_reason(snapshots, now=now)
        if snapshot_error is not None:
            return {"approved": False, "reason": snapshot_error}
        fresh_trades = self._fresh_trades(trades, now=now)
        if len(fresh_trades) < 20:
            return {"approved": False, "reason": "insufficient fresh trades"}

        geometry, geometry_error = self._orderbook_geometry(
            snapshots,
            contract_size=contract_size,
        )
        if geometry_error is not None or geometry is None:
            return {"approved": False, "reason": geometry_error or "invalid spread"}
        flow = self._trade_flow_metrics(fresh_trades, contract_size=contract_size)
        filters, filter_error = self._exchange_filter_metrics(
            market,
            best_bid=geometry["best_bid"],
            sell_vwap=geometry["sell_vwap"],
            buy_vwap=geometry["buy_vwap"],
            contract_size=contract_size,
        )
        if filter_error is not None or filters is None:
            return {"approved": False, "reason": filter_error or "invalid exchange filters"}
        return self._result_packet(
            geometry=geometry,
            flow=flow,
            filters=filters,
            market=market,
            trades=fresh_trades,
            snapshots=snapshots,
            contract_size=contract_size,
        )
