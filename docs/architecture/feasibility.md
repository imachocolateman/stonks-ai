# Integration and hosting evidence

Public documentation reviewed 16 December 2026. No account connection, entitlement test, purchase or server inspection. Public feature descriptions are not proof of access to a particular account.

| Candidate | Evidence | Validation before dependency |
|---|---|---|
| Pearler | [Reports](https://pearler.com/tax-return/us) include historical trades; [MCP](https://pearler.com/developers/mcp) describes balances, holdings and manually tracked assets. Some non-trading changes are possible. | Start with exports. Verify AU and US coverage, fees, transfers, distributions and historical depth. Exclude manual mirrors. Only enable retrieval if permissions can be constrained appropriately. |
| Moomoo AU | [AU product page](https://www.moomoo.com/au/feature/aitrading) advertises account queries and OpenD. The smart trading section specifies US stocks only. | Confirm account entity, history limits, statement format, quote licences, AU/US coverage, options and index entitlements separately. Do not infer SPX support. Use statements if unattended reads are unavailable. |
| EquatePlus | [Computershare release notes](https://content-assets.computershare.com/eh96rkuu9740/58SLY7PQiQOhOyZ3efHv0l/d7b6c7886b3dbfd7f625243a2dc63638/EquatePlus-Release-67-Notes-CPU.pdf) describe plan holdings and optional year-end statements. | Obtain owner-supplied plan documents, transaction history and ESS statements. No universal personal API assumed. |
| ASX research and prices | [ASX access options](https://www.asx.com.au/connectivity-and-data/information-services/price-data/how-to-access-asx-price-data) include direct and vendor routes. | Verify automated use, non-display analysis, caching, model processing, retention and announcement rights separately. Public viewing is not a bulk licence. |
| Historical AU equities | [Norgate package comparison](https://norgatedata.com/stockmarketpackages.php) lists ASX Platinum at A$630/year ex GST including delisted securities and historical constituents. | Approximately A$57.75/month including 10% GST if applicable, annual commitment. Verify current quote, supported OS, delivery, adjustments and permitted storage. Not selected. |
| US stocks and options | Prototype uses yfinance for SPX and Moomoo for options. Neither establishes a historical execution dataset. | Obtain AU customer quotes including FX and tax. Verify timestamps, spreads, delistings, corporate actions and expired contracts. Defer unsupported studies rather than substitute synthetic fills. |

## Deployment decision

Develop natively on Mac with backing services in OrbStack. Eventual target: private TrueNAS home deployment. [TrueNAS documents Compose YAML custom apps](https://apps.truenas.com/managing-apps/installing-custom-apps/). Confirm installed edition/version, CPU architecture, RAM, storage, filesystem permissions and recovery capacity. Verify OpenD compatibility and interactive login requirements separately; keep it off the critical path. No reliance on a continuously available laptop or local inference server.

Separate persistent database, evidence and analytical datasets from disposable application images. Keep personal and work environments separate. Use owner-only private access, local secret storage, minimal redacted logs, encrypted independent backups and tested restores. A filesystem snapshot alone is not proof of database recovery. Restore authoritative records before rebuilding indexes. Verify job replay after a power loss does not duplicate imports, costs or alerts.

**Open gates:** actual entitlements, provider contracts and delivered pricing; compatible host and backup tests; tax exchange contract; optional graph benchmark. Fallback is a local export-based dashboard with labelled data gaps, not guessed balances or trades.
