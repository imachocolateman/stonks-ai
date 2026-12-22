import { useState } from 'react';
import { Heading, Details, account, title, aud, count, instant, utc, value, type Actions } from './main';

type Cost = {
  committed: string;
  billed: string;
  projected: string;
  amortised: string | null;
  unknown_cash: boolean;
  unknown_price: boolean;
};
type Alert = {
  key: string;
  kind: string;
  reason: string;
  account_id: string | null;
  action: string | null;
  until: string | null;
  amount_aud: string | null;
  evidence_ids: string[];
};
export type Queue = {
  now: string;
  items: Alert[];
  last_review: { minutes: number; reviewed_at: string } | null;
  fy_end: string;
  statements: { account_id: string; due_on: string }[];
  budget: {
    month: string;
    target: string | null;
    ceiling: string | null;
    service: Cost;
    infrastructure: Cost;
    trading: Cost;
    above_target: boolean | null;
    exhausted: boolean | null;
    lines: unknown[];
    renewals: { provider: string; due_on: string }[];
  };
};
type Bundle = {
  bundle_id: string;
  manifest: { content_id: string; coverage: string; gaps: unknown[] };
};
function Decision({ id }: { id: string }) {
  const [decision, setDecision] = useState('');
  return (
    <>
      <label>
        Decision on save
        <select form="session" name={id} value={decision} onChange={(e) => setDecision(e.target.value)}>
          <option value="">No change</option>
          <option value="dismiss">Acknowledge</option>
          <option value="defer">Defer</option>
        </select>
      </label>
      {decision === 'defer' && (
        <label>
          Defer until (UTC)
          <input required form="session" type="datetime-local" name={`until-${id}`} />
        </label>
      )}
    </>
  );
}

export function Review({ data, run, refresh, write }: Actions) {
  const { review, cut } = data;
  const { last_review, budget, items } = review;
  const [bundle, setBundle] = useState<Bundle>();
  return (
    <>
      <Heading>Review</Heading>
      <div className="notice">
        <strong>
          {count(items.length, 'review item')} ·{' '}
          {count(data.rejected_documents, 'rejected preview')}
        </strong>
        <p>
          Report at {instant(cut.as_of)} · FY ends {review.fy_end}
        </p>
        {last_review && <span>Last review · {last_review.minutes} min</span>}
      </div>
      <div className="columns">
        <div>
          <section>
            <h2>Review queue</h2>
            <p>Recording a decision never resolves the underlying facts.</p>
            {items.map((item) => (
              <article key={item.key}>
                <h3>{title(item.kind)}</h3>
                <p>
                  {item.account_id && account(data, item.account_id)} {title(item.reason)}{' '}
                  {item.amount_aud && aud(item.amount_aud)}
                </p>
                {item.action && (
                  <strong>
                    {title(item.action)} {item.until}
                  </strong>
                )}
                <Details name="Evidence IDs & impact" record={item} />
                <Decision id={item.key} />
              </article>
            ))}
          </section>
          <section>
            <h2>Costs · {budget.month.slice(0, 7)}</h2>
            <p>
              Monthly target {aud(budget.target)} · Ceiling {aud(budget.ceiling)}
            </p>
            <strong className="warning">
              {budget.exhausted
                ? 'Ceiling reached'
                : budget.above_target
                  ? 'Above target'
                  : budget.exhausted == null || budget.above_target == null
                    ? 'Limit status unavailable'
                    : ''}
            </strong>
            {(['service', 'infrastructure', 'trading'] as const).map((key) => {
              const line = budget[key];
              return (
                <article key={key}>
                  <h3>{title(key)}</h3>
                  <p>
                    Committed {aud(line.committed)} · Billed {aud(line.billed)} · Projected{' '}
                    {aud(line.projected)} · Amortised {aud(line.amortised)}
                  </p>
                  {(line.unknown_cash || line.unknown_price) && (
                    <strong className="warning">Partial · missing amount or price</strong>
                  )}
                </article>
              );
            })}
            {budget.renewals.map((r, i) => (
              <p key={i}>
                {r.provider} renews {r.due_on}
              </p>
            ))}
            <Details name="Charges & obligation IDs" record={budget.lines} />
            <details>
              <summary>Record a charge</summary>
              <p>
                One charge only. Reuse the obligation ID for a matching bill. Blank amounts mean
                unknown.
              </p>
              <form
                autoComplete="off"
                onSubmit={(event) => {
                  event.preventDefault();
                  const fields = new FormData(event.currentTarget);
                  run(async () => {
                    const spend = Object.fromEntries(
                      [...fields].map(([key, item]) => [key, item || null]),
                    );
                    await write('spend', {
                      spend: {
                        ...spend,
                        obligation_id: spend.obligation_id || crypto.randomUUID(),
                      },
                    });
                    await refresh();
                  });
                }}
              >
                <div className="fields">
                  <label>
                    Provider
                    <input required name="provider" />
                  </label>
                  <label>
                    Charged on
                    <input required type="date" name="charged_on" />
                  </label>
                  <label>
                    Category
                    <select name="category">
                      <option>service</option>
                      <option>infrastructure</option>
                      <option>trading</option>
                    </select>
                  </label>
                  <label>
                    Status
                    <select name="status">
                      <option>estimate</option>
                      <option>fixed</option>
                      <option>bill</option>
                    </select>
                  </label>
                  <label>
                    Term
                    <select name="term">
                      <option>monthly</option>
                      <option>annual</option>
                    </select>
                  </label>
                  <label>
                    Currency
                    <select name="currency">
                      <option>AUD</option>
                      <option>USD</option>
                    </select>
                  </label>
                  <label>
                    Pre-tax amount
                    <input inputMode="decimal" name="amount" />
                  </label>
                  <label>
                    Tax
                    <input inputMode="decimal" name="tax" />
                  </label>
                  <label>
                    Price version
                    <input name="price_version" />
                  </label>
                  <label>
                    FX observation ID
                    <input name="fx_id" />
                  </label>
                  <label>
                    Renews on
                    <input type="date" name="renews_on" />
                  </label>
                  <label>
                    Obligation ID
                    <input name="obligation_id" />
                  </label>
                </div>
                <button>Record cost</button>
              </form>
            </details>
          </section>
        </div>
        <aside>
          <section>
            <h2>Accountant bundle</h2>
            <p>
              Selected scope only. Writes a local evidence bundle, without originals. Verification
              checks integrity, not tax completeness.
            </p>
            <form
              autoComplete="off"
              onSubmit={(event) => {
                event.preventDefault();
                const fy = value(new FormData(event.currentTarget), 'fy');
                setBundle(undefined);
                run(async () => setBundle(await write('exports', { digest: data.digest, fy })));
              }}
            >
              <label>
                Australian FY
                <input
                  name="fy"
                  required
                  placeholder="YYYY-YY"
                  pattern="[0-9]{4}-[0-9]{2}"
                  onChange={() => setBundle(undefined)}
                />
              </label>
              <button>Verify and export</button>
            </form>
            {bundle && (
              <article role="status">
                <strong>Bundle verified</strong>
                <p>Export folder: {bundle.bundle_id}</p>
                <p>
                  Coverage: {bundle.manifest.coverage} · {count(bundle.manifest.gaps.length, 'gap')}
                </p>
                <Details name="Manifest & gaps" record={bundle.manifest} />
              </article>
            )}
          </section>
          <section>
            <h2>Review log</h2>
            <p>
              Pin this report for comparison. Enter the next expected statement date for each
              account.
            </p>
            <form
              id="session"
              autoComplete="off"
              onSubmit={(event) => {
                event.preventDefault();
                const form = new FormData(event.currentTarget);
                run(async () => {
                  const statements = cut.scope
                    .filter((id) => value(form, id))
                    .map((id) => ({ account_id: id, due_on: value(form, id) }));
                  const actions = items.flatMap(({ key }) => {
                    const action = value(form, key);
                    if (!action) return [];
                    const until = action === 'defer' ? utc(form, `until-${key}`) : null;
                    return [{ key, action, until }];
                  });
                  await write('reviews', {
                    observed_at: review.now,
                    entry: {
                      digest: data.digest,
                      minutes: Number(value(form, 'minutes')),
                      statements,
                      actions,
                    },
                  });
                  await refresh();
                });
              }}
            >
              {cut.scope.map((id) => (
                <label key={id}>
                  {account(data, id)} · due
                  <input
                    type="date"
                    name={id}
                    defaultValue={review.statements.find((s) => s.account_id === id)?.due_on}
                  />
                </label>
              ))}
              <label>
                Minutes spent
                <input required type="number" min="0" max="1440" name="minutes" />
              </label>
              <button>Save review</button>
            </form>
          </section>
        </aside>
      </div>
    </>
  );
}
