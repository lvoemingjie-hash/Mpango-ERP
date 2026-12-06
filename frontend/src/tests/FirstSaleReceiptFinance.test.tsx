import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { FinancePage } from '@/pages/finance/FinancePage';
import { PaymentListPage } from '@/pages/finance/PaymentListPage';
import { financeService } from '@/services/financeService';
import { paymentService } from '@/services/paymentService';

const orderId = 'c15baba0-2526-4f44-bc98-022bc817ef0b';
const receiptA = 'adb5f0bb-720c-43df-ab83-1520f664c110';
const receiptB = '0db0c7ba-acc0-4330-a830-d69dcc0fd464';
const envelope = (data: unknown) => ({ data: { data } }) as never;
const page = (items: unknown[]) => envelope({ items, pagination: { page: 1, size: 20, total: items.length, pages: 1 } });

afterEach(() => { cleanup(); vi.restoreAllMocks(); });

describe('First sale: trace each receipt from Payments', () => {
  it('links each completed payment to its own declaration and never guesses missing receipts', async () => {
    const payment = {
      order_id: orderId, retailer_id: 'branch-retailer', transaction_id: null,
      currency: 'KES', currency_status: 'KNOWN', status: 'completed', method: 'cash',
      created_at: '2026-12-06T10:00:00Z', updated_at: '2026-12-06T10:00:00Z',
    };
    vi.spyOn(paymentService, 'getAll').mockResolvedValue(page([
      { ...payment, id: 'p1', amount: 40, receipt_declaration_id: receiptA },
      { ...payment, id: 'p2', amount: 60, receipt_declaration_id: receiptB },
      { ...payment, id: 'p3', amount: 20 },
      { ...payment, id: 'p4', amount: 30, status: 'pending', receipt_declaration_id: receiptB },
    ]));
    render(<MemoryRouter><PaymentListPage /></MemoryRouter>);
    await screen.findByRole('cell', { name: 'KES 40' });
    const paymentRow = (amount: number) => screen.getByRole('row', { name: new RegExp(`KES ${amount} `) });
    expect(within(paymentRow(40)).getByRole('link', { name: 'View receipt' })).toHaveAttribute('href', `/declarations/${receiptA}/receipt`);
    expect(within(paymentRow(60)).getByRole('link', { name: 'View receipt' })).toHaveAttribute('href', `/declarations/${receiptB}/receipt`);
    expect(within(paymentRow(20)).queryByRole('link', { name: 'View receipt' })).toBeNull();
    expect(within(paymentRow(30)).queryByRole('link', { name: 'View receipt' })).toBeNull();
  });
});

describe('First sale: read the server amounts on the same Finance row', () => {
  it.each([
    { status: 'confirmed', label: 'Confirmed', classification: 'unpaid_order', balanceType: 'Non-credit balance', received: 0, due: 100 },
    { status: 'partially_paid', label: 'Partially Paid', classification: 'unpaid_order', balanceType: 'Non-credit balance', received: 40, due: 60 },
    { status: 'paid', label: 'Paid', classification: null, balanceType: '—', received: 100, due: 0 },
  ])('shows $status with a separate order status and explicit received/still due amounts', async ({ status, label, classification, balanceType, received, due }) => {
    vi.spyOn(financeService, 'getSummary').mockResolvedValue(envelope({
      currency: 'KES', outstanding_receivables: due, total_cash_received: received, total_revenue: 0,
      overdue_receivables_count: 0, generated_at: '2026-12-06T10:00:00Z',
    }));
    vi.spyOn(financeService, 'getReceivablesSummary').mockResolvedValue(envelope({
      retailer_count: 1, order_count: 1, credit_receivables: 0,
    }));
    vi.spyOn(financeService, 'getReceivablesOrders').mockResolvedValue(page([{
      order_id: orderId, retailer_id: 'branch-retailer', retailer_name: 'Retail Shop',
      status, classification, currency: 'KES', total_amount: 100, cash_paid: received,
      balance_due: due, age_days: 0,
    }]));
    render(<MemoryRouter><FinancePage /></MemoryRouter>);
    const row = await screen.findByRole('row', { name: /c15baba0/ });
    const headings = screen.getAllByRole('columnheader');
    const valueFor = (name: string) => within(row).getAllByRole('cell')[headings.indexOf(screen.getByRole('columnheader', { name }))];
    expect(valueFor('Balance type')).toHaveTextContent(balanceType);
    expect(valueFor('Order status')).toHaveTextContent(label);
    expect(valueFor('Received')).toHaveTextContent(`KES ${received}`);
    expect(valueFor('Still due')).toHaveTextContent(`KES ${due}`);
    expect(within(row).queryByText('Unpaid', { exact: true })).toBeNull();
  });
});
