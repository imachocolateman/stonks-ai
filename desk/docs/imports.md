# Reviewed imports • canonical/1, reviewed/1

Only the owner-reviewed UTF-8 CSV below is admitted. **No provider format, connection or OCR is enabled.** A candidate is not a holding, a closing control is not a transaction and an approval is not a posting.

## Starting the local desk

For a synthetic rehearsal, use an isolated PostgreSQL 17 database on loopback with permission to create `btree_gist`. From `desk/`, run `uv sync --frozen`, then `(cd web && pnpm install --frozen-lockfile && pnpm build)`. Supply `DESK_DB_PORT`, `DESK_DB_USER`, `DESK_DB_NAME` and `DESK_DB_PASSWORD` privately in the local process environment. Do not put secrets in Git, URLs, shell history or logs. Never start the SPX prototype for this workflow.

1. Pre-create **two separate directories** on encrypted storage: `DESK_EVIDENCE_ROOT` for source bytes and `DESK_EXPORT_ROOT` for plaintext handoffs. Set each variable to an absolute physical path outside any checkout. Both must belong to the current OS user, mode `0700`, with no symlinks or nesting in either direction. On macOS use `pwd -P` inside each directory (e.g. `/private/var/...` rather than `/var/...`). Do not change paths or permissions while running.
2. Run `uv run python -m desk.app` in a private terminal. It validates storage, migrates the database and prints a loopback URL and one-time code. Open that URL locally and enter the code within **120 seconds**. If expired, already consumed and locked out, or restarting after configuration changes, stop with Ctrl-C and relaunch for a new URL and code. No remote access or code reissue endpoint.
3. Use **Latest** or select a historical cut and check the scope. In Review, acknowledge or defer individual alerts until a future UTC instant, record minutes and save. The dashboard uses server time. Decisions do not clear accounting blockers or acknowledge unrelated alerts. On a 409 reload and recheck the revision and alert before deciding again. For a 422 check the fields and evidence; for a 503 check private storage and the local database, then reload and inspect the outcome before retrying.
4. In Review enter the Australian FY (`YYYY-YY`) and choose **Verify and export**. Find the displayed opaque folder ID under `DESK_EXPORT_ROOT`. The dashboard exports an **index only**, with no original copies. Inspect coverage and gaps, then follow [offline verification and explicit copy approvals](evidence-v1.md). Nothing is sent automatically. Follow [recovery precautions](recovery.md) before relying on records.

## Setup and update boundary

The browser setup is initial onboarding only. Later changes require trusted local Python calls or the authenticated same-origin JSON API (session, origin and `X-CSRF-Token`; use the current `expected_revision` from `GET /api/review`). There is no update wizard. Do not edit database rows directly.

- `desk.scope.onboard(db, draft)` or `POST /api/onboard`: submit a dated `MandateDraft` for the **same owner** with the full mandate, accounts, ownership and restrictions for that snapshot, plus explicit instrument additions and alias changes. Preserve stable account identities including `private_key`. The dashboard response omits private keys and is **not** a round-trip draft; use trusted local `desk.scope.scope_at` for the existing dated snapshot. Never substitute newly generated keys for existing accounts.
- Benchmark selection belongs in the mandate. Separately use `desk.reports.record_terms(db, owner_id, expected_revision, terms)` or `POST /api/reviews` with `expected_revision` and `terms` (`desk.performance.BenchmarkTerms`). A cited pre-period election matching the mandate revision and scope is required. Do not backdate or retrospectively reprice a benchmark. Reload after each write.

## Evidence and workflow

- Use private files outside Git on encrypted storage. Set `DESK_EVIDENCE_ROOT` to a dedicated absolute directory **outside the checkout**, owner-only (0700), on the same protected storage. Use independent encrypted backups. Paths are local trusted inputs, not API parameters. No credentials, account numbers, employer material or private examples in source, logs or test artifacts.
- Supply `ImportScope` with T2 `owner_id`, `account_id`, opaque `source_ref`, finite `period` `[start,end)`, `basis` (`settled`, `trade_date`, `pending` or `available`), IANA `zone`, `issued` date or null, offset-aware `observed`, `rights` confirming permitted retention, and `retain_until` (inclusive UTC date at transaction start; null only if no expiry). Set `parser_version="canonical/1"`, `mapping_version="reviewed/1"`. Unknown versions are rejected. Scope is one account/document per capture. The same original can support multiple accounts.
- For transcriptions supply `original=Path(...)` to the distinct, nonempty original; cite each page/item or original line/item. A standalone canonical file cites its own physical lines. Never treat it as proof of an independent statement. Verify every transcription and control against the original before approval; the software cannot certify the contents of a cited page.
- `preview(db, file, scope)` stores SHA-256-addressed originals and canonical bytes, verifies temporary bytes before atomic rename, then records metadata, capture, row locators, raw fingerprints and decisions. Existing objects must verify. Repeated observation preserves the first observation time and returns the same preview at the same revision. A new parser or mapping over historical bytes requires comparison, not rebooking. `evidence.verify(db, digest)` rejects unavailable or damaged evidence. Run `evidence.expire(db)` as a standalone maintenance transaction to tombstone and remove expired bytes; shared blobs take the earliest expiry. Keep only permitted audit metadata. Interrupted publication can leave an orphan: never remove a referenced digest; only collect unreferenced files after a grace period with writers quiesced.
- Review `Preview.rows` including `header`, `candidate`, `control`, `corroboration`, `quarantine` and `error`. Invalid UTF-8, header or broken record structure reject the document; a non-decodable source or unparseable remainder is fingerprinted as a single error. Header alone means no rows, **not** verified zero activity. Unknown kinds, invalid fields, excluded accounts, out-of-period rows and unresolved identities stay visible. A quarantine blocks its group and dependent groups. Correct the source with a new evidenced capture; do not edit history.
- `approve(db, preview_id, revision)` requires the displayed revision. First approval verifies bytes and advances the locked owner clock **once**. The persisted `Batch.id` identifies the approval; `Batch.groups` contains new candidates only. `controls`, `corroborations` (with origin `match_id`) and `quarantines` are separate. Every row ID points to `source_row`, then `capture` → `document`. No ledger or balances are written. A stale unapproved preview needs a fresh preview. Exact retries, including after later revisions, return the original approval. Use `Batch.revision` as the initial T4 posting fence: if the owner clock has moved, revalidate before posting under a current fence; never mint a duplicate batch or blindly advance the expected revision.

## Canonical CSV

Exact header, no BOM, comma separator, double quotes with doubled embedded quotes:

```csv
account_ref,source_ref,locator,kind,external_id,effective_date,settlement_date,instrument_ref,quantity,currency,gross,fee,group_ref,details_json
```

- `account_ref` = canonical T2 account UUID; `source_ref` must match scope. `locator` = `line:N` (1-based physical start line, header is 1), or `page:N/item:M` or `line:N/item:M` for a cited original, positive integers. One locator per item. `group_ref` is a nonempty local link for an indivisible set of rows.
- `external_id` is the native execution or movement ID **not an order ID**, blank if absent. Native keys use account (bound to provider/entity), kind namespace (`buy`/`sell` share `fill`), ID and component. Same key and payload corroborate; changed payload conflicts. Different fills with identical economics survive. Without an ID, compare multiplicity within overlapping periods by kind, dates, resolved instrument, units, currency, gross, fee and reference. Also distinguish controls by dimension/basis/tranche, awards by plan/grant/tranche/action, settlements by execution reference, DRPs by distribution reference and FX by received currency and amount. A unique equal match corroborates, ambiguous overlap is quarantined. Distinct first-seen occurrences are retained. Changing an already cited original item requires review, even if it only corroborated another source.
- Dates `YYYY-MM-DD`; `effective_date` required, `settlement_date` separate when known. Instants use ISO 8601 with offset. Do not invent times. `instrument_ref` = `MIC:TICKER` resolved at effective date. Amounts are finite decimal strings (≤20 integer, ≤18 fractional digits), no separators or exponent. Signed `quantity` and `gross` from the owner's perspective; `currency` AUD or USD iff gross present. `fee` is a separate nonnegative charge, explicit even when zero for fills, DRP and FX. Empty optional fields mean unknown/not applicable, not zero.
- `details_json` = strict JSON object, `{}` if no extras. No duplicate keys, unknown fields or numeric JSON money. Optional common extras: `component`, `reference` (stable economic reference, not locator), `sequence` (nonnegative integer). Below `?` denotes optional. Dates, decimals and references are strings, flags are booleans.

| `kind` | Movement and extras |
|---|---|
| `buy`, `sell` | Buy +units/−gross, sell −units/+gross; positive `price`, `executed_at?`, `parcel_ref?` |
| `deposit`, `withdrawal`, `fee`, `opening_cash`, `opening_units` | +deposit, −withdrawal or standalone −charge, signed opening cash or positive opening units; `acquired?`, `basis_aud?` for opening evidence |
| `settlement` | Signed cash with `execution_ref`; link rather than repeat the purchase |
| `fx` | Negative source gross; `received_currency`, positive `received` and `rate`, `fee_included`, `spread?` |
| `dividend`, `distribution`, `interest` | Gross before nonnegative `withheld`; `franking?`, `entitlement?`, `payment?` |
| `drp` | +units/−gross; `distribution_ref`, `direct?` |
| `split` | Instrument, no cash; positive `numerator`, `denominator` |
| `basis_adjustment`, `classification` | Non-cash signed amount, `authority`, `period` (`start`, `end`), `allocation_ref`, `supersedes?` |
| `transfer` | Signed units or cash; `reference`, `counterparty_ref`, `parcel_ref?` |
| `award` | Positive units; `plan`, `grant`, `tranche`, `action` (allocation/vest/release/delivery/lapse/withholding/clearance), `restriction?` (restricted/cleared/unknown), `expiry?`, `ess_ref?`. Never infer delivery or tax status. |
| `control` | Independent observed cash or units, no fee; `dimension` (cash/units/award), `basis`, integer `precision` 0–18, `cut?`, `rounding?` (half_even/half_up), `exhaustive?`, `tranche` required for award |

## Provider admission gate

Apply the [acquisition checklist](../../docs/superpowers/plans/2026-12-16-r1-sources.md) privately for **each** provider/product/market/version. Pearler: separate native products and mirrors, compare partial executions, brokerage and registry DRP. Moomoo Australia: separate currency pockets, fills, cash, fees and unsettled items. EquatePlus / Computershare: compare adjacent award/tranche windows, restrictions and delivery independently. All three use reviewed transcription until representative private schema and rights are confirmed.

Before approving, compare counts and totals by type/currency, opening and independent closing controls, adjacent periods, overlap and a zero-activity period. Explain differences, record earliest coverage, gaps, manual/missing/not-applicable status, discrepancies and review minutes. Before adding any native mapping, document identifiers, signs, dates, precision, cancellation/correction semantics and missing fields, and require a synthetic parity fixture for that exact format. Synthetic tests alone never establish provider support or completeness.
