import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { MemoryRouter, Route, Routes, useNavigate } from 'react-router-dom';
import { ClientLayout } from '@/components/layout/ClientLayout';
import { CreateOrderPage } from '@/pages/client/CreateOrderPage';
import { useAuthStore } from '@/stores/authStore';
import { clientOrderService } from '@/services/clientOrderService';
import { getClientPortalContext } from '@/services/partyContextService';
import { operationScope, pendingStorageKey, savePending } from '@/utils/pendingClientOperation';

vi.mock('@/services/clientOrderService', () => ({ clientOrderService: { preview: vi.fn(), create: vi.fn(), replaceDraft: vi.fn() } }));
vi.mock('@/services/partyContextService', () => ({ getClientPortalContext: vi.fn() }));
const user = { id: 'self', tenant_id: 'shop', tenant_schema: 't_shop', full_name: 'User', email: null,
  roles: ['retailer_operator'], permissions: ['client:orders:read', 'client:orders:create'] };
const A = '00000000-1111-4222-8333-000000000001';
const B = '00000000-1111-4222-8333-000000000002';
const path = '/client/orders/new';
const retry = 'Retry same accepted submission';
const refresh = 'Refresh business identity';
const portal = vi.mocked(getClientPortalContext);
const create = vi.mocked(clientOrderService.create);
const replace = vi.mocked(clientOrderService.replaceDraft);

function verified(binding = 'original') {
  const auth = useAuthStore.getState();
  if (!auth.user?.tenant_id || !auth.tenantCode) throw new Error('Missing test identity');
  const party = { name: 'Store', name_resolution: 'RESOLVED' as const };
  return { success: true, timestamp: '2026-12-23T09:00:00Z', data: {
    context: { tenant_id: auth.user.tenant_id, user_id: auth.user.id },
    supplier: { ...party, id: auth.user.tenant_id, code: auth.tenantCode }, retailer: { ...party, id: 'customer' },
    binding: { id: binding, status: 'active' as const }, observed_at: '2026-12-23T09:00:00Z',
  } };
}

function seed(target: string, note = 'Private kiln', binding = 'original') {
  const kind = target ? 'replace' : 'create';
  const scope = operationScope(kind, target || 'new')!;
  const quote_token = target ? 'p3.example.invalid' : 'p2.example.invalid';
  const key = crypto.randomUUID();
  const body = { quote_token, notes: note, items: [{ sellable_unit_id: B, sku_code: 'clay', quantity: 3 }] };
  savePending({ version: 1, kind, scope, key, body, relationship: { retailer: 'customer', binding },
    quote: { quote_token, ...(target ? { intent: 'replace', signature_version: 'P3', replaces_order_id: target }
      : { intent: 'create', signature_version: 'P2' }), ...{ reconsent_reason: null }, total: '141.00', currency: 'KES', country: 'KE',
      expires_at: 1900000000, lines: [{ sku_id: B, sku_code: 'clay', product_name: 'Private pottery', unit: 'box', quantity: 3,
        unit_price: '47.00', subtotal: '141.00', revision: 1, package_quantity: '12', display_label: 'box', source: 'BASE_PRICE' }] } });
  const slot = pendingStorageKey(scope);
  const raw = sessionStorage.getItem(slot);
  expect(raw).toBeTruthy();
  return { body, key, unchanged: () => expect(sessionStorage.getItem(slot)).toBe(raw) };
}

function mount(target: string) {
  let go!: ReturnType<typeof useNavigate>;
  function Navigation() { go = useNavigate(); return null; }
  render(<MemoryRouter initialEntries={[path + (target ? '?replace=' + target : '')]}>
    <Navigation /><Routes><Route element={<ClientLayout />}>
      <Route path={path} element={<CreateOrderPage />} />
      <Route path="/client" element={<p>Elsewhere</p>} />
      <Route path="/client/orders/:id" element={<p>Unexpected success</p>} />
    </Route></Routes></MemoryRouter>);
  return go;
}

function hidden() {
  const main = screen.getByRole('main');
  expect(main.textContent, 'LATE_CONTEXT_MUST_NOT_REOPEN').not.toMatch(/Private|clay|47\.00|141\.00|Unexpected success/);
  expect(main.querySelector('input,textarea,select,button:not(:disabled),[aria-label*="clay"]')).toBeNull();
  expect(screen.queryByText(retry)).toBeNull();
}

beforeEach(() => {
  vi.resetAllMocks();
  useAuthStore.setState({ user, sessionGeneration: 21, accessToken: 'synthetic', retailerPortalCode: 'PORTAL', tenantCode: 'PORTAL' });
  portal.mockImplementation(async () => verified());
});
afterEach(() => { cleanup(); sessionStorage.clear(); });

for (const target of ['', A]) {
  const post = target ? replace : create;
  const version = target ? 'P3' : 'P2';
  it.each([401, 403])(version + ' %i earlier identity success cannot reopen refused POST', async status => {
    const saved = seed(target);
    let refuse!: () => void;
    let finish!: (value: ReturnType<typeof verified>) => void;
    post.mockReturnValueOnce(new Promise<never>((_, reject) => { refuse = () => reject({ response: { status } }); }));
    mount(target);
    await screen.findByDisplayValue('Private kiln');
    fireEvent.click(screen.getByText(retry));
    expect(post).toHaveBeenCalledWith(...(target ? [target] : []), saved.body, saved.key);
    portal.mockReturnValueOnce(new Promise(resolve => { finish = resolve; }));
    fireEvent.click(screen.getByText(refresh)); hidden();
    await act(async () => refuse()); hidden(); saved.unchanged();
    await act(async () => finish(verified())); hidden(); saved.unchanged();
    expect(portal).toHaveBeenCalledTimes(2);
    portal.mockResolvedValueOnce(verified('changed'));
    fireEvent.click(screen.getByText(refresh));
    await screen.findByText(/original business relationship/); hidden(); saved.unchanged();
    fireEvent.click(screen.getByText(refresh));
    await screen.findByDisplayValue('Private kiln');
    expect(post).toHaveBeenCalledTimes(1);
    expect(target ? create : replace).not.toHaveBeenCalled();
    expect(clientOrderService.preview).not.toHaveBeenCalled();
    saved.unchanged();
    post.mockRejectedValueOnce(new Error('unknown'));
    fireEvent.click(screen.getByText(retry));
    await screen.findByText(/Result unknown/);
    expect(post).toHaveBeenCalledTimes(2);
    expect(post.mock.calls[1]).toEqual(post.mock.calls[0]); saved.unchanged();
  });
}

for (const result of ['refusal', 'success']) {
  it.each(['portal', 'account', 'permissions', 'target', 'history', 'binding'])('old ' + result + ' leaves new %s visit alone', async change => {
    const saved = seed(A);
    let finish!: () => void;
    replace.mockReturnValueOnce(new Promise<never>((resolve, reject) => {
      finish = () => result === 'refusal' ? reject({ response: { status: 403 } })
        : resolve({ data: { data: { id: 'other', replaces_order_id: A } } } as never);
    }));
    const go = mount(A);
    fireEvent.click(await screen.findByText(retry));
    expect(replace).toHaveBeenCalledTimes(1);
    let current = saved;
    if (change === 'history') {
      act(() => go('/client')); await screen.findByText('Elsewhere'); act(() => go(-1));
    } else if (change === 'target') {
      current = seed(B, 'New choice'); act(() => go(path + '?replace=' + B));
    } else if (change === 'binding') {
      portal.mockResolvedValueOnce(verified('changed'));
      fireEvent.click(screen.getByText(refresh)); await screen.findByText(/original business relationship/);
    } else {
      act(() => {
        if (change === 'portal') useAuthStore.setState({ retailerPortalCode: 'OTHER', tenantCode: 'OTHER' });
        if (change === 'account') useAuthStore.setState({ user: { ...user, id: 'new' } });
        if (change === 'permissions') useAuthStore.setState({ user: { ...user, permissions: [...user.permissions, 'client:payments:read'] } });
        else current = seed(A, 'New choice');
      });
    }
    if (change !== 'binding') await screen.findByText(retry);
    const before = screen.getByRole('main').textContent;
    await act(async () => finish());
    expect(screen.getByRole('main').textContent).toBe(before);
    if (change === 'binding') hidden();
    else expect(screen.getByText(retry)).toBeEnabled();
    saved.unchanged(); current.unchanged();
    expect(replace).toHaveBeenCalledTimes(1); expect(create).not.toHaveBeenCalled();
  });
}
