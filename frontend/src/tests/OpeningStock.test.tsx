import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { beforeEach, expect, it, vi } from 'vitest';
import { OpeningStockPage } from '@/pages/inventory/OpeningStockPage';

const service = vi.hoisted(() => ({ getStocks: vi.fn(), previewOpening: vi.fn(), postOpening: vi.fn(), submitAdjustment: vi.fn() }));
vi.mock('@/services/inventoryService', () => ({ inventoryService: service }));

beforeEach(() => {
  vi.resetAllMocks();
  service.getStocks.mockResolvedValue({ data: { data: {
    items: [{ sku_id: 's1', sku_code: 'MILK-BOX', sku_name: 'Milk' }], pagination: { pages: 1 },
  } } });
  service.previewOpening.mockResolvedValue({
    sku_id: 's1', sku_code: 'MILK-BOX', unit: 'box', package_quantity: '12.000', quantity: '5.00',
    quantity_on_hand: '0.00', quantity_after: '5.00', stock_revision: 1, policy_version: 2, authz_revision: 4,
  });
});

async function reviewOpening() {
  render(<MemoryRouter><OpeningStockPage /></MemoryRouter>);
  const user = userEvent.setup();
  await screen.findByRole('option', { name: 'Milk · MILK-BOX' });
  await user.selectOptions(screen.getByLabelText('SKU'), 's1');
  await user.type(screen.getByLabelText('Quantity to add'), '5');
  expect(screen.getByRole('button', { name: 'Review opening stock' })).toBeDisabled();
  await user.type(screen.getByLabelText('Reason'), 'First physical count');
  await user.click(screen.getByRole('button', { name: 'Review opening stock' }));
  return user;
}

it('shows the exact SKU, unit and before/after with the no-review warning before any posting', async () => {
  service.postOpening.mockResolvedValue({ sku_code: 'MILK-BOX', quantity_before: '0.00', quantity_after: '5.00', unit: 'box' });
  const user = await reviewOpening();
  expect(await screen.findByRole('heading', { name: 'Confirm opening stock' })).toHaveFocus();
  expect(screen.getByText(/No one else is reviewing this/)).toBeVisible();
  for (const value of ['MILK-BOX', 'box (pack of 12.000)', '+5.00', '0.00 → 5.00', 'First physical count']) {
    expect(screen.getByText(value, { exact: true })).toBeVisible();
  }
  expect(service.postOpening).not.toHaveBeenCalled();
  await user.click(screen.getByRole('button', { name: 'Record opening stock' }));
  expect(await screen.findByRole('status')).toHaveTextContent('Opening stock recorded');
  expect(service.postOpening).toHaveBeenCalledWith('s1', {
    quantity: '5.00', reason: 'First physical count', expected_stock_revision: 1, expected_policy_version: 2, expected_authz_revision: 4,
  }, expect.any(String));
  expect(service.submitAdjustment).not.toHaveBeenCalled();
});

it('guides a team to approval settings and never offers a direct fallback', async () => {
  service.previewOpening.mockRejectedValue({ response: { status: 403, data: { code: 'OPENING_STOCK_SOLO_MODE_REQUIRED' } } });
  await reviewOpening();
  expect(await screen.findByRole('alert')).toHaveTextContent(/configure an eligible approver/i);
  expect(screen.getByRole('link', { name: 'Stock approval settings' })).toHaveAttribute('href', '/settings/stock-approval');
  expect(screen.queryByRole('button', { name: 'Record opening stock' })).not.toBeInTheDocument();
  expect(service.postOpening).not.toHaveBeenCalled();
  expect(service.submitAdjustment).not.toHaveBeenCalled();
});

it('retains the same confirmation and key when the posting outcome is unknown', async () => {
  service.postOpening.mockRejectedValue(new Error('Connection dropped'));
  const user = await reviewOpening();
  await user.click(await screen.findByRole('button', { name: 'Record opening stock' }));
  expect(await screen.findByRole('alert')).toHaveTextContent(/could not confirm/i);
  expect(screen.queryByRole('button', { name: 'Edit details' })).not.toBeInTheDocument();
  await user.click(screen.getByRole('button', { name: 'Retry same confirmation' }));
  await waitFor(() => expect(service.postOpening).toHaveBeenCalledTimes(2));
  expect(service.postOpening.mock.calls[1]).toEqual(service.postOpening.mock.calls[0]);
});
