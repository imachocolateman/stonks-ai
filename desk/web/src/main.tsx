import { useEffect, useState, useRef, type ReactNode } from 'react';
import { createRoot } from 'react-dom/client';
import { Import, History } from './Import';
import { Portfolio, Setup, type Financials } from './Portfolio';
import { Review, type Queue } from './Review';
import './style.css';

export type Desk = Financials & {
  csrf: string;
  revision: number;
  owner_id: string;
  digest: string;
  account_ids: string[];
  cut: { scope: string[]; as_of: string };
  known_at: string;
  review: Queue;
  rejected_documents: number;
};
type Filter = { asOf?: string; accounts?: string[] };
export type Actions = {
  data: Desk;
  rowId?: string;
  trace: (rowId: string) => void;
  read: <T>(route: string) => Promise<T>;
  write: <T = unknown>(route: string, body: object) => Promise<T>;
  run: (action: () => Promise<void>) => void;
  refresh: (filter?: Filter) => Promise<void>;
};
export const title = (text: string) =>
  text.charAt(0).toUpperCase() + text.slice(1).replaceAll('_', ' ');
export const instant = (iso: string) => iso.slice(0, 19).replace('T', ' ') + ' UTC';
export const count = (n: number, noun: string) => `${n} ${noun}${n === 1 ? '' : 's'}`;
export const aud = (value: string | null | undefined) =>
  value == null ? 'Unavailable' : `AUD ${value}`;
export const value = (form: FormData, key: string) => String(form.get(key) ?? '').trim();
export const utc = (form: FormData, key: string) => value(form, key) + 'Z';
export function Heading({ children }: { children: ReactNode }) {
  const ref = useRef<HTMLHeadingElement>(null);
  useEffect(() => {
    ref.current?.focus();
  }, [children]);
  return (
    <h1 ref={ref} tabIndex={-1}>
      {children}
    </h1>
  );
}
export function Details({ name, record }: { name: string; record: unknown }) {
  return (
    <details>
      <summary>{name}</summary>
      <pre>{JSON.stringify(record, null, 2)}</pre>
    </details>
  );
}
export function account(data: Desk, id: string) {
  return data.policy?.accounts.find((a) => a.id === id)?.masked_label ?? id;
}
export function Accounts({ data, ids = data.account_ids }: { data: Desk; ids?: string[] }) {
  return (
    <label>
      Account
      <select required name="account">
        {ids.map((id) => (
          <option key={id} value={id}>
            {account(data, id)}
          </option>
        ))}
      </select>
    </label>
  );
}
export class RequestError extends Error {
  constructor(readonly status: number) {
    super();
  }
}
async function request<T>(
  path: string,
  headers: Record<string, string> = {},
  body?: object,
): Promise<T> {
  const response = await fetch(path, {
    cache: 'no-store',
    mode: 'same-origin',
    redirect: 'error',
    headers: { 'Content-Type': 'application/json', ...headers },
    method: body ? 'POST' : 'GET',
    body: JSON.stringify(body),
  });
  if (!response.ok) throw new RequestError(response.status);
  return response.status === 204 ? (undefined as T) : await response.json();
}
const views = { Portfolio, Import, History, Review };
function App() {
  const [data, setData] = useState<Desk>();
  const [rowId, setRowId] = useState<string>();
  const [view, setView] = useState<keyof typeof views>('Portfolio');
  const [filter, setFilter] = useState<Filter>({});
  const [error, setError] = useState('');
  const [stale, setStale] = useState(false);
  const [busy, setBusy] = useState(false);
  const alert = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (error) alert.current?.focus();
  }, [error]);
  async function refresh(next = filter) {
    const headers: Record<string, string> = {};
    if (next.asOf) headers['X-Desk-As-Of'] = next.asOf;
    if (next.accounts) headers['X-Desk-Accounts'] = next.accounts.join(',');
    const fresh = await request<Desk>('/api/review', headers);
    setData(fresh);
    setFilter(next);
  }
  async function run(action: () => Promise<void>) {
    if (busy) return;
    setBusy(true);
    setError('');
    try {
      await action();
    } catch (e) {
      const status = e instanceof RequestError ? e.status : 0;
      if (status === 403) setData(undefined);
      if (status === 409) setStale(true);
      setError(
        status === 403
          ? 'Locked. Check your code or restart the local desk.'
          : status === 409
            ? 'Revision changed or review expired. Reload before continuing.'
            : status === 413
              ? 'Upload exceeds the 8 MiB request limit.'
              : status === 422
                ? 'Check dates, references, evidence and field formats.'
                : status === 503
                  ? 'Check private storage and the local database. Reload before retrying.'
                  : e instanceof SyntaxError
                    ? 'Check the JSON format.'
                    : 'Could not confirm the result. Reload before retrying.',
      );
    } finally {
      setBusy(false);
    }
  }
  useEffect(() => {
    run(async () => {
      try {
        await refresh();
      } catch (e) {
        if (!(e instanceof RequestError && e.status === 403)) throw e;
      }
    });
  }, []);
  const active = data?.owner_id;
  const actions = data && {
    data,
    run,
    refresh,
    rowId,
    trace: (id: string) => {
      setRowId(id);
      setView('History');
    },
    read: <T,>(route: string) => request<T>('/api/' + route),
    write: <T,>(route: string, body: object) =>
      request<T>(
        '/api/' + route,
        { 'X-CSRF-Token': data.csrf },
        { ...body, expected_revision: data.revision },
      ),
  };
  const View = active ? views[view] : Setup;
  return (
    <div className="shell" spellCheck={false}>
      <header>
        <strong>
          <span className="logo" aria-hidden="true">
            W
          </span>{' '}
          Wealth desk
        </strong>
        <span className="meta">Local only{active && ` · Revision ${data.revision}`}</span>
      </header>
      {active && (
        <nav>
          {(Object.keys(views) as (keyof typeof views)[]).map((tab) => (
            <button
              disabled={busy || stale}
              aria-current={tab === view ? 'page' : undefined}
              key={tab}
              onClick={() => {
                setError('');
                setRowId(undefined);
                setView(tab);
              }}
            >
              {tab}
            </button>
          ))}
        </nav>
      )}
      {error && (
        <div role="alert" tabIndex={-1} ref={alert}>
          {error} <button onClick={() => location.reload()}>Reload</button>
        </div>
      )}
      <main aria-busy={busy} inert={busy || stale || undefined}>
        {!actions ? (
          <form
            className="unlock"
            autoComplete="off"
            onSubmit={(event) => {
              event.preventDefault();
              const code = value(new FormData(event.currentTarget), 'code');
              event.currentTarget.reset();
              run(async () => {
                await request('/unlock', {}, { code });
                await refresh();
              });
            }}
          >
            <span className="meta">Owner access</span>
            <h1>Private review</h1>
            <p>Enter the code shown in the local terminal. It expires after two minutes.</p>
            <label>
              One-time code
              <input required name="code" type="password" autoComplete="off" />
            </label>
            <button>Unlock</button>
          </form>
        ) : (
          <View {...actions} key={data.digest ?? data.revision} />
        )}
      </main>
      {busy && (
        <div role="status" className="busy">
          Working locally…
        </div>
      )}
    </div>
  );
}
createRoot(document.getElementById('root')!).render(<App />);
