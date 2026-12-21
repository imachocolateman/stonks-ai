import { useState } from 'react';
import {
  Accounts,
  Details,
  Heading,
  account,
  aud,
  count,
  instant,
  title,
  utc,
  value,
  type Actions,
} from './main';

type Amount = string | null;
type Status = {
  account_id: string;
  ownership: string;
  cash: string;
  quantity: string;
  history: string;
  basis: string;
  reasons: string[];
};
type Check = {
  account_id: string;
  basis: string;
  dimension: string;
  commodity: string;
  statement_at: string | null;
  expected: Amount;
  actual: Amount;
  delta: Amount;
  control_id: string | null;
  reason: string | null;
};
export type Financials = {
  policy: {
    accounts: { id: string; masked_label: string; kind: string; exclusion_reason: string | null }[];
    restrictions: unknown[];
    mandate: object;
  } | null;
  prior: { nav_delta: Amount; as_of: string; reason: string | null } | null;
  valuation: {
    nav_aud: Amount;
    free_cash_aud: Amount;
    exclusions: { account_id: string; reason: string }[];
    reconciliation: {
      statuses: Status[];
      verified_accounts: string[];
      checks: Check[];
      decisions: unknown[];
    };
    positions: {
      account_id: string;
      units: string;
      aud: string;
      instrument: { security_class: string };
      restriction: 'unknown' | 'restricted' | 'cleared';
    }[];
    cash: {
      account_id: string;
      currency: string;
      settled: Amount;
      pending: Amount;
      free: Amount;
    }[];
  };
  exposure: object;
  scorecard: {
    change: Amount;
    twr: Amount;
    xirr: Amount;
    drawdown: Amount;
    reasons: string[];
    benchmark_reason: string | null;
    income: { costs: Amount; gross: Amount; liquid: Amount };
  };
};

export function Setup({ run, write, refresh }: Actions) {
  const [ids, setIds] = useState(() => [crypto.randomUUID()]);
  return (
    <form
      autoComplete="off"
      onSubmit={(event) => {
        event.preventDefault();
        const form = new FormData(event.currentTarget);
        run(async () => {
          const effective = { start: value(form, 'start'), end: null };
          const accounts = ids.map((id) => {
            const get = (field: string) => value(form, id + field);
            const status = get('ownership');
            return {
              id,
              provider: get('provider'),
              entity: get('entity'),
              product: get('product'),
              masked_label: get('label'),
              private_key: crypto.randomUUID(),
              mode: 'real',
              kind: get('kind'),
              coverage: get('from') ? { start: get('from'), end: get('to') || null } : null,
              exclusion_reason: get('exclude') || null,
              ownership: {
                effective,
                status,
                evidence_id: get('evidence') || null,
                share: status === 'verified_sole' ? '1' : null,
              },
            };
          });
          await write('onboard', {
            owner_id: crypto.randomUUID(),
            effective,
            accounts,
            mandate: {
              residency: value(form, 'residency'),
              income_definition: 'unknown',
              monthly_target_aud: value(form, 'target') || null,
              monthly_ceiling_aud: value(form, 'ceiling') || null,
              source_validity_days: value(form, 'days') ? Number(value(form, 'days')) : null,
              review_minutes: null,
            },
            instruments: JSON.parse(value(form, 'instruments') || '[]'),
            aliases: JSON.parse(value(form, 'aliases') || '[]'),
            restrictions: JSON.parse(value(form, 'restrictions') || '[]'),
          });
          await refresh();
        });
      }}
    >
      <Heading>Set up scope</Heading>
      <p>
        Use masked labels, never account numbers. Leave unknown amounts blank. Sole ownership
        requires a full share and an evidence UUID.
      </p>
      <section className="fields">
        <label>
          Effective from
          <input type="date" required name="start" />
        </label>
        <label>
          Validity days
          <input type="number" min="0" name="days" />
        </label>
        <label>
          Residency
          <select name="residency">
            <option>unknown</option>
            <option>au_resident</option>
            <option>non_resident</option>
          </select>
        </label>
        <label>
          Monthly target · AUD
          <input name="target" inputMode="decimal" />
        </label>
        <label>
          Monthly ceiling · AUD
          <input name="ceiling" inputMode="decimal" />
        </label>
      </section>
      {ids.map((id, i) => (
        <fieldset key={id}>
          <legend>Account {i + 1}</legend>
          <div className="fields">
            <label>
              Masked label
              <input required name={id + 'label'} />
            </label>
            <label>
              Provider
              <input required name={id + 'provider'} />
            </label>
            <label>
              Entity
              <input required name={id + 'entity'} />
            </label>
            <label>
              Product
              <input required name={id + 'product'} />
            </label>
            <label>
              Kind
              <select name={id + 'kind'}>
                <option>native</option>
                <option>mirror</option>
              </select>
            </label>
            <label>
              Ownership
              <select name={id + 'ownership'}>
                {['unknown', 'unverified', 'verified_sole', 'joint', 'entity'].map((s) => (
                  <option key={s}>{s}</option>
                ))}
              </select>
            </label>
            <label>
              Ownership evidence ID
              <input name={id + 'evidence'} />
            </label>
            <label>
              Coverage from
              <input type="date" name={id + 'from'} />
            </label>
            <label>
              Coverage end (exclusive)
              <input type="date" name={id + 'to'} />
            </label>
            <label>
              Exclusion reason
              <input name={id + 'exclude'} />
            </label>
          </div>
        </fieldset>
      ))}
      <details>
        <summary>Instrument identities & restrictions</summary>
        <p>
          Optional arrays of instrument, alias and restriction records. Use decimal strings for
          multipliers.
        </p>
        {['instruments', 'aliases', 'restrictions'].map((key) => (
          <label key={key}>
            {title(key)} · JSON
            <textarea name={key} placeholder="[]" />
          </label>
        ))}
      </details>
      <div className="actions">
        <button
          type="button"
          className="secondary"
          onClick={() => setIds([...ids, crypto.randomUUID()])}
        >
          Add account
        </button>
        <button>Save scope</button>
      </div>
    </form>
  );
}

export function Portfolio({ data, run, refresh, write, trace }: Actions) {
  const { cut, review, valuation: v, prior, scorecard: s } = data;
  const reconciliation = v.reconciliation;
  const alerts = review.items.filter((i) =>
    ['failed_import', 'failed_job', 'stale_source', 'pending_job', 'validity_unknown'].includes(
      i.kind,
    ),
  );
  const [selectionError, setSelectionError] = useState(false);
  const [action, setAction] = useState('acknowledge');
  const cited = action === 'correct' || action === 'add_evidence';
  return (
    <>
      <Heading>Portfolio</Heading>
      <div className="notice">
        <strong>
          {alerts.length || data.rejected_documents
            ? 'Check sources before relying on values'
            : 'Source review'}
        </strong>
        <p>
          As of {instant(cut.as_of)} · Known {instant(data.known_at)}
        </p>
        <div className="tags">
          {[...new Set(alerts.map((i) => i.kind))].map((kind) => (
            <span key={kind}>{title(kind)}</span>
          ))}
          <span>{count(review.items.length, 'review item')}</span>
          {data.rejected_documents > 0 && (
            <span>{count(data.rejected_documents, 'rejected preview')}</span>
          )}
        </div>
      </div>
      <div className="metrics">
        <section>
          <span className="meta">Valued subtotal · AUD</span>
          <strong>{v.nav_aud ?? 'Unavailable'}</strong>
          <p>{count(v.exclusions.length, 'valuation exclusion')}</p>
        </section>
        <section>
          <span className="meta">Free cash</span>
          <strong>{aud(v.free_cash_aud)}</strong>
          <p>Not the settled balance</p>
        </section>
        <section>
          <span className="meta">Since last review</span>
          <strong>{aud(prior?.nav_delta)}</strong>
          <p>
            {prior
              ? prior.reason
                ? title(prior.reason)
                : instant(prior.as_of)
              : 'No comparable review'}
          </p>
        </section>
      </div>
      <div className="columns">
        <div>
          <section>
            <h2>Scope waterfall</h2>
            <p>
              {data.account_ids.length} recorded → {cut.scope.length} selected →{' '}
              {reconciliation.verified_accounts.length} reconciled
            </p>
            {data.account_ids.map((id) => {
              const status = reconciliation.statuses.find((a) => a.account_id === id);
              const exclusions = v.exclusions.filter((item) => item.account_id === id);
              const verified = reconciliation.verified_accounts.includes(id);
              const label = !status
                ? 'Outside report'
                : !verified
                  ? 'Excluded'
                  : exclusions.length
                    ? 'Incomplete valuation'
                    : 'Reconciled';
              const policy = data.policy?.accounts.find((a) => a.id === id);
              return (
                <article key={id}>
                  <h3>
                    {account(data, id)} · {label}
                  </h3>
                  <p>
                    {policy?.kind} {policy?.exclusion_reason} {status?.ownership}
                  </p>
                  {status && (
                    <p>
                      Cash: {status.cash} · Units: {status.quantity} · History: {status.history} ·
                      Basis: {status.basis}
                    </p>
                  )}
                  <div className="warning">
                    {[
                      ...new Set([
                        ...(status?.reasons ?? []),
                        ...exclusions.map((item) => item.reason),
                      ]),
                    ]
                      .map(title)
                      .join(' · ')}
                  </div>
                  {reconciliation.checks
                    .filter((c) => c.account_id === id)
                    .map((c, i) => (
                      <details key={i}>
                        <summary>
                          {title(c.dimension)} {c.commodity} · {title(c.basis)} · Δ{' '}
                          {c.delta ?? 'Unknown'}
                        </summary>
                        <p>
                          Statement {c.actual ?? 'unknown'} · Ledger {c.expected ?? 'unknown'} ·{' '}
                          {c.statement_at ? instant(c.statement_at) : 'Unknown cut'}
                        </p>
                        <ControlTrace control={c} trace={trace} />
                        <pre>{JSON.stringify(c, null, 2)}</pre>
                      </details>
                    ))}
                </article>
              );
            })}
            <Details name="Excluded quantities & reasons" record={v.exclusions} />
            <Details
              name="Mandate & restrictions"
              record={data.policy ?? 'No policy for this date'}
            />
          </section>
          <section>
            <h2>Holdings & restrictions</h2>
            {v.cash.map((c, i) => (
              <article key={i}>
                <strong>
                  {account(data, c.account_id)} · {c.currency}
                </strong>
                <p>
                  Settled {c.settled ?? 'unavailable'} · Pending {c.pending ?? 'unavailable'} · Free{' '}
                  {c.free ?? 'unavailable'}
                </p>
              </article>
            ))}
            {!v.positions.length && <p>No priced positions. This does not imply clearance.</p>}
            {v.positions.map((p, i) => (
              <Details
                key={i}
                name={`${account(data, p.account_id)} · ${p.instrument.security_class} · ${p.units} units · ${aud(p.aud)} · ${title(p.restriction)}`}
                record={p}
              />
            ))}
            <Details name="Exposure by issuer, sleeve & restriction" record={data.exposure} />
          </section>
        </div>
        <aside>
          <section>
            <h2>Report cut</h2>
            <form
              autoComplete="off"
              key={data.digest}
              onSubmit={(event) => {
                event.preventDefault();
                const form = new FormData(event.currentTarget);
                const accounts = form.getAll('include').map(String);
                setSelectionError(!accounts.length);
                if (accounts.length) run(() => refresh({ asOf: utc(form, 'asOf'), accounts }));
              }}
            >
              <label>
                As of (UTC)
                <input
                  required
                  type="datetime-local"
                  name="asOf"
                  step="any"
                  defaultValue={cut.as_of.slice(0, 19)}
                />
              </label>
              {data.account_ids.map((id) => (
                <label className="check" key={id}>
                  <input
                    type="checkbox"
                    name="include"
                    value={id}
                    defaultChecked={cut.scope.includes(id)}
                  />
                  Include {account(data, id)}
                </label>
              ))}
              {selectionError && <p role="alert">Select at least one account.</p>}
              <div className="actions">
                <button>Rebuild report</button>
                <button type="button" className="secondary" onClick={() => run(() => refresh({}))}>
                  Latest
                </button>
              </div>
            </form>
          </section>
          <section>
            <h2>Performance</h2>
            <strong>Flow-adjusted change · {aud(s.change)}</strong>
            <p>
              TWR {s.twr ?? 'unavailable'} · XIRR {s.xirr ?? 'unavailable'} · Drawdown{' '}
              {s.drawdown ?? 'unavailable'} (fractions)
            </p>
            <p className="warning">{s.reasons.map(title).join(' · ')}</p>
            <h3>Rolling income · observed</h3>
            <p>
              Gross {aud(s.income.gross)} · Liquid {aud(s.income.liquid)} · Costs{' '}
              {aud(s.income.costs)}
            </p>
            <p>After tax unavailable. No matching tax snapshot.</p>
            <Details name="Full scorecard & benchmarks" record={s} />
          </section>
          <section>
            <h2>Reconcile</h2>
            <p>Acknowledging a gap does not verify it. Use row IDs from History for corrections.</p>
            <form
              autoComplete="off"
              onSubmit={(event) => {
                event.preventDefault();
                const fields = new FormData(event.currentTarget);
                run(async () => {
                  await write('resolutions', {
                    owner_id: data.owner_id,
                    account_id: value(fields, 'account'),
                    action,
                    reason: value(fields, 'reason'),
                    starts_at: utc(fields, 'start'),
                    ends_at: utc(fields, action === 'correct' ? 'start' : 'end'),
                    control_id: value(fields, 'control') || null,
                    evidence_id: value(fields, 'evidence') || null,
                    complete: fields.has('complete'),
                  });
                  await refresh();
                });
              }}
            >
              <Accounts data={data} ids={cut.scope} />
              <label>
                Decision
                <select value={action} onChange={(e) => setAction(e.target.value)}>
                  {['acknowledge', 'exclude', 'correct', 'add_evidence'].map((a) => (
                    <option key={a} value={a}>
                      {title(a)}
                    </option>
                  ))}
                </select>
              </label>
              <label>
                Reason
                <input required name="reason" />
              </label>
              <label>
                Start (UTC)
                <input required type="datetime-local" name="start" />
              </label>
              {action !== 'correct' && (
                <label>
                  End (UTC)
                  <input required type="datetime-local" name="end" />
                </label>
              )}
              {cited && (
                <>
                  <label>
                    Control ID
                    <input required name="control" />
                  </label>
                  <label>
                    Evidence ID
                    <input required name="evidence" />
                  </label>
                </>
              )}
              {action === 'add_evidence' && (
                <label className="check">
                  <input required type="checkbox" name="complete" />
                  Reviewed complete interval
                </label>
              )}
              <button>Record decision</button>
            </form>
            <Details name="Decision history" record={reconciliation.decisions} />
          </section>
        </aside>
      </div>
    </>
  );
}

function ControlTrace({ control, trace }: { control: Check; trace: Actions['trace'] }) {
  const id = control.control_id;
  return (
    id && (
      <button className="secondary" onClick={() => trace(id)}>
        Trace statement row
      </button>
    )
  );
}
