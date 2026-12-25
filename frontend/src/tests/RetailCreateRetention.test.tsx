import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { VerifiedOrderPortal } from './fixtures/VerifiedOrderPortal';
import { CreateOrderPage } from '@/pages/client/CreateOrderPage';
import { clientOrderService } from '@/services/clientOrderService';
import { useAuthStore } from '@/stores/authStore';
import { operationScope, pendingStorageKey, readPending, savePending } from '@/utils/pendingClientOperation';

vi.mock('@/services/clientOrderService', () => ({ clientOrderService: {
  preview: vi.fn(), create: vi.fn(), replaceDraft: vi.fn(),
} }));

// Full HTTP projection. Opaque placeholders have no signing authority.
const lines = [
  { sku_id: '00000000-1111-4222-8333-000000000001', sku_code: 'case', product_name: 'S1 boxes', quantity: 1,
    unit: 'box', package_quantity: '12', display_label: 'box', unit_price: '108.00', subtotal: '108.00', revision: 1, source: 'RETAILER_OVERRIDE' },
  { sku_id: '00000000-1111-4222-8333-000000000002', sku_code: 'bottle', product_name: 'S1 boxes', quantity: 3,
    unit: 'bottle', package_quantity: '1', display_label: 'bottle', unit_price: '11.00', subtotal: '33.00', revision: 1, source: 'RETAILER_OVERRIDE' },
];
const items = lines.map(l => ({ sellable_unit_id: l.sku_id, sku_code: l.sku_code, quantity: l.quantity }));
const quote = { quote_token: 'p2.example.invalid', signature_version: 'P2', currency: 'KES' as const, country: 'KE' as const,
  total: '141.00', expires_at: 1797999000, lines, reconsent_reason: null, intent: 'create' };
const actor = { id: 'user-A', tenant_id: 'tenant-A', tenant_schema: 't_a', full_name: 'Test', email: null,
  roles: ['retailer_operator'], permissions: ['client:orders:create','client:orders:read'] };
function entry() {
  return { version: 1 as const, scope: operationScope('create', 'new')!, kind: 'create' as const, key: crypto.randomUUID(),
    relationship: { retailer: 'fixture-retailer', binding: 'fixture-binding' },
    body: { quote_token: quote.quote_token, items: [...items].reverse(), notes: 'keep' }, quote };
}
const page = (search = '') => render(<MemoryRouter initialEntries={[{ pathname: '/client/orders/new', search,
  state: { items: items.map(item => ({ ...item, name: 'Boxes' })) } }]}>
  <Routes><Route element={<VerifiedOrderPortal />}>
          <Route path="/client/orders/new" element={<CreateOrderPage />} />
        </Route>
    <Route path="/client/orders/:id" element={<p>Current order</p>} /></Routes></MemoryRouter>);
const retry = 'Retry same accepted submission';
async function consent(replace = false) {
  fireEvent.click(screen.getByText('Review server quote'));
  await screen.findByText('Server total: KES 141.00');
  fireEvent.click(screen.getByText(replace ? 'Accept and replace old draft' : 'Accept these prices and create draft'));
}
beforeEach(() => {
  vi.resetAllMocks();
  sessionStorage.clear();
  useAuthStore.setState({ accessToken: 'synthetic', user: actor, tenantCode: 'SHOP', retailerPortalCode: 'SHOP' });
  vi.mocked(clientOrderService.preview).mockResolvedValue({ data: { data: quote } } as never);
});
afterEach(() => { cleanup(); vi.restoreAllMocks(); });

describe('retail create consent', () => {
  it('P2 create 141 persists before POST and recovers exactly once on manual retry', async () => {
    const create = vi.mocked(clientOrderService.create);
    create.mockRejectedValueOnce(new Error('response lost')).mockResolvedValueOnce({ data: { data: { id: 'one' } } } as never);
    const original = page();
    await consent();
    expect(create, 'P2_CREATE_MUST_REACH_POST').toHaveBeenCalledTimes(1);
    await screen.findByText(retry);
    const [body, key] = create.mock.calls[0];
    const intent = entry();
    expect(readPending(intent.scope,'create').value).toEqual({ ...intent, body, key });
    expect(body).toEqual({ items, quote_token: quote.quote_token });
    original.unmount(); page();
    expect(create).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByText(retry));
    await screen.findByText('Current order');
    expect(create.mock.calls).toEqual([[body, key], [body, key]]);
    expect(clientOrderService.preview).toHaveBeenCalledTimes(1);
    expect(sessionStorage.getItem(pendingStorageKey(intent.scope))).toBeNull();
  });
  it.each(['legacy', 'S1', 'UGX'])('keeps the exact %s ordinary record without filling fields', how => {
    const op = entry();
    const plain = { quote_token: 's1.example.invalid', currency: 'KES' as const, country: 'KE' as const, total: '108.00',
      expires_at: 123456, lines: [{ ...lines[0], source: 'BASE_PRICE' }] };
    const value = how === 'legacy' ? plain : { ...plain, signature_version: 'S1', intent: 'create', reconsent_reason: null,
      ...(how === 'UGX' && { country: 'UG' as const, currency: 'UGX' as const, total: '108', lines: [{ ...plain.lines[0], unit_price: '108', subtotal: '108' }] }) };
    const saved = { ...op, quote: value, body: { items: [items[0]], quote_token: value.quote_token } };
    savePending(saved);
    expect(readPending(op.scope,'create').value).toEqual(saved);
  });
  it.each([
    { intent: 'replace', replaces_order_id: 'A' }, { intent: 'reorder', source_order_id: 'B' },
    { replaces_order_id: 'A' }, { selections: [] }, { signature_version: 'P3' }, { signature_version: 'P9' },
    { signature_version: 'S1' }, { intent: undefined }, { reconsent_reason: undefined }, { reconsent_reason: false },
    { reconsent_reason: 'UNRECOGNIZED' }, { total: '142.00' }, { country: 'UG' }, { expires_at: null },
    { lines: [lines[0], { ...lines[1], source: 'UNKNOWN' }] },
    { lines: [lines[0], { ...lines[1], unit_price: '10.00' }] },
    { lines: [lines[0], lines[0]] }, { lines: [lines[0]] }, { lines: [lines[0], { ...lines[1], basis: {} }] },
    { signature_version: undefined, intent: undefined, reconsent_reason: undefined },
  ])('rejects incompatible quote %# without clearing it', change => {
    const op = entry(), key = pendingStorageKey(op.scope);
    const raw = JSON.stringify({ ...op, quote: { ...op.quote, ...change } });
    sessionStorage.setItem(key,raw);
    page();
    expect(screen.getByRole('alert')).toBeVisible();
    expect(screen.queryByText(retry)).toBeNull();
    expect(sessionStorage.getItem(key)).toEqual(raw);
    expect(clientOrderService.create).not.toHaveBeenCalled();
  });
  it.each([{quantity: 2}, {sku_code: 'other'}, {sellable_unit_id: 'other'}, {quantity: true}])('refuses mismatched original selection %#', change => {
    const op = entry();
    sessionStorage.setItem(pendingStorageKey(op.scope), JSON.stringify({ ...op, body: { ...op.body, items: [items[0], { ...items[1], ...change }] } }));
    expect(readPending(op.scope,'create').value).toBeNull();
  });
  it('keeps the consent and key on a committed intent conflict', async () => {
    vi.mocked(clientOrderService.create).mockRejectedValue({
      response: { status: 409, data: { code: 'ORDER_CREATE_IDEMPOTENCY_CONFLICT' } },
    });
    const saved = entry();
    savePending(saved); page();
    fireEvent.click(screen.getByText(retry));
    await screen.findByText(/conflicts with an earlier submission/);
    expect(readPending(saved.scope, 'create').value).toEqual(saved);
    expect(clientOrderService.create).toHaveBeenCalledTimes(1);
  });
  it('leaves a previous request untouched if its key changes during recovery', async () => {
    const saved = entry(); savePending(saved); page();
    const different = entry();
    sessionStorage.setItem(pendingStorageKey(saved.scope), JSON.stringify(different));
    fireEvent.click(screen.getByText(retry));
    await screen.findByText(/Result unknown/);
    expect(clientOrderService.create).not.toHaveBeenCalled();
    expect(readPending(saved.scope, 'create').value).toEqual(different);
  });
  it('does not use a create projection on a replacement page', async () => {
    page('?replace=draft-A');
    fireEvent.click(screen.getByText('Review server quote'));
    expect(await screen.findByRole('alert')).toHaveTextContent('does not match this draft');
    expect(screen.queryByText('Accept and replace old draft')).toBeNull();
    expect(clientOrderService.replaceDraft).not.toHaveBeenCalled();
    expect(clientOrderService.create).not.toHaveBeenCalled();
  });
  it.each(['?replace=', '?replace=A&replace=B'])('does not treat an ambiguous target as new %s', search => {
    page(search);
    expect(screen.queryByText('Review server quote')).toBeNull();
    expect(clientOrderService.create).not.toHaveBeenCalled();
  });
  it('does not display or send the pending purchase after revocation', () => {
    const op = entry();
    savePending(op); page();
    expect(screen.getByText('Server total: KES 141.00')).toBeVisible();
    act(() => useAuthStore.setState({ user: { ...actor, permissions: ['client:orders:read'] } }));
    expect(screen.queryByText('Server total: KES 141.00')).toBeNull();
    expect(screen.queryByDisplayValue('keep')).toBeNull();
    expect(clientOrderService.create).not.toHaveBeenCalled();
    expect(sessionStorage.getItem(pendingStorageKey(op.scope))).not.toBeNull();
  });
  it('does not transfer a matching amount or key between two replacement targets', () => {
    const op = entry();
    const scopeA = operationScope('replace', 'draft-A')!;
    const scopeB = operationScope('replace', 'draft-B')!;
    const legacy = { quote_token: 's1.example.invalid', currency: quote.currency, country: quote.country,
      expires_at: quote.expires_at, lines: quote.lines, total: quote.total };
    const record = { version: op.version, key: op.key, kind: 'replace' as const, scope: scopeA, quote: legacy, body: { ...op.body, quote_token: legacy.quote_token } };
    savePending(record);
    expect(readPending(scopeA, 'replace').value).toEqual(record);
    expect(readPending(scopeB, 'replace').value).toBeNull();
    sessionStorage.setItem(pendingStorageKey(scopeB), JSON.stringify(record));
    expect(readPending(scopeB, 'replace').error).toBeTruthy();
    expect(readPending(scopeA, 'replace').value).toEqual(record);
  });
  it('cannot recover an equally priced purchase under another supplier or replace target', () => {
    const op = entry();
    savePending(op);
    const other = page('?replace=draft-B');
    expect(screen.queryByText(retry)).toBeNull();
    other.unmount();
    useAuthStore.setState({ retailerPortalCode: 'OTHER' }); page();
    expect(screen.queryByText(retry)).toBeNull();
    expect(screen.queryByDisplayValue('keep')).toBeNull();
  });
  it('preserves a conflicting original if storage changed while the editor was open', async () => {
    page();
    const op = entry(); savePending(op);
    await consent();
    expect(clientOrderService.create).not.toHaveBeenCalled();
    expect(readPending(op.scope,'create').value).toEqual(op);
    expect(screen.getByRole('alert')).toHaveTextContent(/not sent/i);
  });
  it('does not recreate missing storage when recovering a previous submission', async () => {
    const op = entry(); savePending(op); page();
    sessionStorage.removeItem(pendingStorageKey(op.scope));
    fireEvent.click(screen.getByText(retry));
    await screen.findByText(/Result unknown/);
    expect(clientOrderService.create).not.toHaveBeenCalled();
    expect(sessionStorage.getItem(pendingStorageKey(op.scope))).toBeNull();
  });
});
