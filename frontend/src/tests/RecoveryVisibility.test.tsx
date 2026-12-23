import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { Link, MemoryRouter, Route, Routes } from 'react-router-dom';
import { ClientLayout } from '@/components/layout/ClientLayout';
import { CreateOrderPage } from '@/pages/client/CreateOrderPage';
import { useAuthStore } from '@/stores/authStore';
import { clientOrderService } from '@/services/clientOrderService';
import { getClientPortalContext } from '@/services/partyContextService';
import { operationScope, pendingStorageKey, savePending } from '@/utils/pendingClientOperation';

vi.mock('@/services/clientOrderService', () => ({ clientOrderService: { preview: vi.fn(), create: vi.fn() } }));
vi.mock('@/services/partyContextService', () => ({ getClientPortalContext: vi.fn() }));
const user = { id: 'self', tenant_id: 'shop', tenant_schema: 't_shop', full_name: 'User', email: null,
  roles: ['retailer_operator'], permissions: ['client:orders:read', 'client:orders:create'] };
function verified() {
  const party = { name: 'Store', name_resolution: 'RESOLVED' as const };
  return { success: true, timestamp: '2026-12-23T09:00:00Z', data: {
    context: { tenant_id: 'shop', user_id: 'self' }, supplier: { ...party, id: 'shop', code: 'PORTAL' },
    retailer: { ...party, id: 'customer' }, binding: { id: 'original', status: 'active' as const },
    observed_at: '2026-12-23T09:00:00Z',
  } };
}
const retry = 'Retry same accepted submission';
const note = 'Private kiln order';
function record() {
  const quote = { quote_token: 'p2.synthetic.invalid', signature_version: 'P2', intent: 'create', reconsent_reason: null,
    total: '141.00', currency: 'KES' as const, country: 'KE' as const, expires_at: 1900000000,
    lines: [{ sku_id: 'item', sku_code: 'clay', product_name: 'Private pottery', unit: 'box', quantity: 3,
      unit_price: '47.00', subtotal: '141.00', revision: 1, package_quantity: '12', display_label: 'box', source: 'BASE_PRICE' }] };
  return { version: 1 as const, kind: 'create' as const, scope: operationScope('create','new')!, key: crypto.randomUUID(), quote,
    body: { quote_token: quote.quote_token, notes: note, items: [{ sellable_unit_id: 'item', sku_code: 'clay', quantity: 3 }] } };
}
function mount(path = '/client/orders/new') {
  return render(<MemoryRouter initialEntries={[path]}><Routes><Route element={<ClientLayout />}>
    <Route path="/client/orders/new" element={<CreateOrderPage />} />
    <Route path="/client" element={<Link to="/client/orders/new">Open editor</Link>} />
    <Route path="/client/orders/:id" element={<p>Recovered order</p>} />
  </Route></Routes></MemoryRouter>);
}
function hidden() {
  const main = screen.getByRole('main');
  expect(main.textContent, 'UNVERIFIED_MUST_HIDE_RETAINED_DETAIL').not.toMatch(/Private pottery|clay|47\.00|141\.00|Private kiln/);
  expect(main.querySelector('input,textarea,[aria-label*="clay"]')).toBeNull();
  expect(screen.queryByRole('button', { name: retry })).toBeNull();
  expect(screen.queryByText(/Add Product|Review server quote|Accept these prices/)).toBeNull();
}
const portal = vi.mocked(getClientPortalContext);
const create = vi.mocked(clientOrderService.create);
beforeEach(() => {
  vi.resetAllMocks(); sessionStorage.clear();
  useAuthStore.setState({ user, sessionGeneration: 21, accessToken: 'synthetic', retailerPortalCode: 'PORTAL', tenantCode: 'PORTAL' });
  portal.mockResolvedValue(verified());
});
afterEach(cleanup);

it('hides saved data before the first context and on refusal', async () => {
  const old = record();
  savePending(old);
  let fail!: () => void;
  portal.mockReturnValueOnce(new Promise((_, reject) => { fail = () => reject({ response: { status: 403 } }); }));
  mount();
  hidden();
  await act(async () => fail());
  hidden();
  expect(create).not.toHaveBeenCalled();
  expect(sessionStorage.getItem(pendingStorageKey(old.scope))).toBe(JSON.stringify(old));
});

function seed() {
  const saved = { ...record(), relationship: { retailer: 'customer', binding: 'original' } };
  savePending(saved);
  return () => expect(sessionStorage.getItem(pendingStorageKey(saved.scope))).toBe(JSON.stringify(saved));
}

it('keeps an unbound legacy record intact and closed even with a valid context', async () => {
  const legacy = record();
  savePending(legacy);
  mount();
  await screen.findByText(/original business relationship/);
  hidden();
  expect(sessionStorage.getItem(pendingStorageKey(legacy.scope))).toBe(JSON.stringify(legacy));
});

it.each(['binding', 'retailer', 'supplier', 'code', 'user', 'tenant', 'inactive', 'timeout'])(
  'keeps recovery closed for %s', async kind => {
    const unchanged = seed();
    const response = verified();
    const d = response.data;
    if (kind === 'binding') d.binding.id = 'rebound';
    if (kind === 'retailer') d.retailer.id = 'other';
    if (kind === 'supplier') d.supplier.id = 'other';
    if (kind === 'code') d.supplier.code = 'OTHER';
    if (kind === 'user') d.context.user_id = 'other';
    if (kind === 'tenant') d.context.tenant_id = 'other';
    if (kind === 'inactive') Object.assign(d.binding, { status: 'inactive' });
    if (kind === 'timeout') portal.mockRejectedValueOnce(new Error('timeout'));
    else portal.mockResolvedValueOnce(response);
    mount();
    await waitFor(() => expect(screen.queryByText(/Checking current business identity/)).toBeNull());
    hidden();
    unchanged();
    expect(create).not.toHaveBeenCalled();
  });

it.each([401, 403])('withdraws the editor on %s until the same relation is verified again', async status => {
  const unchanged = seed();
  create.mockRejectedValueOnce({ response: { status } }).mockResolvedValueOnce({ data: { data: { id: 'returned' } } } as never);
  mount();
  fireEvent.click(await screen.findByText(retry));
  await screen.findByText(/Business identity not verified/);
  hidden();
  unchanged();
  act(() => useAuthStore.setState({ user: { ...user } }));
  hidden();
  expect(portal).toHaveBeenCalledTimes(1);
  expect(create).toHaveBeenCalledTimes(1);
  const wrong = verified();
  wrong.data.binding.id = 'different';
  portal.mockResolvedValueOnce(wrong);
  fireEvent.click(screen.getByText('Refresh business identity'));
  await screen.findByText(/original business relationship/);
  hidden();
  fireEvent.click(screen.getByText('Refresh business identity'));
  await screen.findByText(retry);
  expect(create).toHaveBeenCalledTimes(1);
  unchanged();
  fireEvent.click(screen.getByText(retry));
  await screen.findByText('Recovered order');
  expect(create).toHaveBeenCalledTimes(2);
  expect(create.mock.calls[1]).toEqual(create.mock.calls[0]);
});

it('does not inherit a previous route observation and hides immediately on recheck', async () => {
  seed();
  mount('/client');
  await screen.findByText(/Active binding/);
  let resolve!: (result: ReturnType<typeof verified>) => void;
  portal.mockReturnValueOnce(new Promise(r => { resolve = r; }));
  fireEvent.click(screen.getByText('Open editor'));
  hidden();
  await act(async () => resolve(verified()));
  await screen.findByText(retry);
  portal.mockRejectedValueOnce(new Error('timeout'));
  fireEvent.click(screen.getByText('Refresh business identity'));
  hidden();
  await screen.findByText(/Business identity not verified/);
  hidden();
  expect(create).not.toHaveBeenCalled();
});

it.each(['portal', 'generation', 'account', 'permissions'])('ignores late context after %s changes', async mode => {
  const unchanged = seed();
  let resolve!: (result: ReturnType<typeof verified>) => void;
  portal.mockReturnValueOnce(new Promise(r => { resolve = r; })).mockRejectedValueOnce(new Error('denied'));
  mount();
  act(() => useAuthStore.setState(mode === 'portal' ? { retailerPortalCode: 'OTHER' }
    : mode === 'generation' ? { sessionGeneration: 22 }
    : { user: mode === 'account' ? { ...user, id: 'elsewhere' } : { ...user, permissions: [] } }));
  await screen.findByText(/Business identity not verified/);
  await act(async () => resolve(verified()));
  hidden();
  unchanged();
  expect(create).not.toHaveBeenCalled();
});

it('retains the original when an old success arrives after losing access', async () => {
  const unchanged = seed();
  let finish!: (v: never) => void;
  create.mockReturnValueOnce(new Promise(r => { finish = r; }));
  mount();
  fireEvent.click(await screen.findByText(retry));
  portal.mockRejectedValueOnce(new Error('denied'));
  fireEvent.click(screen.getByText('Refresh business identity'));
  await screen.findByText(/Business identity not verified/);
  await act(async () => finish({ data: { data: { id: 'stale' } } } as never));
  hidden();
  unchanged();
  expect(screen.queryByText('Recovered order')).toBeNull();
  expect(create).toHaveBeenCalledTimes(1);
});

it('cannot reopen using a successful check started before the POST refusal', async () => {
  const unchanged = seed();
  let refuse!: () => void;
  let finish!: (v: ReturnType<typeof verified>) => void;
  create.mockReturnValueOnce(new Promise((_, reject) => { refuse = () => reject({ response: { status: 403 } }); }));
  mount();
  fireEvent.click(await screen.findByText(retry));
  portal.mockReturnValueOnce(new Promise(r => { finish = r; }));
  fireEvent.click(screen.getByText('Refresh business identity'));
  hidden();
  await act(async () => refuse());
  await act(async () => finish(verified()));
  hidden();
  unchanged();
  expect(create).toHaveBeenCalledTimes(1);
});
