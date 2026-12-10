import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { AxiosError } from 'axios';
import { DashboardPage } from '@/pages/DashboardPage';
import { RetailerPricingPage } from '@/pages/pricing/RetailerPricingPage';
import { StaffPage } from '@/pages/staff/StaffPage';
import { dashboardService } from '@/services/dashboardService';
import { inventoryService } from '@/services/inventoryService';
import { orderService } from '@/services/orderService';
import { retailerService } from '@/services/retailerService';
import { useAuthStore } from '@/stores/authStore';
import type { CurrentUserData } from '@/types/auth';
import type { StaffMember } from '@/types/staff';

// Every session, employee and response below is synthetic and belongs to this file only.
const mocks = vi.hoisted(() => ({ list: vi.fn(), create: vi.fn(), edit: vi.fn(), invite: vi.fn() }));
vi.mock('@/services/staffService', () => ({ staffService: mocks }));
vi.mock('@/services/dashboardService', () => ({ dashboardService: { getKpiSummary: vi.fn(), getSalesTrend: vi.fn() } }));
vi.mock('@/services/orderService', () => ({ orderService: { getAll: vi.fn() } }));
vi.mock('@/services/inventoryService', () => ({ inventoryService: { getStocks: vi.fn() } }));
vi.mock('@/services/retailerService', () => ({ retailerService: { getAll: vi.fn() } }));

const stockWork = ['skus:read', 'inventory:read', 'orders:read', 'orders:ship',
  'inventory:adjustments:request', 'inventory:adjustments:read'];
const commerceReads = ['retailers:read', 'pricing:read', 'finance:read', 'payments:read'];
const owner: CurrentUserData = {
  id: 'syn-owner-01', email: 'owner@synthetic.example', full_name: 'Synthetic Owner',
  tenant_id: 'syn-tenant', tenant_schema: 't_syn', roles: ['admin'], is_owner: true, staff_state: null,
  permissions: [...stockWork, 'skus:create', ...commerceReads, 'pricing:write', 'invitations:create',
    'orders:create', 'dashboards:read'],
};
// Exactly the permissions a warehouse job starts with.
const warehouseKeeper: CurrentUserData = {
  id: 'syn-keeper-01', email: 'keeper@synthetic.example', full_name: 'Synthetic Keeper',
  tenant_id: 'syn-tenant', tenant_schema: 't_syn', roles: ['staff_warehouse'], is_owner: false,
  staff_state: 'active', permissions: [...stockWork],
};
// Exactly the permissions a sales job starts with: reads customers, cannot invite.
const salesClerk: CurrentUserData = {
  id: 'syn-sales-01', email: 'sales@synthetic.example', full_name: 'Synthetic Sales',
  tenant_id: 'syn-tenant', tenant_schema: 't_syn', roles: ['staff_sales'], is_owner: false,
  staff_state: 'active', permissions: ['skus:read', ...commerceReads.slice(0, 2), 'orders:read', 'orders:create'],
};

// What the backend stores right after "Create pending employee": the membership row is inserted
// without a state, so credential_state='pending', employment_state='invited', version=1.
const justCreated: StaffMember = {
  id: 'syn-emp-01', email: 'abena@synthetic.example', full_name: 'Abena Mensah', template_key: 'warehouse',
  credential_state: 'pending', employment_state: 'invited', version: 1, is_active: false,
};
// After an accepted send the backend writes the same 'invited' state again; only the version moves.
const requestAccepted: StaffMember = {
  ...justCreated, id: 'syn-emp-02', email: 'kwame@synthetic.example', full_name: 'Kwame Boateng', version: 2,
};
const activated: StaffMember = {
  ...justCreated, id: 'syn-emp-03', email: 'akosua@synthetic.example', full_name: 'Akosua Frimpong',
  template_key: 'sales', credential_state: 'ready', employment_state: 'active', version: 3, is_active: true,
};

const envelope = (data: unknown) => ({ data: { data } } as never);
const noCustomers = () => envelope({ items: [], pagination: { pages: 1, total: 0 } });
const staffList = (items: StaffMember[]) => ({ items, owner_id: 'syn-owner-01', authz_revision: 1 });
const refusal = (status: number, data: unknown) =>
  Object.assign(new AxiosError('Request refused'), { response: { status, data } });
const signIn = (user: CurrentUserData) => useAuthStore.setState({ user });

function mountPricing() {
  return render(<MemoryRouter initialEntries={['/pricing']}><Routes>
    <Route path="/pricing" element={<RetailerPricingPage />} />
    <Route path="/retailers/invite" element={<h1>Invite destination</h1>} />
    <Route path="/retailers" element={<h1>Customers destination</h1>} />
  </Routes></MemoryRouter>);
}
const employeeCard = (name: string) =>
  screen.getByRole('heading', { name }).closest('article') as HTMLElement;
async function sendInvitation(password: string) {
  await userEvent.click(screen.getByRole('button', { name: 'Send invitation' }));
  await userEvent.type(screen.getByLabelText('Your current Owner password'), password);
  await userEvent.click(screen.getByRole('button', { name: 'Confirm email invitation' }));
}

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(orderService.getAll).mockResolvedValue(envelope({ items: [] }));
  vi.mocked(inventoryService.getStocks).mockResolvedValue(envelope({ items: [] }));
  vi.mocked(dashboardService.getKpiSummary).mockResolvedValue(envelope({ cards: [], currency: 'KES' }));
  vi.mocked(dashboardService.getSalesTrend).mockResolvedValue(envelope({ data: [], currency: 'KES' }));
  vi.mocked(retailerService.getAll).mockResolvedValue(noCustomers());
  mocks.list.mockResolvedValue(staffList([justCreated]));
  mocks.create.mockResolvedValue(justCreated);
  mocks.edit.mockResolvedValue(justCreated);
  mocks.invite.mockResolvedValue({ action: 'invitation_sent', member: requestAccepted });
});
afterEach(() => { cleanup(); useAuthStore.setState({ user: null }); });

describe('Home guide for a business that has no customers yet', () => {
  it('sends the Owner to the first customer before pricing and keeps the opening-stock entry', async () => {
    signIn(owner);
    render(<MemoryRouter><DashboardPage /></MemoryRouter>);
    const links = within(await screen.findByRole('region', { name: 'Getting started' })).getAllByRole('link');
    const labels = links.map(link => link.textContent ?? '');
    const step = (pattern: RegExp) => {
      const index = labels.findIndex(label => pattern.test(label));
      if (index < 0) throw new Error(`No guide step matching ${pattern}; the guide reads: ${labels.join(' | ')}`);
      return { index, link: links[index] };
    };
    const firstCustomer = step(/first customer/i);
    const pricing = step(/price/i);
    expect(firstCustomer.index).toBeLessThan(pricing.index);
    expect(firstCustomer.link).toHaveAttribute('href', '/retailers/invite');
    // The step names what clicking it does. Binding is the customer's own action, not an Owner's.
    expect(labels[firstCustomer.index]).toMatch(/^\d+\. Invite your first customer$/);
    expect(labels.some(label => /bind/i.test(label))).toBe(false);
    expect(pricing.link).toHaveAttribute('href', '/pricing');
    const shortcuts = within(screen.getByRole('region', { name: 'Your work shortcuts' }));
    expect(shortcuts.getByRole('link', { name: 'Record first opening stock' }))
      .toHaveAttribute('href', '/inventory/opening-stock');
  });

  it('gives a warehouse keeper no customer or pricing task and no Owner-only entry', async () => {
    signIn(warehouseKeeper);
    render(<MemoryRouter><DashboardPage /></MemoryRouter>);
    const guide = within(await screen.findByRole('region', { name: 'Getting started' }));
    expect(guide.getByRole('link', { name: /Check stock/ })).toBeVisible();
    expect(guide.queryByRole('link', { name: /customer|invite|price/i })).not.toBeInTheDocument();
    expect(screen.queryByRole('link', { name: /opening stock|employees/i })).not.toBeInTheDocument();
  });
});

describe('Pricing page when the business has no customers', () => {
  it('tells the Owner what to do first and offers the entries the Owner may use', async () => {
    signIn(owner);
    mountPricing();
    // The first status is the "select a customer" hint; wait for the empty state to replace it.
    await waitFor(() => expect(screen.getByRole('status'))
      .toHaveTextContent('No customers yet. Invite your first customer, then come back to pricing.'));
    // There is no "add a customer" entry for an Owner, so the page must not promise one.
    expect(screen.getByRole('status')).not.toHaveTextContent(/\badd\b/i);
    expect(screen.queryByText(/select a customer above/i)).not.toBeInTheDocument();
    const entries = screen.getByRole('navigation', { name: 'Ways to get your first customer' });
    expect(within(entries).getByRole('link', { name: 'Invite a customer' })).toHaveAttribute('href', '/retailers/invite');
    expect(within(entries).getByRole('link', { name: 'Customers' })).toHaveAttribute('href', '/retailers');
    await userEvent.click(within(entries).getByRole('link', { name: 'Invite a customer' }));
    expect(await screen.findByRole('heading', { name: 'Invite destination' })).toBeVisible();
  });

  it('gives a warehouse keeper neither the invite entry nor a customer entry', async () => {
    signIn(warehouseKeeper);
    mountPricing();
    await waitFor(() => expect(screen.getByRole('combobox', { name: 'Customer' })).toBeEnabled());
    expect(screen.queryByRole('link')).not.toBeInTheDocument();
  });

  it('points a sales employee to the Owner instead of an entry that employee cannot use', async () => {
    signIn(salesClerk);
    mountPricing();
    await waitFor(() => expect(screen.getByRole('status'))
      .toHaveTextContent('Ask your business owner to invite the first customer, then come back to pricing.'));
    expect(screen.getByRole('status')).not.toHaveTextContent(/\badd\b/i);
    const entries = within(screen.getByRole('navigation', { name: 'Ways to get your first customer' }));
    expect(entries.queryByRole('link', { name: /invite/i })).not.toBeInTheDocument();
    expect(entries.getByRole('link', { name: 'Customers' })).toHaveAttribute('href', '/retailers');
  });
});

describe('Employee list: was the invitation sent?', () => {
  it('shows a just-created employee as Pending activation, never as Invited', async () => {
    signIn(owner);
    render(<MemoryRouter><StaffPage /></MemoryRouter>);
    await screen.findByText('Abena Mensah');
    const card = employeeCard('Abena Mensah');
    expect(card).toHaveTextContent('Pending activation');
    expect(card).not.toHaveTextContent(/invited/i);
    expect(mocks.invite).not.toHaveBeenCalled();
  });

  it('says right after creating an employee that no invitation has been sent yet', async () => {
    signIn(owner);
    mocks.list.mockResolvedValueOnce(staffList([]));
    render(<MemoryRouter><StaffPage /></MemoryRouter>);
    await userEvent.type(screen.getByLabelText('Full name'), 'Abena Mensah');
    await userEvent.type(screen.getByLabelText('Employee email'), 'abena@synthetic.example');
    await userEvent.click(screen.getByRole('button', { name: 'Create pending employee' }));
    const feedback = await screen.findByRole('status');
    expect(feedback).toHaveTextContent('No invitation has been sent yet');
    expect(feedback).not.toHaveTextContent(/request accepted|invitation sent/i);
    const card = employeeCard('Abena Mensah');
    expect(card).toHaveTextContent('Pending activation');
    expect(card).not.toHaveTextContent(/invited/i);
  });

  it('says the request was accepted only once the send returns, and never claims delivery', async () => {
    signIn(owner);
    render(<MemoryRouter><StaffPage /></MemoryRouter>);
    await screen.findByText('Abena Mensah');
    expect(screen.queryByRole('status')).not.toBeInTheDocument();
    await sendInvitation('synthetic-owner-proof');
    expect(mocks.invite).toHaveBeenCalledWith(justCreated, 'synthetic-owner-proof');
    const feedback = await screen.findByRole('status');
    expect(feedback).toHaveTextContent('Invitation request accepted');
    expect(feedback).toHaveTextContent('Inbox delivery is not confirmed');
    expect(feedback).not.toHaveTextContent('could not be confirmed');
    expect(feedback).not.toHaveTextContent(/delivered/i);
    // The list still cannot tell an accepted request from "not sent yet".
    expect(employeeCard('Abena Mensah')).toHaveTextContent('Pending activation');
  });

  it('keeps a failed send apart from an accepted one and lets the Owner retry', async () => {
    signIn(owner);
    render(<MemoryRouter><StaffPage /></MemoryRouter>);
    await screen.findByText('Abena Mensah');
    mocks.invite.mockRejectedValueOnce(refusal(500, { code: 'INTERNAL_SERVER_ERROR' }));
    await sendInvitation('synthetic-owner-proof');
    const failed = await screen.findByRole('status');
    expect(failed).toHaveTextContent('Invitation could not be confirmed');
    expect(failed).not.toHaveTextContent(/request accepted|invitation sent|no invitation has been sent/i);
    expect(employeeCard('Abena Mensah')).toHaveTextContent('Pending activation');
    mocks.invite.mockResolvedValueOnce({ action: 'invitation_sent', member: requestAccepted });
    await sendInvitation('synthetic-owner-proof-again');
    await waitFor(() => expect(screen.getByRole('status')).toHaveTextContent('Invitation request accepted'));
    expect(screen.getAllByRole('status')).toHaveLength(1);
    expect(screen.getByRole('status')).not.toHaveTextContent('could not be confirmed');
    expect(screen.queryByRole('button', { name: 'Confirm email invitation' })).not.toBeInTheDocument();
  });

  it('leaves an activated employee showing the activated status', async () => {
    signIn(owner);
    mocks.list.mockResolvedValue(staffList([activated]));
    render(<MemoryRouter><StaffPage /></MemoryRouter>);
    await screen.findByText('Akosua Frimpong');
    const card = employeeCard('Akosua Frimpong');
    expect(within(card).getByText(/Identity verified/).textContent).toMatch(/^active\b/);
    expect(card).not.toHaveTextContent('Pending activation');
  });
});
