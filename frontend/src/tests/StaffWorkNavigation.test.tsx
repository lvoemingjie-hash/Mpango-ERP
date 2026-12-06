import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { Sidebar } from '@/components/layout/Sidebar';
import { DashboardPage } from '@/pages/DashboardPage';
import { StockAdjustmentPage } from '@/pages/inventory/StockAdjustmentPage';
import { inventoryService } from '@/services/inventoryService';
import { orderService } from '@/services/orderService';
import { useAuthStore } from '@/stores/authStore';
import type { CurrentUserData } from '@/types/auth';

const warehouse: CurrentUserData = {
  id: 'worker', email: 'worker@example.com', full_name: 'Warehouse staff',
  tenant_id: 'tenant', tenant_schema: 't_tenant', roles: ['staff_warehouse'],
  staff_state: 'active', is_owner: false,
  permissions: ['orders:read', 'inventory:read', 'skus:read', 'inventory:adjustments:request', 'inventory:adjustments:read'],
};
const commerceReads = ['finance:read', 'payments:read', 'retailers:read', 'pricing:read'];
const commerceMenu = ['Finance', 'Payments', 'Declarations', 'Customers', 'Pricing'];

function mount(user: CurrentUserData) {
  useAuthStore.setState({ user });
  render(<MemoryRouter initialEntries={['/']}>
    <Sidebar />
    <Routes>
      <Route path="/" element={<DashboardPage />} />
      <Route path="/inventory/adjustments" element={<StockAdjustmentPage />} />
    </Routes>
  </MemoryRouter>);
}

const nav = () => within(screen.getByRole('navigation'));
const shortcuts = () => within(screen.getByRole('region', { name: 'Your work shortcuts' }));
const guide = () => within(screen.getByRole('region', { name: 'Getting started' }));

beforeEach(() => {
  vi.spyOn(orderService, 'getAll').mockResolvedValue({ data: { data: { items: [] } } } as never);
  vi.spyOn(inventoryService, 'getStocks').mockResolvedValue({ data: { data: { items: [] } } } as never);
  vi.spyOn(inventoryService, 'getAdjustmentRequests').mockResolvedValue({ items: [], can_approve: false });
});
afterEach(() => { cleanup(); vi.restoreAllMocks(); useAuthStore.setState({ user: null }); });

describe('Navigation from effective staff permissions', () => {
  it('gives warehouse staff direct request and progress links without inviting them to manage the business', async () => {
    mount(warehouse);
    for (const name of [...commerceMenu, 'Team']) expect(nav().queryByRole('link', { name })).not.toBeInTheDocument();
    for (const name of ['Sales', 'Stock', 'Products']) expect(nav().getByRole('link', { name })).toBeInTheDocument();
    expect(guide().getByRole('link', { name: /View products/ })).toBeVisible();
    expect(screen.queryByText(/add products|invite customers|review prices|review adjustments/i)).not.toBeInTheDocument();
    expect(shortcuts().queryByRole('link', { name: 'Review stock requests' })).not.toBeInTheDocument();
    expect(shortcuts().getByRole('link', { name: 'Request stock adjustment' })).toHaveAttribute('href', '/inventory/adjustments#request-stock-adjustment');
    await userEvent.click(shortcuts().getByRole('link', { name: 'View stock requests' }));
    expect(screen.getByRole('heading', { name: /^Stock requests$/ })).toHaveFocus();
    expect(await screen.findByText(/only the requests you submit/i)).toBeVisible();
  });

  it('keeps a verified Owner’s approval and Team entries discoverable alongside requesting', () => {
    mount({ ...warehouse, id: 'owner', is_owner: true, staff_state: null,
      permissions: [...warehouse.permissions, ...commerceReads, 'skus:create', 'invitations:create', 'payments:confirm_declaration'] });
    expect(nav().getByRole('link', { name: 'Team' })).toHaveAttribute('href', '/users');
    expect(shortcuts().getByRole('link', { name: 'Manage employees' })).toHaveAttribute('href', '/users');
    expect(shortcuts().getByRole('link', { name: 'Review stock requests' })).toBeVisible();
    expect(shortcuts().getByRole('link', { name: 'Request stock adjustment' })).toBeVisible();
    expect(guide().getByRole('link', { name: /Add products/ })).toBeVisible();
  });

  it('keeps read destinations and both stock actions for a non-Owner whose permissions allow them', () => {
    mount({ ...warehouse, permissions: [...warehouse.permissions, ...commerceReads, 'inventory:adjustments:approve'] });
    for (const name of commerceMenu) expect(nav().getByRole('link', { name })).toBeVisible();
    expect(nav().queryByRole('link', { name: 'Team' })).not.toBeInTheDocument();
    expect(shortcuts().getByRole('link', { name: /View payment declarations/ })).toBeVisible();
    expect(shortcuts().queryByRole('link', { name: /Verify incoming payments/ })).not.toBeInTheDocument();
    expect(shortcuts().getByRole('link', { name: 'Request stock adjustment' })).toBeVisible();
    expect(shortcuts().getByRole('link', { name: 'Review stock requests' })).toBeVisible();
  });

  it('does not infer customer reads from pricing permission or an admin label', () => {
    mount({ ...warehouse, roles: ['admin'], staff_state: null, permissions: ['orders:read', 'pricing:read'] });
    for (const name of commerceMenu) expect(nav().queryByRole('link', { name })).not.toBeInTheDocument();
    expect(guide().queryByRole('link', { name: /price/i })).not.toBeInTheDocument();
  });
});
