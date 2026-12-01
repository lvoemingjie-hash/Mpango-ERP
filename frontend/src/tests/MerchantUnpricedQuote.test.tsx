import { cleanup, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, expect, it, vi } from 'vitest';
import { CreateOrderPage } from '@/pages/orders/CreateOrderPage';
import { orderService } from '@/services/orderService';
import { useAuthStore } from '@/stores/authStore';

vi.mock('@/services/orderService', () => ({
  orderService: { preview: vi.fn(), create: vi.fn() },
}));
vi.mock('@/services/retailerService', () => ({
  retailerService: { getAll: async () => ({ data: { data: { items: [{ retailer: { id: 'retailer', name: 'Customer' } }] } } }) },
}));
vi.mock('@/services/skuService', () => ({
  skuService: { getAll: async () => ({ data: { data: { items: [{ id: 'unit', sku_code: 'NO-BASE', name: 'Product', unit: 'bag', package_quantity: 1 }] } } }) },
}));
vi.mock('@/services/pricingService', () => ({
  pricingService: { getPrices: async () => ({ data: { data: { items: [] } } }) },
}));
vi.mock('@/services/inventoryService', () => ({
  inventoryService: { getStocks: async () => ({ data: { data: { items: [] } } }) },
}));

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
