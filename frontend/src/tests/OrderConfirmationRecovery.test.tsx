import { AxiosError, type InternalAxiosRequestConfig } from 'axios';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, expect, it } from 'vitest';
import { OrderListPage } from '@/pages/orders/OrderListPage';
import { api } from '@/services/api';
import { useAuthStore } from '@/stores/authStore';
import { useToastStore } from '@/stores/toastStore';

const a = '10000000-0000-4000-8000-000000000001';
const b = '10000000-0000-4000-8000-000000000002';
const busy = 'Confirmation is busy. Check this order’s status before trying again.';
const unknown = 'We couldn’t verify the result. Check this order’s status.';
const check = () => screen.getByRole('button', { name: 'Check order status' });
const confirm = (n = 0) => screen.getAllByRole('button', { name: 'Confirm' })[n];
const user = (id = 'merchant') => ({
  id, tenant_id: id, tenant_schema: 't_' + id, email: null, full_name: 'Merchant', roles: [],
  permissions: ['orders:read', 'orders:confirm'],
});
const order = (id: string, status = 'draft') => ({
  id, status, retailer_id: id, retailer_name: id === a ? 'First shop' : 'Second shop',
  wholesaler_id: 'merchant', created_at: '2026-12-01', total_amount: '135', currency: 'KES',
});
type Request = InternalAxiosRequestConfig;
const ok = (config: Request, data: unknown) => ({
  status: 200, statusText: 'OK', config, headers: {}, data: { success: true, data },
});
const fail = (config: Request, status = 503, code = 'ORDER_CONFIRMATION_BUSY'): never => {
  throw new AxiosError('unsafe internal error', 'ERR_BAD_RESPONSE', config, undefined,
    { ...ok(config, {}), status, data: { code, message: 'private detail' } });
};
function pause() {
  let resume!: () => void;
  const pending = new Promise<void>(done => { resume = done; });
  return { pending, resume };
}
let calls: string[];
let send: (config: Request) => Promise<ReturnType<typeof ok>>;
let list: ReturnType<typeof order>[];
const original = api.defaults.adapter;
beforeEach(() => {
  useAuthStore.setState({ accessToken: 'synthetic', user: user(), sessionGeneration: 1 });
  useToastStore.setState({ toasts: [] });
  calls = [];
  list = [order(a), order(b)];
  send = async c => fail(c);
  api.defaults.adapter = async c => {
    calls.push(c.method + ' ' + c.url);
    if (c.url === '/orders') return ok(c, { items: list });
    if (c.url === '/auth/me') return ok(c, { ...user(), permissions: ['orders:read'] });
    return send(c);
  };
});
afterEach(() => {
  cleanup();
  api.defaults.adapter = original;
  useAuthStore.getState().logout();
});
async function open() {
  render(<MemoryRouter><OrderListPage /></MemoryRouter>);
  await screen.findByText('First shop');
}
async function start() {
  await open();
  fireEvent.click(confirm());
  await waitFor(() => expect(calls).toContain('post /orders/' + a + '/confirm'));
}
it('BUSY_MUST_HAVE_LOCAL_RECOVERY', async () => {
  await start();
  await waitFor(() => expect(screen.queryAllByText(busy), 'BUSY_MUST_HAVE_LOCAL_RECOVERY').toHaveLength(1));
  expect(confirm()).toBeDisabled();
  expect(confirm(1)).toBeEnabled();
  expect(useToastStore.getState().toasts).toEqual([]);
  expect(document.body.textContent).not.toContain('private detail');
  send = async c => ok(c, order(a));
  fireEvent.click(check());
  await waitFor(() => expect(confirm()).toBeEnabled());
  expect(calls).toEqual(['get /orders', 'post /orders/' + a + '/confirm', 'get /orders/' + a]);
});

it.each(['500', '503', 'network', 'timeout'])('unknown result %s requires a current GET', async kind => {
  send = async c => {
    if (kind === 'timeout' || kind === 'network') {
      throw new AxiosError('unsafe internal error', kind === 'timeout' ? 'ECONNABORTED' : 'ERR_NETWORK', c);
    }
    return fail(c, Number(kind), kind === '500' ? 'ORDER_CONFIRMATION_BUSY' : 'OTHER');
  };
  await start();
  expect(await screen.findByText(unknown)).toBeVisible();
  expect(confirm()).toBeDisabled();
  expect(useToastStore.getState().toasts).toEqual([]);
  send = async c => ok(c, order(a, 'confirmed'));
  fireEvent.click(check());
  const first = screen.getByText('First shop').closest('tr')!;
  expect(await within(first).findByText('Confirmed')).toBeVisible();
  expect(within(first).queryByRole('button', { name: 'Confirm' })).toBeNull();
  expect(calls.filter(c => c.startsWith('post'))).toHaveLength(1);
});
it('one in-flight request per order, including while checking', async () => {
  const gate = pause();
  send = async c => { await gate.pending; return fail(c); };
  await start();
  fireEvent.click(confirm());
  expect(confirm()).toBeDisabled();
  expect(confirm(1)).toBeEnabled();
  await act(async () => gate.resume());
  const read = pause();
  send = async c => { await read.pending; return ok(c, order(a)); };
  const button = check();
  fireEvent.click(button);
  fireEvent.click(button);
  expect(confirm()).toBeDisabled();
  await act(async () => read.resume());
  expect(calls).toEqual(['get /orders', 'post /orders/' + a + '/confirm', 'get /orders/' + a]);
});
it.each(['wrong-id', 'wrong-tenant', 'failure', 'forbidden', 'missing'])('fails closed on %s', async kind => {
  await start();
  await screen.findByText(busy);
  send = async c => {
    if (kind === 'forbidden') return fail(c, 403, 'PERMISSION_DENIED');
    if (kind === 'failure') return fail(c, 500, 'OTHER');
    if (kind === 'missing') return ok(c, null);
    return ok(c, kind === 'wrong-id' ? order(b) : { ...order(a), wholesaler_id: 'another' });
  };
  fireEvent.click(check());
  await waitFor(() => expect(calls).toContain('get /orders/' + a));
  expect(screen.queryByText('First shop')).toBeNull();
  expect(screen.getAllByText('Second shop')).toHaveLength(1);
  expect(calls.filter(c => c.startsWith('post'))).toHaveLength(1);
  if (kind === 'forbidden') expect(calls).toContain('get /auth/me');
});
it('checks the full id even after refresh moves the order off page one', async () => {
  await start();
  await screen.findByText(busy);
  list = [order(b)];
  fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
  await waitFor(() => expect(screen.queryByText('First shop')).toBeNull());
  send = async c => ok(c, order(a));
  fireEvent.click(check());
  expect(await screen.findByText('First shop')).toBeVisible();
  expect(calls[calls.length - 1]).toBe('get /orders/' + a);
});
it('late result for A cannot clear the block on B', async () => {
  await start();
  await screen.findByText(busy);
  const gate = pause();
  send = async c => {
    if (c.method === 'get') { await gate.pending; return ok(c, order(a, 'confirmed')); }
    return fail(c);
  };
  fireEvent.click(check());
  fireEvent.click(confirm(1));
  await act(async () => gate.resume());
  await screen.findByText('Confirmed');
  expect(confirm()).toBeDisabled();
  expect(screen.getAllByText(busy)).toHaveLength(1);
});
it.each(['confirm', 'check'])('ignores late %s after changing account', async phase => {
  const gate = pause();
  send = async c => {
    if (phase === 'confirm') { await gate.pending; return fail(c); }
    if (c.method === 'post') return fail(c);
    await gate.pending;
    return ok(c, order(a, 'confirmed'));
  };
  await start();
  if (phase === 'check') {
    await screen.findByText(busy);
    fireEvent.click(check());
    await waitFor(() => expect(calls).toContain('get /orders/' + a));
  }
  list = [];
  act(() => useAuthStore.getState().setUser(user('other')));
  await act(async () => gate.resume());
  expect(screen.queryByText('First shop')).toBeNull();
  expect(screen.queryByText('Confirmed')).toBeNull();
  expect(screen.queryByText(busy)).toBeNull();
  expect(useToastStore.getState().toasts).toEqual([]);
});
it.each(['NEGOTIATION_EXPIRED', 'ORDER_NOT_DRAFT', 'PERMISSION_DENIED'])('retains existing %s handling', async code => {
  send = async c => fail(c, code === 'PERMISSION_DENIED' ? 403 : 409, code);
  await start();
  expect(screen.queryByText(busy)).toBeNull();
  expect(screen.queryByText(unknown)).toBeNull();
  if (code === 'PERMISSION_DENIED') {
    expect(calls).toContain('get /auth/me');
    expect(confirm()).toBeDisabled();
  } else expect(useToastStore.getState().toasts[0].title).toBe('Action Not Allowed');
});
it('keeps the default server error for unrelated requests', async () => {
  await expect(api.post('/orders/quote')).rejects.toBeInstanceOf(AxiosError);
  expect(useToastStore.getState().toasts[0].title).toBe('Server Error');
});

it('a successful read never restores confirmation permission lost during the read', async () => {
  await start();
  await screen.findByText(busy);
  const gate = pause();
  send = async c => { await gate.pending; return ok(c, order(a)); };
  fireEvent.click(check());
  await waitFor(() => expect(calls).toContain('get /orders/' + a));
  act(() => useAuthStore.getState().setUser({ ...user(), permissions: ['orders:read'] }));
  await act(async () => gate.resume());
  expect(screen.queryByText(busy)).toBeNull();
  expect(confirm()).toBeDisabled();
  expect(calls.filter(c => c.startsWith('post'))).toHaveLength(1);
});

it('a late list response cannot replace the newer single-order result', async () => {
  await start();
  await screen.findByText(busy);
  const gate = pause();
  const adapter = api.defaults.adapter as typeof send;
  api.defaults.adapter = async c => {
    if (c.url === '/orders') await gate.pending;
    return adapter(c);
  };
  send = async c => ok(c, order(a, 'confirmed'));
  fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
  fireEvent.click(check());
  await waitFor(() => expect(screen.queryByRole('button', { name: 'Check order status' })).toBeNull());
  await act(async () => gate.resume());
  const first = screen.getByText('First shop').closest('tr')!;
  expect(within(first).getByText('Confirmed')).toBeVisible();
  expect(within(first).queryByRole('button', { name: 'Confirm' })).toBeNull();
});
