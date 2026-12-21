import { AxiosError, type InternalAxiosRequestConfig } from 'axios';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, useNavigate } from 'react-router-dom';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { OrderListPage } from '@/pages/orders/OrderListPage';
import { api } from '@/services/api';
import { useAuthStore } from '@/stores/authStore';
import { useToastStore } from '@/stores/toastStore';

const a = '10000000-0000-4000-8000-000000000001';
const b = '10000000-0000-4000-8000-000000000002';
const merchant = {
  id: 'seller', tenant_id: 'store', tenant_schema: 't_store', email: null, full_name: 'Seller', roles: [],
  permissions: ['orders:read', 'orders:create', 'orders:update', 'orders:confirm', 'orders:cancel',
    'orders:ship', 'orders:return', 'payments:create', 'pricing:write'],
};
const order = (id = a, status = 'draft') => ({
  id, status, retailer_id: id, retailer_name: id === a ? 'One' : 'Two', items: [],
  wholesaler_id: 'store', created_at: '2026-12-01', total_amount: '135', currency: 'KES',
});
const row = (id = a) => within(screen.getByText(id === a ? 'One' : 'Two').closest('tr')!);
const button = (name: string, id = a) => row(id).getByRole('button', { name });
const replace = (id = a) => row(id).queryByRole('link', { name: /replace draft/i });
const check = () => screen.getByRole('button', { name: 'Check order status' });
const dialog = () => vi.mocked(window.confirm);
const busy = 'Confirmation is busy. Check this order’s status before trying again.';
const unknown = 'We couldn’t verify the result. Check this order’s status.';
const post = 'post /orders/' + a + '/confirm';
const get = 'get /orders/' + a;
const requests: string[] = [];
const writes = () => requests.filter(s => !s.startsWith('get '));
const original = api.defaults.adapter;
let items: ReturnType<typeof order>[];
let read: () => Promise<unknown>;
let submit: () => Promise<void>;
let proposals: unknown[];
function gate() {
  let release!: () => void;
  const wait = new Promise<void>(resolve => { release = resolve; });
  return { wait, release };
}
const ok = (config: InternalAxiosRequestConfig, data: unknown) => ({
  config, headers: {}, data: { success: true, data }, status: 200, statusText: 'OK',
});
beforeEach(() => {
  vi.spyOn(window, 'confirm').mockReturnValue(false);
  useAuthStore.setState({ accessToken: 'synthetic', user: merchant, sessionGeneration: 1 });
  useToastStore.setState({ toasts: [] });
  requests.length = 0;
  items = [order(), order(b)];
  proposals = [];
  read = async () => order();
  submit = async () => {};
  api.defaults.adapter = async c => {
    const call = c.method + ' ' + c.url;
    requests.push(call);
    if (call === 'get /orders') return ok(c, { items });
    if (call === get) return ok(c, await read());
    if (call === get + '/negotiations') return ok(c, { items: proposals });
    if (call !== post) throw new Error('Unexpected request');
    await submit();
    throw new AxiosError('busy', 'ERR_BAD_RESPONSE', c, undefined, {
      ...ok(c, null), data: { code: 'ORDER_CONFIRMATION_BUSY' }, status: 503,
    });
  };
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  api.defaults.adapter = original;
  useAuthStore.getState().logout();
});
function CollectShortcut() {
  const navigate = useNavigate();
  return <button onClick={() => navigate('/orders?collect=' + a + '&returnTo=finance')}>Collect shortcut</button>;
}
async function open() {
  render(<MemoryRouter><CollectShortcut /><OrderListPage /></MemoryRouter>);
  await screen.findByText('One');
  expect(button('Cancel')).toBeEnabled();
  expect(replace()?.getAttribute('href')).toContain('replace=' + a);
  expect(button('Negotiated prices')).toBeEnabled();
}
async function start(lost = false) {
  if (lost) submit = async () => { throw new AxiosError('network', 'ERR_NETWORK'); };
  await open();
  fireEvent.click(button('Confirm'));
  await screen.findByText(lost ? unknown : busy);
}

it.each([false, true])('UNVERIFIED_ORDER_MUST_BE_READ_ONLY lost=%s', async lost => {
  await start(lost);
  const cancel = button('Cancel');
  fireEvent.click(cancel);
  cancel.focus();
  if (document.activeElement === cancel) await userEvent.keyboard('{Enter}');
  expect({
    dialogs: dialog().mock.calls.length, canCancel: !cancel.hasAttribute('disabled'),
    replace: replace()?.getAttribute('href') ?? null, writes: writes(),
  }, 'UNVERIFIED_ORDER_MUST_BE_READ_ONLY').toEqual({ dialogs: 0, canCancel: false, replace: null, writes: [post] });
  expect(row().getByRole('link', { name: /Print/ })).toHaveAttribute('href', '/orders/' + a + '/print');
  expect(button('Cancel', b)).toBeEnabled();
  expect(button('Confirm', b)).toBeEnabled();
  expect(replace(b)?.getAttribute('href')).toContain('replace=' + b);
  expect(check()).toBeEnabled();
});

async function reload(status: string) {
  items = [order(a, status), order(b)];
  fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
  await screen.findByText('One');
}

it('blocks all writes while sending and while holding the GET, then restores only draft actions', async () => {
  const slowPost = gate();
  submit = () => slowPost.wait;
  await open();
  fireEvent.click(button('Confirm'));
  await waitFor(() => expect(writes()).toEqual([post]));
  expect(button('Cancel')).toBeDisabled();
  expect(replace()).toBeNull();
  fireEvent.click(button('Cancel'));
  await act(async () => slowPost.release());
  await screen.findByText(busy);
  const slowRead = gate();
  read = async () => { await slowRead.wait; return order(); };
  fireEvent.click(check());
  await waitFor(() => expect(requests).toContain(get));
  expect(check()).toBeDisabled();
  expect(button('Cancel')).toBeDisabled();
  expect(replace()).toBeNull();
  fireEvent.click(button('Confirm'));
  fireEvent.click(button('Cancel'));
  await reload('paid');
  expect(button('Fulfill')).toBeDisabled();
  await act(async () => slowRead.release());
  expect(button('Confirm')).toBeEnabled();
  expect(button('Cancel')).toBeEnabled();
  expect(replace()?.getAttribute('href')).toContain('replace=' + a);
  expect(dialog()).not.toHaveBeenCalled();
  fireEvent.click(button('Cancel'));
  expect(dialog()).toHaveBeenCalledOnce();
  expect(requests).toEqual(['get /orders', post, get, 'get /orders']);
});

it.each(['confirmed', 'paid', 'fulfilled'])('a refreshed %s row and the Finance shortcut cannot enable writes', async status => {
  await start();
  await reload(status);
  const names = status === 'confirmed' ? ['Cancel', 'Record Payment', 'Pick sealed cases']
    : status === 'paid' ? ['Pick sealed cases', 'Fulfill'] : ['Return'];
  for (const name of names) {
    expect(button(name)).toBeDisabled();
    fireEvent.click(button(name));
  }
  expect(button('Invoice')).toBeEnabled();
  expect(row().getByRole('link', { name: /Print/ })).toBeVisible();
  fireEvent.click(screen.getByRole('button', { name: 'Collect shortcut' }));
  expect(screen.queryByRole('dialog')).toBeNull();
  expect(dialog()).not.toHaveBeenCalled();
  expect(requests).toEqual(['get /orders', post, 'get /orders']);
  read = async () => order(a, status);
  fireEvent.click(check());
  await waitFor(() => expect(screen.queryByText(busy)).toBeNull());
  await waitFor(() => expect(button(names[0])).toBeEnabled());
  for (const name of names) expect(button(name)).toBeEnabled();
  expect(row().queryByText('Confirm')).toBeNull();
  expect(replace()).toBeNull();
  expect(writes()).toEqual([post]);
});

it.each(['failed', 'wrong order', 'wrong tenant'])('keeps the block after a %s read and page reload', async kind => {
  await start(true);
  read = async () => {
    if (kind === 'failed') throw new AxiosError('offline', 'ERR_NETWORK');
    return kind === 'wrong order' ? order(b) : { ...order(), wholesaler_id: 'foreign' };
  };
  fireEvent.click(check());
  await screen.findByText(/couldn’t check this order/);
  expect(screen.queryByText('One')).toBeNull();
  await reload('draft');
  expect(replace()).toBeNull();
  expect(button('Cancel')).toBeDisabled();
  expect(button('Confirm')).toBeDisabled();
  expect(button('Cancel', b)).toBeEnabled();
  read = async () => order(a, 'confirmed');
  fireEvent.click(check());
  await screen.findByText('Confirmed');
  expect(button('Cancel')).toBeEnabled();
  expect(row().queryByText('Confirm')).toBeNull();
  expect(replace()).toBeNull();
  expect(requests).toEqual(['get /orders', post, get, 'get /orders', get]);
});

it('ignores an older negotiation detail response even after checking the order', async () => {
  const pending = gate();
  read = async () => { await pending.wait; return order(); };
  await open();
  fireEvent.click(button('Negotiated prices'));
  await waitFor(() => expect(requests).toContain(get));
  fireEvent.click(button('Confirm'));
  await screen.findByText(busy);
  read = async () => order(a, 'confirmed');
  fireEvent.click(check());
  await screen.findByText('Confirmed');
  await act(async () => pending.release());
  expect(screen.queryByRole('dialog')).toBeNull();
  expect(requests).toEqual(['get /orders', get, post, get]);
});

it('closes an existing offer panel and still allows read-only negotiation history', async () => {
  await open();
  const trigger = button('Confirm');
  fireEvent.click(button('Negotiated prices'));
  await screen.findByText('Offer new unit prices');
  fireEvent.click(trigger);
  await screen.findByText(busy);
  expect(screen.queryByRole('dialog')).toBeNull();
  fireEvent.click(button('Negotiated prices'));
  await screen.findByText('No negotiated proposal for this order.');
  expect(screen.queryByText('Offer new unit prices')).toBeNull();
  expect(screen.queryByText('Send price proposal')).toBeNull();
  expect(screen.queryByText('Withdraw proposal')).toBeNull();
  expect(requests.filter(r => r === get + '/negotiations')).toHaveLength(2);
  expect(writes()).toEqual([post]);
});

it.each(['revoke', 'switch'])('no order data or write access after %s during the GET', async change => {
  const pending = gate();
  await start();
  read = async () => { await pending.wait; return order(); };
  fireEvent.click(check());
  await waitFor(() => expect(requests).toContain(get));
  items = [];
  act(() => useAuthStore.getState().setUser(change === 'switch' ?
    { ...merchant, tenant_id: 'second', tenant_schema: 't_second' } : { ...merchant, permissions: [] }));
  await act(async () => pending.release());
  expect(screen.queryByText('One')).toBeNull();
  expect(document.body.textContent).not.toContain(a);
  expect(screen.queryByText('Cancel')).toBeNull();
  expect(writes()).toEqual([post]);
});

it('a draft GET cannot restore revoked cancellation or replacement rights', async () => {
  await start();
  act(() => useAuthStore.getState().setUser({ ...merchant, permissions: ['orders:read'] }));
  fireEvent.click(check());
  await waitFor(() => expect(screen.queryByText('Check order status')).toBeNull());
  expect(button('Cancel')).toBeDisabled();
  expect(button('Confirm')).toBeDisabled();
  expect(replace()).toBeNull();
  expect(row().queryByText('Negotiated prices')).toBeNull();
  expect(writes()).toEqual([post]);
});

it('can read a pending proposal during recovery but cannot withdraw it', async () => {
  proposals = [{
    id: 'proposal', version: 1, status: 'pending', expires_at: '2027-01-01T00:00:00Z',
    lines: [], original_lines: [], currency: 'KES', original_total: '150', total: '135',
  }];
  await start();
  fireEvent.click(button('Negotiated prices'));
  await screen.findByText('Proposal 1');
  expect(screen.queryByText('Withdraw proposal')).toBeNull();
  expect(screen.queryByText('Send price proposal')).toBeNull();
  expect(writes()).toEqual([post]);
});

it('a pending collection history read cannot open a payment panel after confirmation starts', async () => {
  const delayed = gate();
  const history = '/payments?order_id=' + a + '&page=1&size=100';
  const adapter = api.defaults.adapter as (c: InternalAxiosRequestConfig) => Promise<ReturnType<typeof ok>>;
  api.defaults.adapter = async c => {
    if (c.url !== history) return adapter(c);
    requests.push('get ' + history);
    await delayed.wait;
    return ok(c, { items: [] });
  };
  items = [order(a, 'confirmed'), order(b)];
  render(<MemoryRouter><OrderListPage /></MemoryRouter>);
  await screen.findByText('One');
  fireEvent.click(button('Record Payment'));
  await waitFor(() => expect(requests).toContain('get ' + history));
  await reload('draft');
  fireEvent.click(button('Confirm'));
  await screen.findByText(busy);
  await act(async () => delayed.release());
  expect(screen.queryByLabelText(/payment method/i)).toBeNull();
  expect(screen.queryByRole('dialog')).toBeNull();
  expect(writes()).toEqual([post]);
});
