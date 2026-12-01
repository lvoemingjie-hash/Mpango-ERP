import { act, cleanup, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, expect, it } from 'vitest';
import { api } from '@/services/api';
import { CreateOrderPage } from '@/pages/orders/CreateOrderPage';
import { BasePriceDialog } from '@/components/pricing/BasePriceDialog';
import { useAuthStore } from '@/stores/authStore';
import { useToastStore } from '@/stores/toastStore';

const adapter = api.defaults.adapter;
const sku = { id: 'exact-unit', sku_code: 'EXACT', name: 'Selected product', unit: 'bag', package_quantity: 1,
  base_price: null, pricing_revision: 2, is_active: true };

function authorize(edit = true) {
  useAuthStore.setState({ user: {
    id: 'merchant', tenant_id: 'tenant', tenant_schema: 't_tenant', email: null, full_name: 'Merchant', roles: [],
    permissions: ['orders:create', 'skus:read', ...(edit ? ['pricing:write'] : [])],
  } });
}

afterEach(() => {
  cleanup();
  api.defaults.adapter = adapter;
  useAuthStore.setState({ user: null });
  useToastStore.setState({ toasts: [] });
});

it('opens pricing for the selected SKU and preserves customer, quantity and notes through a fresh quote', async () => {
  authorize();
  let saved = false;
  const quotes: unknown[] = [];
  const writes: unknown[] = [];
  api.defaults.adapter = async config => {
    const envelope = (data: unknown) => ({ status: 200, statusText: 'OK', headers: {}, config, data: { success: true, data } });
    switch (config.url?.split('?')[0]) {
      case '/retailers':
        return envelope({ items: [{ retailer: { id: 'customer-one', name: 'Customer One' } },
          { retailer: { id: 'other-customer', name: 'Other customer' } }] });
      case '/skus': return envelope({ items: [sku] });
      case '/pricing/prices': return envelope({ items: [] });
      case '/inventory/stocks': return envelope({ items: [] });
      case '/skus/EXACT': return envelope(sku);
      case '/pricing/base-prices/exact-unit':
        expect(config.method).toBe('put');
        writes.push(JSON.parse(config.data));
        saved = true;
        return envelope({ sku_id: sku.id });
      case '/orders/quote':
        quotes.push(JSON.parse(config.data));
        if (!saved) throw Object.assign(new Error('Request failed with status code 409'), {
          isAxiosError: true, config, response: { status: 409, data: { code: 'BASE_PRICE_REQUIRED' } },
        });
        return envelope({ currency: 'KES', total: '20', quote_token: 'synthetic-quote', lines: [] });
      default: throw new Error('Unexpected endpoint: ' + config.url);
    }
  };

  const user = userEvent.setup();
  render(<MemoryRouter><CreateOrderPage /></MemoryRouter>);
  await screen.findByRole('option', { name: 'Customer One' });
  await user.selectOptions(screen.getByLabelText('Select Customer'), 'customer-one');
  await user.click(screen.getByRole('button', { name: 'Add Product' }));
  await user.click(await screen.findByRole('button', { name: /^Add$/ }));
  await user.click(screen.getByRole('button', { name: /^\+$/ }));
  await user.type(screen.getByLabelText('Order Notes'), 'Keep this note');
  const review = () => screen.getByRole('button', { name: 'Review server quote' });
  await user.click(review());
  expect(await screen.findByRole('alert')).toHaveTextContent('SKU EXACT is missing a base price');
  await user.click(screen.getByRole('button', { name: 'Open Pricing for EXACT' }));
  const editor = await screen.findByRole('dialog', { name: 'Pricing' });
  expect(editor).toHaveTextContent('Customer One');
  const input = screen.getByLabelText('Base price');
  await waitFor(() => expect(input).toBeEnabled());
  await user.type(input, '10');
  await user.click(screen.getByRole('button', { name: 'Save base price and return' }));
  await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
  expect(screen.getByLabelText('Select Customer')).toHaveValue('customer-one');
  expect(screen.getByLabelText('Order Notes')).toHaveValue('Keep this note');
  expect(quotes).toHaveLength(1);
  await user.click(review());
  await screen.findByText(/Server total:/);
  expect(quotes).toEqual(Array(2).fill({ retailer_id: 'customer-one', items: [
    { sellable_unit_id: 'exact-unit', sku_code: 'EXACT', quantity: 2 },
  ] }));
  expect(writes).toEqual([{ price: '10', expected_revision: 2 }]);
  expect(useToastStore.getState().toasts).toHaveLength(0);
  act(() => authorize(false));
  expect(screen.queryByRole('button', { name: 'Open Pricing for EXACT' })).not.toBeInTheDocument();
});

it.each([
  [409, 'PRICE_VERSION_CONFLICT', /Reload the current price/],
  [409, 'ANOTHER_CONFLICT', /conflicts with the current SKU data/],
  [403, 'PERMISSION_DENIED', /Your role cannot perform/],
  [null, 'ERR_NETWORK', /Check your connection/],
  [500, 'INTERNAL_SERVER_ERROR', /Could not confirm the price save/],
] as const)('shows one distinct pricing error for %s / %s', async (status, code, expected) => {
  authorize();
  api.defaults.adapter = async config => {
    if (config.url === '/auth/me') return { status: 200, statusText: 'OK', headers: {}, config,
      data: { data: useAuthStore.getState().user } };
    if (config.method === 'get') return { status: 200, statusText: 'OK', headers: {}, config, data: { data: sku } };
    throw Object.assign(new Error(`Request failed with status code ${status}`), {
      isAxiosError: true, config, code, response: status === null ? undefined : { status, data: { code } },
    });
  };
  const user = userEvent.setup();
  render(<BasePriceDialog skuId={sku.id} skuCode={sku.sku_code} customerName="Customer One"
    generation={useAuthStore.getState().sessionGeneration} onClose={() => {}} onSaved={() => { throw new Error('Unexpected save'); }} />);
  const input = screen.getByLabelText('Base price');
  await waitFor(() => expect(input).toBeEnabled());
  await user.type(input, '10');
  await user.click(screen.getByRole('button', { name: 'Save base price and return' }));
  expect(await screen.findByRole('alert')).toHaveTextContent(expected);
  expect(screen.getAllByRole('alert')).toHaveLength(1);
  expect(useToastStore.getState().toasts).toHaveLength(0);
});


it('rejects a lookup that returns a different SKU identity without enabling a save', async () => {
  authorize();
  const methods: string[] = [];
  api.defaults.adapter = async config => {
    methods.push(config.method ?? '');
    return { status: 200, statusText: 'OK', headers: {}, config,
      data: { data: { ...sku, id: 'different-unit' } } };
  };
  render(<BasePriceDialog skuId={sku.id} skuCode={sku.sku_code} customerName="Customer One"
    generation={useAuthStore.getState().sessionGeneration} onClose={() => {}} onSaved={() => {}} />);
  expect(await screen.findByRole('alert')).toHaveTextContent('Could not verify the selected SKU');
  expect(screen.getByRole('button', { name: 'Save base price and return' })).toBeDisabled();
  expect(methods).toEqual(['get']);
});
