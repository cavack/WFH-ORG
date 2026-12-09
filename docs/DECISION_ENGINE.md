# Canonical Decision Engine

Every symbol receives one public entry decision:

`NO_TRADE | FORMING | ENTRY_READY | ACTIVE | LATE | INVALIDATED | EXPIRED | UNAVAILABLE`

Only `ENTRY_READY` is a proactive entry signal. `ACTIVE` means an earlier entry-ready event is now in progress; lifecycle `TRIGGERED` never means “enter now”.

## Readiness policy

The current `entry_policy_v2` uses hard invalidators plus weighted evidence. Its versioned bands are `ENTRY_READY >= 78`, `FORMING >= 55`, otherwise `NO_TRADE`, subject to mandatory timing/direction/execution checks and anti-chase. The Anti-Chase hard-extension boundary is `2 ATR`. Since 2026-12-09, cross-exchange confirmation contributes 0–5 readiness points but is no longer a hard entry gate, and the timing gate requires one confirmed timeframe (timing >= 5).

## Post-mortem risk policy (`entry_policy_v2`, `adaptive_signal_leverage_v3`)

The risk rules below come from the LBank USDT-perp post-mortem of 143 short positions (2026-09-14..2026-10-14, 48 memecoin/alt symbols): voluntary closes made +122.99 USDT while six liquidations lost −279.69 USDT, so the loss came from holding losing shorts without a hard stop until liquidation, not from the signals. A stop-loss counterfactual on the same sample (MEXC USDT-perp M5 klines as the price proxy; LBank publishes no futures klines) turned the period to +45.41 USDT at a 2% stop and +33.27 USDT at a 3% stop, while 5% and 8% stops still lost money. Leverage 5x or lower avoids all six liquidations; the worst adverse excursion in the month was +16.06%.

- **Hard stop, 2–3%.** The structural short stop distance is capped at 3% of entry, with 2% the preferred default (`position_calculator.MAX_STOP_DISTANCE_PCT`, `PREFERRED_STOP_DISTANCE_PCT`). A stop derived from a distant recent high is capped before the risk/TP math and re-enforced after tick alignment, so the persisted stop never exceeds entry + 3%. A setup whose stop sits wider than the cap fails closed (`NO_TRADE` with `STOP_DISTANCE_ABOVE_POLICY_CAP`) instead of emitting `ENTRY_READY`.
- **Leverage advisory, 3x–5x.** `recommend_signal_leverage` returns 3x–5x (`LEVERAGE_POLICY_VERSION "adaptive_signal_leverage_v3"`). 5x is the hard cap (liquidation threshold ~20%, above the worst observed +16.06% excursion) and 3x is the conservative tier (~33% room, twice the worst move). The stop ceiling encodes "a stopped trade loses at most ~10% of its isolated margin" (leverage x stop distance <= 10%): a 2% stop permits 5x, a 3% stop lands on the conservative 3x tier, and a stop wider than ~3.33% recommends no leverage at all. The legacy deterministic `get_leverage` (BTC/ETH 2x, else 3x) is retained unchanged for replay compatibility.
- **Per-symbol cool-down.** After a `STOP_FIRST` outcome on a symbol, no new `ENTRY_READY` is emitted for that symbol for the rest of the UTC day (one loss per coin per day). After a `LIQUIDATION` outcome, the symbol is suppressed for four hours, which covers the observed revenge-re-entry cluster (three WAL liquidations in ~3.5 hours on 2026-10-14). Suppression is SIGNAL_ONLY: it blocks `ENTRY_READY` with `SYMBOL_COOLDOWN_ACTIVE` and never places an order. The rule lives in `core/symbol_cooldown.py` and is applied by the live evaluation path from the outcome store; the historical replay calls the same module.
- **Time stop, ~2h.** A position that has not resolved within two hours is closed at the time stop (`TIME_STOP`, or `TP1_ONLY_TIME_STOP` when TP1 was banked first). Winners in the post-mortem sample were held 1.5h on average while liquidated positions were held 5.2h; the 2h cap leaves the average winner's hold intact and cuts the losing tail. The live outcome evaluator and settlement worker apply `DEFAULT_MAX_HOLD_SECONDS = 7200`; the historical replay applies the same constant through the shared settlement scan (`core/position_settlement.py`).

The two backtest modes (historical Backtest Lab replay and live forward-test) share this rule engine: the stop, leverage, cool-down, and time-stop logic lives in `core/` and both modes call it. See `docs/backtest-two-mode-design.md`.

## Hard invalidators

Examples include stale/missing mandatory market reference, invalid contract identity, invalid execution geometry, contradictory fresh market identity, and deterministic market-data veto conditions. These fail closed before Anti-Chase classification; stale or otherwise invalid evidence is not relabelled `LATE` merely because the price is extended.

## Anti-Chase ordering

Anti-Chase is mandatory, but it is a late-entry classification rather than a source of positive readiness:

1. Validate freshness and deterministic invalidators.
2. Compute readiness and mandatory direction/timing/execution gates.
3. Classify readiness below `55` as `NO_TRADE`.
4. Convert an otherwise `FORMING`, `ENTRY_READY`, or `ACTIVE` decision to `LATE` when extension is at least `2 ATR`.
5. Classify lifecycle `EXHAUSTED` as `LATE` independently of readiness.

Therefore Anti-Chase does not turn sub-`FORMING` evidence into `LATE`. New `LATE` packets persist explicit `late_origin` provenance (`ANTI_CHASE` or `LIFECYCLE_EXHAUSTED`) while `lifecycle_state` always reports the state of the current evaluation. Terminal retention preserves `late_origin` rather than freezing the displayed lifecycle state. A same-lifecycle, non-`EXHAUSTED` legacy packet may recover only when it predates this provenance field, has readiness below `55`, and has exactly `ANTI_CHASE_HARD_BLOCK`; current genuine Anti-Chase and lifecycle-`EXHAUSTED` terminals remain terminal, and material changes to lifecycle/origin/blockers are persisted in the immutable event history.

## Persistence

`ENTRY_READY` is an immutable event. It does not silently disappear. Later transitions are explicit (`ACTIVE`, `LATE`, `INVALIDATED`, `EXPIRED`) with timestamp, reason codes, evidence/model version, and provenance.

There is one user-facing readiness score. Research scores may exist internally but cannot become parallel actionable rankings.

Decision and policy changes are recorded in the [Model Change Ledger](MODEL_CHANGELOG.md).
