import { useEffect, useState } from 'react';
import {
  Accounts,
  Details,
  Heading,
  RequestError,
  account,
  title,
  utc,
  value,
  type Actions,
} from './main';

type Row = {
  id: string;
  line: number;
  status: string;
  reason: string | null;
  locator: string;
  data: { details: { kind: string } } | null;
};
type Preview = {
  id: string;
  rows: Row[];
  already_approved: boolean;
  digest: string;
  original_digest: string | null;
};
type RecordRow = Omit<Row, 'data'> & {
  kind: string | null;
  account_id: string;
  posted_revision: number | null;
  document_id: string;
  effective_date: string;
  gross: string | null;
  currency: string | null;
  quantity: string | null;
};
type Evidence = RecordRow & { available: boolean; original_digest: string | null };
const header =
  'account_ref,source_ref,locator,kind,external_id,effective_date,settlement_date,instrument_ref,quantity,currency,gross,fee,group_ref,details_json';
async function encode(file: File) {
  if (file.size > 6 * 1024 ** 2) throw new RequestError(413);
  const bytes = new Uint8Array(await file.arrayBuffer());
  let binary = '';
  for (let i = 0; i < bytes.length; i += 8192)
    binary += String.fromCharCode(...bytes.subarray(i, i + 8192));
  return btoa(binary);
}
export function Import({ data, run, write, refresh }: Actions) {
  const [preview, setPreview] = useState<Preview>();
  const [csv, setCsv] = useState('');
  const [id, setId] = useState(data.account_ids[0]);
  const [ref, setRef] = useState('');
  const [checked, setChecked] = useState(false);
  const rejected = preview?.rows.some((row) => row.status === 'error');
  return (
    <>
      <div hidden={!!preview}>
        {!preview && <Heading>Import</Heading>}
        <p>
          Use a reviewed transcription and its original, never a path. Up to 8 MiB including
          encoding. Previews retain evidence; only approval posts entries.
        </p>
        <form
          autoComplete="off"
          id="source"
          onSubmit={(event) => {
            event.preventDefault();
            const fields = new FormData(event.currentTarget);
            run(async () => {
              const original = await encode(fields.get('file') as File);
              const scope = {
                account_id: id,
                source_ref: ref,
                owner_id: data.owner_id,
                period: { start: value(fields, 'start'), end: value(fields, 'end') },
                basis: value(fields, 'basis'),
                zone: value(fields, 'zone'),
                issued: value(fields, 'issued') || null,
                observed: utc(fields, 'observed'),
                rights: value(fields, 'rights'),
                retain_until: value(fields, 'retain') || null,
                parser_version: 'canonical/1',
                mapping_version: 'reviewed/1',
              };
              const next = await write<Preview>('previews', { scope, canonical: csv, original });
              setChecked(false);
              setPreview(next);
            });
          }}
        >
          <section>
            <h2>Statement details</h2>
            <div className="fields">
              <label>
                Account
                <select required value={id} onChange={(e) => setId(e.target.value)}>
                  {data.account_ids.map((key) => (
                    <option key={key} value={key}>
                      {account(data, key)}
                    </option>
                  ))}
                </select>
              </label>
              <label>
                Source reference
                <input required value={ref} onChange={(e) => setRef(e.target.value)} />
              </label>
              <label>
                Start
                <input required type="date" name="start" />
              </label>
              <label>
                End (exclusive)
                <input required type="date" name="end" />
              </label>
              <label>
                Statement basis
                <select name="basis" required defaultValue="">
                  <option value="">Select basis</option>
                  <option>trade_date</option>
                  <option>settled</option>
                  <option>pending</option>
                  <option>available</option>
                </select>
              </label>
              <label>
                Time zone
                <input required name="zone" defaultValue="UTC" />
              </label>
              <label>
                Issued
                <input type="date" name="issued" />
              </label>
              <label>
                Observed (UTC)
                <input required type="datetime-local" name="observed" />
              </label>
              <label>
                Retention rights
                <input required name="rights" />
              </label>
              <label>
                Retain until
                <input type="date" name="retain" />
              </label>
              <label>
                Original statement
                <input type="file" name="file" required />
              </label>
            </div>
          </section>
        </form>
        <section>
          <h2>Reviewed transcription</h2>
          <p>Account reference: {id}</p>
          <details>
            <summary>Enter a row manually</summary>
            <p>
              Set account and source above. Preserve signed amounts and use the original page and
              item. Supply kind-specific details without the kind key.
            </p>
            <form
              autoComplete="off"
              onSubmit={(event) => {
                event.preventDefault();
                const form = new FormData(event.currentTarget);
                const cells = header
                  .split(',')
                  .slice(2)
                  .map((field) => value(form, field));
                const line = [id, ref, ...cells]
                  .map((cell) => '"' + cell.replaceAll('"', '""') + '"')
                  .join(',');
                setCsv((csv.trimEnd() || header) + '\n' + line);
                event.currentTarget.reset();
              }}
            >
              <div className="fields">
                {header
                  .split(',')
                  .slice(2)
                  .map((field) => (
                    <label key={field}>
                      {title(field)}
                      <input
                        name={field}
                        type={field.endsWith('_date') ? 'date' : 'text'}
                        required={[
                          'locator',
                          'kind',
                          'effective_date',
                          'group_ref',
                          'details_json',
                        ].includes(field)}
                        defaultValue={field === 'details_json' ? '{}' : ''}
                        placeholder={field === 'locator' ? 'page:1/item:1' : undefined}
                      />
                    </label>
                  ))}
              </div>
              <button disabled={!ref} className="secondary">
                Append to CSV
              </button>
            </form>
          </details>
          <label>
            Reviewed CSV
            <textarea
              rows={8}
              spellCheck={false}
              required
              form="source"
              value={csv}
              placeholder={header}
              onChange={(event) => setCsv(event.target.value)}
            />
          </label>
          <button form="source">Preview rows</button>
        </section>
        <details>
          <summary>Record reviewed market observations</summary>
          <p>
            Enter an array of cited prices, FX rates, netting, sleeves or weights with source digest
            and validity dates. Upload the matching original if not already held.
          </p>
          <form
            autoComplete="off"
            onSubmit={(event) => {
              event.preventDefault();
              const fields = new FormData(event.currentTarget);
              run(async () => {
                const file = fields.get('file') as File;
                await write('marks', {
                  marks: JSON.parse(value(fields, 'marks')),
                  original: file.size ? await encode(file) : null,
                  retain_until: value(fields, 'retain') || null,
                });
                await refresh();
              });
            }}
          >
            <label>
              Observations · JSON
              <textarea required name="marks" />
            </label>
            <label>
              Market evidence
              <input type="file" name="file" />
            </label>
            <label>
              Evidence retention end
              <input type="date" name="retain" />
            </label>
            <label className="check">
              <input type="checkbox" required />
              Checked sources and validity
            </label>
            <button>Record observations</button>
          </form>
        </details>
      </div>
      {preview && (
        <>
          <Heading>Row decisions</Heading>
          <section>
            <h2>
              {account(data, id)} · {ref}
            </h2>
            <p>Original digest: {preview.original_digest}</p>
            {rejected && <strong className="warning">Rejected document</strong>}
            {preview.already_approved && <strong>Already approved</strong>}
            {preview.rows
              .filter((row) => row.status !== 'header')
              .map((row) => (
                <article key={row.id}>
                  <h3>
                    Line {row.line} · {row.locator} · {row.data?.details.kind}
                  </h3>
                  <strong className={['error', 'quarantine'].includes(row.status) ? 'warning' : ''}>
                    {title(row.status)} {row.reason && `· ${title(row.reason)}`}
                  </strong>
                  <Details name="Compare row & references" record={row} />
                </article>
              ))}
            <p>
              Only candidates post movements. Conflicts stay quarantined; corroboration does not
              duplicate entries.
            </p>
            <label className="check">
              <input
                type="checkbox"
                checked={checked}
                onChange={(e) => setChecked(e.target.checked)}
              />
              Checked against original
            </label>
            <div className="actions">
              <button className="secondary" onClick={() => setPreview(undefined)}>
                Edit source
              </button>
              <button
                disabled={!checked || rejected || preview.already_approved}
                onClick={() =>
                  run(async () => {
                    await write('approvals', { preview_id: preview.id });
                    await refresh();
                  })
                }
              >
                Approve and post
              </button>
            </div>
          </section>
        </>
      )}
    </>
  );
}

export function History({ data, read, run, write, refresh, rowId }: Actions) {
  const [rows, setRows] = useState<RecordRow[]>([]);
  const [detail, setDetail] = useState<Evidence>();
  const [filter, setFilter] = useState('');
  useEffect(() => {
    run(async () => {
      setRows(await read('history'));
      if (rowId) setDetail(await read('evidence/' + rowId));
    });
  }, []);
  return (
    <>
      <Heading>History</Heading>
      <p>
        All source rows, including rejected previews. Approval and posting are distinct from
        reconciliation.
      </p>
      <div className="columns">
        <section>
          <label>
            Filter rows
            <input
              autoComplete="off"
              value={filter}
              onChange={(e) => setFilter(e.target.value)}
              placeholder="Account, date, kind or row ID"
            />
          </label>
          {rows
            .filter((r) =>
              [account(data, r.account_id), r.effective_date, r.kind, r.status, r.id, r.locator]
                .join(' ')
                .toLowerCase()
                .includes(filter.toLowerCase()),
            )
            .map((row) => (
              <article key={row.id}>
                <strong>
                  {account(data, row.account_id)} · {row.effective_date || 'Undated'}
                </strong>
                <p>
                  {title(row.status)} ·{' '}
                  {row.posted_revision ? `Batch revision ${row.posted_revision}` : 'Not posted'}{' '}
                  {row.currency} {row.gross} {row.quantity && `${row.quantity} units`}
                </p>
                <button
                  className="secondary"
                  onClick={() => run(async () => setDetail(await read('evidence/' + row.id)))}
                >
                  {title(row.kind ?? 'Source row')} · {row.locator}
                </button>
              </article>
            ))}
        </section>
        <aside>
          {detail && (
            <section key={detail.id}>
              <Heading>{detail.available ? 'Evidence verified' : 'Evidence unavailable'}</Heading>
              <p>
                {account(data, detail.account_id)} · {detail.locator}
              </p>
              <p>Row ID: {detail.id}</p>
              <Details name="Original, data & journal versions" record={detail} />
              {detail.available && detail.posted_revision && detail.original_digest && (
                <form
                  autoComplete="off"
                  onSubmit={(event) => {
                    event.preventDefault();
                    const form = new FormData(event.currentTarget);
                    run(async () => {
                      await write('reviews', {
                        account_id: detail.account_id,
                        document_id: detail.document_id,
                        locator: detail.locator,
                        starts_at: utc(form, 'start'),
                        ends_at: utc(form, 'end'),
                        streams: form.getAll('streams'),
                        complete: true,
                      });
                      await refresh();
                    });
                  }}
                >
                  <h2>Interval coverage</h2>
                  <p>
                    Confirm only streams checked in full against this original, including quiet
                    periods.
                  </p>
                  <label>
                    Review start (UTC)
                    <input type="datetime-local" required name="start" />
                  </label>
                  <label>
                    Review end (UTC)
                    <input type="datetime-local" required name="end" />
                  </label>
                  {['capital', 'income', 'costs'].map((stream) => (
                    <label key={stream} className="check">
                      <input type="checkbox" name="streams" value={stream} />
                      {title(stream)}
                    </label>
                  ))}
                  <button>Confirm complete interval</button>
                </form>
              )}
            </section>
          )}
        </aside>
      </div>
    </>
  );
}
