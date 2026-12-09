# Two-mode backtest design

Historical Backtest Lab replay **and** live forward-testing of the
post-mortem risk rules, sharing one rule engine. Status: design +
Mode 1 implementation + Mode 2 wiring, on local branch
`postmortem-hardening-2026-12-09` (NOT_DEPLOYED, no push, no PR).

## 1. The two modes, one rule engine

| | Mode 1 — historical replay | Mode 2 — live forward-test |
|---|---|---|
| What | Executed LBank positions replayed against MEXC M5 klines through the Backtest Lab | Live `ENTRY_READY` signals settled against live LBank 1m prices by the outcome recorder |
| Entry | Executed positions from the export (Phase A); signal re-derivation is Phase B | Live signals, as emitted |
| Engine | `core/lbank_replay.py` → shared scan | `core/lbank_signal_outcome.py` → shared scan |
| Report | Backtest Lab portfolio + signal-level reports | Execution-outcome report, `postmortem_rules` section |
| Money | USDT on executed quantities | No quantity: event counts, MAE/MFE, would-liquidate flags |

The stop / leverage / cool-down / time-stop logic lives in `core/` and
both modes call it. There is no separate re-implementation for live vs
historical — otherwise the comparison would be meaningless.

### Shared-engine proof (call graph)

| Rule | Canonical home | Mode 1 caller | Mode 2 caller |
|---|---|---|---|
| Stop scan (stop-first ordering, TP tracking) | `core/position_settlement.py::scan_short_position` | `core/lbank_replay.py::replay_position` | `core/lbank_signal_outcome.py::LBankSignalOutcomeEvaluator.evaluate` |
| Stop cap 3% / preferred 2% | `core/position_calculator.py::MAX_STOP_DISTANCE_PCT` (3.0), `PREFERRED_STOP_DISTANCE_PCT` (2.0) | bundle plans carry the capped stop; scan applies it | `core/entry_decision.py` fails setups wider than the cap closed (`STOP_DISTANCE_ABOVE_POLICY_CAP`); evaluator records compliance in `details.postmortem_rules` |
| Leverage cap 5x / 3x tier; liquidation threshold | `core/risk_manager.py::liquidation_threshold_pct` (100/leverage), `would_liquidate`; `LEVERAGE_POLICY_VERSION "adaptive_signal_leverage_v3"` | `replay_position` / `replay_variant` (`leverage=5.0`) | evaluator `_rule_assessment` (applied leverage from `trigger_metrics_json`); advisory attached to the decision packet |
| Per-symbol cool-down | `core/symbol_cooldown.py::suppression_for` | `replay_variant` (outcomes feed the next position's check) | `main.py::_symbol_cooldown_suppression` → decision packet `block_reasons: SYMBOL_COOLDOWN_ACTIVE` |
| Time stop ~2h | `core/lbank_signal_outcome.py::DEFAULT_MAX_HOLD_SECONDS` (7200) | `replay_position` (`max_hold_seconds=7200`, same constant) | settlement worker default `max_hold_seconds=7200`; evaluator `time_stop_ms` |

### Price-source topology: live vs replay (audit 2026-12-09)

The shared engine is the same code, but the two modes do NOT see
the same prices — and the backtest does not run Has's designed
fallback chain:

- **Mode 1 (replay)** reads hardcoded MEXC USDT-perp M5 klines
  (`~/workspace/lbank_hist/`, trimmed into the fixture). No chain
  runs at replay time; MEXC is the chain's 4th venue, used as the
  replay source by availability, not by design — the replay source
  is unchanged by the 2026-12-09 chain implementation.
- **Mode 2 (live)** settles against closed 1m trade OHLCV from the
  LBank reference-price layer (`main.py`, 30s refresh, swap-only,
  perp-filtered). LBank publishes no public futures klines, so the
  live feed is the LBank reference price, not a kline chain.
- **The designed chain** (LBank → Binance → Bybit → MEXC → KuCoin →
  OKX → Gate.io, all perp USDT futures, isolated margin) is now
  implemented as an ordered failover in `core/multi_exchange.py`
  (`PRICE_DATA_FALLBACK_CHAIN`, 2026-12-09; the old chain was
  Binance-first with 9 venues — binance, bybit, kucoin, okx, mexc,
  bingx, gateio, bitget, htx — no LBank). The chain probes each
  venue and falls through on failure, never hard-failing on one
  venue; LBank publishes no public futures klines, so the LBank
  step falls through today and starts succeeding automatically if
  LBank ever publishes them. The live feed is still the separate
  LBank reference-price layer, not this chain. `ProviderRegistry`
  failover is dead code (zero instantiations) — untouched.
- **Geo-blocks, verified from this VM 2026-12-09:** Binance futures
  HTTP 451, Bybit HTTP 403 (CloudFront). Gate.io futures returned
  HTTP 400 in an earlier test but HTTP 200 on re-check — the earlier
  400 was likely a malformed request, so Gate was an available
  fallback never tried.
- **Behavioural divergence (audit Area 3).** The shared-engine claim
  holds at the function level, not fully at the behavioural level:
  the replay passes no TPs, so the TP/ambiguity branches
  (`TP1_THEN_STOP`, `TP1_ONLY`, `AMBIGUOUS`) are Mode-2-only and
  unvalidated by replay — that is the decided F1a accounting
  (§2.1, 2026-12-09: TP1 banked is modeled via
  `TP1_ONLY_TIME_STOP`; TP2 runner outcomes stay Mode-2 only).
  Replay scans M5 bars while live settles on 1m bars, and the
  replay misses first-bar adverse moves; the time-stop anchor
  differs by up to 60s between modes. Early settlement is decided
  (§3.3, 2026-12-09): terminal events settle at their event time,
  so the live cool-down, the live liquidation cool-down and the
  live loss-cap walk now fire same-day.

## 2. Mode 1 — historical replay

### 2.1 What the harness replays

Executed positions, not re-derived signals (Phase A). The LBank export
has no signal record — only fills — and the scanner that produced the
signals needs 1m/15m/4h OHLCV plus orderbook, funding, open interest,
and CoinGecko/DexScreener history, none of which survives in the
dataset. Phase A therefore answers: **did the new risk rules save the
executed positions?** It cannot answer whether the signals themselves
were good. Phase B (signal replay) is specified in §6.

Each of the 143 FIFO positions is replayed as one Backtest Lab bundle
entry: an `OPEN` carrying a complete hash-bound plan from the canonical
planner, `MARK` events at each M5 bar close between open and exit, and
an explicit `CLOSE` at the exit the shared scan decides (stop, time
stop, or the actual close). Suppressed positions (cool-down variants)
emit no events — they were never opened — but are recorded as
`SUPPRESSED` signal rows.

### 2.2 Dataset manifest / provenance rule

- Source CSV: `lbank-perps-postmortem-2026-12-08.csv` (209 rows: 120 Open
  Short, 83 Close Short, 6 Forced Short; 48 symbols; Sep 14–Oct 14 2026).
- Prices: MEXC USDT-perp M5 klines, public API, no key, 45 symbols
  (1MBABYDOGE, PTB, PUMP have no MEXC perp: 6 positions, +4.53 USDT,
  counted at actual P&L). LBank publishes no futures klines, so MEXC is
  a proxy. Reconciliation: MEXC-computed actual P&L is −156.69 USDT,
  exactly the export's realized P&L sum.
- The in-repo fixture (`backend/tests/fixtures/lbank-postmortem/`) holds
  the CSV plus klines trimmed to the bars inside a position window
  (1,784 bars, copied verbatim). The full capture (45 × 8,929 bars,
  Sep 14 00:00 UTC – Oct 15 00:00 UTC) is too large to commit; the trim
  reproduces the full-capture totals exactly (verified). Provenance:
  `backend/tests/fixtures/lbank-postmortem/DATASET_PROVENANCE.md`.
- The bundle's dataset manifest (`manifest_<variant>.json`) is a
  SHA-256 sidecar over the source file hashes, the variant spec, and
  the rule parameters (v4.3.1 provenance pattern). The Lab request
  carries its hash as `dataset_manifest_hash`.
- **Kline-window correction (2026-12-09).** The first re-fetch used
  epoch constants 1789248000/1791926400, believed to be Sep 14–Oct 15
  UTC; they are in fact Sep 12 21:20 – Oct 13 21:20 UTC, 26h40m early,
  and missed all 18 Oct-14 rows including WAL's three liquidations.
  The stop variants then came out wrong (−84.24 at 2% instead of
  +45.41). The constants were corrected to 1789344000/1792022400
  (verified against `datetime`), the capture re-fetched, and the
  counterfactuals reproduced to the cent. Lesson recorded in the fetch
  script: never trust an epoch constant without converting it back to
  a date.

### 2.3 Bundle builder

`scripts/build_lbank_backtest_bundle.py` (thin CLI) over
`core/lbank_bundle.py`:

```
PYTHONPATH=backend/src:. python scripts/build_lbank_backtest_bundle.py \
    --variant stop_2pct --out-dir /tmp/lbank-bundles
```

Writes the unsigned bundle (`bundle_<variant>.json`, HMAC `"0"*64`),
the manifest sidecar, and a build report including the in-process Lab
replay reconciliation. Attest with `scripts/sign_backtest_bundle.py`
(operator-held `BACKTEST_ARTIFACT_HMAC_KEY`) before importing into the
Lab. Variants: `baseline`, `stop_2pct`, `stop_3pct`, `all_rules_2pct`,
`all_rules_3pct`.

Reconstruction choices (all documented in `core/lbank_bundle.py`):

- **Executed size, not re-sized.** The bundle replays executed
  positions, so the plan's size is solved to reproduce the executed
  quantity: the requested risk rate is inverted per position
  (`(qty + 1e-6) × risk_per_contract / equity`; the absolute guard
  defeats float flooring at the quantity step — a relative guard
  overshoots the step on the ~11M-coin PEPE positions). The question
  under test is the risk rules' effect on executed positions, not a
  sizing rule. The builder asserts every plan is `READY`, 5x, and
  sized exactly to the executed quantity; any failure aborts the build.
- **TP levels are fixed 1R/2R placeholders** (the export carries no TP
  levels). They exist only to satisfy the planner's reward/risk gate;
  the replay never uses them — exits are explicit `CLOSE` events.
  Mode-1 scope is therefore stop/time-stop-only: the replay passes no
  TPs to the shared scan, so the TP/ambiguity branches are Mode-2-only
  and unvalidated by replay (audit 2026-12-09, F1a). **Decision
  2026-12-09 (Has, via delegation): keep the current TP accounting
  in the replay.** TP1 banked is already modeled via
  `TP1_ONLY_TIME_STOP`; TP2 runner outcomes stay Mode-2 only. Do
  NOT pass additional TP branches into the replay.
- **Zero modeled cost rates** in the plan, because the export's actual
  fees are charged on the `CLOSE` event (`exit_cost` = open+close fee
  shares). Charging both would double-count.
- **Constraints are reconstructed** per position (observed at the open
  time, valid one day), not live-observed; the provenance sidecar says
  so. All leverage bounds are 5.0, so the post-mortem cap binds.
- **Per-symbol tick** is the smallest power of ten reproducing the
  export's prices exactly (entry decimals + 2 for the stop/TP
  arithmetic). PEPE needs 1e-12; a flat 1e-5 tick would round a
  0.0000041591 entry to zero.
- **No funding.** The export has no funding column, so no `FUNDING`
  events are emitted and `execution_cost_complete` is false. Funding
  was probably favourable to shorts in this sample; the reported
  totals are therefore conservative on that axis, and the flag says so.
- **Initial equity 10,000 USDT** (the scanner's default equity), the
  same value the planner sizes against and the replay starts from.

### 2.3.1 Sizing model: executed-size validation plus the $150 sized variant

The bundle and the acceptance table (§2.5) are in **executed size**:
they replay the quantities Has actually traded, so the numbers are a
validation of the risk rules on the real fills, not a sizing claim.
The bundle's 10,000 USDT initial equity is the planner's default; it
is not Has's account size and must not be read as one.

The **sized variant** (Has's rule, 2026-12-09) replays the same 143
positions on Has's account size: **capital $150; each entry's notional
is 25% of CURRENT equity, compounding** — P&L updates the equity and
the next entry sizes off the new equity, so entries grow after wins
and shrink after losses. Implementation: `core/lbank_replay.py`
(`replay_sized_variant`, `replay_sized_all_variants`); runner
`scripts/run_lbank_caps.py`; report
`backend/tests/fixtures/lbank-postmortem/caps_2026-12-09.json`.

- **Notional vs margin — flagged for Has to confirm.** "Deploys 25%
  of equity" is read as POSITION SIZE (notional) = 25% of current
  equity; at the 5x leverage cap the posted margin is therefore 5%
  of equity. The alternative reading (margin = 25% of equity,
  notional = 125% at 5x) scales every dollar figure in the sized
  variant by exactly 5x; percentages, verdicts, and cap levels as %
  of equity are unchanged under it, but dollar totals are not.
- The price path (stop / time stop / actual close) is the same shared
  scan as the executed-size replay; only the money is re-sized. Fees
  scale with the sized notional at the export's fee rate.
- The sized variant has no Lab bundle: the Lab portfolio uses the
  10,000 USDT initial equity and executed-size plans, so a sized Lab
  reconciliation is future work (see §7).

### 2.4 Metrics

Per variant, gross and net of the export fees: total P&L, win/loss
counts, liquidations (scan, high-based, exact), stopped count,
time-stopped count, suppressed count, maximum drawdown (Lab replay),
capacity rejects (Lab replay), per-position outcomes (signal rows).
Per-rule attribution is the variant table (§2.5): each rule alone and
combined, against the same baseline.

### 2.5 Acceptance run (2026-12-09, fixture == full dataset)

Scan totals, gross of the 20.04 USDT export fees:

| variant | scan gross | scan net | stopped | time-stopped | suppressed | liquidations |
|---|---|---|---|---|---|---|
| baseline (no rules) | −156.69 | −176.74 | 0 | 0 | 0 | 0 at 5x; 4 at 8x/10x; 7 at 11x |
| 1% stop | +17.09 | −2.95 | 58 | 0 | 0 | 0 |
| **2% stop** | **+45.41** | **+25.36** | 35 | 0 | 0 | 0 |
| **3% stop** | **+33.27** | **+13.23** | 21 | 0 | 0 | 0 |
| 5% stop | −39.45 | −59.49 | 19 | 0 | 0 | 0 |
| 8% stop | −98.77 | −118.81 | 8 | 0 | 0 | 0 |
| 2% stop + cool-down | +77.06 | +60.03 | 26 | 0 | 13 | 0 |
| 2% stop + time stop | +31.10 | +11.05 | 25 | 32 | 0 | 0 |
| all rules, 2% stop | +56.14 | +39.24 | 17 | 27 | 15 | 0 |
| all rules, 3% stop | +60.24 | +43.34 | 5 | 32 | 15 | 0 |

The 2% and 3% rows reproduce the post-mortem counterfactuals exactly
(+45.41 / +33.27). The 1%/5%/8% rows reproduce them too — the shared
scan is the same code the original test used, now with the rules
factored into `core/`.

Per-rule attribution (gross, vs baseline −156.69): the 2% stop alone
adds +202.10; the cool-down adds +31.65 over stop-only (it kills the
WAL Oct-14 revenge chain: 13 suppressed re-entries); the time stop
SUBTRACTS −14.31 vs stop-only (31.10 vs 45.41); combined +212.83.
The time stop's standalone contribution turned negative in the second
Codex round (PR #58, full-bar-coverage P1): time-stop exits now use
the last fully-covered bar's close, so the 2h exits give back much of
the stop's gain on this sample. The combined rules still beat
stop-only by +10.73 gross (56.14 vs 45.41), and the cool-down carries
that margin. The cool-down and time stop interact (not additive):
once the cool-down suppresses re-entries, fewer positions remain to
be time-stopped.

The cool-down counts fell after the Codex future-leak fix (PR #58):
a loss that resolves after a later position opens no longer
suppresses it, so the cool-down suppresses 13 re-entries instead of
25 and the all-rules totals fell from +94.32/+78.61 to +75.35/+58.44
(2%) and +84.42/+67.78 to +79.59/+62.69 (3%). The old totals were
flattered by lookahead; the new ones are the honest ones. After the
second Codex round (PR #58, full-bar-coverage P1): the time-stop
exits moved to the last fully-covered bar's close, so all-rules fell
again +75.35/+58.44 to +56.14/+39.24 (2%) and +79.59/+62.69 to
+60.24/+43.34 (3%), and the 2% stop + time stop row fell +49.78 to
+31.10. The old totals were flattered by post-cutoff bar values; the
new ones are the honest ones.

Lab replay reconciliation (portfolio-realizable, `RiskPolicy.v1`):

| variant | Lab gross | Lab net | capacity rejects | max drawdown | Lab liquidations |
|---|---|---|---|---|---|
| baseline | −133.89 | −150.49 | 30 | 1.71% | 0 |
| stop_2pct | +45.95 | +28.95 | 26 | 0.33% | 0 |
| stop_3pct | +31.84 | +14.92 | 27 | 0.61% | 0 |
| all_rules_2pct | +85.58 | +71.56 | 20 | 0.13% | 0 |
| all_rules_3pct | +76.75 | +62.53 | 24 | 0.13% | 0 |

The Lab replay reproduces the scan **exactly to the cent for every
position it admits** (verified: Lab gross == admitted scan gross,
Lab net == admitted scan net, all variants). The only divergence is
the Lab's capacity rule: `RiskPolicy.v1` allows at most 3 concurrent
open positions, while the sample peaks at 7 concurrent. Every skipped
open is reported with reason `PORTFOLIO_SLOT_CAP_REACHED` — 20–30 per
variant — and the rejected positions' scan P&L accounts for the whole
gap (e.g. stop_2pct: rejected positions were −0.54 combined, so the
Lab gross is 0.54 above the scan gross). This is a portfolio
realizability constraint, not a rule error: the historical positions
were opened without any concurrency limit, and the Lab correctly
refuses to pretend 7 simultaneous positions fit a 3-slot policy.
Do not "fix" it by raising the slot cap — that would change the
server-selected policy.

The Lab replay's liquidation count is a lower bound, not the exact
figure: `MARK` events carry bar closes, so an intrabar spike past the
liquidation price is missed by the replay (the scan, which uses bar
highs, is exact). At 5x both agree on zero (worst adverse +16.06%
vs the shared 20.0% threshold; the Lab's exact tiered liquidation
price sits ~19.2% above entry). At higher leverage use the scan's
count.

**Placebo check (2026-12-09).** Formal placebo, 500 runs per arm per
variant, seed 20261209, same shared scan, same fixture, same fees.
Runner `scripts/run_lbank_placebo.py`; full report with all samples in
`backend/tests/fixtures/lbank-postmortem/placebo_2026-12-09.json`.
Two arms: random entry times (same symbol, quantity, fees and hold
duration; entry at the then-current price; identical rules) and random
stops (same entries; each position's stop drawn i.i.d. uniform from
the tested levels {1, 2, 3, 5, 8}%).

| arm | variant | real gross | placebo median | placebo p95 | real percentile | verdict |
|---|---|---|---|---|---|---|
| random entry times | all rules, 2% stop | +56.14 | +0.94 | +58.92 | 94.8 | inside placebo |
| random entry times | 2% stop only | +45.41 | −0.28 | +68.76 | 88.6 | inside placebo |
| random stops | all rules, 2% stop | +56.14 | +44.29 | +62.76 | 82.4 | inside placebo |
| random stops | 2% stop only | +45.41 | −6.33 | +35.70 | 98.4 | beats p95 |

The verdict is mixed, stated plainly — and weaker than before the
Codex fixes (PR #58). After the second Codex round the combined
rules beat p95 against NEITHER placebo: random entries 94.8th
percentile (median +0.94, 26 of 500 runs beat +56.14) and random
stops 82.4th percentile (median +44.29, 88 of 500 runs beat
+56.14). The 2% stop alone does NOT beat the 95th percentile
against random entry times (88.6th percentile; 57 of 500
random-entry runs did better, best +314.44): in this regime,
tight-stop shorts profited at random entries too, so the stop-alone
profit is partly a regime effect. Two readings follow. First, the
stop LEVEL is better than a random level from the tested set (98.4th
percentile against random stops). Second, most of the all-rules
profit comes from the cool-down + time stop, not the stop level:
with those two rules, nearly every random-stop run was positive (min
−1.78, median +44.29) — the 2% stop adds the margin from ~44 to
~56. The random-stop arm is the binding constraint, and after the
second round the entry-time arm joins it below the bar: with the
lookahead removed, the rules' edge over a random stop choice AND
over random entry times is no longer proven at the 95% bar. The
backtest verdict (profitable in every sizing and calibration) stands;
the placebo claim does not extend to 95% significance.
A pure permutation of per-position outcome P&Ls was not run: the sum
is invariant under permutation, so it cannot test anything; the
entry-time arm is the permutation placebo that preserves the structure
while breaking the entry-to-price-path link.

**Sized variant ($150, 25% of current equity, compounding) — 2026-12-09.**
Same 143 positions, same klines. Runner `scripts/run_lbank_caps.py`;
report `backend/tests/fixtures/lbank-postmortem/caps_2026-12-09.json`.

| variant | gross | net | stopped | time-stopped | suppressed | equity end | max drawdown |
|---|---|---|---|---|---|---|---|
| baseline (no rules) | −13.67 | −19.56 | 0 | 0 | 0 | 130.44 | 26.89 (17.09%) |
| 2% stop | +17.62 | +11.45 | 35 | 0 | 0 | 161.45 | 9.69 (6.28%) |
| 3% stop | +19.99 | +13.74 | 21 | 0 | 0 | 163.74 | 10.08 (6.42%) |
| all rules, 2% stop | +18.83 | +13.44 | 17 | 27 | 15 | 163.44 | 6.51 (4.26%) |
| all rules, 3% stop | +22.51 | +17.10 | 5 | 32 | 15 | 167.10 | 5.74 (3.76%) |

Two readings. First, the verdict holds at Has's size: all-rules 2%
turns $150 into $163.44 (+9.0%) with a 4.26% max drawdown, against
$130.44 (−13.0%) and a 17.09% drawdown with no rules. Second, sizing
changes the 2%-vs-3% ranking slightly: under compounding the 3% stop
edges out the 2% stop (+19.99 vs +17.62 gross), while in executed
size the 2% stop wins (+45.41 vs +33.27) — early wins compound into
bigger later positions, so the ranking is size-dependent and neither
stop is dominant. After the Codex future-leak fix (PR #58) the
all-rules ranking flipped: 3% now beats 2% in both sizings
(executed +60.24 vs +56.14, sized +22.51 vs +18.83).

**LBank venue calibration (2026-12-09) — the numbers for LBank
futures perp USDT.** The locked totals above fill stops at the stop
price with zero slippage and no spread. The calibration replaces
that with measured LBank venue parameters
(`core/lbank_venue.py`, fixture
`backend/tests/fixtures/lbank-postmortem/lbank_venue_2026-12-09.json`,
snapshot 2026-12-08T23:41:19Z; runner
`scripts/run_lbank_venue_calibration.py`, report
`backend/tests/fixtures/lbank-postmortem/lbank_venue_calibration_2026-12-09.json`):
per-symbol spread from the live order book, the 20-level ask book
(depth walk for the position's own notional), the price tick (stop
rounded to the nearest tick), min order cost/volume, max leverage,
and funding rates; modeled exits (stop or time stop) are charged the
measured taker fee, 6 bps on the exit notional, instead of the
historical close-leg fee. The locked model is unchanged — the
calibration is an opt-in layer (`venue=...` on the replay
functions), so the locked pins still hold exactly.

Executed size (gross / net, fees in the net):

| variant | locked gross / net | LBank-calibrated gross / net | delta gross |
|---|---|---|---|
| baseline (no rules) | −156.69 / −176.74 | −156.69 / −176.74 | 0.00 |
| 2% stop | +45.41 / +25.36 | +30.83 / +10.91 | −14.57 |
| 3% stop | +33.27 / +13.23 | +27.94 / +8.01 | −5.33 |
| all rules, 2% stop | +56.14 / +39.24 | +42.11 / +25.24 | −14.04 |
| all rules, 3% stop | +60.24 / +43.34 | +55.03 / +38.17 | −5.22 |

(Deltas are from the unrounded totals; the rounded columns differ
by up to 1 cent.)

Sized ($150, 25% of current equity, compounding):

| variant | locked gross / net (equity end) | LBank-calibrated gross / net (equity end) | delta gross |
|---|---|---|---|
| baseline (no rules) | −13.67 / −19.56 (130.44) | −13.67 / −19.56 (130.44) | 0.00 |
| 2% stop | +17.62 / +11.45 (161.45) | +11.85 / +5.80 (155.80) | −5.77 |
| 3% stop | +19.99 / +13.74 (163.74) | +18.98 / +12.77 (162.77) | −1.01 |
| all rules, 2% stop | +18.83 / +13.44 (163.44) | +12.98 / +7.66 (157.66) | −5.85 |
| all rules, 3% stop | +22.51 / +17.10 (167.10) | +21.25 / +15.87 (165.87) | −1.26 |

The verdict does NOT change: all-rules 2% stays profitable in both
sizings (executed +42.11/+25.24, sized +12.98/+7.66, equity
$157.66, max drawdown $7.34 / 4.81%), and it stays above the generic
worst cell (executed +34.70, sized +11.68). What changes is the
margin, and one ranking. The stop alone takes the biggest hit
(executed −14.57 gross, net +25.36 → +10.91): 35 stops each pay the
full spread on both legs, and the decomposition reconciles to the
cent — entry spread $6.49, stop-fill spread $6.62, depth walk $1.34,
tick rounding $0.13. The spread is the story, not depth: the walk
is $1.34 of the $14.57. All-rules costs more (−14.04) because the
cool-down suppresses fewer stops (17 stops, 27 time stops): entry
spread $6.58, stop-fill spread $4.86, walk $0.31, time-stop fill
$2.20, rounding $0.09 — the entry spread is the biggest single
piece, and the time-stop fill is a cost the generic grid did NOT charge
(time-stop fills were free in the old grid). And the sized 2%-vs-3%
ranking now favours 3%: all-rules 2% +12.98/+7.66 vs all-rules
3% +21.25/+15.87 — gross differs by $8.27, net by $8.21. On
executed size 3% also wins (+55.03 vs +42.11). So under
LBank friction the choice between 2% and 3% on the $150 account is
now decided in favour of 3% by this sample; the 2% stop's edge was
a large-notional effect inflated by the cool-down lookahead. The baseline is untouched by the calibration (no modeled
exits, fees actual), and the stop counts, time-stop counts,
suppressions and liquidations are identical to the locked run in
every variant — the calibration prices fills, it does not change
which positions stop.

**Loss caps (2026-12-09) — DONE, null on the headline variant.**
Per-day loss cap 5% of current equity ($7.50 at $150) and
per-coin-per-day cap 2% ($3.00), tested over the grid per-day
2%/5%/10% × per-coin 1%/2% (`core/loss_caps.py`,
`LOSS_CAP_POLICY_VERSION = "loss_caps_v1"`). Semantics: when the
day's realized net loss (or that coin's day loss) reaches the cap,
further NEW positions are suppressed for the rest of that UTC day
(`SUPPRESSED` rows, reason `DAY_LOSS_CAP` / `COIN_DAY_LOSS_CAP`,
per-coin checked first); a cap never closes an open position and
never changes a recorded outcome. The caps run in both modes through
the shared code: the replay (`replay_sized_variant`, `loss_caps=True`)
and the live path (`main.py` `_loss_caps_suppression`, wired into the
entry decision as `LOSS_CAP_ACTIVE`, fed by a sized-ledger walk over
settled outcomes from $150 at 25% — the evaluator records
`details.postmortem_rules.realized_return_pct` for the walk; AMBIGUOUS
outcomes carry no return and are skipped, live fees are unknown and
counted as 0).

| variant (sized) | gross | net | caps-suppressed | by reason |
|---|---|---|---|---|
| all-rules 2% + caps, coin 1.0% | +18.83 | +13.44 | 0 | — |
| all-rules 2% + caps, coin 2.0% | +18.83 | +13.44 | 0 | — |
| stop 2% + caps 5%/2% | +20.26 | +14.30 | 4 | coin 4 |
| baseline + caps 5%/2% | +2.34 | −3.27 | 9 | day 2 + coin 7 |
| baseline, day cap only 5% | +1.02 | −4.68 | 7 | day 7 |
| baseline, coin cap only 2% | −2.64 | −8.24 | 7 | coin 7 |

The caps add nothing to all-rules 2% in any grid cell — and that
null result is now the honest one. The 3 firings the grid showed
after the first Codex round were themselves an artefact: the
cap-ledger check counted losses that had not resolved yet when the
suppressed positions opened (second Codex round, PR #58, Bht1m).
Once the ledger is restricted to outcomes resolved by open time,
the tightest coin cap (1.0% of $150 = $1.50 per coin-day) never
reaches its threshold on this variant, and the day cap never fires
either. The caps are a safety net for weaker rule sets, not an
enhancer of the good one: on the baseline they alone lift −19.56
net to −3.27 (9 suppressions), and on stop-2% alone they add +2.85
net (4 coin-cap firings). On the baseline the per-day cap now
recovers more than the per-coin cap (day-only −4.68 vs coin-only
−8.24) — the old reading (coin cap does nearly all the work) was
the same lookahead: the coin cap's extra firings were triggered by
same-coin losses that resolve late, mostly after the re-entries
they would have blocked. The headline defaults stay 5% day / 2%
coin: no level in the grid changes the all-rules result, so the
choice is a risk preference, not a fit.

**Time-stop horizon, one line (2026-12-09).** Dropping the 2h time
stop entirely gives all-rules 2% +77.06 gross executed (+23.05
sized) vs +56.14 (+18.83) with it — the 2h stop costs ~$20.92 gross
executed (~$4.22 sized) but cuts the sized max drawdown from $8.78
to $6.51. The 2h rule stays LOCKED. The 72h figure is the PUMP LOOKBACK (§6), not a hold time;
no 24h/72h hold was tested and none is proposed.

### 2.6 Perturbation check (2026-12-09)

All-rules bundle (base 2% stop / 2h hold, +56.14):

| perturbation | total |
|---|---|
| stop 1.5% (−25%) | +53.47 |
| stop 2.5% (+25%) | +64.20 |
| hold 90 min (−25%) | +43.03 |
| hold 150 min (+25%) | +79.36 |

The verdict (the rules turn the period profitable) holds in both
directions for both parameters and degrades gradually. The hold
asymmetry is informative: a 90-minute hold cuts winners short
(33 time stops vs 20 at 150 min), so 2h sits near the sweet spot.
The cool-down durations were not perturbed: the 4h liquidation
cool-down covers the observed 3.5h revenge cluster, and 3h/5h (±25%)
both still cover it, so the verdict is insensitive by construction.
Placebo ran 2026-12-09 — mixed verdict, see §7 and the §2.5 placebo
table: the combined rules beat p95 in both arms, the 2% stop alone
does not beat p95 against random entry times.

### 2.7 What a run can and cannot claim

- `strategy_equivalent` is always `false`. A successful replay is
  research evidence about the risk rules on executed positions, not a
  validated strategy and not a profitability claim.
- The STRICT / walk-forward / holdout gates still apply before any
  promotion claim. This sample is one month, 143 positions, 48
  symbols, all short, all memecoin/alt perps in a single regime.
- The replay cannot validate the entry trigger (Phase A replays
  executed positions; the signals' quality is out of scope).
- Costs are the export's actual fees only in the locked totals.
  Funding is unknown in the locked model
  (`execution_cost_complete=false`); slippage is not modeled in the
  locked totals (fills assumed at the stop price, same as the
  original counterfactual) — see §2.8 for the friction sensitivity
  and the LBank venue calibration, which prices measured spreads,
  depth, ticks and funding and finds funding negligible (+$0.03 on
  all-rules 2% executed at today's rates).
- MEXC prices proxy LBank prices. Aggregate P&L matches the export
  exactly, but per-position marks may differ by the venue spread.

### 2.8 Execution realism (2026-12-09)

Has's requirement: the numbers must include spread, slippage,
exchange games, stop hunts, and anything where a few small numbers
could ruin the result. Runner `scripts/run_lbank_execution_realism.py`;
report
`backend/tests/fixtures/lbank-postmortem/execution_realism_2026-12-09.json`;
implementation `core/execution_realism.py` (analysis) plus
replay-only sensitivity knobs on `replay_position` /
`replay_variant` / `replay_sized_variant`
(`entry_spread_bps`, `stop_slippage_pct`, `stop_buffer_pct`,
`stop_trigger`) and on the shared scan (`stop_trigger`, default
`"touch"` — the live evaluator never passes it, so live behaviour is
unchanged). No locked rule changed; the tables are for Has's decision.
Nets here are exact gross minus exact fees, rounded to 2dp from the
unrounded components — e.g. stop-2% is 45.4060 − 20.0419 = 25.3641 →
+25.36. Subtracting the rounded components instead (45.41 − 20.04 =
25.37) is off by a cent and is not used anywhere; every net in this
document follows the unrounded convention.

**Assumptions, stated.** Until 2026-12-09 no LBank spread data was
available (the export has no spread column, and LBank publishes no
futures klines), so the spread range above is a sensitivity, not a
measurement. The scanner's own friction gate (`quantumshort` §4.3:
spread < 0.02% scores 10, 0.02–0.04% scores 5) shows spreads of
2–4 bps were the normal band it traded in; the grid tests 5/10/20
bps anyway. Entries are real LBank fills, so the spread leg is a
conservative extra cost (what a live re-entry would pay on top of
historical fill quality), not the historical spread. Stop fills are
the modeled gap: a stop-market fills at the next available price,
worse than the trigger. Time-stop fills are at the bar close with
no added slippage in the generic grid; actual closes are real
export fills and take no friction. The LBank calibration below
replaces the generic range as the central case — and, unlike the
generic grid, it DOES charge time-stop exits the ask-side fill
cost. The old grid stays as the stress case.

**Friction grid (gross / net): entry spread × stop-fill slippage.**

| variant | spread 0, slip 0 | spread 10 bps, slip 0.25% | spread 20 bps, slip 0.5% (worst) |
|---|---|---|---|
| stop 2%, executed | +45.41 / +25.36 | +28.30 / +8.26 | +11.20 / −8.84 |
| stop 2%, sized | +17.62 / +11.45 | +12.54 / +6.47 | +7.62 / +1.62 |
| all-rules 2%, executed | +56.14 / +39.24 | +45.42 / +28.52 | +34.70 / +17.79 |
| all-rules 2%, sized | +18.83 / +13.44 | +15.22 / +9.89 | +11.68 / +6.40 |

The all-rules verdict survives even the worst cell (+34.70 gross
executed, +11.68 sized — friction costs ~38% of gross). The stop
alone does not: at the worst cell it is net-negative executed
(−8.84) and barely positive sized (+1.62). At the mid-range
(10 bps + 0.25%) the stop alone keeps +28.30 / +8.26 executed.

**LBank venue calibration (2026-12-09) — the central case.** The
generic range above is now the stress case only. Measured live
from LBank on 2026-12-09 (ccxt, no key): instrument parameters and
a 20-level order book for all 48 historical symbols plus EDEN /
RIVER / DOGE as cross-checks; fees from Has's own export (203
trades, $35,544 notional, $20.04 fees — verified in the repo: 182
taker rows at exactly 6.00 bps, 21 maker rows at exactly 2.00 bps,
6 liquidation rows at 6.00 bps). Fixture
`backend/tests/fixtures/lbank-postmortem/lbank_venue_2026-12-09.json`
(snapshot 2026-12-08T23:41:19Z); implementation
`core/lbank_venue.py`; runner
`scripts/run_lbank_venue_calibration.py`; report
`backend/tests/fixtures/lbank-postmortem/lbank_venue_calibration_2026-12-09.json`;
tests `backend/tests/test_lbank_venue.py` (17 tests). The
calibrated acceptance tables are in §2.5; this section is the
venue evidence behind them.

- Fees: taker 6.0 bps, maker 2.0 bps (median; range 2.0–6.0). The
  export's per-trade fees are already in the replay; the modeled
  exit leg (a stop-market or time-stop close is a taker fill) is
  charged 6 bps on the exit notional instead of the historical
  close-leg fee. The change is tiny: the modeled-exit fees come out
  $0.12 BELOW the historical close fees on stop-2% executed
  ($0.06 on all-rules 2%) — stops exit below the historical close
  prices, so the exit notional is smaller. All 83 historical closes
  were taker; the 21 maker rows are all opens (limit entries).
- Spreads (snapshot): median 3.93 bps, mean 9.41, min 0.27 (PEPE),
  max 175.44 (CASHCAT). Only two symbols above 20 bps (CASHCAT
  175.44, ZETA 52.03); 8 above 10 bps. Thin-coin spreads MOVE
  between snapshots — EDEN read 2.44 bps at 23:39:16Z and 9.66 bps
  at 23:41:19Z — so the snapshot is a point estimate, not a stable
  average; the median is the stable number. The task's live values
  (EDEN 6.0, PEPE 0.5, DOGE 2.1, RIVER 1.6, ZETA 3.9 bps) sit
  inside the same band. The old 5/10/20 bps range is kept only as
  the stress case.
- Depth: a $37.50 sized order exceeds the top ask level on 5
  symbols in this snapshot (1INCH $32.09, 4USDT $16.26, CYS
  $20.26, MAGIC $31.51, PLAY $22.57) but the walk at $37.50 is at
  most 1.22 bps (CYS) — depth is not the binding cost at Has's
  size. At max executed notional the worst walk is 9.69 bps
  (CASHCAT, $740.85 notional), then 4USDT 8.46 and WAL 6.06; the
  20-level book fills every historical position (depth-unfilled 0
  in every variant). Top-of-book depth is thin on small coins
  (EDEN ~$769/$810, RIVER $107/$189, ZETA $317/$45 in the task's
  read) vs deep on DOGE/PEPE ($42k/$58k).
- Min order cost $5.00 on every symbol; the $37.50 notional clears
  it everywhere and the smallest executed position ($5.61) clears
  it too — zero min-cost and zero min-volume violations in either
  sizing. The $5.61 position is the closest to the line.
- Max leverage 20–75x per symbol (EDEN 50, PEPE 75, DOGE 75,
  RIVER 20, ZETA 75, TIA 75, WAL 50; minimum across the universe
  10x on TAKE). The 5x cap is inside all of them — no symbol is
  leverage-constrained at 5x.
- Price ticks (EDEN 1e-05, PEPE 1e-10, DOGE 1e-05, RIVER 1e-04,
  ZETA 1e-05, TIA 1e-04): the stop is rounded to the nearest tick
  in the replay. Max rounding effect is 2.49 bps on a stop level
  (ARK position 48; CASHCAT +2.31, SAGA +2.19) — $0.13 of P&L on
  stop-2% executed, $0.01 on all-rules 2%. Negligible, but real
  and now priced.
- Funding: median 0.00005 per 4h interval (0.5 bps), max +0.00074
  (PLAY), min −0.004775 (ZETA — re-confirmed on a second fetch,
  real, not a glitch; ZETA shorts pay ~48 bps per 4h right now).
  Outliers above 0.0004: ZETA −0.004775, VANA −0.000902, PLAY
  +0.000744, 4USDT +0.000481, POWER +0.000451. The central case
  models funding as 0 and the sensitivity is reported separately:
  at today's rates with exact 4h-timestamp crossing, all-rules 2%
  funding is −$0.04 executed (−$0.01 sized) — effectively zero —
  and the baseline is +$0.68 executed (+$0.12 sized). ZETA is the only material case:
  one $212 position, and even if its −48 bps rate persisted
  through a funding timestamp it costs ~$1.01 executed (~$0.18
  sized). Funding does not move any verdict.
- Liquidation: the calibrated 100/leverage threshold is unchanged,
  with the 50x WAL account-level gap still noted (see the late-
  liquidation paragraph below).

One modelling difference from the generic grid, stated plainly:
the generic grid charged time-stop exits 0, while the LBank
calibration charges them the same ask-side fill cost (spread +
walk) as a stop exit — a live market close of a short pays the
ask. That is $2.20 of the all-rules 2% executed delta and $2.34
of the all-rules 3% delta. The calibrated all-rules totals
(+42.11 / +55.03 executed) still sit ABOVE the generic worst
cell (+34.70 / +45.10) even while charging a cost the generic
grid did not have.

**Stop hunts.** Of the 35 stops in stop-2%, 11 fired on a wick that
ran less than 0.1% past the stop (31%), 18 less than 0.25% (51%);
median exceedance 0.21%, max 2.92%. In all-rules 2% (17 stops), 5 of
17 are under 0.1%. Two confirmation rules were tested. A 0.1%
trigger buffer (stop fires only when the high exceeds the stop by
0.1%, fill at the buffered level) SUBTRACTS profit — stop-2%
+45.41 → +43.93, all-rules +56.14 → +54.78 — so the marginal
touches were mostly real adverse moves that continued, not hunts
that reverse. A close-beyond rule (stop fires only when a bar
CLOSES beyond the stop, fill at the close) is a harsh stress, not
the expected fill model: stop-2% falls to +22.44 / +2.40 net
(stopped 35 → 28), while all-rules barely moves (+57.39, stopped
17 → 11, suppressed 15 → 15) because the cool-down + time stop
already remove most stop-dependence. The realistic fill model is
touch + slippage (the grid above); close-beyond bounds the bad case.

**Price noise.** All proxy bars shifted ±0.1% / ±0.25% (entry fixed:
it is the real fill), stop-2% and all-rules-2%, both sizings. The
verdict holds in every cell. All-rules 2% executed ranges +38.50
(+0.25% shift) to +70.84 (−0.25%), base +56.14; sized +15.31 to
+24.49, base +18.83. Stop-2% executed ranges +45.28 to +59.94,
base +45.41 — the +0.25% shift is nearly flat (+45.28) because a
stopped position loses the fixed 2% either way; the −0.25% shift
avoids stops and adds profit. A few small numbers do not flip the
result; the worst noise case costs all-rules ~$18 gross executed.

**Late liquidation — known gap, threshold NOT changed.** The 6
forced events, theoretical 100/leverage threshold vs quantity-
weighted adverse at the close: KAS 11x, 9.09% vs 9.05% (loss
−99.6% of margin); 4USDT 11x, 9.09% vs 9.14% (−100.6%); TIA 8x,
12.50% vs 12.44% (−99.5%); WAL 19:31 8x, 12.50% vs 12.05%
(−96.4%); WAL 20:40 10x, 10.00% vs 9.94% (−99.4%); WAL 23:01
50x, 2.00% vs 6.47% (−323.3%). Five of six liquidated at 96–101%
of position margin: the theoretical threshold is calibrated for
8–11x, and the MEXC proxy tracks the LBank liquidation prices to
within half a percent. The single exception is the 50x WAL event:
the account kept the position alive ~3× past its isolated margin
until an account-level liquidation — the same event liquidated a
position that was IN profit (−0.09), which an isolated-margin
model cannot produce. Zero non-forced positions survived past the
8x/10x/11x thresholds (the 20 "survivors" past the 50x threshold
were not at 50x — typical leverage was 8x — so that count is not
evidence about the 50x threshold). `would_liquidate` stays as the
conservative isolated-margin bound; the gap matters only for the
no-stop baseline assessment, not for any rule variant (all-rules
liquidations are 0 at 5x, far below the 20% threshold).

## 3. Mode 2 — live forward-test

Live means forward-testing of live signals under the same rules,
not live trading. Nothing here places orders; `LIVE_TRADING_ENABLED`
stays `false`.

### 3.1 What already existed

- The live outcome evaluator and settlement worker already call the
  shared scan (`scan_short_position`) with the 2h time stop
  (`DEFAULT_MAX_HOLD_SECONDS = 7200`).
- Live signals already carry the capped stop (decision layer fails
  wider stops closed) and the capped leverage advisory (3x–5x).
- Cool-down suppression already blocks `ENTRY_READY` on the live path
  and is recorded on the decision packet
  (`block_reasons: SYMBOL_COOLDOWN_ACTIVE`).

### 3.2 What this change adds

- **Evaluator rule assessment** (`core/lbank_signal_outcome.py`,
  `LBankSignalOutcomeEvaluator._rule_assessment`): every settled
  outcome packet now carries `details.postmortem_rules` — stop
  distance vs the 3% cap, applied leverage, liquidation threshold,
  exit-aware max adverse (measured only up to the exit, never past
  it), `realized_return_pct` (the settled price return in percent;
  `None` for an ambiguous intrabar path, which is unknown rather
  than guessed), and `would_liquidate`. A stop-first or TP2 exit can
  never liquidate (the stop fills first, same model as the
  historical replay); an ambiguous intrabar path leaves the flag
  unknown instead of guessed. Stored in the existing `details_json`
  column — no schema migration.
- **Loss-cap suppression on the live path** (`core/loss_caps.py`,
  `main.py` `_loss_caps_suppression`): the store's settled outcomes
  (`settled_outcomes_with_details`, oldest first) are walked into a
  sized equity ledger from $150 at 25% sizing
  (`sized_ledger_from_settled`), and the shared cap policy (per-day
  5%, per-coin-per-day 2% of current equity) suppresses new entries
  for the rest of the UTC day (`LOSS_CAP_ACTIVE` on the decision
  packet, alongside `SYMBOL_COOLDOWN_ACTIVE`). Same fail-open
  posture as the cool-down: a store-read failure logs and proceeds
  unsuppressed. Live fees are unknown and counted as 0 in the walk,
  and AMBIGUOUS outcomes (no recorded return) are skipped — both
  are documented limitations, not silent assumptions.
- **Forward-test reporting**
  (`core/lbank_execution_outcome_report.py`): the outcome report
  (`GET /api/execution-outcome-validation`) now carries a
  `postmortem_rules` section — top-level over all settled outcomes and
  per execution-status group — with stop-cap compliance counts,
  would-liquidate count, time-stop / stop-first counts, and applied
  leverage median/max. It also reports `suppressed_decisions.count`
  (entry decisions cool-down suppressed since the earliest signal in
  the report, read from `entry_decision_events`). This is the live
  counterpart of the historical variant table: same event vocabulary,
  same rules, same attribution shape. Live signals carry no quantity,
  so there is no live P&L column — the forward test compares event
  counts and liquidation flags, not USDT.
- **Tests**: evaluator rule-assessment cases
  (`test_lbank_signal_outcome.py`) and a report-aggregation case
  (`test_lbank_execution_outcome_report.py`).

### 3.3 Early settlement — DECIDED 2026-12-09 (Option A)

**Decision (Has, via delegation).** Terminal events settle at
their event time instead of waiting the 24h horizon
(`DEFAULT_HORIZON_SECONDS = 86_400`): `STOP_FIRST`, `TIME_STOP`
and `TP1_ONLY_TIME_STOP` settle early — at the event time (the
2h time stop + the worker's small offsets), not at maturity.
Runners (TP1 banked, still open toward TP2) and `AMBIGUOUS`
outcomes keep the 24h horizon. The strict-three scope is pinned
by test (`test_worker_defers_decisive_tp2_until_full_horizon`);
the one-line extension point is `EARLY_SETTLEMENT_STATUSES` in
`core/lbank_signal_outcome.py`.

**Two-track accounting.** The settlement worker checks full
maturity first (basis `"matured"`), then the early set (basis
`"early"`), so a terminal event settled at a mature cycle is
labeled `"matured"`, not `"early"`. Every settled row carries
`details["settlement"]["basis"]`; the outcome report
(`core/lbank_execution_outcome_report.py`) counts early / matured
/ unlabeled rows separately (`settlement_basis`), and the
mature-settlement coverage rate counts settled rows among mature
signals only, so early rows cannot inflate it. 24h coverage
numbers stay comparable.

**What it unblocks.** The live per-day cool-down, the live
liquidation cool-down and the live loss-cap walk now fire
same-day for terminal events: they read settled rows, and
settled rows now land at the event time. The audit's Area-3
consequence (cool-down never fires, liquidation cool-down dead
code, loss-cap walk a day late) is closed by this decision.

**F4b — liquidation writer.** The evaluator
(`core/lbank_signal_outcome.py`) now writes `LIQUIDATION` status
when `would_liquidate` is true at settlement, so the 4h
liquidation suppression has a writer. Any liquidation also counts
as a loss for the per-symbol loss cool-down
(`LOSS_OUTCOME_STATUSES = {"STOP_FIRST", "LIQUIDATION"}` in
`core/symbol_cooldown.py`).

## 4. Reference material: reused, left out, and why

### 4.1 v4.3.1 backtest system (Drive, hassanpour367)

Reused as design, not copied as code:

- **Provenance (SHA-256 sidecars).** The bundle manifest is a
  hash-bound sidecar over source file hashes, variant, and rule
  parameters; the Lab request carries its hash. A bundle whose
  dataset changed without a manifest change is rejected by
  construction (the hash would not match).
- **Explicit operator-supplied fees, no defaults.** The plan's modeled
  cost rates are zero *explicitly* because the export's actual fees
  are charged on `CLOSE`; the choice is written in the builder, not
  assumed silently.
- **Real funding attached to the first candle after settlement — left
  out.** The export has no funding column, so there is nothing to
  attach. The bundle records `execution_cost_complete=false` instead
  of inventing funding.
- **Walk-forward structure — adapted, not copied.** The Lab contract
  has no walk-forward endpoint; the variant table (§2.5) plus the
  perturbation check (§2.6) play that role for this dataset. A
  walk-forward split of the 143 positions would leave each fold too
  small to read (the sample is one month); it belongs to the Phase B
  dataset, not this one.
- **Stop-first same-bar ambiguity.** The shared scan resolves it the
  same way (stop first); the live evaluator additionally records
  `AMBIGUOUS` when a bar touches both stop and TP1, and the
  liquidation flag is left unknown there.
- **Metrics (win rate, PF, drawdown, median hold).** The Lab replay
  reports drawdown and per-position outcomes; PF/expectancy over the
  admitted positions are computable from the signal rows. Median hold
  is not reported — the positions' holds are execution artifacts of
  the original trading, not of the rules.
- **No live capture via ccxt.** The dataset was already captured;
  adding a ccxt dependency to replay it would be pure weight.
- **LBank as price source — forbidden.** LBank publishes no futures
  klines; MEXC is the proxy, with the aggregate reconciliation in
  §2.2.

### 4.2 The dropped old backtester (cavack/nwfh, 1,375 lines)

NOT restored. Its reusable ideas: the metrics set (win rate, profit
factor, expectancy, equity curve, max drawdown) and the per-trade
attribution table — both already present in the Lab replay + variant
table. Its conflicting ideas, deliberately left out:

- **TP1/TP2/TP3 partial closes (30/40/30).** The Lab contract
  replays whole positions with explicit `CLOSE` events; partial
  closes have no event type and would break the deterministic replay.
- **SQLite mistake journal / self-learning.** The Lab performs no
  database writes on replay; learning from outcomes belongs to the
  research loop, not the replay.
- **$200 capital, 2% risk/trade sizing.** The bundle replays executed
  sizes (§2.3); a sizing rule is a separate decision, not part of
  validating the risk rules.
- **Funding credited as profit.** No funding data exists in this
  sample; crediting modeled funding would invent P&L.

### 4.3 quantumshort scanner (Drive, hassanpour44)

Read as the signal-side reference for Phase B. What it establishes:

- The scanner that generated the Sep–Oct 2026 shorts had **no hard
  stop** (stop = `max(sweep_high, entry×1.002)×1.003`, structural and
  unbounded), **no leverage cap** in the executed path (scanner cap
  ≤3x, executed 8–50x), **no cool-down, no per-day loss limit, no time
  stop, no max hold, no liquidation branch**. Dedup blocked only a
  concurrent position per symbol; re-entry after a close was
  immediate. The new rules are therefore a genuine change, not a
  restatement of the scanner's logic.
- Its signal definition (1m sweep of the 15m swing high + close back
  + CHOCH + volume spike, CVD divergence, VWAP bands, PDH/Asia high)
  is the specification Phase B must re-derive — see §6.

## 5. How to run it

```bash
# Acceptance test (fixture-based, runs in the suite)
PYTHONPATH=backend/src:. pytest -q backend/tests/test_lbank_backtest_bundle.py

# Full-dataset bundle + in-process Lab replay + reconciliation
PYTHONPATH=backend/src:. python scripts/build_lbank_backtest_bundle.py \
    --csv ~/workspace/lbank-perps-postmortem-2026-12-08.csv \
    --klines ~/workspace/lbank_hist/ \
    --variant stop_2pct --out-dir /tmp/lbank-bundles

# Attest (operator-held key, never printed) and import into the Lab
PYTHONPATH=backend/src:. python scripts/sign_backtest_bundle.py \
    --input /tmp/lbank-bundles/bundle_stop_2pct.json \
    --output /tmp/lbank-bundles/bundle_stop_2pct.signed.json
```

## 6. Phase B — signal replay (specified, not built)

Phase A validates the risk rules on executed positions. Phase B
replays the real signals (entry triggers, filters) and is specified
here so the dataset work is not lost:

- **Required dataset (does not exist yet):** 1m/15m/4h OHLCV +
  orderbook snapshots + funding + open interest + CoinGecko/
  DexScreener history for the 48 symbols, Sep 14–Oct 14 2026, captured
  with provenance (the v4.3.1 `live_backtest.py` capture pattern:
  real non-LBank perp OHLCV + funding with SHA-256 sidecars).
- **What it replays:** the quantumshort trigger (1m sweep of 15m
  swing high + close back + CHOCH + volume spike, CVD divergence,
  VWAP bands, PDH/Asia high) and its filters, under the new rules.
- **Pump lookback (scanner/trigger rule, Has 2026-12-09): 72h.** A
  coin may have pumped up to 72 hours ago and still not have
  dropped; it remains a short candidate. The scanner must keep a
  coin on the watchlist for up to 72h after its pump. This is the
  lookback for the PUMP (entry trigger), NOT a hold time after entry,
  and it does not put the locked 2h time stop in question.
  - **Verification (2026-12-09, KEPT at 72h — the data cannot
    distinguish).** For each of the 143 executed entries, the pump
    age at entry was measured against the MEXC M5 klines with an
    explicit operational definition (`core/pump_age.py`): the most
    recent peak before entry whose high is at least X% above the
    lowest low in the trailing 24h (base X = 10%; sensitivity
    5%/15%/20% and a 72h rise window). The quantumshort code has no
    pump-age parameter anywhere — the trigger fires on a sweep of a
    fresh 15m swing high — so any pump definition is imposed, not
    recovered, and the answer is definition-driven: at ≥5% (loose,
    any sharp move) the median age is 0.85h, max 43.3h, ZERO entries
    beyond 72h; at ≥10% the median is 11.2h, max 195.5h, 14 beyond
    72h; at ≥15%/20% the tail grows to 24/32 beyond — but the count
    with NO qualifying pump grows too (35 at ≥10%, 67 at ≥20%), so
    the stricter definitions do not describe what the scanner traded
    on. There is no cliff at 72h (ages beyond it spread 86–527h).
    And the executed entries cannot measure the watchlist lifetime
    anyway: they are conditioned on the scanner having signalled, so
    an all-inside-72h result is consistent with 72h but cannot prove
    it. The typical entry comes hours after the pump top, not days
    (median under 12h at every definition). 72h stays.
  - The fixture klines are trimmed to position windows and carry
    almost no pre-entry history, so the distribution is reproduced
    by `scripts/run_lbank_execution_realism.py` on the full klines,
    not by the fixture; the report is
    `backend/tests/fixtures/lbank-postmortem/execution_realism_2026-12-09.json`.
- **Dynamic universe (Has's rule, 2026-12-09).** The tradable
  universe is dynamic: coins are added and removed during the day,
  with a 4h refresh. A backtest universe frozen at day start would
  misstate the live scanner's opportunity set; Phase B must model
  the refresh, and any future live-capture dataset must record
  universe membership per refresh, not just prices.
- **Acceptance:** the re-derived signals must reproduce the executed
  positions' entries within a stated tolerance, and the rule variants
  must reproduce the Phase A totals. If the re-derivation cannot
  reproduce the entries, the trigger specification is incomplete —
  say so, do not tune the trigger to fit the fills.
- **Why it is not built now:** the historical data for the trigger's
  inputs no longer exists in retrievable form (orderbook and funding
  history for Sep–Oct 2026 memecoin perps is not available from the
  public MEXC endpoint). Phase B needs a live-capture dataset going
  forward, not a reconstruction.

## 7. Open items

- **Placebo run — RUN 2026-12-09, mixed verdict (no all-rules arm
  beats p95 after the second Codex round).** 500 runs per arm per
  variant (seed 20261209; `scripts/run_lbank_placebo.py`; report
  `backend/tests/fixtures/lbank-postmortem/placebo_2026-12-09.json`).
  All-rules +56.14 beats the 95th percentile against NEITHER
  placebo: random entries 94.8 (median +0.94, 26 of 500 runs beat
  the real total) and random stops 82.4 (median +44.29, 88 of 500
  runs beat the real total). Stop-2pct alone +45.41 beats p95 vs
  random stops (98.4) but NOT vs random entry times (88.6th
  percentile; best random-entry run +314.44). The cool-down + time
  stop carry most of the all-rules profit (random-stop median
  +44.29, min −1.78). The combined rules are therefore not proven
  better than chance at the 95% bar against either placebo — a limit
  on the claim, not just on the stop alone. Re-run with a fresh seed
  before any promotion claim; the small-placebo test
  (`backend/tests/test_lbank_placebo.py`) pins the median comparison.
  **Re-run 2026-12-09 with the audit-fixed placebo code** (same seed
  20261209; `forced=False` on shifted positions, rejection sampling
  onto covered bars): all four percentiles unchanged (98.2 / 88.6 /
  98.6 / 98.4); the only moved summary is the entry-time all-rules
  median (−0.37 → −0.29). The stored report is the fixed-code run;
  the pre-fix report is backed up outside the repo
  (`~/workspace/placebo_before_fix.json`). **Re-run 2026-12-09 after
  the early-settlement / F4b change** (same seed 20261209): the
  entry-time arm is identical in every summary statistic (the
  distribution does not touch the changed cool-down path); the
  random-stop all-rules arm moves slightly — median +70.74 → +70.35,
  p95 +90.64 → +89.85, percentile 98.6 → 98.2, runs at/above real
  7 → 9 — because the real total fell (+95.18 → +94.32) and the
  random-stop samples shift with it. Percentiles are now 98.2 /
  88.6 / 98.2 / 98.4; the verdict stays MIXED. **Re-run 2026-12-09
  after the Codex cool-down future-leak fix (PR #58)** (same seed
  20261209): the real total fell further (+94.32 → +75.35) while the
  random-stop distribution fell less (median +70.35 → +63.05, p95
  +89.85 → +81.22), so the random-stop all-rules percentile drops
  98.2 → 83.8 and the arm no longer beats p95 (runs at/above real
  9 → 81). Entry-time all-rules percentile 98.2 → 96.8 (runs
  at/above real 9 → 16; median −0.29 → −0.36). The stop-only arms
  are unchanged (88.6 / 98.4). Percentiles are now 96.8 / 88.6 /
  83.8 / 98.4; the verdict stays MIXED but weaker — the random-stop
  arm is now the binding constraint. **Re-run 2026-12-09 after the
  second Codex round (PR #58)** (same seed 20261209): the real total
  fell again (+75.35 → +56.14) while the random-stop distribution
  fell more (median +63.05 → +44.29, p95 +81.22 → +62.76), so the
  random-stop all-rules percentile drops 83.8 → 82.4 (runs at/above
  real 81 → 88); and the entry-time all-rules percentile drops
  96.8 → 94.8 (runs at/above real 16 → 26; median −0.36 → +0.94,
  p95 +61.60 → +58.92), so that arm no longer beats p95 either.
  The stop-only arms are unchanged (88.6 / 98.4). Percentiles are
  now 94.8 / 88.6 / 82.4 / 98.4; the verdict stays MIXED and is now
  at its weakest — no all-rules arm beats p95. The backtest verdict
  (profitable in every sizing and calibration) stands; the placebo
  claim does not extend to 95% significance against either arm.
- **Per-day loss caps — DONE 2026-12-09 (no firings on the headline
  variant; the earlier 3 firings were a second lookahead).** Per-day
  5% and per-coin-per-day 2% of current equity (`core/loss_caps.py`,
  `loss_caps_v1`; live path `LOSS_CAP_ACTIVE`; replay `loss_caps=True`).
  Grid per-day 2%/5%/10% × per-coin 1%/2% on all-rules 2% (sized):
  0 firings in all 6 cells, total +18.83 gross / +13.44 net in every
  cell. The 3 firings the grid showed after the first Codex round
  were themselves lookahead (PR #58, Bht1m): the cap-ledger check
  counted losses that had not resolved yet when the suppressed
  positions opened; once the ledger is restricted to outcomes
  resolved by open time, the tightest coin cap (1.0% = $1.50 per
  coin-day) never reaches its threshold on this variant, and the day
  cap never fires either. The caps are a safety net for weaker rule
  sets: baseline alone −19.56 → −3.27 net sized (9 suppressions:
  day 2 + coin 7), stop-2% alone +11.45 → +14.30 (4 coin-cap
  firings). On the baseline the per-day cap now recovers more than
  the per-coin cap (day-only −4.68 vs coin-only −8.24) — the old
  reading (coin cap does nearly all the work) was the same
  lookahead. Headline defaults stay 5% day / 2% coin (a risk
  preference, not a fit). Sized variant: $150, 25% of current
  equity compounding — all-rules 2% +18.83 gross / +13.44 net,
  equity $163.44, max drawdown 4.26% (§2.5).
- **Execution realism — DONE 2026-12-09; LBank venue calibration
  — DONE 2026-12-09.** Friction grid (spread 5/10/20 bps × stop
  slippage 0.1/0.25/0.5%), stop-hunt exceedances + confirmation
  rules, ±0.1%/±0.25% price noise, late-liquidation threshold check
  (`scripts/run_lbank_execution_realism.py`, §2.8). All-rules
  survives the worst friction cell (+34.70 gross executed); the stop
  alone does not (net −8.84 at the extreme). Marginal touches were
  mostly real moves, not hunts (a 0.1% buffer subtracts profit). The
  verdict holds under ±0.25% price noise (all-rules +38.50 to
  +70.84). `would_liquidate`'s 100/leverage threshold is calibrated
  for 8–11x (5 of 6 forced events within 0.5pp); the 50x WAL event
  is account-level liquidation, recorded as a known gap, threshold
  unchanged. The generic grid is now the stress case only: the
  central case is the LBank calibration (`core/lbank_venue.py`,
  `scripts/run_lbank_venue_calibration.py`, §2.5/§2.8) — measured
  per-symbol spreads (median 3.93 bps), 20-level ask books, price
  ticks, min order cost $5, max leverage 10–75x, funding rates,
  taker fee 6 bps. Calibrated all-rules 2%: executed +42.11/+25.24,
  sized +12.98/+7.66 (equity $157.66); stop-2% alone executed
  +30.83/+10.91. The verdict does not change; the sized 2%-vs-3%
  ranking now favours 3% (+12.98 vs +21.25 gross). No
  min-cost/min-volume violations, no depth-unfilled positions;
  funding sensitivity −$0.04 executed (ZETA would cost ~$1.01 per crossed
  funding timestamp; its actual hold crosses none, so $0.00 in the
  sensitivity).
- **Pump lookback — VERIFIED, 72h KEPT 2026-12-09.** Pump-age
  distribution over the 143 entries (`core/pump_age.py`, §6):
  definition-driven (0 entries beyond 72h at the loose ≥5%
  definition, 14 at ≥10%), no cliff at 72h, executed entries
  cannot measure the watchlist lifetime. 72h stays; it is the pump
  lookback, not a hold time.
- **Sized Lab reconciliation (open).** The Lab portfolio uses the
  10,000 USDT initial equity and executed-size plans; the $150 /
  25% sized variant has no Lab bundle yet. The sized totals are
  replay-only until a sized bundle is built and reconciled.
- **Live loss-cap walk limitations (open).** Live fees are unknown
  (counted as 0) and AMBIGUOUS outcomes carry no recorded return
  (skipped); the walk uses reference notionals reconstructed from
  `realized_return_pct`, not live quantities. A live fee feed or a
  recorded notional per signal would close this.
- **Early settlement of time-stopped live signals — DONE
  2026-12-09 (Option A, §3.3).** Terminal events (`STOP_FIRST`,
  `TIME_STOP`, `TP1_ONLY_TIME_STOP`) settle at their event time;
  runners and `AMBIGUOUS` keep the 24h horizon; two-track
  accounting (`settlement_basis` early / matured / unlabeled) keeps
  24h coverage comparable. The live cool-down, liquidation
  cool-down and loss-cap walk now fire same-day. **Option A
  extension (PR #58 second Codex round, Bht1W):** the settlement
  worker settles price-terminal young signals — `STOP_FIRST`,
  `TP1_THEN_STOP`, `TP2_FIRST`, `TP2_AFTER_TP1`, `LIQUIDATION` —
  as soon as their event bar closes, before the 2h effective window
  elapses, via a partial-window evaluator mode; `resolved_at` is
  the event bar, not the poll time. **Headline move
  caused by the F4b side of this change, stated plainly:** making
  any `LIQUIDATION` row count as a loss for the per-day cool-down
  moved all-rules 2% from +95.18/+79.35 to +94.32/+78.61 executed
  (+30.96/+25.82 to +30.60/+25.51 sized). Cause: a 4USDT position
  opened 2026-09-18 10:49 UTC time-stopped for +0.86 under the old
  code, but the same-day 00:12 4USDT position — time-stopped for
  +0.18 under the variant — is recorded as `LIQUIDATION` in the
  variant history because the export says it was force-closed
  (actual 4USDT liquidation 21:23 that day, −46.01); that row now
  consumes the day's loss budget, so the 10:49 re-entry is
  suppressed to end of UTC day. The verdict does not change
  (all-rules 2% stays strongly positive in every sizing and
  calibration); the pins, the tables in §2.5/§2.6/§2.8 and the
  placebo reference were re-verified and updated to the new values
  in the same change.
- **Codex review fixes on PR #58 — DONE 2026-12-09 (6 findings,
  all valid, all fixed).** `chatgpt-codex-connector[bot]` reviewed
  the PR's new backtest code and found 6 defects, each verified
  against the code before fixing: (1) the settled-outcomes read for
  the live loss-cap walk was capped at 5,000 rows oldest-first, so
  newer outcomes stopped affecting the caps once the table grew
  past it — the LIMIT is removed; (2) the settlement worker only
  picked up signals after the 2h effective window, so a stop hit at
  30 minutes stayed invisible to cool-down/loss caps for up to 2h,
  and `resolved_at` was the poll time (a loss near UTC midnight
  landed on the next day) — the worker now fetches young signals
  and settles price-terminal events (STOP_FIRST, TP1_THEN_STOP,
  TP2_FIRST, TP2_AFTER_TP1, LIQUIDATION) as soon as their bar
  closes via a partial-window evaluator mode, and `resolved_at` is
  the event bar; (3) the live cool-down lookup was bounded to the
  UTC day, so a liquidation resolved at 23:00 UTC lapsed at 01:00
  UTC although its 4h cool-down runs to 03:00 — the lookup now
  extends back by the cool-down; (4) the replay's cool-down history
  leaked the future: an outcome resolved after a later position's
  open suppressed it — rows resolved after the candidate time are
  now excluded from `suppression_for`; (5) the placebo window guard
  checked only the open- and close-containing bars, so a shifted
  window could cross an interior gap and hide stop/liquidation
  events — every 5-minute grid bar in the window must now be
  present; (6) a `LIQUIDATION` outcome classified UNAVAILABLE in
  the live outcome resolver (gross_r unset, tier UNAVAILABLE) —
  it now classifies STOP at −1.0R. **Headline move caused by the
  future-leak fix (4), stated plainly:** the old totals were
  flattered by lookahead. All-rules 2% moved +94.32/+78.61 →
  +75.35/+58.44 executed (+30.60/+25.51 → +22.12/+16.71 sized,
  equity $175.51 → $166.71, max drawdown 2.01% → 3.90%); all-rules
  3% +84.42/+67.78 → +79.59/+62.69 executed (+29.15/+23.78 →
  +25.89/+20.46 sized). The 3% stop now leads 2% in both sizings
  (executed +79.59 vs +75.35, sized +25.89 vs +22.12) and on the
  LBank calibration (executed +74.38 vs +61.32, sized +24.61 vs
  +16.15); the old sized dead heat is gone. The tight coin-day loss
  cap (1.0%) was recorded here as firing 3 times on all-rules 2%
  (+22.12 → +24.74) — that recording was itself lookahead: the
  cap-ledger check counted losses not yet resolved when the
  suppressed positions opened, and on the corrected ledger (second
  Codex round, below) it fires 0 times. Generic
  worst cell +79.37/+63.66 → +53.90/+36.99 executed. Placebo
  percentiles 98.2 / 88.6 / 98.2 / 98.4 → 96.8 / 88.6 / 83.8 /
  98.4: the random-stop all-rules arm no longer beats p95 (81 of
  500 runs beat the real total), so the combined rules are no longer
  proven better than chance at the 95% bar against random stops.
  The verdict (profitable in every sizing and calibration) does not
  change, but the placebo claim is weaker and the 2%-vs-3% ranking
  flipped. No locked rule changes; 12 new regression tests.
- **Codex review fixes on PR #58 — SECOND ROUND 2026-12-09
  (4 findings, all valid, all fixed; 11 new regression tests).**
  `chatgpt-codex-connector[bot]` reviewed the same PR again:
  (1) `Bi8EF` — `LIQUIDATION` was missing from the early-settlement
  allowlist, so a liquidation never settled early and its cool-down
  started late — the allowlist now includes it (a direct gap in
  the F4b change in this same PR); (2) `Bi8EJ` — deferred rows
  starved the settlement batch: the batch cap counted deferred rows
  against it, so a backlog of deferred rows could block all new
  settlements — deferred rows no longer consume the batch budget;
  (3) `Bi8EN` (P1) — the replay scan admitted bars past the exit
  cutoff whole, so a time-stop exit could use a straddling bar's
  post-cutoff values — only fully-covered bars are admitted now
  (`timestamp + bar_ms <= window_end_ms`), in the scan and in
  `window_bars`; (4) `Bi8EQ` — losing `TIME_STOP`s did not consume
  the daily loss budget — `realized_return_pct` is now plumbed from
  the evaluator through the live store read path and `pnl` in replay
  history, and a `TIME_STOP` counts only when its realized return is
  negative. Reconciliation also caught and fixed a second part of
  the round-1 cool-down leak (`Bht1m`): the cap-check ledger in
  `replay_sized_variant` was passed unfiltered to
  `loss_caps_suppression_for`, so losses resolved after a candidate's
  open suppressed it — the ledger is now filtered to
  `resolved_at <= open_time` (the history filter inside
  `suppression_for` covers both variants). **Headline move caused
  by this round, stated plainly:** the P1 full-bar fix is the main
  mover. All-rules 2% moved +75.35/+58.44 → +56.14/+39.24 executed
  (+22.12/+16.71 → +18.83/+13.44 sized, equity $166.71 → $163.44,
  max drawdown 3.90% → 4.26%); all-rules 3% +79.59/+62.69 →
  +60.24/+43.34 executed (+25.89/+20.46 → +22.51/+17.10 sized).
  The 3% stop still leads 2% in both sizings (executed +60.24 vs
  +56.14, sized +22.51 vs +18.83) and on the LBank calibration
  (executed +55.03 vs +42.11, sized +21.25 vs +12.98). The caps
  grid is now a clean null on the headline variant: 0 firings in
  all 6 cells (the 3 firings were the `Bht1m` lookahead); on the
  baseline the day cap now recovers more than the coin cap (day-only
  −4.68 vs coin-only −8.24 net), inverting the old attribution.
  Generic worst cell +53.90/+36.99 → +34.70/+17.79 executed.
  Placebo re-run (500 runs, seed 20261209): percentiles 96.8 / 88.6
  / 83.8 / 98.4 → 94.8 / 88.6 / 82.4 / 98.4 — the entry-time
  all-rules arm no longer beats p95 either (94.8; 26 of 500 runs beat
  the real total), so no all-rules arm beats p95. The verdict
  (profitable in every sizing and calibration) does not change; the
  edge is smaller and the 2%-vs-3% ranking still favours 3%. No
  locked rule changes.
- **Live-events log — wired in 2026-12-09.** Has's standing
  instruction: record experiences and events and use them for the
  continuous improvement of the model. Log:
  `~/workspace/wfh-live-events-2026-12-09.md` (outside the repo; the
  first event is the live EDEN signal — TP1 missed by 15 ticks, then
  stopped out at 23:59 UTC, ~−$0.81 net — with five lessons). The
  model reproduces that outcome exactly through the shared scan
  (`STOP_FIRST`, exit 23:59 UTC at 0.0847, TP1 untouched, gross
  −$0.7681, net −$0.8131 with 2×6 bps taker fees), verified
  2026-12-09. Open improvement items from the lessons (no locked
  rule changes):
  - **L1 — TP near-miss sensitivity.** Concrete next step: a script
    counting historical TPs missed by <0.25% and re-running the
    variants with near-misses counted / a tick buffer (measurement
    only).
  - **L2 — stop-hunt live data point.** The 23:59 spike reversed
    within a minute — record it, re-run the buffer test when live
    cases accumulate (n=1 now). Note the 23:59 bar closed ABOVE the
    stop, so close-beyond confirmation would not have saved it
    either.
  - **L3 — proxy-gap error term.** Concrete next step: measure the
    gap from the export — each of the 209 LBank fill prices vs the
    MEXC M5 bar containing that timestamp.
  - L4 (exit order worked as designed) and L5 (size scales the
    lesson) need no change.
- **Price-data fallback chain — DONE 2026-12-09.** Has's designed
  chain is LBank → Binance → Bybit → MEXC → KuCoin → OKX →
  Gate.io (perp USDT futures, isolated margin), implemented as
  `PRICE_DATA_FALLBACK_CHAIN` in `core/multi_exchange.py` (the old
  chain was Binance-first, 9 venues, no LBank). The chain probes
  per-venue availability and falls through, never hard-failing on
  one venue; LBank publishes no public futures klines so the LBank
  step falls through (no spot anywhere, isolated margin only, perp
  USDT futures only). MEXC stays the replay data source (replay
  reads hardcoded MEXC klines; the chain order is implemented and
  the replay source is unchanged). `ProviderRegistry` failover is
  dead code (untouched). Geo-blocks from this VM: Binance 451,
  Bybit 403, Gate 200 on re-check. Futures-only is now enforced structurally
  (bare `XXX/USDT` dropped from `_map_symbol`; MEXC unwatch
  fails closed on spot, audit fixes 2026-12-09); isolated margin
  is confirmed throughout (per-position 100/leverage only, no
  cross-margin leak in any path; the 50x WAL account-level event
  stays the recorded exception).
- **Full-span fixture klines for repo-only placebo reproduction —
  open decision.** The 500-run placebo's entry-time arm cannot be
  reproduced from the repo alone: the fixture klines are trimmed to
  position windows, so shifted entries fall outside them
  (53–56 `UNTESTED_ACTUAL` per trial on fixture klines vs exactly 6
  on full klines). The small in-repo placebo now guards the
  `UNTESTED_ACTUAL` count (exactly 6) and the `forced`-flag fix, but
  committing full-span klines (45 symbols × 8,929 bars) is a size
  decision for Has.
- **Passing TPs into the replay — DECIDED 2026-12-09 (F1a, §2.1).**
  Keep the current TP accounting in the replay. TP1 banked is
  already modeled via `TP1_ONLY_TIME_STOP`; TP2 runner outcomes stay
  Mode-2 only. Do NOT pass additional TP branches into the replay.
- **Phase B signal replay** (§6) — needs a live-capture dataset.
- The `MODEL_CHANGELOG.md` ledger rows for the loss-caps / sized /
  execution-realism change is commit `eb2e01e` and for the LBank
  venue calibration is commit `e439f56` (2026-12-09, local branch,
  no PR).
