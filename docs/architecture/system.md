# Architecture and memory decisions

## Shape

Proposed modular monolith: responsive React/TypeScript dashboard, Python/FastAPI API and a durable worker sharing domain code. Domains: ledger, tax exchange, subscriptions, research, journal, simulation, risk and reporting. Live execution is absent from initial releases. Use database-backed jobs with unique work keys, bounded retries, visible failures and resumable checkpoints. Avoid a message cluster or agent fleet until load justifies it.

## One owner for each fact

| Store | Authoritative for | Reconstruction |
|---|---|---|
| PostgreSQL | Owner mandate versions, account identities, ledger events, decisions, source manifests, approvals and costs | Restore from backup; reconcile with source records |
| Local evidence files | Permitted statements, filings, documents and revisions | Store by content hash with rights and deletion policy |
| PostgreSQL full-text, optionally pgvector | Nothing financial; search indexes | Regenerate from permitted text with model and chunk versions |
| Parquet queried via DuckDB | Versioned numerical snapshots and simulation inputs | Retain manifest, hashes, vendor, adjustment mode and as-of cut |
| Optional Graphiti with Neo4j | Derived relationships and retrieval context only | Rebuild from eligible claims; never update ledger from graph output |

SQLite remains suitable for a standalone application. PostgreSQL is proposed here to share transactional records, job coordination and retrieval across API and workers. No change to Tax Assistant storage. Graph-only storage cannot substitute for accounting constraints. Start SQL-only; add semantic search and graph independently based on measured benefit.

## Minimum data contracts

- Owner → account → instrument → ledger event → parcel allocation. Stable internal identities; exchange, ticker and identifier aliases have validity dates. Use exact decimals with explicit currency, quantity, price unit, multiplier and rounding policy. Preserve local trade and settlement dates and UTC instants with venue time zones.
- Ledger events reference the originating statement row or broker event. Corrections reference superseded events. Balances and remaining parcels are projections; a disposal cannot consume more units than available. Snapshots include revision, reconciliation status and source cut-off.
- Source → document version → passage → claim → entity relationship. Keep original wording reference, confidence, status, validity interval and claim revision. Record effective, published, observed and recorded times independently. Unknown publication time excludes an item from time-sensitive tests. Preserve when a correction became known; never retroactively expose it to a prior decision.
- Opportunity → decision → review references immutable strategy, model, market, evidence, mandate and ledger versions. Private mandate changes have effective dates. Rebuild context for a decision using only versions then available. Original live replay requires actual observation and recording by the cutoff; historical public simulations must disclose assumed latency.

## Retrieval and graph evaluation

Route numerical questions to deterministic queries. Restrict by scope, time and evidence permissions **before** ranking passages or traversing links. Prefer current verified claims, return conflicts, cite supporting passages and distinguish interpretation. Chats are not authoritative memory. User confirmation is required for durable preference or rule changes.

Evaluate [Graphiti](https://github.com/getzep/graphiti) on a fixed set of permitted mining announcements and SMB material against SQL/full-text and semantic search. Include ownership before and after completion, conflicting sources, aliases, expired watchlists, absent evidence and multi-hop dependencies. Score correct cited answers, temporal errors, unsupported claims, latency, rebuild time and total AUD cost. Require no future leakage on the test set and a repeatable improvement on relationship questions within budget. Otherwise keep SQL. Graph failure must not prevent reconciliation or reporting.

## AI and cost controls

Filter and deduplicate in software. Benchmark local models for classification and embeddings. Reserve paid reasoning for material changes, counterarguments and reviews. Do not send full financial statements or personal identifiers by default; supply minimum derived context. No model can mutate balances or authorise trades.

Record workload, source/decision ID, provider, model, usage, price version, FX and cost including retries and unsuccessful calls. Proposed A$150 monthly target, A$200 ceiling for subscriptions and metered services. Reserve fixed commitments and worst-case call costs before dispatch, including concurrent jobs. Defer optional work when pricing is unknown or budget exhausted. Report estimated versus billed spend and separately track infrastructure and trading costs. Never suppress deterministic risk alerts due to model budget.
