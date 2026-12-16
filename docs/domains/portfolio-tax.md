# Portfolio and tax intelligence

## Reconciliation before advice

1. Establish the owner, account, currency, reporting period and cut-off for every statement. Import all available history, not only recent research. Start with owner-supplied exports. Record missing intervals explicitly.
2. Preserve source identifiers, document hash, row reference and import version. Re-importing a file changes nothing. Match overlapping exports to broker identifiers or quarantine ambiguous duplicates. Match transfers without manufacturing sales. Exclude manually mirrored external assets from consolidated totals.
3. Reconstruct cash and quantities from opening positions, fills, fees, FX, transfers, distributions, reinvestments and corporate actions. Reconcile by account, instrument and currency at the statement date. Explain settlement timing and rounding; never silently plug a gap. A verified quantity need not imply a verified cost base.
4. Show core ETF and active exposures separately from vested, restricted and unvested employee interests. Confirm availability before treating anything as deployable cash. Report ETF overlap using dated constituent weights and an explicit unknown residual. Look-through is a decomposition, not additional wealth.
5. Stress-test broad markets, commodities, employer equity, FX and simultaneous loss of employment income. Review risk before the owner's discomfort boundary. No guaranteed drawdown cap or automatic liquidation of long-term investments.

## Tax Assistant boundary — proposed, not an existing API

Desk owns investment evidence and proposed actions. Tax Assistant owns versioned AU rules, classification, personal income context and calculations. Exchange versioned snapshots, not direct writes to one another's databases. A local file handoff is sufficient initially.

- **Request:** scenario ID, ledger revision, owner and residency status, financial year, as-of date, actual transaction references, proposed parcel quantities, dates, prices, fees and AUD conversion sources. Personal income, deductions, rental results, ESS income and prior losses belong on the tax side.
- **Response:** baseline and scenario liabilities, incremental tax, timing, available losses consumed or carried forward, cash reserve impact, assumptions, missing inputs, rule version, source references and review status. Compare against the same baseline. Invalidate after ledger or tax revisions.
- **Invariant:** scenarios never enter the actual ledger or lodged records. A real fill must arrive independently. If integration or ownership is unresolved, provide an accountant-ready evidence bundle and mark estimates unavailable.

## Decisions to support

Compare hold, sell specific identifiable parcels now, wait for a verified eligibility date, defer to another financial year, or rebalance using new cash. Include spread, fees, FX, lost exposure and adverse price scenarios. Display investment rationale separately from potential tax timing benefits. Never treat a tax deduction as profit.

- Under capital treatment, apply available capital losses before applicable discounts; do not offset salary with capital losses. Check whether a genuine disposal is justified independent of tax. Flag same or substantially similar reacquisitions for accountant review; no assumed Australian wash-sale safe period.
- Capture ETF annual statements, AMMA adjustments, attributed gains, foreign withholding, franking eligibility and reinvestment lots. Replace estimates with traceable revisions; broker average cost is insufficient.
- Reconcile employee awards to plan and ESS statements, restrictions, taxing points and subsequent cost bases. Do not infer these from vesting or market value alone. Escalate ambiguous events, options expiry/exercise/assignment, and investor versus trading-business classification.
- Show FY-end reminders early enough to review; never assume a particular tax rate or discount from salary alone. Separate tax payable from incremental liability and withholding.

**Checks:** a duplicate import, partial transfer, split, foreign dividend, reinvestment, AMIT adjustment and uncertain employee lot each have traceable outcomes. Running the same scenario twice leaves balances unchanged. Missing rental data is unknown, not zero.

ATO references: [capital losses](https://www.ato.gov.au/individuals-and-families/investments-and-assets/capital-gains-tax/calculating-your-cgt/using-capital-losses-to-reduce-capital-gains), [wash sales](https://www.ato.gov.au/media-centre/wash-sales-the-ato-is-cleaning-up-dirty-laundry), [AMIT adjustments](https://www.ato.gov.au/businesses-and-organisations/trusts/specific-rules-for-some-trusts/managed-investment-trusts/managed-investment-trusts-overview/attribution-managed-investment-trusts/attribution-method-for-managed-investment-trusts/cost-base-adjustments-for-amit-members), [ESS restrictions](https://www.ato.gov.au/businesses-and-organisations/corporate-tax-measures-and-assurance/employee-share-schemes/in-detail/restrictions-and-forfeitures/genuine-disposal-restrictions-and-deferred-taxing-points). Verify applicable-year rules with the accountant.
