import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useNavigate } from 'react-router-dom';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { VerifiedOrderPortal } from './fixtures/VerifiedOrderPortal';
import { CreateOrderPage as Retail } from '@/pages/client/CreateOrderPage';
import { CreateOrderPage as Merchant } from '@/pages/orders/CreateOrderPage';
import { clientOrderService as client } from '@/services/clientOrderService';
import { orderService as merchant } from '@/services/orderService';
import { retailerService } from '@/services/retailerService';
import { useAuthStore } from '@/stores/authStore';
import { operationScope, pendingStorageKey, savePending } from '@/utils/pendingClientOperation';

vi.mock('@/services/clientOrderService', () => ({ clientOrderService: {
  preview: vi.fn(), create: vi.fn(), replaceDraft: vi.fn(),
} }));
vi.mock('@/services/orderService', () => ({ orderService: {
  preview: vi.fn(), create: vi.fn(), replaceDraft: vi.fn(), getById: vi.fn(),
} }));
vi.mock('@/services/retailerService', () => ({ retailerService: { getBindings: vi.fn(), getAll: vi.fn() } }));
vi.mock('@/services/skuService', () => ({ skuService: { getAll: async () => result({ items: [{ id: unit, sku_code: 'BOX', name: 'Juice' }] }) } }));
vi.mock('@/services/pricingService', () => ({ pricingService: { getPrices: async () => result({ items: [] }) } }));
const A = '01234567-89ab-4567-8123-000000000001';
const B = '01234567-89ab-4567-8123-000000000002';
const rid = '01234567-89ab-4567-8123-000000000003';
const unit = '01234567-89ab-4567-8123-000000000004';
const item = { sellable_unit_id: unit, sku_code: 'BOX', quantity: 1 };
const state = { items: [{ ...item, name: 'Juice' }] };
const actor = { id: 'user', tenant_id: 'tenant', tenant_schema: 't_tenant', full_name: 'Test', email: null,
  roles: [], permissions: ['client:orders:create', 'orders:create', 'orders:update', 'orders:read', 'retailers:read'] };
const result = (data: unknown) => ({ data: { data } } as never);
const offer = (target = A) => ({
  signature_version: 'P3', intent: 'replace', replaces_order_id: target, reconsent_reason: null,
  quote_token: 'p3.example.invalid', total: '120.00', currency: 'KES' as const, country: 'KE' as const, expires_at: 9999999999,
  lines: [{ sku_id: unit, sku_code: 'BOX', product_name: 'Juice', quantity: 1, unit: 'box',
    package_quantity: '12', display_label: 'case', unit_price: '120.00', subtotal: '120.00', revision: 1, source: 'BASE_PRICE' }],
});
const review = 'Review server quote';
const accept = 'Accept and replace old draft';
const retry = 'Retry same accepted submission';
const link = (m: boolean, id: string) => '?replace=' + id + (m ? '&retailer=' + rid : '');

function Switch({ m }: { m: boolean }) {
  const navigate = useNavigate();
  return <button onClick={() => navigate({ search: link(m, B) }, { state })}>Select B</button>;
}
function mount(m = false, search = link(m, A)) {
  const pathname = m ? '/orders/new' : '/client/orders/new';
  return render(<MemoryRouter initialEntries={[{ pathname, search, state }]}>
    <Switch m={m} />
    <Routes>
      <Route element={<VerifiedOrderPortal />}><Route path="/client/orders/new" element={<Retail />} /></Route>
      <Route path="/orders/new" element={<Merchant />} />
      <Route path="*" element={<p>Done</p>} />
    </Routes>
  </MemoryRouter>);
}
async function pick(m: boolean) {
  if (m) {
    fireEvent.click(await screen.findByText('Add Product'));
    fireEvent.click(await screen.findByText('Add'));
  }
  await waitFor(() => expect(screen.getByText(review)).toBeEnabled());
  fireEvent.click(screen.getByText(review));
}
beforeEach(() => {
  sessionStorage.clear();
  useAuthStore.setState({ accessToken: 'synthetic', user: actor, tenantCode: 'SHOP', retailerPortalCode: 'SHOP' });
  vi.mocked(merchant.getById).mockImplementation(async id => result({ id, retailer_id: rid, wholesaler_id: 'tenant', status: 'draft' }));
  vi.mocked(retailerService.getBindings).mockResolvedValue(result({ items: [{ retailer: { id: rid, name: 'Customer' },
    binding: { id: 'binding', wholesaler_id: 'tenant', retailer_id: rid, status: 'active' } }] }));
});
afterEach(() => {
  expect(client.create).not.toHaveBeenCalled();
  expect(merchant.create).not.toHaveBeenCalled();
  cleanup(); vi.restoreAllMocks(); vi.resetAllMocks(); sessionStorage.clear();
});

it('sends the selected target with retail preview', async () => {
  vi.mocked(client.preview).mockResolvedValue(result(offer()));
  mount(); await pick(false);
  expect(vi.mocked(client.preview).mock.calls[0][0], 'PREVIEW_MUST_NAME_SELECTED_DRAFT')
    .toEqual({ items: [item], replaces_order_id: A });
  await screen.findByText(accept);
});

for (const m of [false, true]) {
  const who = m ? 'merchant' : 'retail';
  const service = m ? merchant : client;
  it(who + ' discards an equal-price consent after switching target', async () => {
    vi.mocked(service.preview).mockResolvedValueOnce(result(offer())).mockResolvedValueOnce(result(offer(B)));
    mount(m); await pick(m); await screen.findByText(accept);
    fireEvent.click(screen.getByText('Select B'));
    await screen.findByText('Original draft #' + B);
    expect(screen.queryByText(accept), 'TARGET_CHANGED_REQUIRES_CONSENT').toBeNull();
    await pick(m); await screen.findByText(accept);
    expect(vi.mocked(service.preview).mock.calls.map(([v]) => v.replaces_order_id)).toEqual([A,B]);
    expect(service.replaceDraft).not.toHaveBeenCalled();
  });

  it(who + ' ignores a late quote for A while B is open', async () => {
    let finish!: () => void;
    vi.mocked(service.preview).mockImplementationOnce(() => new Promise(resolve => { finish = () => resolve(result(offer())); }));
    mount(m); await pick(m);
    fireEvent.click(screen.getByText('Select B'));
    await screen.findByText('Original draft #' + B);
    await act(async () => finish());
    expect(screen.queryByText(accept)).toBeNull();
    expect(service.replaceDraft).not.toHaveBeenCalled();
  });

  it.each([{ replaces_order_id: B }, { signature_version: 'P2' }, { intent: 'create' },
    { lines: [] }, { lines: [{ ...offer().lines[0], sku_id: rid }] }, { signature_version: 'S1' }, { replaces_order_id: undefined }])(
    who + ' refuses a mismatched replacement projection %#', async change => {
      vi.mocked(service.preview).mockResolvedValueOnce(result({ ...offer(), ...change }));
      mount(m); await pick(m);
      await screen.findByText(/does not match this draft/);
      expect(screen.queryByText(accept)).toBeNull();
      expect(service.replaceDraft).not.toHaveBeenCalled();
    });

  it(who + ' will not send after storage failure', async () => {
    vi.mocked(service.preview).mockResolvedValueOnce(result(offer()));
    mount(m); await pick(m);
    const action = await screen.findByText(accept);
    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => { throw new Error('quota'); });
    fireEvent.click(action);
    await screen.findByText(/Unable to retain/);
    expect(service.replaceDraft).not.toHaveBeenCalled();
  });

  it(who + ' blocks a failed read after a successful write', async () => {
    vi.mocked(service.preview).mockResolvedValueOnce(result(offer()));
    mount(m); await pick(m);
    const action = await screen.findByText(accept);
    const get = Storage.prototype.getItem;
    const read = vi.spyOn(Storage.prototype, 'getItem').mockImplementation(function (this: Storage, key) {
      const raw = get.call(this, key);
      if (raw && key.startsWith('mpango-pending:')) throw new Error('unreadable');
      return raw;
    });
    fireEvent.click(action);
    await screen.findByText(/Unable to retain/);
    read.mockRestore();
    expect(Object.keys(sessionStorage).filter(k => k.startsWith('mpango-pending:'))).toHaveLength(1);
    expect(screen.queryByText(/Server total/)).toBeNull();
    expect(service.replaceDraft).not.toHaveBeenCalled();
  });

  it.each(['binding', 'target', 'line', 'version'])(who + ' preserves but hides incomplete %s evidence', async axis => {
    vi.mocked(service.preview).mockResolvedValueOnce(result(offer()));
    vi.mocked(service.replaceDraft).mockRejectedValueOnce(new Error('lost'));
    const first = mount(m); await pick(m);
    fireEvent.click(await screen.findByText(accept)); await screen.findByText(retry);
    first.unmount();
    const slot = Object.keys(sessionStorage).find(k => k.startsWith('mpango-pending:'))!;
    const saved = JSON.parse(sessionStorage.getItem(slot)!);
    if (axis === 'binding') delete saved.relationship;
    if (axis === 'target') delete saved.quote.replaces_order_id;
    if (axis === 'line') saved.body.items[0].quantity++;
    if (axis === 'version') saved.quote.signature_version = 'P2';
    const raw = JSON.stringify(saved);
    sessionStorage.setItem(slot, raw); mount(m);
    await screen.findByRole('alert');
    expect(sessionStorage.getItem(slot)).toBe(raw);
    expect(screen.queryByText(/Server total|Juice/)).toBeNull();
    expect(screen.queryByText(retry)).toBeNull();
    expect(service.replaceDraft).toHaveBeenCalledTimes(1);
  });
}

it.each(['?replace=', '?replace=' + A, '?retailer=' + rid, link(true, A) + '&replace=' + B,
  link(true, A) + '&retailer=' + rid, link(true, 'invalid')])('blocks ambiguous Sales targets %s', search => {
  mount(true, search);
  expect(screen.queryByText(review)).toBeNull();
  expect(merchant.getById).not.toHaveBeenCalled();
});

it.each(['orders:create', 'orders:update', 'orders:read', 'retailers:read'])('requires %s before inspecting the target', permission => {
  useAuthStore.setState({ user: { ...actor, permissions: actor.permissions.filter(p => p !== permission) } });
  mount(true);
  expect(merchant.getById).not.toHaveBeenCalled();
  expect(screen.queryByText(review)).toBeNull();
});

it.each([{ retailer_id: B }, { wholesaler_id: 'other' }, { id: B }, { status: 'cancelled' }])(
  'merchant blocks a conflicting original %j', async change => {
    vi.mocked(merchant.getById).mockResolvedValueOnce(result({ id: A, retailer_id: rid, wholesaler_id: 'tenant', status: 'draft', ...change }));
    mount(true);
    await screen.findByText(/Cannot verify this draft/);
    expect(screen.queryByText(review)).toBeNull();
    expect(merchant.preview).not.toHaveBeenCalled();
  });

it('rejects an unqualified historical request without removing it', () => {
  const scope = operationScope('replace', A)!;
  const legacy = { quote_token: 'synthetic', currency: 'KES' as const, country: 'KE' as const,
    total: '120.00', expires_at: 9999999999, lines: offer().lines };
  savePending({ version: 1, scope, kind: 'replace', key: crypto.randomUUID(),
    body: { items: [item], quote_token: legacy.quote_token }, quote: legacy });
  const before = sessionStorage.getItem(pendingStorageKey(scope));
  mount();
  expect(screen.getByRole('alert')).toHaveTextContent('relationship');
  expect(screen.queryByText(retry)).toBeNull();
  expect(screen.queryByText(review)).toBeNull();
  expect(sessionStorage.getItem(pendingStorageKey(scope))).toEqual(before);
  expect(client.replaceDraft).not.toHaveBeenCalled();
});

it.each(['portal','tenant','account','rights','binding','target','storage'])(
  'keeps the first request private on %s change', async axis => {
    vi.mocked(client.preview).mockResolvedValueOnce(result(offer()));
    vi.mocked(client.replaceDraft).mockRejectedValueOnce(new Error('lost'));
    const first = mount(); await pick(false);
    fireEvent.click(await screen.findByText(accept));
    await screen.findByText(retry);
    const slot = pendingStorageKey(operationScope('replace', A)!);
    const raw = sessionStorage.getItem(slot)!;
    expect(raw).toBeTruthy();
    if (axis === 'storage') {
      sessionStorage.removeItem(slot);
      fireEvent.click(screen.getByText(retry));
      await screen.findByText(/Unable to retain/);
      expect(screen.queryByText(retry)).toBeNull();
      expect(screen.queryByText(/Server total/)).toBeNull();
      expect(sessionStorage.getItem(slot)).toBeNull();
    } else {
      first.unmount();
      if (axis === 'binding' || axis === 'target') {
        const value = JSON.parse(raw);
        if (axis === 'binding') value.relationship.binding = 'superseded';
        else value.quote.replaces_order_id = B;
        sessionStorage.setItem(slot, JSON.stringify(value));
      }
      if (axis === 'portal') useAuthStore.setState({ retailerPortalCode: 'SHOP2' });
      if (axis === 'rights') useAuthStore.setState({ user: { ...actor, permissions: [] } });
      if (axis === 'account') useAuthStore.setState({ user: { ...actor, id: 'other' } });
      if (axis === 'tenant') useAuthStore.setState({ user: { ...actor, tenant_id: 'other' } });
      mount();
      expect(screen.queryByText(retry)).toBeNull();
      expect(screen.queryByText(/Server total/)).toBeNull();
      expect(sessionStorage.getItem(slot)).toBeTruthy();
    }
    expect(client.replaceDraft).toHaveBeenCalledTimes(1);
  });

it('merchant keeps only the accepted customer and original request on recovery', async () => {
  vi.mocked(merchant.preview).mockResolvedValueOnce(result(offer()));
  vi.mocked(merchant.replaceDraft).mockRejectedValueOnce(new Error('lost')).mockResolvedValueOnce(
    result({ id: B, replaces_order_id: A, retailer_id: rid, wholesaler_id: 'tenant' }));
  const first = mount(true);
  fireEvent.change(await screen.findByLabelText('Order Notes'), { target: { value: 'Keep this' } });
  await pick(true);
  expect(screen.getByLabelText('Select Customer')).toBeDisabled();
  fireEvent.click(await screen.findByText(accept)); await screen.findByText(retry);
  first.unmount();
  vi.mocked(merchant.getById).mockResolvedValueOnce(result({ id: A, status: 'cancelled', wholesaler_id: 'tenant', retailer_id: rid }));
  mount(true);
  const action = await screen.findByText(retry);
  expect(screen.getByText(/Original accepted prices/)).toBeVisible();
  expect(screen.getByText('KES 120.00')).toBeVisible();
  expect(screen.queryByText('No Price')).toBeNull();
  expect(screen.getByLabelText('Select Customer')).toBeDisabled();
  expect(screen.getByLabelText('Order Notes')).toBeDisabled();
  fireEvent.change(screen.getByLabelText('Order Notes'), { target: { value: 'Changed' } });
  expect(screen.getByLabelText('Order Notes')).toHaveValue('Keep this');
  for (const label of ['Add Product', '+', '-', 'Remove']) expect(screen.getByText(label)).toBeDisabled();
  expect(merchant.preview).toHaveBeenCalledTimes(1);
  expect(merchant.replaceDraft).toHaveBeenCalledTimes(1);
  fireEvent.click(action);
  await screen.findByText('Done');
  const calls = vi.mocked(merchant.replaceDraft).mock.calls;
  expect(calls).toHaveLength(2);
  expect(calls[1]).toEqual(calls[0]);
  expect(calls[0][0]).toBe(A);
  expect(calls[0][1].notes).toBe('Keep this');
  expect(calls[0][1]).not.toHaveProperty('replaces_order_id');
});

it('keeps No Price for a normal merchant item without a reference price', async () => {
  vi.mocked(retailerService.getAll).mockResolvedValue(result({ items: [{ retailer: { id: rid, name: 'Customer' },
    binding: { id: 'binding', wholesaler_id: 'tenant', retailer_id: rid, status: 'active' } }] }));
  mount(true, '');
  await screen.findByRole('option', { name: 'Customer' });
  fireEvent.change(screen.getByLabelText('Select Customer'), { target: { value: rid } });
  fireEvent.click(screen.getByText('Add Product'));
  fireEvent.click(await screen.findByText('Add'));
  expect(screen.getByText('No Price')).toBeVisible();
  expect(screen.queryByText(/Original accepted prices/)).toBeNull();
});
