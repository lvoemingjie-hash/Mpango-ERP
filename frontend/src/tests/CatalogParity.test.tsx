import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { QuoteConsent } from '@/components/pricing/QuoteConsent';
import { ProductListPage } from '@/pages/client/ProductListPage';
import { CreateOrderPage } from '@/pages/orders/CreateOrderPage';
import { clientProductService } from '@/services/clientProductService';
import { pricingService } from '@/services/pricingService';
import { useAuthStore } from '@/stores/authStore';

vi.mock('@/services/clientProductService', () => ({ clientProductService: { getAll: vi.fn() } }));
vi.mock('@/services/pricingService', () => ({ pricingService: { getPrices: vi.fn() } }));
vi.mock('@/services/retailerService', () => ({
  retailerService: { getAll: async () => ({ data: { data: { items: ['A', 'B'].map(id => ({ retailer: { id, name: id } })) } } }) },
}));
vi.mock('@/services/skuService', () => ({
  skuService: { getAll: async () => ({ data: { data: { items: [{ id: 'u', sku_code: 'BTL', name: 'Juice', unit: 'bottle', package_quantity: 1 }] } } }) },
}));

beforeEach(() => {
  useAuthStore.setState({ user: {
    id: 'm', tenant_id: 'supplier', tenant_schema: 't_supplier', full_name: 'Merchant',
    email: null, roles: [], permissions: ['orders:create', 'pricing:read', 'skus:read'],
  } });
});
afterEach(() => { cleanup(); vi.resetAllMocks(); useAuthStore.setState({ user: null }); });

it('removes superseded consent on a bottle ban without sending an order', async () => {
  const submit = vi.fn();
  const preview = vi.fn().mockResolvedValueOnce({ total: '141.00', currency: 'KES', lines: [] })
    .mockRejectedValueOnce({ response: { status: 409, data: { code: 'BOTTLE_SALE_DISABLED' } } });
  render(<QuoteConsent intent="selected" catalogOrder preview={preview} submit={submit} />);
  fireEvent.click(screen.getByText('Review server quote'));
  await screen.findByText(/Accept these prices/);
  fireEvent.click(screen.getByText('Review server quote'));
  expect(await screen.findByRole('alert')).toHaveTextContent('Bottles are not sold separately');
  expect(screen.queryByText(/Accept these prices/)).toBeNull();
  expect(submit).not.toHaveBeenCalled();
});

it.each([
  [{ code: 'DUPLICATE' }, 'A record with this identifier already exists.'],
  [{ detail: { code: 'OTHER', message: 'Item changed' } }, 'Item changed'],
])('preserves unrelated conflicts %j', async (data, message) => {
  const preview = vi.fn().mockRejectedValue({ response: { status: 409, data } });
  render(<QuoteConsent intent="selected" catalogOrder preview={preview} submit={vi.fn()} />);
  fireEvent.click(screen.getByText('Review server quote'));
  expect(await screen.findByRole('alert')).toHaveTextContent(message);
});

it('ignores an earlier customer response and never offers the banned unit', async () => {
  const refs = vi.mocked(pricingService.getPrices);
  let finish!: () => void;
  const response = (id: string, price: string | null) => ({ data: { data: { items: [{
    sku_id: 'u', sku_code: 'BTL', retailer_id: id, currency: 'KES', price, order_reference: true,
    price_source: price ? 'DERIVED_BASE_CASE' : null, unorderable_reason: price ? null : 'BOTTLE_SALE_DISABLED',
  }] } } }) as never;
  refs.mockImplementationOnce(() => new Promise(resolve => { finish = () => resolve(response('A', '10')); }))
    .mockResolvedValueOnce(response('B', null)).mockResolvedValueOnce(response('A', '10'));
  render(<MemoryRouter><CreateOrderPage /></MemoryRouter>);
  await screen.findByRole('option', { name: 'A' });
  const pick = (value: string) => {
    fireEvent.change(screen.getByLabelText('Select Customer'), { target: { value } });
    fireEvent.click(screen.getByText('Add Product'));
  };
  pick('A');
  await waitFor(() => expect(refs).toHaveBeenCalledTimes(1));
  pick('B');
  await screen.findByText(/Bottles are not sold separately/);
  await act(async () => finish());
  expect(screen.queryByText(/KES 10/)).toBeNull();
  expect(screen.getByText('Add')).toBeDisabled();
  pick('A');
  expect(await screen.findByText('From case price')).toBeVisible();
  expect(screen.getByText('Add')).toBeEnabled();
});

it('discards a late list after supplier change and permission denial', async () => {
  let finish!: () => void;
  const list = vi.mocked(clientProductService.getAll);
  list.mockImplementationOnce(() => new Promise(resolve => {
    finish = () => resolve({ data: { data: { pagination: { pages: 1 }, items: [
      { id: 'p', name: 'Earlier store', units: [], stock_level: 'LOW' },
    ] } } } as never);
  })).mockRejectedValueOnce({ response: { status: 403 } });
  render(<MemoryRouter><ProductListPage /></MemoryRouter>);
  act(() => useAuthStore.setState({ retailerPortalCode: 'OTHER' }));
  await screen.findByText(/cannot view this supplier/);
  await act(async () => finish());
  expect(screen.queryByText('Earlier store')).toBeNull();
  expect(screen.getByRole('alert')).toHaveTextContent('cannot view this supplier');
});
