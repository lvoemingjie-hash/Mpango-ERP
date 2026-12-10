import { useEffect, useState, useCallback, useRef } from 'react';
import { useAuthStore } from '@/stores/authStore';
import { dashboardService } from '@/services/dashboardService';
import { orderService } from '@/services/orderService';
import { inventoryService } from '@/services/inventoryService';
import { ORDER_STATUS_LABELS, ORDER_STATUS_COLORS } from '@/types/order';
import type { Order } from '@/types/order';
import type { StockView } from '@/types/inventory';
import { Link } from 'react-router-dom';
import { can } from '@/utils/permissions';
import { STOCK_ADJUSTMENT_SECTIONS, wholesalerNavigation } from '@/utils/wholesalerNavigation';
import type { KpiCard as KpiCardType, ChartDataPoint } from '@/services/dashboardService';

import { PageHeader } from '@/components/layout/PageHeader';
import { EmptyState } from '@/components/ui/EmptyState';
import { HomeIcon } from '@heroicons/react/24/outline';

type Section = 'summary' | 'trend' | 'orders' | 'stock';
const sectionLabels: Record<Section, string> = { summary: 'Business summary', trend: 'Sales trend', orders: 'Orders', stock: 'Stock' };

export function DashboardPage() {
  const user = useAuthStore((s) => s.user);
  const tenantCode = useAuthStore((s) => s.tenantCode);

  const sessionGeneration = useAuthStore((s) => s.sessionGeneration);
  const canReadDashboard = can(user, 'dashboards:read');
  const navigation = wholesalerNavigation(user);
  const canReadStock = navigation.stock;
  const stockRequestForm = `/inventory/adjustments#${STOCK_ADJUSTMENT_SECTIONS.request}`;
  const stockRequestList = `/inventory/adjustments#${STOCK_ADJUSTMENT_SECTIONS.list}`;
  const setupSteps = [
    navigation.products ? { to: '/skus', label: navigation.addProducts ? 'Add products and pack sizes' : 'View products' } : null,
    navigation.stock ? { to: '/inventory', label: 'Check stock' } : null,
    // The first customer comes before pricing: a customer price needs a customer.
    // The step leads to the invite page, so it names only inviting; binding is the customer's own step.
    navigation.inviteCustomers ? { to: '/retailers/invite', label: 'Invite your first customer' } : null,
    navigation.pricing ? { to: '/pricing', label: 'Set prices for your customers' } : null,
    navigation.sales ? { to: '/orders', label: 'Review orders' } : null,
  ].filter(step => step !== null);

  // Legacy data (orders table + status breakdown)
  const [orders, setOrders] = useState<Order[]>([]);

  // BI data (from S6-3 Dashboard API)
  const [kpiCards, setKpiCards] = useState<KpiCardType[]>([]);
  const [salesTrend, setSalesTrend] = useState<ChartDataPoint[]>([]);
  const [stock, setStock] = useState<{ generation: number; items: StockView[] } | null>(null);
  const currentStock = stock?.generation === sessionGeneration ? stock.items : null;
  const [status, setStatus] = useState<Record<Section, 'loading' | 'success' | 'error'>>({ summary: 'loading', trend: 'loading', orders: 'loading', stock: 'loading' });
  const [errors, setErrors] = useState<Partial<Record<Section, string>>>({});
  const attempts = useRef<Record<Section, number>>({ summary: 0, trend: 0, orders: 0, stock: 0 });
  const load = useCallback(async (section: Section) => {
    if (section === 'stock' && !canReadStock) return;
    const attempt = ++attempts.current[section];
    const current = () => attempts.current[section] === attempt;
    setStatus(s => ({ ...s, [section]: 'loading' }));
    setErrors(s => ({ ...s, [section]: undefined }));
    if (section === 'stock') setStock({ generation: sessionGeneration, items: [] });
    try {
      if (section === 'summary') {
        const response = await dashboardService.getKpiSummary();
        if (current()) setKpiCards(response.data.data.cards);
      } else if (section === 'trend') {
        const response = await dashboardService.getSalesTrend();
        if (current()) setSalesTrend(response.data.data.data);
      } else if (section === 'orders') {
        const response = await orderService.getAll(1, 50);
        if (current()) setOrders(response.data.data.items);
      } else {
        const response = await inventoryService.getStocks(1, 5);
        if (current()) setStock({ generation: sessionGeneration, items: response.data.data.items });
      }
      if (current()) setStatus(s => ({ ...s, [section]: 'success' }));
    } catch (error) {
      if (!current()) return;
      const httpStatus = (error as { response?: { status?: number } }).response?.status;
      setErrors(s => ({ ...s, [section]: httpStatus === 403
        ? 'Your role does not have access to this section. Ask your administrator if you need it.'
        : httpStatus === 401 ? 'Your session has expired. Sign in again to load this section.'
        : 'This section could not be loaded. Please retry.' }));
      setStatus(s => ({ ...s, [section]: 'error' }));
    }
  }, [canReadStock, sessionGeneration]);
  useEffect(() => {
    if (!user?.id) return;
    const sections: Section[] = ['orders'];
    if (canReadDashboard) sections.push('summary', 'trend');
    if (canReadStock) sections.push('stock');
    else setStock(null);
    if (!canReadDashboard) {
      setKpiCards([]);
      setSalesTrend([]);
    }
    void Promise.allSettled(sections.map(load));
    return () => { for (const section of Object.keys(sectionLabels) as Section[]) attempts.current[section]++; };
  }, [load, tenantCode, user?.id, canReadDashboard, canReadStock]);
  const sectionState = (section: Section) => status[section] === 'loading'
    ? <p role="status" className="text-sm text-gray-500">Loading {sectionLabels[section]}…</p>
    : errors[section] ? <div role="alert" className="my-3 rounded-md bg-amber-50 px-4 py-3 text-sm text-amber-900">
      <p>{sectionLabels[section]}: {errors[section]}</p>
      <button onClick={() => void load(section)} className="mt-2 underline">Retry {sectionLabels[section]}</button>
    </div> : null;

  // Count orders by status (for breakdown section)
  const statusCounts = orders.reduce<Record<string, number>>((acc, o) => {
    acc[o.status] = (acc[o.status] || 0) + 1;
    return acc;
  }, {});

  // Compute max for simple bar chart scale
  const trendMax = Math.max(...salesTrend.map((p) => p.value), 1);

  return (
    <div>
      <PageHeader
        title="Home"
        description={`Welcome back${user?.full_name ? `, ${user.full_name}` : ''}.${tenantCode ? ` (${tenantCode})` : ''}`}
      />

      <section aria-label="Your work shortcuts" className="my-5">
        {navigation.requestStock && <p className="mb-2 text-sm text-gray-600">Start an inbound stock request here. Stock updates after approval.</p>}
        <div className="flex flex-wrap gap-3 text-sm text-primary-700">
          {user?.is_owner === true && canReadStock && <Link to="/inventory/opening-stock" className="font-semibold underline">Record first opening stock</Link>}
          {navigation.requestStock && <Link to={stockRequestForm} className="font-semibold underline">Request stock adjustment</Link>}
          {navigation.stockRequests && <Link to={stockRequestList} className="underline">View stock requests</Link>}
          {navigation.reviewStock && <Link to={stockRequestList} className="underline">Review stock requests</Link>}
          {navigation.team && <Link to="/users" className="underline">Manage employees</Link>}
          {navigation.sales && <Link to="/orders" className="underline">Sales: review orders</Link>}
          {navigation.declarations && <Link to="/declarations" className="underline">
            {navigation.confirmDeclarations ? 'Declarations: verify incoming payments' : 'View payment declarations'}
          </Link>}
          {navigation.pricing && <Link to="/pricing" className="underline">Pricing: check product prices</Link>}
        </div>
      </section>
      {setupSteps.length > 0 && (
        <section aria-label="Getting started" className="my-5 rounded-xl border bg-white p-4">
          <h2 className="font-semibold">Getting started</h2>
          <div className="mt-3 flex flex-wrap gap-3 text-sm text-primary-700">
            {setupSteps.map(({ to, label }, index) => <Link key={to} to={to} className="underline">{index + 1}. {label}</Link>)}
          </div>
        </section>
      )}
      {canReadStock && (
        <section aria-label="Stock overview" className="mb-6 rounded-xl border border-gray-200 bg-white p-4">
          <div className="flex flex-wrap items-baseline justify-between gap-2">
            <h2 className="font-semibold">Stock overview</h2>
            <Link to="/inventory" className="text-sm text-primary-700 underline">View all stock</Link>
          </div>
          {currentStock === null
            ? <p role="status" className="text-sm text-gray-500">Loading Stock…</p>
            : sectionState('stock')}
          {currentStock !== null && status.stock === 'success' && (
            currentStock.length === 0
              ? <p className="mt-2 text-sm text-gray-600">No stock records yet.</p>
              : <table className="mt-2 w-full text-sm">
                  <thead><tr><th scope="col" className="text-left">Product / SKU</th><th scope="col" className="text-right">On hand</th></tr></thead>
                  <tbody className="divide-y divide-gray-200">
                    {currentStock.map(item => (
                      <tr key={item.sku_id}>
                        <td className="py-2 pr-3 break-words">{item.sku_name} · {item.sku_code}</td>
                        <td className="py-2 text-right tabular-nums">{item.quantity_on_hand}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
          )}
        </section>
      )}
        <div className="space-y-6">
          {/* First-use state: show guidance when there is no data at all */}
          {status.orders === 'success' && (!canReadStock || (status.stock === 'success' && currentStock?.length === 0)) &&
            (!canReadDashboard || (status.summary === 'success' && status.trend === 'success')) && orders.length === 0 && kpiCards.length === 0 && salesTrend.length === 0 && (
            <EmptyState
              icon={HomeIcon}
              title="Welcome to your dashboard"
              description="Your workspace overview will appear here when activity is available."
            />
          )}

          {/* KPI Cards */}
          {canReadDashboard && sectionState('summary')}
          <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-4">
            {canReadDashboard && status.summary === 'success' && kpiCards.map((card, i) => (
              <div key={i} className="rounded-xl border border-gray-200 bg-white p-5 shadow-sm">
                <p className="text-sm font-medium text-gray-500">{card.label}</p>
                <p className="mt-2 text-2xl font-bold text-gray-900">
                  {card.value === null
                    ? card.unavailable_reason ?? 'Unavailable'
                    : (card.currency ?? 'Currency unavailable') + ' ' + card.value.toLocaleString()}
                </p>
              </div>
            ))}
          </div>

          <div className="grid grid-cols-1 gap-6 lg:grid-cols-3">
            {/* Sales Trend Chart (Simple CSS Bar Chart) */}
            {canReadDashboard && <div className="rounded-xl border border-gray-200 bg-white p-6 shadow-sm lg:col-span-2">
              <h3 className="mb-6 text-base font-semibold text-gray-900">Sales Trend</h3>
              {sectionState('trend')}
              <div className="flex h-64 items-end gap-2">
                {status.trend === 'success' && salesTrend.map((point, i) => (
                  <div key={i} className="group relative flex-1">
                    <div
                      className="w-full rounded-t bg-primary-100 transition-all group-hover:bg-primary-600"
                      style={{ height: `${(point.value / trendMax) * 100}%` }}
                    />
                    <div className="absolute bottom-full left-1/2 mb-2 hidden -translate-x-1/2 rounded bg-gray-900 px-2 py-1 text-xs text-white group-hover:block">
                      {point.currency || 'Currency unavailable'} {point.value.toLocaleString()}
                    </div>
                  </div>
                ))}
              </div>
              <div className="mt-2 flex justify-between text-xs text-gray-400">
                {status.trend === 'success' && salesTrend.map((p, i) => (
                  <span key={i}>{p.date}</span>
                ))}
              </div>
            </div>}

            {/* Order Status Breakdown */}
            <div className="rounded-xl border border-gray-200 bg-white p-6 shadow-sm">
              <h3 className="mb-6 text-base font-semibold text-gray-900">Order Status</h3>
              {sectionState('orders')}
              <div className="space-y-4">
                {status.orders === 'success' && Object.entries(statusCounts).map(([status, count]) => (
                  <div key={status} className="flex items-center justify-between">
                    <span
                      className={`inline-flex items-center rounded-full px-2.5 py-0.5 text-xs font-medium ${ORDER_STATUS_COLORS[status as keyof typeof ORDER_STATUS_COLORS] ||
                        'bg-gray-100 text-gray-800'
                        }`}
                    >
                      {ORDER_STATUS_LABELS[status as keyof typeof ORDER_STATUS_LABELS] || status}
                    </span>
                    <span className="font-medium text-gray-900">{count}</span>
                  </div>
                ))}
                {status.orders === 'success' && orders.length === 0 && (
                  <p className="text-sm text-gray-400">No orders yet.</p>
                )}
              </div>
            </div>
          </div>

          {/* Recent Orders Table (Preview) */}
          <div className="overflow-hidden rounded-xl border border-gray-200 bg-white shadow-sm">
            <div className="border-b border-gray-200 bg-gray-50 px-6 py-4">
              <h3 className="text-base font-semibold text-gray-900">Recent Orders</h3>
            </div>
            <div className="overflow-x-auto">
              <table className="min-w-full divide-y divide-gray-200 text-sm">
                <thead className="bg-gray-50">
                  <tr>
                    <th className="px-6 py-3 text-left font-medium text-gray-500">Order ID</th>
                    <th className="px-6 py-3 text-left font-medium text-gray-500">Customer</th>
                    <th className="px-6 py-3 text-left font-medium text-gray-500">Total</th>
                    <th className="px-6 py-3 text-right font-medium text-gray-500">Status</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-gray-200">
                  {status.orders === 'success' && orders.slice(0, 5).map((o) => (
                    <tr key={o.id}>
                      <td className="px-6 py-4 font-medium text-gray-900">{o.id.slice(0, 8)}</td>
                      <td className="px-6 py-4 text-gray-500">{o.retailer_name ?? '—'}</td>
                      <td className="px-6 py-4 text-gray-500">
                        {o.currency || 'Currency unavailable'} {o.total_amount.toLocaleString()}
                      </td>
                      <td className="px-6 py-4 text-right">
                        <span
                          className={`inline-flex items-center rounded-full px-2.5 py-0.5 text-xs font-medium ${ORDER_STATUS_COLORS[o.status] || 'bg-gray-100 text-gray-800'
                            }`}
                        >
                          {ORDER_STATUS_LABELS[o.status] || o.status}
                        </span>
                      </td>
                    </tr>
                  ))}
                  {status.orders === 'success' && orders.length === 0 && (
                    <tr>
                      <td colSpan={4} className="px-6 py-8 text-center text-gray-400">
                        No orders yet.
                      </td>
                    </tr>
                  )}
                </tbody>
              </table>
            </div>
          </div>
        </div>
    </div>
  );
}
