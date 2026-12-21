import { expect, test } from '@playwright/test';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { createInterface } from 'node:readline';
import { createHash, randomUUID } from 'node:crypto';

test('private owner review', async ({ page }, info) => {
  const server = spawn('uv', ['run', 'python', '-m', 'tests.test_workflow'], {
    cwd: '..',
    stdio: ['pipe', 'pipe', 'inherit'],
  });
  const exited = once(server, 'exit');
  try {
    const lines = createInterface({ input: server.stdout });
    const [line] = await Promise.race([
      once(lines, 'line'),
      exited.then(() => {
        throw Error('Fixture stopped');
      }),
    ]);
    const [port, code] = JSON.parse(line);
    const origin = `http://127.0.0.1:${port}`;
    const outside: string[] = [];
    const errors: string[] = [];
    page.on('pageerror', (e) => errors.push(e.name));
    await page.route('**/*', (route) => {
      const url = new URL(route.request().url());
      if (url.origin !== origin || url.search) {
        outside.push(url.origin);
        return route.abort();
      }
      return route.continue();
    });
    const label = (name: string) => page.getByLabel(name, { exact: true });
    const button = (name: string) => page.getByRole('button', { name, exact: true });
    const click = async (name: string) => button(name).click();
    const fits = async () =>
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(
        true,
      );
    const inspect = async (name: string) => {
      await fits();
      if (process.env.DESK_VISUAL === '1') {
        await page.evaluate(() => scrollTo(0, 0));
        await page.screenshot({ path: `../.venv/${info.project.name}-${name}.png` });
      }
    };
    const home = await page.goto(origin);
    expect(home?.status()).toBe(200);
    page.setDefaultTimeout(3500);
    await expect(page.getByRole('main')).toHaveAttribute('aria-busy', 'false');
    await page.keyboard.press('Tab');
    await expect(label('One-time code')).toBeFocused();
    await page.keyboard.insertText(code);
    await page.keyboard.press('Enter');
    await expect(page.getByRole('heading', { name: 'Set up scope' })).toBeFocused();
    await label('Effective from').fill('2023-12-01');
    await label('Validity days').fill('3');
    await click('Add account');
    for (const [i, name] of ['First', 'Second'].entries()) {
      const group = page.getByRole('group', { name: `Account ${i + 1}` });
      for (const [key, value] of Object.entries({
        'Masked label': name,
        Provider: 'Synthetic',
        Entity: 'Demo',
        Product: 'Manual',
        'Ownership evidence ID': randomUUID(),
      }))
        await group.getByLabel(key, { exact: true }).fill(value);
      await group
        .getByRole('combobox', { name: 'Ownership', exact: true })
        .selectOption('verified_sole');
      await group.getByLabel('Coverage from').fill('2023-12-01');
    }
    const instrument_id = randomUUID();
    const effective = { start: '2023-12-01', end: null };
    await page.getByText('Instrument identities & restrictions').click();
    await label('Instruments · JSON').fill(JSON.stringify([{
      id: instrument_id, issuer_id: randomUUID(), security_class: 'ordinary', kind: 'equity',
      quote_currency: 'AUD', quote_unit: 'share', multiplier: '1',
    }]));
    await label('Aliases · JSON').fill(JSON.stringify([{
      id: randomUUID(), instrument_id, namespace: 'ticker', venue: 'XASX', value: 'SYN', effective,
    }]));
    await label('Restrictions · JSON').fill(JSON.stringify([{
      instrument_id, status: 'restricted', effective, evidence_id: randomUUID(),
    }]));
    await click('Save scope');
    await expect(page.getByText('Failed import', { exact: true }).first()).toBeVisible();
    await click('Import');
    const rows = async (account: string, entries: string[][]) => {
      await page
        .getByRole('combobox', { name: 'Account', exact: true })
        .selectOption({ label: account });
      const id = await page.getByRole('combobox', { name: 'Account', exact: true }).inputValue();
      const ref = randomUUID();
      await label('Source reference').fill(ref);
      await label('Start').fill('2023-12-01');
      await label('End (exclusive)').fill('2025-01-02');
      await label('Observed (UTC)').fill('2025-01-01T00:00');
      await label('Retention rights').fill('synthetic');
      await page
        .getByRole('combobox', { name: 'Statement basis', exact: true })
        .selectOption('trade_date');
      await label('Original statement').setInputFiles({
        name: 'fixture.txt',
        mimeType: 'text/plain',
        buffer: Buffer.from(JSON.stringify(entries)),
      });
      const csv = [
        'account_ref,source_ref,locator,kind,external_id,effective_date,settlement_date,instrument_ref,quantity,currency,gross,fee,group_ref,details_json',
      ];
      entries.forEach(([kind, date, amount, security], i) => {
        const cut = new Date(Date.parse(date) + 86400000).toISOString();
        const details =
          kind === 'control'
            ? { dimension: security ? 'units' : 'cash', basis: 'trade_date', precision: 2, cut }
            : {};
        const fields = security ? `${security},${amount},,` : `,,AUD,${amount}`;
        csv.push(
          `${id},${ref},page:1/item:${i + 1},${kind},${randomUUID()},${date},,${fields},,g${i},"${JSON.stringify(details).replaceAll('"', '""')}"`,
        );
      });
      if (account === 'Second' && entries[0]?.[0] === 'opening_cash') {
        await page.getByText('Enter a row manually').click();
        const [kind, date, gross] = entries[0];
        for (const [field, text] of Object.entries({
          Locator: 'page:1/item:1',
          Kind: kind,
          'Effective date': date,
          Currency: 'AUD',
          Gross: gross,
          'Group ref': 'opening',
        })) {
          await label(field).fill(text);
        }
        await click('Append to CSV');
      } else
        await page
          .getByRole('textbox', { name: 'Reviewed CSV', exact: true })
          .fill(entries.length ? csv.join('\n') : 'invalid');
      await click('Preview rows');
      await expect(page.getByRole('heading', { name: 'Row decisions' })).toBeFocused();
      if (!entries.length) {
        await expect(page.getByText('Rejected document')).toBeVisible();
        await expect(button('Approve and post')).toBeDisabled();
        await click('Edit source');
        return;
      }
      await fits();
      await label('Checked against original').check();
      await click('Approve and post');
      await expect(label('Source reference')).toHaveValue('');
    };
    await rows('First', []);
    await rows('First', [
      ['opening_cash', '2023-12-31', '100'],
      ['deposit', '2024-01-05', '100'],
    ]);
    await rows('First', [
      ['control', '2023-12-31', '100'],
      ['control', '2024-01-05', '200'],
      ['control', '2024-12-31', '200'],
    ]);
    await rows('Second', [['opening_cash', '2023-12-31', '50']]);
    await rows('Second', [['control', '2024-12-31', '40']]);
    await click('History');
    await click('Deposit · page:1/item:2');
    await expect(page.getByText('Evidence verified')).toBeVisible();
    await fits();
    await button('Control · page:1/item:1').last().click();
    await label('Review start (UTC)').fill('2024-01-01T00:00');
    await label('Review end (UTC)').fill('2025-01-01T00:00');
    for (const stream of ['Capital', 'Income', 'Costs']) await label(stream).check();
    await click('Confirm complete interval');
    await click('Portfolio');
    await label('As of (UTC)').fill('2025-01-01T00:00');
    await click('Rebuild report');
    await expect(page.getByText('Second · Excluded')).toBeVisible();
    await expect(page.getByText('First · Reconciled')).toBeVisible();
    await expect(page.getByText(/stale source/i).first()).toBeVisible();
    await expect(page.getByText(/all clear/i)).toHaveCount(0);
    await expect(page.getByText(/Cash AUD · Trade date · Δ -10/)).toBeVisible();
    await expect(page.getByText('1 rejected preview', { exact: true })).toBeVisible();
    await inspect('portfolio');
    await page.getByText(/Cash AUD · Trade date · Δ -10/).click();
    await click('Trace statement row');
    await expect(page.getByRole('heading', { name: 'Evidence verified' })).toBeFocused();
    await expect(page.locator('aside')).toContainText('Second · page:1/item:1');
    await click('Portfolio');
    await label('Include Second').uncheck();
    await click('Rebuild report');
    await expect(page.getByText('Flow-adjusted change · AUD 0', { exact: true })).toBeVisible();
    await label('Include Second').check();
    await click('Rebuild report');
    await click('Import');
    await rows('First', [['opening_units', '2023-12-31', '2', 'XASX:SYN']]);
    await rows('First', [['control', '2024-12-31', '2', 'XASX:SYN']]);
    const evidence = Buffer.from('Synthetic price');
    await page.getByText('Record reviewed market observations').click();
    await label('Observations · JSON').fill(JSON.stringify([{
      kind: 'price', instrument_id, unadjusted: true, price: '12', quote_unit: 'share', currency: 'AUD',
      source: 'Synthetic', locator: 'line:1', licence: 'fixture',
      digest: createHash('sha256').update(evidence).digest('hex'),
      effective_at: '2024-12-31T00:00:00Z', available_at: '2024-12-31T00:00:00Z',
      valid_until: '2025-01-02T00:00:00Z',
    }]));
    await label('Market evidence').setInputFiles({
      name: 'price.txt', mimeType: 'text/plain', buffer: evidence,
    });
    await label('Checked sources and validity').check();
    await click('Record observations');
    await click('Portfolio');
    await expect(page.locator('summary').filter({ hasText: '2 units · AUD 24' })).toContainText(
      'Restricted',
    );
    await expect(page.getByText('First · Reconciled')).toBeVisible();
    const first = page.locator('article').filter({ hasText: 'First · Reconciled' });
    await expect(first).toContainText('History: incomplete · Basis: incomplete');
    await expect(page.locator('body')).not.toContainText('undefined');
    await fits();
    await click('Latest');
    await click('Review');
    await page.getByText('Record a charge').click();
    await label('Provider').fill('Synthetic');
    await label('Charged on').fill(new Date().toISOString().slice(0, 10));
    await label('Pre-tax amount').fill('1.23');
    await label('Tax').fill('0.10');
    await label('Price version').fill('fixture');
    await click('Record cost');
    await expect(page.getByText(/Projected AUD 1.33/)).toBeVisible();
    await label('Australian FY').fill('2024-25');
    await click('Verify and export');
    await expect(page.getByText('Bundle verified')).toBeVisible();
    await inspect('review');
    await page.clock.setFixedTime(new Date('2000-01-01T00:00:00Z'));
    const failed = page.locator('article').filter({
      has: page.getByRole('heading', { name: 'Failed import' }),
    });
    await failed.getByLabel('Decision on save').selectOption('defer');
    await failed.getByLabel('Defer until (UTC)').fill('2099-01-01T00:00');
    await fits();
    await label('Minutes spent').fill('12');
    const other = await page.context().newPage();
    await other.route('**/*', (route) => {
      if (new URL(route.request().url()).origin !== origin) {
        outside.push('other');
        return route.abort();
      }
      return route.continue();
    });
    await other.goto(origin);
    await other.getByRole('button', { name: 'Review', exact: true }).click();
    await other.getByLabel('Minutes spent').fill('1');
    await click('Save review');
    await expect(page.getByText('Last review · 12 min')).toBeVisible();
    await expect(failed).toContainText('Defer 2099-01-01');
    await other.getByRole('button', { name: 'Save review' }).click();
    await expect(other.getByRole('alert')).toContainText('Revision changed');
    await expect(other.getByRole('alert')).toBeFocused();
    await expect(other.getByRole('main')).toHaveAttribute('inert', '');
    await other.close();
    expect(await page.evaluate(async () => (await fetch('/api/orders')).status)).toBe(404);
    await expect(page.locator('body')).not.toContainText('private-detail');
    expect(
      await page.evaluate(() => [localStorage.length, sessionStorage.length, document.cookie]),
    ).toEqual([0, 0, '']);
    expect(errors).toEqual([]);
    expect(outside).toEqual([]);
  } finally {
    server.stdin.end();
    expect((await exited)[0]).toBe(0);
  }
});
