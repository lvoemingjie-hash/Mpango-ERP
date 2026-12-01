import { cleanup, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { CreateOrderPage } from '@/pages/orders/CreateOrderPage';
import { inventoryService } from '@/services/inventoryService';
import { skuService } from '@/services/skuService';
import { orderService } from '@/services/orderService';
import { useAuthStore } from '@/stores/authStore';

vi.mock('@/services/orderService', () => ({
  orderService: { preview: vi.fn(), create: vi.fn() },
}));
vi.mock('@/services/retailerService', () => ({
  retailerService: { getAll: async () => ({ data: { data: { items: [{ retailer: { id: 'retailer', name: 'Customer' } }] } } }) },
}));
vi.mock('@/services/skuService', () => ({
  skuService: { getAll: vi.fn() },
}));
vi.mock('@/services/pricingService', () => ({
  pricingService: { getPrices: async () => ({ data: { data: { items: [] } } }) },
}));
vi.mock('@/services/inventoryService', () => ({
  inventoryService: { getStocks: vi.fn() },
}));

beforeEach(() => {
  vi.mocked(skuService.getAll).mockResolvedValue({
    data: { data: { items: [{ id: 'unit', sku_code: 'NO-BASE', name: 'Product', unit: 'bag', package_quantity: 1 }] } },
  } as never);
});

afterEach(() => {
  cleanup();
  useAuthStore.setState({ user: null });
  vi.resetAllMocks();
});

it('guides a missing base price, previews without writing, and preserves real create conflicts', async () => {
  useAuthStore.setState({ user: {
    id: 'merchant', tenant_id: 'tenant', tenant_schema: 't_tenant',
    email: null, full_name: 'Merchant', roles: [], permissions: ['orders:create'],
  } });
  const preview = vi.mocked(orderService.preview);
  const create = vi.mocked(orderService.create);
  preview.mockRejectedValueOnce({
    isAxiosError: true,
    response: { status: 409, data: { code: 'BASE_PRICE_REQUIRED', message: 'Complete the base price before selling this item' } },
  }).mockRejectedValueOnce({
    isAxiosError: true,
    response: { status: 422, data: { code: 'QUOTE_DUPLICATE_LINE' } },
  }).mockResolvedValue({
    data: { data: { quote_token: 'synthetic-quote', currency: 'KES', total: '10', lines: [] } },
  } as never);
  create.mockRejectedValueOnce({
    response: { status: 409, data: { code: 'ORDER_CREATE_IDEMPOTENCY_CONFLICT', message: 'This key already committed a different accepted intent' } },
  });

  const user = userEvent.setup();
  render(<MemoryRouter><CreateOrderPage /></MemoryRouter>);
  await screen.findByRole('option', { name: 'Customer' });
  await user.selectOptions(screen.getByLabelText('Select Customer'), 'retailer');
  await user.click(screen.getByRole('button', { name: 'Add Product' }));
  await user.click(await screen.findByRole('button', { name: /^Add$/ }));
  const review = screen.getByRole('button', { name: 'Review server quote' });
  await user.click(review);
  expect(await screen.findByRole('alert')).toHaveTextContent('SKU NO-BASE is missing a base price. Open Pricing');
  expect(screen.queryByRole('button', { name: 'Accept these prices and create draft' })).not.toBeInTheDocument();
  expect(create).not.toHaveBeenCalled();

  await user.click(review);
  expect(await screen.findByRole('alert')).toHaveTextContent('The same SKU occurs more than once');
  expect(create).not.toHaveBeenCalled();

  await user.click(review);
  await screen.findByText(/Server total:/);
  expect(preview).toHaveBeenCalledTimes(3);
  expect(create).not.toHaveBeenCalled();

  await user.click(screen.getByRole('button', { name: 'Accept these prices and create draft' }));
  expect(await screen.findByRole('alert')).toHaveTextContent('This key already committed a different accepted intent');
  expect(create).toHaveBeenCalledOnce();
});

it.each([
  { permissions: ['orders:create'], stock: undefined, rejects: false, reads: 0 },
  { permissions: ['orders:create', 'inventory:read'], stock: 0, rejects: false, reads: 1 },
  { permissions: ['orders:create', 'inventory:read'], stock: undefined, rejects: true, reads: 1 },
])('keeps SKU selection available with optional inventory ($permissions, rejects=$rejects)', async ({ permissions, stock, rejects, reads }) => {
  useAuthStore.setState({ user: {
    id: 'merchant', tenant_id: 'tenant', tenant_schema: 't_tenant',
    email: null, full_name: 'Merchant', roles: [], permissions,
  } });
  const getStocks = vi.mocked(inventoryService.getStocks);
  if (rejects) getStocks.mockRejectedValue({ response: { status: 403 } });
  else getStocks.mockResolvedValue({ data: { data: { items: [{ sku_code: 'NO-BASE', quantity_on_hand: stock }] } } } as never);

  const user = userEvent.setup();
  render(<MemoryRouter><CreateOrderPage /></MemoryRouter>);
  await user.selectOptions(screen.getByLabelText('Select Customer'), await screen.findByRole('option', { name: 'Customer' }));
  await user.click(screen.getByRole('button', { name: 'Add Product' }));
  const add = await screen.findByRole('button', { name: /^Add$/ });
  expect(getStocks).toHaveBeenCalledTimes(reads);
  if (stock === undefined) expect(screen.queryByText(/in stock/i)).not.toBeInTheDocument();
  else expect(screen.getByText('0 in stock')).toBeVisible();
  await user.click(add);
  if (stock === undefined) expect(screen.queryByText(/in stock/i)).not.toBeInTheDocument();
  else expect(screen.getByText('0 in stock')).toBeVisible();
});

it('shows SKU lookup failure separately from a successful empty result', async () => {
  vi.mocked(skuService.getAll).mockRejectedValueOnce(new Error('Network unavailable'));
  const user = userEvent.setup();
  render(<MemoryRouter><CreateOrderPage /></MemoryRouter>);
  await user.selectOptions(screen.getByLabelText('Select Customer'), await screen.findByRole('option', { name: 'Customer' }));
  await user.click(screen.getByRole('button', { name: 'Add Product' }));
  expect(await screen.findByRole('alert')).toHaveTextContent('Could not load products or prices');
  expect(screen.queryByText('No products found.')).not.toBeInTheDocument();

  vi.mocked(skuService.getAll).mockResolvedValue({ data: { data: { items: [] } } } as never);
  await user.type(screen.getByPlaceholderText('Search SKUs...'), 'missing');
  expect(await screen.findByText('No products found.')).toBeVisible();
});
