# Operations & Runtime

Companion to `docs/SRS.md` Domain 9 (Runtime & Operations). This document defines how Milodex runs day-to-day: the daily schedule, what startup and shutdown must always do, mandatory broker/local reconciliation, behavior under degraded connectivity or data conditions, concurrency rules, command-safety classification, idempotency guarantees, and the audit-trail contents for previews and submits.

Phase 1 intent: Milodex aligns to a **daily market rhythm**, not an intraday decision rhythm. The operator runs it as a scheduled daily workflow with light continuous monitoring — not as an always-on autonomous service.

---

## Operating Model

Milodex is a **scheduled daily workflow** with **light continuous monitoring** in Phase 1. The core trading cycle runs once per trading day around the end-of-day and next-session execution windows. Optional background monitoring may remain active for status, reconciliation, and incident detection, but there is no always-on autonomous service requirement. A daemon/supervisor runtime is explicitly Phase 2+ (per the SRS Phase 2 appendix).

For the GUI-driven Phase 1 paper lifecycle, use
[`PAPER_WORKFLOW.md`](PAPER_WORKFLOW.md). It is the operator runbook for:
Bench backtest evidence, promote to paper, Start Trading, controlled Stop
Trading, paper-evidence inspection, and demotion/walk-back.

---

## Daily Schedule

| Window | Purpose |
|---|---|
| **Pre-market check** | Verify broker and data health, reconcile local vs broker state, confirm readiness before the open. |
| **Market open window** | Monitor any eligible next-open executions and reconcile resulting order state. |
| **Post-close analysis window** | Ingest finalized daily data, evaluate signals, run previews, prepare the next cycle. |
| **End-of-day reporting window** | Persist summaries, update audit records, surface incidents or review items. |

For the end-of-day window, `python scripts/eod_review.py` prints a cross-session INTERACTION / MONEY / BROKER / ANOMALIES review of the day's concurrent runners (wedge-loop, tight-poll, kill-switch, and reconcile detectors) from the event store.

These windows are workflow concepts, not fixed clock times — their exact offsets from market open/close are configurable. The important invariant is that Milodex evaluates, previews, and prepares on a daily cadence, and that every window produces durable artifacts rather than only transient in-memory state.

---

## Startup

Every Milodex startup, regardless of entrypoint, must:

1. Load environment, config, and frozen manifests.
2. Verify config fingerprints and schema compatibility.
3. Connect to required services (broker, market data, database) and test availability.
4. Reconcile local state with broker state (see "State Reconciliation" below).
5. Refresh current strategy, approval, and kill-switch status.
6. Validate data freshness for the current workflow.
7. Detect any unresolved incidents or halted states from the prior session.
8. Write a startup event to the audit log.
9. Surface a concise status summary before allowing any sensitive action.

Startup is the moment Milodex establishes whether the system is **safe and coherent enough to proceed**. Commands that could affect execution state must not be available until startup completes successfully.

Before starting a new trading-day paper runner or any exposure-increasing paper submit, run `python -m milodex.cli.main reconcile` and confirm the latest durable verdict is clean for the current America/New_York calendar date. A clean run from a prior NY date is stale for the next session and must be refreshed before flight.

---

## Shutdown

Every shutdown — whether initiated by controlled stop (R-EXE-011), kill switch (R-EXE-012), or operator exit — must:

1. Flush pending logs and audit events.
2. Persist any in-memory workflow state required to survive restart.
3. Record unresolved orders, incidents, or warnings.
4. Write a shutdown event with timestamp and operator context.
5. Cleanly close broker, data, and database connections.
6. Leave the system in a restart-safe state.

Shutdown must never silently discard operationally important context. A kill-switch shutdown has weaker state-flush guarantees than controlled stop (per R-STR-010) — that asymmetry is acceptable; silent loss of audit or incident context is not.

---

## State Reconciliation

Local state and Alpaca must be reconciled at startup, at the start of each workflow window, and on demand. Reconciliation now writes a durable readiness verdict for every run, clean or dirty, including the NY-local trading date, broker connectivity, checked-dimensions version, incident hash/reasons, and JSON-ready summary payload.

For the durable readiness gate, exposure-increasing paper previews and submits require the latest clean reconciliation run to have `recorded_at` converted to today's America/New_York calendar date. Missing, stale, dirty, broker-unreachable, or incomplete runs block exposure-increasing paper actions with structured reason codes (`reconciliation_required`, `reconciliation_stale`, `reconciliation_drift`, or `reconciliation_incomplete`). Broker-grounded reducing actions remain allowed; backtests remain exempt.

The enforced (R-OPS-004 v1.3) dimensions are:

- open orders
- current positions
- account equity and buying power relevant to policy
- order identifiers and local submission records
- any halt- or incident-relevant discrepancies
- filled-order catch-up since last sync
- canceled/rejected order parity

Filled- and canceled/rejected-order catch-up were promoted from deferred to enforced in v1.3 (founder-approved 2026-07-09). An order that is locally open but no longer open at the broker is detected here as `local_only` order drift — that detection *is* the filled-/canceled-since-last-sync dimension, and it arms the readiness veto. The corrective close is the audited `reconcile sync-orders` path, which the runner also runs best-effort at session close (scoped to its own session's orders) and when the New York day rolls over (also covering orders that a crashed earlier session of its strategy submitted in the last 24 hours). It converges at those points and on demand; it is **not** a live in-session fill feed. The sync closes an order only on a definite broker answer: a terminal status, or "no such order". If the lookup fails, the order stays open locally and is retried at the next sync that covers it. What a sync cannot represent, such as an order that partly filled before it was cancelled, raises an `order_sync_needs_operator` alert from the runner and a warning from the CLI.

Strategy-to-order linkage verification remains a warning-only deferred dimension: a reconcile-time pass that flags any local order or position carrying no strategy attribution is not yet implemented. (PR #337 closed linkage *inheritance* on synced corrective rows — synced terminal rows now inherit their strategy and session from the original submission — which is a distinct, write-side fix and does not implement the reconcile-time check.) Deferred-dimension warnings do not by themselves make a reconciliation run incomplete or dirty.

If local and broker state disagree on any execution-critical fact, Milodex must:

- surface the mismatch with both values shown,
- log the disagreement as an incident,
- **block exposure-increasing actions** until reconciliation is resolved.

Known local-only position drift can be corrected only through the audited append-only path: `python -m milodex.cli.main reconcile resolve-position SYMBOL --reason "..."`. The command computes the broker-local delta from the current comparison, binds the adjustment to the active incident hash, and refuses stale or non-local-only mismatches. Resolving a position drift is necessary but not sufficient for flight if another incident-triggering drift remains.

Run `reconcile sync-orders` before `resolve-position`. An order that the broker cancelled unfilled still counts as held locally, and the sync removes that drift by itself. If `resolve-position` ran first, a later sync brings the drift back with the opposite sign, and `resolve-position` must be run again.

This is consistent with R-XC-010 (split source-of-truth) and R-EXE-004 (broker-vs-local reconciliation check).

---

## Degraded Modes

Milodex fails safe, not open. The three degraded-mode cases:

### Broker down
If broker connectivity fails mid-workflow, Milodex must:

1. Stop any new exposure-increasing actions immediately.
2. Preserve current workflow state.
3. Mark the workflow as degraded.
4. Log the connectivity failure as an incident.
5. Continue read-only analysis where safe.
6. Retry according to a conservative retry policy.
7. Require reconciliation before resuming submit-capable actions.

### Data available, broker down
Research, reporting, and preview generation may continue. All submit-capable actions are blocked. Outputs must be clearly marked **non-executable** until broker connectivity is restored and reconciliation passes. This is an **analysis-only degraded mode**, not permission to operate normally.

### Broker up, data stale
All exposure-increasing decisions that depend on the stale data are blocked. Reconciliation, reporting, and other broker-safe inspection tasks may continue. Milodex must not generate or submit new actionable decisions from untrustworthy inputs. If data freshness is a hard requirement for the current workflow, the workflow moves into a **blocked or review-required state**.

In all three cases: the degraded mode itself is an incident and must be surfaced to the operator, not silently tolerated.

---

## Concurrency Model

Milodex uses a **single-operator, serialized-critical-action** concurrency model with two disjoint lock namespaces:

- **Concurrent OK:** data fetches, reporting, non-critical background checks, read-only inspections.
- **Serialized within the global namespace (`milodex.runtime`):** reconcile, manual `trade submit`, promote, demote, kill-switch handling, config-changing operations, and any state-changing governance event. These commands hold a single shared lock and serialize against each other.
- **Serialized within the per-strategy namespace (`milodex.runtime.strategy.<strategy_id>`):** the `milodex strategy run <strategy_id>` runner. Each runner holds a lock scoped to its own `strategy_id`, so two different strategies can run concurrently in separate foreground processes (per [ADR 0026](adr/0026-concurrent-multi-strategy-uses-per-process-supervisor.md)) but a second invocation of the same `strategy_id` is refused with `advisory_lock_held` identifying the running PID.

Concurrency guards are implemented via file locks under `data/locks/` as resolved by `milodex.config.get_locks_dir()` (per R-XC-006). The two namespaces are deliberately disjoint: a runner does not block a reconcile, and a reconcile does not block a runner. Cross-namespace safety for execution-critical state falls to the broker via the risk evaluator's per-call position query ([ADR 0024](adr/0024-account-scoped-position-caps-are-authoritative.md)), not to inter-process locks.

R-EXE-013 carries the current testable contract for the per-strategy lock invariant (it formerly required "at most one strategy runs at a time" in Phase 1; that restriction was lifted in Phase 3 per ADR 0026).

### Runner and intraday 1D bars

`milodex strategy run` is safe to start at any point in the trading day. On a 1D tempo, the runner does not fetch bars or submit intents while the market is open because the in-progress daily bar shares its timestamp with the post-close finalized bar. After the market closes, the runner waits for the close-lockin stability window to confirm the final OHLCV bar, evaluates that bar once, and then skips further bar fetches until another exchange session has closed.

A daily runner may be left running across days: it evaluates every session's close, and drains each night's queued intents at the next open. Before 2026-12-28 it could not. After its first evaluation it never fetched or evaluated again, so an exit that came due on a later day was never queued and nothing reported it; and its reconciliation at midnight ET read the previous day's fills as drift, which blocked every entry on the account.

What a runner that stays up does when something goes wrong:

- **A session closes and the feed has no bar for it.** One `stale_market_data_idle` alert per missing session; the runner keeps polling and evaluates if the bar arrives before midnight ET.
- **The runner is up at the close but the session is not evaluated before midnight ET** (machine asleep, or no bar from the feed). It is not evaluated late. One `daily_session_missed` alert when the runner next polls, naming the last session missed; the next evaluation is after the next close.
- **The broker is unreachable for 30 minutes, or the data feed for 30 minutes after a close.** The process ends (`crashed:...` in `strategy_runs`). A relaunch does not drain the intents it had queued; it raises an `exit_intent_dropped` alert for each queued exit.
- **The data feed is down while the market is open.** The process stays up and its queued orders wait, without an alert. Known gap (V7 in the 2026-10-05 architecture audit).
- **Its config file is edited.** One `runner_config_changed` alert per edit. Until the edit is frozen (`milodex promotion freeze <strategy_id>`) or undone, the risk layer vetoes every order with `manifest_drift`, exits included; a relaunch alone does not change that. The runner keeps the parameters it started with, and the entries it queues are dropped at the open until it is relaunched too. An exit is dropped at the open if the file changed after it was queued, and undoing the edit counts as a change. That raises an `exit_intent_dropped` alert, and the exit is queued again at the next close if it is still due.
- **Its midnight reconciliation still finds drift after 10 checks.** One `reconciliation_drift` alert. Every entry on the account is blocked for that New York day.
- **It reconciles on a day another runner already traded**, because it was launched, or its machine woke, after the open. It reads those fills as drift and blocks entries for the whole account until a later reconciliation is clean. Run `milodex reconcile sync-orders --reason "<why>"`, then `milodex reconcile`. The same clears a relaunch after a crash that left fills unsynced. An entry a running process already had vetoed that day is not retried afterwards.

> **Daily execution — resolved via queue-at-open (D-1 → [ADR 0057](adr/0057-daily-execution-queue-at-open.md), Accepted 2026-06-22).** Evaluating the post-close bar produces a *decision*, not a *trade*: the risk evaluator's market-hours check (`_check_market_open`, [`src/milodex/risk/evaluator.py:437`](../src/milodex/risk/evaluator.py), reason `market_closed` at `:445`) still vetoes every closed-market submit. Rather than weaken that sacred check, the daily lifecycle is **split** — at the post-close cycle the runner persists the locked-in intent to the append-only `queued_intents` table (migration 016) **instead of** submitting; at the next market open it drains its own active intents, **rebuilds sizing against fresh state**, and re-routes each through `submit_paper`, where the complete 17-check risk battery re-runs (only `_check_market_open` flips BLOCK→ALLOW). A queued intent is a proposal, never a pre-approved order. Scope is the **conservative fail-closed drop**: at drain time an uncertain halt/LULD read or an unreconciled prior-session partial **DROPs** the intent with an audit row, and a dropped *exit* raises a durable operator alert (surfaced, never silently stranded). M1's bar is **one named fill plus the daily branch-proof**, not a high daily fill-rate; full halt/LULD detection + partial-fill reconciliation are an explicit fast-follow.

Within a session, the runner also suppresses duplicate execution attempts keyed by `(latest_bar_timestamp, symbol, side)`. This prevents a persistent same-bar signal or risk-blocked intent from producing hundreds of duplicate trade/explanation records while preserving a fresh opportunity on the next bar.

### Process-scoped runtime logs

Each CLI process writes to `logs/milodex-<pid>.log`. Per-process filenames avoid Windows log-rotation lock contention when multiple strategy runners are active. Durable decisions remain in SQLite; file logs are diagnostic streams, not the source of truth.

---

## Command Safety Classification

Commands fall into two classes. The distinction is not only market hours — it is **whether the command can materially affect live or paper execution state**.

### Safe anytime

- `status`
- health checks
- config inspection
- backtests
- report generation
- experiment registry review
- audit log inspection
- non-executable previews
- reconciliation checks
- startup/shutdown-safe diagnostics

### Requires market-hours relevance or workflow readiness

- executable previews tied to current session conditions
- submit-capable trade actions
- next-open execution preparation tied to the live cycle
- manual exposure-changing overrides

Commands in the second class must check workflow-readiness (reconciliation clean, no active kill switch at the relevant scope, data fresh, broker reachable) and fail with a structured error when preconditions are not met.

---

## Idempotency Guarantees

The following operations must be idempotent — running them twice must either produce the same safe result or explicitly refuse the second action without corrupting state:

- startup initialization routines
- state reconciliation
- health and status commands
- report generation for the same underlying run
- preview generation for the same frozen inputs
- incident logging (duplicate-emission guards)
- order submission protection logic (duplicate-order policy, R-EXE-009)
- kill-switch activation
- promotion / demotion artifact creation guards (R-PRM-007, R-PRM-010)
- any command that could otherwise accidentally create duplicate orders or duplicate governance events

Idempotency is enforced by keying durable writes on content hashes, request identifiers, or explicit "only one per (strategy, window)" constraints — never by relying on the operator to remember.

---

## Audit Trail: Previews and Submits

Every preview and every submit writes an audit record (an explanation record per R-XC-008). The record must make it possible, later and with confidence, to answer: **what did Milodex intend to do, why did it intend to do it, what checks were performed, and what actually happened?**

### Preview audit record — required fields

- timestamp
- operator identity (if applicable)
- strategy instance ID and config fingerprint (per R-STR-011, R-STR-012)
- workflow stage
- symbols considered
- signal inputs used
- decisions proposed
- constraints checked (per-check pass/fail, consistent with R-CLI-007)
- warnings and blockers encountered
- data freshness state
- broker connectivity state
- preview artifact reference or summary hash

### Submit audit record — all of the above, plus

- exact order intent
- symbol, side, quantity, and target exposure
- order timing context
- approval state and approval reference (if the action was gated)
- broker request payload reference
- broker response / order ID
- duplicate-order check result (per R-EXE-009)
- pre-submit risk check results (per R-EXE-004)
- whether the order increased or reduced exposure (per R-EXE-016)
- final local state transition result

Submit records are linked by ID back to the preview they originated from when one exists, so the path from "considered" → "proposed" → "approved" → "submitted" → "filled" is reconstructable end-to-end from durable state alone.

### Strategy reasoning payload (`context.reasoning`)

Every audit record now includes a `context.reasoning` JSON object populated by `Strategy.evaluate()` — the strategy-internal "why" that previously never left the evaluator. The shape is the `asdict()` of `milodex.strategies.base.DecisionReasoning`:

- `rule` — canonical rule ID the strategy fired (`regime.ma_filter_cross`, `regime.hold`, `meanrev.rsi_entry`, `meanrev.rsi_exit`, `meanrev.stop_loss`, `meanrev.max_hold`, or `no_signal` for a cycle that proposed nothing).
- `narrative` — one-sentence operator-readable summary (e.g. `"latest close 450.12 above 200-DMA 432.05 → rotate to SPY"`).
- `triggering_values` / `threshold` — the inputs the rule compared and the threshold side.
- `ranking` / `rejected_alternatives` — for cross-sectional families, the scored candidate list and per-candidate rejection reasons.
- `extras` — strategy-specific debugging fields.

Non-firing cycles (empty `intents`) also write a single `decision_type="no_trade"`, `status="no_signal"` row carrying the same payload, so a backtest that fires once in 250 days still has 249 auditable "why not" rows. Legacy records from before this change retain an empty `context.reasoning` — the contract is forward-only.

Operators can surface the reasoning via `milodex analytics trades --json` (the full `context` dict is in the trade rows) or via the trust report's `recent_decisions` section.

### Frozen manifests and runtime drift (`manifest_drift`, `no_frozen_manifest`)

Strategies at `paper`, `micro_live`, or `live` stage must have a frozen manifest recorded in the event store. The manifest is a hash of the strategy's YAML captured at the moment the operator ran `milodex promotion freeze`. On every evaluation the risk layer compares the runtime YAML's hash against the latest frozen hash for the strategy's current stage and emits one of two blocking reason codes when they disagree:

- `no_frozen_manifest` — the strategy is at paper+ stage but has never been frozen. Remedy: run `milodex promotion freeze <strategy_id>` once. (`backtest`-stage strategies and manual operator trades are exempt.)
- `manifest_drift` — the live YAML has changed since the last freeze. Remedy: revert the edit, or re-freeze intentionally if the new config is the one you want to promote. The audit trail keeps every freeze event, so re-freezing is append-only and auditable.

Both codes are hard blocks, not warnings — the refuse-by-default posture matches the kill-switch philosophy. The intent is that config edits to a promoted strategy require an explicit human freeze action, so the evidence behind the promotion decision stays tied to the config the strategy actually ran under.

Operators onboarding a strategy for the first time run the freeze command once at the current stage; subsequent stage changes (slice 2) will freeze automatically as part of the promote transition.

### `milodex promotion` operator surface

- `milodex promotion freeze <strategy_id>` — snapshot the strategy's current YAML at its declared stage into the event store. Refuses `backtest` stage (nothing to freeze). Supports `--frozen-by <name>` for attribution.
- `milodex promotion manifest <strategy_id>` — read-only; print the active frozen manifest for the strategy's current stage, or "No active manifest" if none exists.
- `milodex promotion promote <strategy_id> --to <stage> --recommendation "..." --risk "..."` — governed promotion (slice 2). Assembles the evidence package, runs gate checks (Sharpe / max-drawdown / trade count unless `--lifecycle-exempt`), auto-freezes the manifest, and updates the YAML's `stage:` line — all transactionally. Refuses without `--recommendation` and at least one `--risk` (R-PRM-008).
- `milodex promotion demote <strategy_id> --to {backtest,disabled} --reason "..."` — governed demotion. Always allowed; records `promotion_type=demotion` with `reverses_event_id` linking the prior promotion (R-PRM-010). `--to backtest` edits the YAML; `--to disabled` is ledger-only (runtime refusal lands in slice 3).
- `milodex promotion history <strategy_id> [--limit N]` — newest-first audit log. Reversals are marked with a `↩` glyph pointing at the reversed promotion id.
- **Phase 1 lock:** `--to micro_live` and `--to live` are refused by the state machine with a message citing ADR 0004 / R-PRM-006. The lock lifts only via a future ADR, not a config edit. R-EXE-007 at the risk layer is the runtime defense-in-depth.

All commands honor the global `--json` flag for scripting (ADR 0014). The legacy top-level `milodex promote` is **refused** (it bypassed the ADR 0015 manifest freeze) — it raises a hard error pointing to `milodex promotion promote`.

#### Standard promotion ceremony

```bash
# 1. Confirm the current ledger + active manifest.
milodex promotion history <strategy_id>
milodex promotion manifest <strategy_id>

# 2. Promote with full evidence. Lifecycle-exempt strategies bypass statistical gates.
milodex promotion promote <strategy_id> \
  --to paper \
  --recommendation "Ready for paper: <one sentence>" \
  --risk "<risk 1>" \
  --risk "<risk 2>" \
  [--run-id <uuid>]          # statistical promotions only
  [--lifecycle-exempt]        # regime / lifecycle-proof strategies only
  [--confirm]                 # required when --to live

# 3. If something goes wrong, demote with a reason.
milodex promotion demote <strategy_id> \
  --to backtest \
  --reason "Post-incident: <what happened>" \
  [--evidence-ref INC-1234]
```

---

## Cache management

Backtest data lives in a versioned parquet cache under
`market_cache/<version>/<timeframe>/<SYMBOL>.parquet`. The version is bumped
when the underlying fetch semantics change — e.g. v1 → v2 added split
adjustments; the current version is `v3` (`milodex.data.alpaca_provider.CACHE_VERSION`). Files cached
under the old version are ignored automatically; a fresh fill is required before
any backtest can run.

### Filling the cache for a universe

After a version bump (or when starting fresh), populate the cache for the
strategy's declared universe with:

```bash
milodex data fetch-universe \
    --universe-ref universe.sp100_liquid.v1 \
    --start 2019-01-01 \
    --end 2024-12-31
```

Requires `.env` to have valid `ALPACA_API_KEY` / `ALPACA_SECRET_KEY` under a
paper-trading subscription. The fill runs against Alpaca's free-tier rate limit
(200 requests/minute as of 2026-04); a full sp100_liquid universe over 5 years
takes 5–15 minutes.

### Verifying coverage

```bash
python -c "
from pathlib import Path
from milodex.strategies.loader import resolve_universe_ref
expected = resolve_universe_ref('universe.sp100_liquid.v1', Path('configs/_dummy.yaml'))
cached = {f.stem for f in Path('market_cache/v3/1Day').glob('*.parquet')}
missing = sorted(set(expected) - cached)
print(f'expected={len(expected)} cached={len(cached)} missing={len(missing)}')
print('missing:', missing[:10], '...' if len(missing) > 10 else '')
"
```

Expected output for a clean fill: `missing: []`.

For intraday universes, `milodex data readiness --universe-ref <ref> --timeframe 5m --cross-check-reference` flags IEX inward price bias against consolidated reference data before you trust price-action evidence (live Yahoo call; advisory WARNING only — ADR 0017).

---

## Relationship to SRS and Other Docs

- `docs/SRS.md` Domain 9 contains the testable requirements (R-OPS-*) that enforce the rules above.
- `docs/RISK_POLICY.md` owns the numeric defaults and kill-switch triggers referenced here.
- `docs/PROMOTION_GOVERNANCE.md` owns the append-only governance-event model that incident-reversal records follow.
- `configs/risk_defaults.yaml` is the machine-readable source of truth for thresholds invoked during the windows above.
