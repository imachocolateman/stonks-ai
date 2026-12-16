# Existing repository disposition

Static assessment of the prototype on 16 December 2026. This is a future migration boundary, not a directive to remove files now. The original [SPX guide](../SPX_0DTE_V_DIP_STRATEGY.md) is historical strategy material, not a verified playbook.

| Path | Disposition | Evidence or prerequisite |
|---|---|---|
| `src/server.py`, `src/main.py` | Retain Python, FastAPI and CLI conventions | Separate reporting startup from broker connectivity. Stock analysis at main.py:30–47 is a placeholder. |
| `src/api/signals.py`, `src/analysis/suggester.py`, `pinescript/` | Isolate as experimental SPX strategy | Current suggestions select long calls/puts. Keep instrument choice outside the common opportunity model. |
| `src/analysis/indicators.py`, `src/data/moomoo_client.py` | Reuse selectively | Verify calendars, data quality, unit conventions, entitlement and quote freshness against independent examples. |
| `src/llm/client.py:69–70` | Retain usage accounting concept | Token counts alone cannot attribute cost or value. Separate model advice from approvals. |
| `src/analysis/risk.py:11–17` | Replace sizing rule before use | A minimum of one contract breaches budgets smaller than a single lot. Invalid inputs or oversized lots must result in no order. |
| `src/execution/order_manager.py:100–153`, `src/execution/executor.py` | Quarantine execution | Submission is not a fill. No runtime caller of record_fill found. Require durable order, fill, partial-fill and restart reconciliation. |
| `src/api/webhook.py:224–233` | Replace status reporting | Approval ignores submission failure. Test rejection, uncertain status and duplicate approval. |
| `src/execution/position_tracker.py:176–222` | Rework before reuse | Failed exits can leave exposure marked closing. Daily loss check has no caller. Require failed-exit and loss-limit replay tests. |
| `src/backtest/` and `tests/` | Preserve experimental work, untracked at review | data_loader.py:66 uses same-day closing VIX for opening decisions in iron_condor.py:178–195. Daily extremes cannot timestamp fills. Test point-in-time inputs and validate against real quotes. |

Do not treat the README's advertised limits as proven safeguards. Keep prototype runtime and data isolated; do not import historic simulated orders as real transactions. Preserve original evidence before any migration. No live route is needed for releases 1–3.
