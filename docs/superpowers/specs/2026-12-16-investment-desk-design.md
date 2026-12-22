# Personal investment desk — design for review

16 December 2026 · Planning only. This is the entry point, not a description of working software. The repository README describes the earlier SPX prototype. No live execution is approved.

**Goal:** help one Australian investor build long-term after-tax wealth and eventually supplement employment income. A quiet day with no action is a successful outcome. The desk must explain what changed, why it matters, what could go wrong and how we will know whether a decision helped.

## Approaches

| Approach | Benefit | Limitation |
|---|---|---|
| Research assistant | Cheap discovery and summaries | Cannot measure portfolio outcomes or tax consequences alone |
| **Assisted investment desk — selected** | Combines reconciled holdings, research, decisions and outcomes | Needs disciplined data collection and manual review |
| Autonomous fund | Less manual execution | Unproven edge, incomplete broker lifecycle and unacceptable delegation of risk |

## Reading order

1. [Mandate, product requirements and scorecard](../../product/mandate.md) — outcomes and user experience.
2. [Portfolio and tax](../../domains/portfolio-tax.md) — evidence, reconciliation and scenarios.
3. [Research and mining](../../domains/research.md) — subscriptions, catalysts and compliance.
4. [Journal, strategies and execution](../../domains/decisions.md) — testing decisions without hindsight.
5. [System and memory design](../../architecture/system.md) — boundaries, storage and AI costs.
6. [Integration and deployment evidence](../../architecture/feasibility.md) — what public documentation establishes and what it does not.
7. [Migration decisions](../../decisions/migration.md) and [release gates](../../product/roadmap.md).

## Decision status

**Agreed:** AU and US, diversified core with selective active investing, reinvest initially, dashboard and contextual chat, dashboard alerts first, subscription monitoring, six months of research backfill by default, local development and eventual home hosting. Manual decisions; options optional.

**Proposed:** PostgreSQL foundation, optional temporal graph, modular Python application, licensed data selection, TrueNAS Compose deployment, a target spend inside the agreed range. Release gates are proposals for review, not permission to connect accounts or trade.

**Private onboarding:** record the actual income goal and stretch goal, salary, drawdown discomfort, ownership evidence, tax residency, account balances, employer restrictions and property details in a private mandate, never in tracked examples. Earlier estimates are not reconciled balances. Do not infer these values from prototype defaults.

**Out of scope:** implementation plans until design approval, credentials, account access, orders, tax lodgement, automated trading, native apps and a second tax engine.
