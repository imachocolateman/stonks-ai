# Decision journal, strategy laboratory and execution

## Preserve the decision, not just the trade

At observation time assign an opportunity ID. Record source versions, strategy version, market regime, quote timestamp, accessible information, portfolio snapshot, thesis and bear case, catalyst, trigger, horizon, invalidation, risk, tax scenario and alternatives including doing nothing. Save the model output separately from the owner's decision and reasons. Include hold, reject, defer and no-trigger outcomes. Corrections append; they do not rewrite a prediction.

During a position, link actual fills, changes of plan, costs, adverse and favourable excursions, and new evidence. On review, separate process quality from profit. Compare against the predeclared alternative at the same horizon. Label hypothetical returns as such. Add a lesson with supporting and conflicting examples, a next review date and a proposed rule revision. Never let a summary silently change a strategy.

## Establish evidence

Start with ETF allocation reviews and one public-event equity hypothesis. Compare against relevant sector and passive alternatives. Extend to earnings continuation, swing momentum and other markets only after the first evaluation works. Same-day options stay experimental.

- Hypothesis → historical test → untouched out-of-sample evaluation → forward paper record → human review. Promotion to limited live use is a separate decision, never automatic. Suspend or retire on broken assumptions, unreliable data, excessive drawdown or deteriorating evidence.
- Before each test, freeze universe, eligibility, trigger, exit, benchmark, horizon, cost model, minimum observations, risk limits, promotion and retirement criteria. Log discarded variants and avoid selecting on the holdout. A revised rule needs a new evaluation window.
- Use contemporaneous constituents, delistings, corporate actions, exchange calendars, release timestamps, trading halts and the first realistically executable quote. Distinguish historical public availability from actual system latency. A daily bar cannot establish the order of intraday events.
- Report net expectancy, dispersion, drawdown, turnover, exposure, sample size and uncertainty across regimes. Include commissions, spread, slippage, FX, financing, data and model costs once. Compare after-tax scenarios on like terms. Track a rules-only shadow portfolio on the same candidate set and an owner-override comparison. No claim of AI value from a single profitable trade.
- Compare stock, no trade and an option only when quotes and permissions support it. Include multiplier, expiry, liquidity, implied volatility, decay, exercise/assignment, settlement, loss scenarios and tax uncertainty. A theoretical midpoint is not evidence of an executable price.

## Live boundary — future release only

Deterministic checks run at proposal and again immediately before submission. Require fresh reconciled positions, cash and quotes, allowed session, compliance clearance, instrument permissions and human approval bound to exact terms and expiry. Include pending orders and partial fills in exposure. Reject missing limits, unknown loss or a minimum lot above budget. Enforce per-trade, daily, aggregate, concentration, liquidity and drawdown constraints independently of model output.

Persist intent before contact with a broker. Distinguish approved, submitted, acknowledged, partially filled, filled, cancelled, rejected and unknown. On timeout reconcile before any retry. Deduplicate fills by broker identity. A failed exit remains exposure and raises an exception. Restart must recover open orders and holdings from the broker; discrepancies stop new risk. A kill switch blocks new risk without preventing reviewed risk reduction. Paper and live records never mix.
