# Portfolio & Wealth — Release 1 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Give one owner a reproducible, evidence-backed AUD portfolio, with an honest account of exclusions, performance, costs and tax gaps.

**Architecture:** Proposed isolated local Python modular monolith with PostgreSQL, private content-addressed files and a React dashboard. One durable worker uses the same domain functions as the API; reports are disposable projections. No account connections.

**Tech Stack:** Python 3.13, uv, FastAPI, Pydantic 2, psycopg 3, versioned SQL, pytest, Ruff; PostgreSQL 17 via Compose/OrbStack; Node 24 via mise, pnpm, Vite, React/TypeScript, Playwright. Pin resolved versions and lockfiles at implementation.

**Spec:** [Approved master at dcd67c3](../specs/2026-12-16-investment-desk-design.md) and [R1 exit](../../product/roadmap.md). Required companions: [evidence and provider admission](2026-12-16-r1-sources.md), [financial contracts and formulas](2026-12-16-r1-contracts.md). Proposal for review, not permission to execute.

## Global Constraints

- Private onboarding only. No real inputs, account numbers, mandate values, employer data, documents, database dumps or credentials in Git, logs, browser persistence or test artifacts. Synthetic fixtures only. Private data outside checkout; restrictive permissions, encrypted disk and independent encrypted backup. Bind loopback, one OS owner, local session, same-origin writes, no remote access or telemetry.
- AU and US, AUD reporting, original units and dates retained. All available financial history, not the six-month research window. Verified, estimated, incomplete and excluded distinguished. Missing ≠ zero. Fit normal review into one hour or less.
- No live route, SDK startup, gateway, LLM, paid feed, research, graph, strategy scoring, tax engine, lodgement or deployment. Manual decisions only. No writes to Tax Assistant. TrueNAS later subject to [hosting gates](../../architecture/feasibility.md).
- Existing HEAD is SPX only. src/server.py:20–53 connects even before execution checks; src/execution/order_types.py uses float and option-specific state. Reuse conventions, not imports, settings, examples, state or dependency graph. Preserve root uv.lock, broken .venv, src/backtest/ and tests/ untouched. No broad staging.
- After approval use isolated pi worktree, feature/portfolio-wealth. New independent desk/ uv project and desk/web/ package. Run from desk/ unless stated. No bare Python or global installs. Each milestone can run on synthetic fixtures with earlier dependencies; no external credentials or later UI required.

## Review Focus

1. Identical same-day fills survive overlapping exports and retries (T3).
2. Settlement straddling an AU/US date boundary never creates extra cash or an unexplained plug (T7).
3. An employee transfer cannot be counted as both plan wealth and broker wealth (T6).
4. A late annual revision changes today's basis without rewriting yesterday's report (T5).
5. Crash after commit but before acknowledgement cannot book a second import or hide a failed job (T13).

---

## Delivery map

| Milestone | Tasks | Demonstrable exit |
|---|---|---|
| A Private evidence | 1–3 | Empty system starts without broker; approved, attributable preview replayable |
| B Accounting | 4–7 | Reconstruct controls at common cut, explain every difference |
| C Useful reports | 8–11 | Rebuild exposure, performance, costs and portable accountant evidence |
| D Owner workflow | 12–13 | Complete local review and independent disaster recovery |

File map below precedes tasks. Paths relative to desk/. Each listed test owns its synthetic data. Shared types live with producer; downstream tests import only prior interfaces. Concrete records are frozen strict Pydantic models following the companion tables. DB = psycopg.Connection; ID = UUID; Cut = (as_of UTC, known_revision int, scope tuple of account IDs); Money = Decimal + currency. All monetary API values use strings. No generic plugin system.

- T1 Local boundary and durable jobs: pyproject.toml uv.lock .python-version compose.yaml desk/__init__.py desk/app.py desk/db.py desk/jobs.py sql/001_core.sql tests/conftest.py; tests/test_runtime.py
- T2 Private scope and identities: desk/scope.py sql/002_scope.sql; tests/test_scope.py
- T3 Evidence preview and admission: desk/evidence.py desk/imports.py sql/003_evidence.sql docs/imports.md; tests/test_imports.py
- T4 Balanced journal, settlement and FX: desk/journal.py sql/004_journal.sql; tests/test_journal.py
- T5 Lots, distributions and revisions: desk/lots.py sql/005_lots.sql modify desk/journal.py; tests/test_lots.py
- T6 Transfers and employee interests: desk/transfers.py desk/awards.py sql/006_awards.sql modify desk/journal.py modify desk/lots.py; tests/test_transfers.py
- T7 Common-cut reconciliation: desk/reconcile.py sql/007_controls.sql; tests/test_reconcile.py
- T8 Valuation, overlap and stress: desk/valuation.py desk/exposure.py sql/008_marks.sql; tests/test_valuation.py
- T9 Flow-adjusted scorecard: desk/performance.py desk/income.py desk/reports.py sql/009_reports.sql; tests/test_returns.py
- T10 Accountant evidence handoff: desk/exchange.py docs/evidence-v1.md; tests/test_exchange.py
- T11 Operating budget and review queue: desk/budget.py desk/review.py sql/010_review.sql; tests/test_review.py
- T12 Local owner workflow: desk/routes.py modify desk/app.py web/mise.toml web/package.json web/pnpm-lock.yaml web/tsconfig.json web/vite.config.ts web/index.html web/src/main.tsx web/src/Import.tsx web/src/Portfolio.tsx web/src/Review.tsx web/src/style.css web/playwright.config.ts web/tests/owner.spec.ts; tests/test_workflow.py
- T13 Recovery and release rehearsal: desk/backup.py desk/worker.py docs/recovery.md tests/fixtures/release.json modify desk/jobs.py; tests/test_recovery.py

## Build sequence

Execute in order. File map is normative (+ in tasks means modify; otherwise create). Each test's named fixture is local to its test module: arrange the specified records, call the listed interfaces, return observed values in a test-only SimpleNamespace, never hard-coded outcomes. Compare Decimals at stated scale as strings. Use real disposable PostgreSQL for persistence. Before each commit also run uv run pytest -q, uv run ruff check . and uv run ruff format --check . from desk/; all green required. Stage only listed paths, review staged diff for privacy. Each SQL migration runs through T1 migrate.

### Task 1: Local boundary and durable jobs

**Files:** pyproject.toml uv.lock .python-version compose.yaml desk/__init__.py desk/app.py desk/db.py desk/jobs.py sql/001_core.sql tests/conftest.py. **Test:** tests/test_runtime.py.

**Interfaces:** New isolated project. create_app(db: DB) -> FastAPI; migrate(db: DB) -> None; run_one(db: DB, now: datetime) -> bool. DB, ID and Cut in desk/db.py.

- [ ] **Red:** Pin 3.13 in desk/, add only listed Python dependencies with uv, dev pytest/Ruff/httpx, isolated PostgreSQL database and loopback port. Before red: uv sync then docker compose up -d --wait. Provide disposable test DB with network denied except local DB.

```python
def test_local_only(local_only_case):
    r = local_only_case
    assert (r.health, r.foreign_origin_write, r.webhook) == (200, 403, 404)
    assert r.broker_imports == [] and r.schema_versions == r.expected_migrations and r.claim_count == 1
```

- [ ] Run `uv run pytest tests/test_runtime.py -q` → fails on missing local_only behaviour or interface, not infrastructure.
- [ ] **Implement:** Migrations under advisory lock with checksum table; repeat bootstrap twice, compare installed versions with the numbered SQL files (initially [1]), reject altered checksums. GET /health only initially. Validate host/origin, local owner session and CSRF for writes. Unique job key, row lock skip locked, bounded lease, three attempts then visible failure. Race two claimers.
- [ ] Run `uv run pytest tests/test_runtime.py -q` → all cases pass; run shared checks above.
- [ ] Commit: `git add -- pyproject.toml uv.lock .python-version compose.yaml desk/__init__.py desk/app.py desk/db.py desk/jobs.py sql/001_core.sql tests/conftest.py tests/test_runtime.py && git commit -m "desk: local boundary and durable jobs"`.

### Task 2: Private scope and identities

**Files:** desk/scope.py sql/002_scope.sql. **Test:** tests/test_scope.py.

**Interfaces:** T1 DB. onboard(db: DB, draft: MandateDraft) -> int; resolve(db: DB, alias: Alias, on: date) -> ID | None.

- [ ] **Red:** Use one verified native, one mirrored external, one unknown ownership and reused ticker with adjoining date ranges.

```python
def test_scope_at_date(scope_at_date_case):
    r = scope_at_date_case
    assert r.included == {"native"} and r.unverified == {"pending"}
    assert r.before != r.after and r.ambiguous is None and r.old_revision_unchanged
```

- [ ] Run `uv run pytest tests/test_scope.py -q` → fails on missing scope_at_date behaviour or interface, not infrastructure.
- [ ] **Implement:** Implement owner, mandate, ownership, account, aliases and restriction evidence as specified. Require explicit coverage, residency status, source validity, budgets and optional thresholds; allow unknowns without certifying them. Reject overlapping alias ranges, cross-owner links and paper accounts.
- [ ] Run `uv run pytest tests/test_scope.py -q` → all cases pass; run shared checks above.
- [ ] Commit: `git add -- desk/scope.py sql/002_scope.sql tests/test_scope.py && git commit -m "desk: private scope and identities"`.

### Task 3: Evidence preview and admission

**Files:** desk/evidence.py desk/imports.py sql/003_evidence.sql docs/imports.md. **Test:** tests/test_imports.py.

**Interfaces:** T2 resolve. preview(db: DB, file: Path, scope: ImportScope) -> Preview; approve(db: DB, preview_id: ID, revision: int) -> Batch. Batch contains approved candidate groups, controls and quarantines, not posted balances.

- [ ] **Red:** Two identical economics with distinct fill IDs, overlapping file, changed payload for same ID, no-ID collision, malformed version and interrupted write. Parameterise all three provider workflows from acquisition checklist.

```python
def test_overlap(overlap_case):
    r = overlap_case
    assert (r.fills, r.replayed_new, r.conflicts, r.ambiguous) == (2, 0, 1, 1)
    assert r.rows_accounted and r.ledger_count == 0 and r.stale_rejected
```

- [ ] Run `uv run pytest tests/test_imports.py -q` → fails on missing overlap behaviour or interface, not infrastructure.
- [ ] **Implement:** Implement verified byte store, parser-version preview, native ID/multiset matching, per-row decisions and manual page-linked path. Document canonical UTF-8 CSV columns: account_ref, source_ref, locator, kind, external_id, effective_date, settlement_date, instrument_ref, quantity, currency, gross, fee, group_ref, details_json. ISO dates, signed movements, nonnegative fee, typed per-kind extras per contracts; header exact. Reject invalid encoding, truncated records and unknown kinds visibly. No fabricated native formats. Add provider-specific mapping only after private schema gate; require synthetic parity fixture per admitted format.
- [ ] Run `uv run pytest tests/test_imports.py -q` → all cases pass; run shared checks above.
- [ ] Commit: `git add -- desk/evidence.py desk/imports.py sql/003_evidence.sql docs/imports.md tests/test_imports.py && git commit -m "desk: evidence preview and admission"`.

### Task 4: Balanced journal, settlement and FX

**Files:** desk/journal.py sql/004_journal.sql. **Test:** tests/test_journal.py.

**Interfaces:** T3 Batch, T1 Cut. post(db: DB, batch: Batch, expected_revision: int) -> int; replay(db: DB, cut: Cut) -> Book.

- [ ] **Red:** Deposit 151 AUD, exchange and buy as in templates. Include execution and linked statement cash row, second replay, invalid one-sided group, competing approval and reversal.

```python
def test_fx_buy(fx_buy_case):
    r = fx_buy_case
    assert r.cash == {"AUD": "0", "USD": "19"} and r.units == "2"
    assert r.pending_before == "-81" and r.pending_after == "0" and r.imbalances == []
```

- [ ] Run `uv run pytest tests/test_journal.py -q` → fails on missing fx_buy behaviour or interface, not infrastructure.
- [ ] **Implement:** Implement journal constraints, signed compartments, explicit deposits/withdrawals, openings, fills, fees, conversions and settlements. Lock owner, check expected revision and unique batch, commit postings and job checkpoint together. Roll back entire invalid group. Test unchanged digest on retry, no partial revision and prior-cut replay after void. Reject templates not yet implemented.
- [ ] Run `uv run pytest tests/test_journal.py -q` → all cases pass; run shared checks above.
- [ ] Commit: `git add -- desk/journal.py sql/004_journal.sql tests/test_journal.py && git commit -m "desk: balanced journal, settlement and fx"`.

### Task 5: Lots, distributions and revisions

**Files:** desk/lots.py sql/005_lots.sql +desk/journal.py. **Test:** tests/test_lots.py.

**Interfaces:** T4 post/replay. inventory(book: Book) -> Inventory; validate_lots(book: Book) -> None before commit.

- [ ] **Red:** Separate cases: three units cost 30 split 2:1 and later +3 evidenced adjustment; foreign DRP as specified; sell two of six adjusted units consuming 11; oversell seven; unknown opening and negative-basis attempt.

```python
def test_late_amma(late_amma_case):
    r = late_amma_case
    assert (r.old_basis, r.new_basis, r.old_replay_basis) == ("30", "33", "30")
    assert (r.gross, r.withheld, r.reinvested, r.cash_change) == ("10", "2", "8", "0")
```

- [ ] Run `uv run pytest tests/test_lots.py -q` → fails on missing late_amma behaviour or interface, not infrastructure.
- [ ] **Implement:** Add immutable lineage, exact proportional allocation with remainder, sale proceeds and unresolved pool, split, cash/income/interest/DRP, withholding and classification revisions. Assert six units after split, remaining basis 22 after sale, no extra cash on amendment. Enforce downstream replay validity including prior partial sales, linked group correction, stale reports and missing selection flags.
- [ ] Run `uv run pytest tests/test_lots.py -q` → all cases pass; run shared checks above.
- [ ] Commit: `git add -- desk/lots.py sql/005_lots.sql desk/journal.py tests/test_lots.py && git commit -m "desk: lots, distributions and revisions"`.

### Task 6: Transfers and employee interests

**Files:** desk/transfers.py desk/awards.py sql/006_awards.sql +desk/journal.py +desk/lots.py. **Test:** tests/test_transfers.py.

**Interfaces:** T5 Inventory, T4 Book. match(book: Book) -> tuple[Transfer, ...]; awards(book: Book) -> tuple[AwardState, ...].

- [ ] **Red:** Ten delivered but restricted units, four moved with restrictions to same owner broker, additional unvested tranche, mirror, unmatched partial leg, transfer fee and internal USD cash transfer.

```python
def test_award_transfer(award_transfer_case):
    r = award_transfer_case
    assert (r.plan_owned, r.broker_owned, r.consolidated) == (6, 4, 10)
    assert r.liquid == 0 and r.realised == 0 and r.original_date_preserved
```

- [ ] Run `uv run pytest tests/test_transfers.py -q` → fails on missing award_transfer behaviour or interface, not infrastructure.
- [ ] **Implement:** Apply transfer and award templates. Separate plan allocation, vest, release, delivery, lapse, withholding and clearance. Require explicit evidence of release before changing restrictions. Assert one transit balance between legs, fee once, unmatched pair blocked, no tax point inferred, same-owner transfer zero consolidated flow but account-level flow retained.
- [ ] Run `uv run pytest tests/test_transfers.py -q` → all cases pass; run shared checks above.
- [ ] Commit: `git add -- desk/transfers.py desk/awards.py sql/006_awards.sql desk/journal.py desk/lots.py tests/test_transfers.py && git commit -m "desk: transfers and employee interests"`.

### Task 7: Common-cut reconciliation

**Files:** desk/reconcile.py sql/007_controls.sql. **Test:** tests/test_reconcile.py.

**Interfaces:** T4 replay, T5 inventory, T6 match/awards. reconcile(db: DB, cut: Cut) -> Reconciliation; resolve_gap(db: DB, decision: Resolution) -> int.

- [ ] **Red:** A: US fill 30 June 15:30 New York, July in Sydney, later settlement, unknown historical basis. B: one-cent difference. C: earlier statement without bridge. Repeat with controls explicitly rounded and missing keys on either side.

```python
def test_boundary(boundary_case):
    r = boundary_case
    assert r.verified_accounts == {"A"} and r.excluded == {"B", "C"}
    assert r.unexplained_usd == "0.01" and not r.basis_verified and r.no_plugs
```

- [ ] Run `uv run pytest tests/test_reconcile.py -q` → fails on missing boundary behaviour or interface, not infrastructure.
- [ ] **Implement:** Implement companion reconciliation algorithm and dated status matrix. Compare against independent controls, not derived checksum. Require complete bridge to T, no date invention. Show typed differences, scope and affected periods; owner can add evidence, correct, exclude or acknowledge but not force green. Test verified opening replacement, stale preview and that no eligible accounts returns unavailable.
- [ ] Run `uv run pytest tests/test_reconcile.py -q` → all cases pass; run shared checks above.
- [ ] Commit: `git add -- desk/reconcile.py sql/007_controls.sql tests/test_reconcile.py && git commit -m "desk: common-cut reconciliation"`.

### Task 8: Valuation, overlap and stress

**Files:** desk/valuation.py desk/exposure.py sql/008_marks.sql. **Test:** tests/test_valuation.py.

**Interfaces:** T7 Reconciliation. value(db: DB, result: Reconciliation) -> Valuation; expose(nav: Valuation, sets: tuple[ConstituentSet, ...], shocks: ShockSet) -> Exposure.

- [ ] **Red:** Two AUD 100 funds with 60% and 20% in one issuer, rest unknown; direct USD 25 at AUD 2/USD; shock only known issuer −10%. Include late weights, stale FX, restricted shares and an overallocated set.

```python
def test_lookthrough(lookthrough_case):
    r = lookthrough_case
    assert (r.nav, r.issuer, r.unknown) == ("250", "130", "120")
    assert r.stressed_nav == "237" and r.stale_excluded and not r.future_used
```

- [ ] Run `uv run pytest tests/test_valuation.py -q` → fails on missing lookthrough behaviour or interface, not infrastructure.
- [ ] **Implement:** Implement versioned price, FX and weight intake with evidence and validity, lot multiplier, eligible observation selection, free cash net of obligations and explicit exclusions. Compute one-level overlap and concentration by sleeve, issuer, currency and restriction. Apply each shock once per exposure, mark unknown remainder unmodelled; test broad, commodity, employer, FX and income interruption separately and together. No implied liquidation.
- [ ] Run `uv run pytest tests/test_valuation.py -q` → all cases pass; run shared checks above.
- [ ] Commit: `git add -- desk/valuation.py desk/exposure.py sql/008_marks.sql tests/test_valuation.py && git commit -m "desk: valuation, overlap and stress"`.

### Task 9: Flow-adjusted scorecard

**Files:** desk/performance.py desk/income.py desk/reports.py sql/009_reports.sql. **Test:** tests/test_returns.py.

**Interfaces:** T8 Valuation (including timestamp, boundary flows, benchmark observations and source validity), T4 Book. score(points: tuple[Valuation, ...], book: Book, mandate: Mandate) -> Scorecard; report(db: DB, cut: Cut) -> Report. Mandate from T2.

- [ ] **Red:** 100 flat before 100 contribution then close 180. Separately 100→110 over 365 days, multiple sign transitions, partial month, missing pre-flow mark and T5 DRP.

```python
def test_deposit_not_profit(deposit_not_profit_case):
    r = deposit_not_profit_case
    assert (r.change, r.twr, r.drawdown) == ("-20", "-0.10", "-0.10")
    assert r.xirr_365 == "0.10" and r.after_tax is None and r.goal_pct is None
```

- [ ] Run `uv run pytest tests/test_returns.py -q` → fails on missing deposit_not_profit behaviour or interface, not infrastructure.
- [ ] **Implement:** Use contract formulas; XIRR bracket −0.999999 to 100, tolerance 1e−10, cap 128 iterations, suppress unbracketed. Freeze inputs including benchmark election before period, compare identical flows at eligible prices for portfolio and sleeve; missing benchmark blocks relative result only. Assert flat deposit zero, internal transfer neutral, DRP gross once, no proceeds as income, no short-period annualisation or after-tax substitution. Store deterministic report and prior-review delta.
- [ ] Run `uv run pytest tests/test_returns.py -q` → all cases pass; run shared checks above.
- [ ] Commit: `git add -- desk/performance.py desk/income.py desk/reports.py sql/009_reports.sql tests/test_returns.py && git commit -m "desk: flow-adjusted scorecard"`.

### Task 10: Accountant evidence handoff

**Files:** desk/exchange.py docs/evidence-v1.md. **Test:** tests/test_exchange.py.

**Interfaces:** T9 Report and T5 Inventory. export_actuals(db: DB, report: Report, fy: str, destination: Path, include: tuple[str, ...] = ()) -> Manifest; verify_bundle(path: Path, owner: ID, fy: str) -> Manifest.

- [ ] **Red:** Build two identical synthetic FY bundles including prior lot, missing basis, ESS and amended AMMA. Reject tampering, wrong owner/year, path escape, duplicate keys, hypothetical rows and unapproved originals.

```python
def test_handoff(handoff_case):
    r = handoff_case
    assert r.first_id == r.second_id and r.before == r.after
    assert r.copies == [] and r.unsupported_year_estimate is None and r.gaps_visible
```

- [ ] Run `uv run pytest tests/test_exchange.py -q` → fails on missing handoff behaviour or interface, not infrastructure.
- [ ] **Implement:** Implement actuals-only v1 and printable review per contract; publish atomically into private directory. Export strict JSON Schema with examples in docs/evidence-v1.md. Verify every cited row resolves or is flagged missing, leg totals cross-foot, revisions replace not duplicate, no expense-sheet ingestion or Tax Assistant dependency. Test offline review of incomplete year without suggesting tax payable.
- [ ] Run `uv run pytest tests/test_exchange.py -q` → all cases pass; run shared checks above.
- [ ] Commit: `git add -- desk/exchange.py docs/evidence-v1.md tests/test_exchange.py && git commit -m "desk: accountant evidence handoff"`.

### Task 11: Operating budget and review queue

**Files:** desk/budget.py desk/review.py sql/010_review.sql. **Test:** tests/test_review.py.

**Interfaces:** T1 jobs, T2 Mandate, T9 Report. budget(db: DB, month: date) -> Budget; review(db: DB, report: Report, now: datetime) -> Review.

- [ ] **Red:** Synthetic monthly fixed 5 plus estimate 6 replaced by bill 7, unknown FX commitment, failed import after last good report, deferred exception and threshold breach.

```python
def test_outage_not_quiet(outage_not_quiet_case):
    r = outage_not_quiet_case
    assert r.committed == "12" and r.billed == "7" and r.unknown_price
    assert not r.all_clear and r.first == "failed_import" and r.risk_visible
```

- [ ] Run `uv run pytest tests/test_review.py -q` → fails on missing outage_not_quiet behaviour or interface, not infrastructure.
- [ ] **Implement:** Track private target/ceiling and tax-inclusive original currency, actual vs projected AUD, renewals and annual cash vs amortised view. Keep trading and infrastructure separate. Unknown pricing prevents budget clearance; no paid dispatcher. Rank failed/stale sources, reconciliation and risk by urgency/materiality. Persist dismiss/defer/last review/time spent and evidence links; unresolved blockers survive dismissal. Include upcoming statement and FY dates, configurable early drawdown warning and a genuinely quiet case.
- [ ] Run `uv run pytest tests/test_review.py -q` → all cases pass; run shared checks above.
- [ ] Commit: `git add -- desk/budget.py desk/review.py sql/010_review.sql tests/test_review.py && git commit -m "desk: operating budget and review queue"`.

### Task 12: Local owner workflow

**Files:** desk/routes.py +desk/app.py web/mise.toml web/package.json web/pnpm-lock.yaml web/tsconfig.json web/vite.config.ts web/index.html web/src/main.tsx web/src/Import.tsx web/src/Portfolio.tsx web/src/Review.tsx web/src/style.css web/playwright.config.ts web/tests/owner.spec.ts. **Test:** tests/test_workflow.py.

**Interfaces:** T1–11 services. register(app: FastAPI, db: DB) -> None. GET /api/review, /api/report, /api/history, /api/evidence/{id}; POST /api/onboard, /api/previews, /api/approvals, /api/resolutions, /api/marks, /api/spend, /api/reviews, /api/exports.

- [ ] **Red:** Fixture drives onboarding through verified and disputed accounts, failed import and review bundle via HTTP. Write equivalent Playwright journey at 390×844 and 1440×900. In web/ install pinned dependencies with pnpm, run pnpm exec playwright test; expect missing views before implementation.

```python
def test_owner_journey(owner_journey_case):
    r = owner_journey_case
    assert r.deposit_change == "0" and r.excluded_visible and r.export_verified
    assert r.stale_status == 409 and r.order_route == 404 and not r.external_requests
```

- [ ] Run `uv run pytest tests/test_workflow.py -q` → fails on missing owner_journey behaviour or interface, not infrastructure.
- [ ] **Implement:** Expose strict typed payloads from prior tasks, opaque evidence IDs, bounded uploads and revision-bound mutations. Serve built dashboard same origin. Show freshness first, changed values, scope waterfall, restrictions, drill-down history to row, reviewed manual entry, import preview/conflicts, reconcile, dates, costs and export. No sensitive URLs or client storage. Test keyboard, focus, text not colour alone, no overflow, no stale green. Run cd web && pnpm build && pnpm exec playwright test with isolated local fixture server; expect both viewport journeys pass.
- [ ] Run `uv run pytest tests/test_workflow.py -q` → all cases pass; run shared checks above.
- [ ] Commit: `git add -- desk/routes.py desk/app.py web/mise.toml web/package.json web/pnpm-lock.yaml web/tsconfig.json web/vite.config.ts web/index.html web/src/main.tsx web/src/Import.tsx web/src/Portfolio.tsx web/src/Review.tsx web/src/style.css web/playwright.config.ts web/tests/owner.spec.ts tests/test_workflow.py && git commit -m "desk: local owner workflow"`.

### Task 13: Recovery and release rehearsal

**Files:** desk/backup.py desk/worker.py docs/recovery.md tests/fixtures/release.json +desk/jobs.py. **Test:** tests/test_recovery.py.

**Interfaces:** T1 run_one, T9 report, T10 verify_bundle. backup(db: DB, target: Path) -> BackupManifest; restore_check(target: Path, empty_db: DB) -> RestoreResult. Worker CLI: uv run python -m desk.worker.

- [ ] **Red:** Run against two disposable DBs and separate evidence roots. Crash after durable commit before ack; restart with expired lease. Include all seven release cases below, corrupted bytes, missing archive and wrong schema.

```python
def test_restore_replay(restore_replay_case):
    r = restore_replay_case
    assert r.before_digest == r.restored_digest and r.before_totals == r.restored_totals
    assert r.new_events == 0 and r.new_alerts == 0 and r.new_costs == 0 and r.corrupt_rejected
```

- [ ] Run `uv run pytest tests/test_recovery.py -q` → fails on missing restore_replay behaviour or interface, not infrastructure.
- [ ] **Implement:** Quiesce writers and evidence deletion, transactional pg_dump plus referenced immutable files, migrations, versions, policy and checksums. Use encrypted independent backup tool with key outside archive, no plaintext spill. Restore only to empty isolated destination, verify hashes, migrate compatibly, rebuild projections, resume leases, replay files and compare digests, statuses and FY bundle. Demonstrate three failed attempts surface. Document recovery steps, key custody, elapsed time and manual restore rehearsal; never overwrite original.
- [ ] Run `uv run pytest tests/test_recovery.py -q` → all cases pass; run shared checks above.
- [ ] Commit: `git add -- desk/backup.py desk/worker.py docs/recovery.md tests/fixtures/release.json desk/jobs.py tests/test_recovery.py && git commit -m "desk: recovery and release rehearsal"`.

## Exit evidence — no silent downgrades

- T13 synthetic rehearsal: (1) duplicate plus overlap, (2) partial inter-account movement, (3) FX buy through settlement, (4) distribution reinvestment, (5) split and amended basis, (6) restricted award and transfer, (7) missing history and unexplained cash. Freeze independently hand-calculated expected native totals, AUD values, exclusions, basis flags, coverage and evidence links before running. Two replays and clean restore must agree with controls, not merely each other.
- T12 owner trial after separate permission: privately exercise [provider admission](2026-12-16-r1-sources.md) for every included product. Require a reconciled common cut or enumerated exclusions, no unclassified rows hidden, at least one verified scope before claiming useful totals. Record coverage and exception counts, never balances in repo. Confirm export understandable without application or Tax Assistant. Time routine refresh and review separately from initial backfill; if over one hour, reduce scope or improve verified mapping before declaring ready.
- T13 independent restore with owner-held recovery material before relying on real records. A local fixture restore proves software, not backup custody. No deployment without later host/licence review. No release claim based solely on unit tests.

## Decisions before implementation

1. Isolated desk/ + PostgreSQL, or single-process SQLite? Recommend PostgreSQL for transactional worker coordination and one migration path; SQLite simpler only if worker concurrency is dropped.
2. Accept reviewed transcription fallback per unverified format, or gate release on native imports? Recommend fallback plus schema-proven parsers for high-volume files.
3. Accept statement-date valuations and unavailable metrics until marks exist, or require licensed daily coverage first? Recommend statement-first; no invented daily drawdown.
4. Accountant bundle only, or separately scope a Tax Assistant receiver now? Recommend bundle only; after-tax progress unavailable until supported.

Private onboarding later: verify ownership, residency, covered accounts, available history, restrictions, evidence retention and backup custody. Confirm thresholds, targets, shocks, benchmark and cost assumptions privately before use. No answers or financial documents required in Git.
