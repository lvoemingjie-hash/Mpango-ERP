import { useEffect, useRef, useState, useCallback } from 'react';
import { isAxiosError, isCancel } from 'axios';
import { useNavigate, useSearchParams, Link } from 'react-router-dom';
import { formatMoney } from '@/utils/printFormat';
import { orderService } from '@/services/orderService';
import type { PayOrderData } from '@/services/orderService';
import { financeService } from '@/services/financeService';
import { useAuthStore } from '@/stores/authStore';
import { useToastStore } from '@/stores/toastStore';
import { PageHeader } from '@/components/layout/PageHeader';
import { PaymentRecordModal } from '@/components/ui/PaymentRecordModal';
import { paymentService } from '@/services/paymentService';
import type { Order, OrderStatus } from '@/types/order';
import {
  ALLOWED_TRANSITIONS,
} from '@/types/order';
import { EmptyState } from '@/components/ui/EmptyState';
import { StatusBadge } from '@/components/ui/StatusBadge';
import { TableSkeleton } from '@/components/skeletons/TableSkeleton';
import { ClipboardDocumentListIcon } from '@heroicons/react/24/outline';
import { PrinterIcon } from '@heroicons/react/24/outline';
import type { PaymentData } from '@/services/paymentService';
import { OrderNegotiationPanel } from '@/components/orders/OrderNegotiationPanel';
import { PackSplitModal } from '@/components/orders/PackSplitModal';
import { Modal } from '@/components/ui/Modal';
import { CsvExportButton } from '@/components/ui/CsvExportButton';

function buildFinanceCollectionReturnPath(returnPath: string, orderId: string): string {
  const [path, query = ''] = returnPath.split('?');
  const params = new URLSearchParams(query);
  params.set('collection', 'recorded');
  params.set('collectedOrder', orderId);
  const search = params.toString();
  return search ? `${path}?${search}` : path;
}

export function calculatePaymentModalState(order: Order, payments: PaymentData[]) {
  const creditTotal = payments
    .filter((payment) => payment.method === 'credit')
    .reduce((sum, payment) => sum + Number(payment.amount), 0);
  const collectionTotal = payments
    .filter((payment) => payment.method === 'cash' || payment.method === 'transfer')
    .reduce((sum, payment) => sum + Number(payment.amount), 0);

  if (creditTotal > 0) {
    return {
      remainingAmount: Math.max(creditTotal - collectionTotal, 0),
      allowCreditSale: false,
    };
  }

  return {
    remainingAmount: Math.max(Number(order.total_amount) - collectionTotal, 0),
    allowCreditSale: collectionTotal === 0 && order.status !== 'paid',
  };
}

export function isOrderListPaymentActionVisible(status: OrderStatus) {
  return status !== 'paid'
    && (ALLOWED_TRANSITIONS[status]?.includes('paid') || status === 'partially_paid');
}

export function paymentModalBindings(order: Order, remaining: number | null) {
  return {
    orderId: order.id,
    orderTotal: Number(order.total_amount),
    remainingAmount: remaining ?? Number(order.total_amount),
    currency: order.currency ?? null,
  };
}

export function buildPaymentSuccessMessage(
  resp: { payment_id?: string | null; payment_amount?: string | number | null; payment_method?: string | null; status: string },
  currency: string | null | undefined,
  orderId: string,
): string {
  if (resp.payment_id) {
    return `${formatMoney(Number(resp.payment_amount), currency)} via ${resp.payment_method}. Order ${orderId.slice(0, 8)}... -> ${resp.status}.`;
  }
  return `Order ${orderId.slice(0, 8)}... marked as ${resp.status}.`;
}

type Confirmation = 'sending' | 'busy' | 'unknown' | 'checking' | 'unavailable';

export function OrderListPage() {
  const generation = useAuthStore(s => s.sessionGeneration);
  return <SessionOrders key={generation} generation={generation} />;
}

function SessionOrders({ generation }: { generation: number }) {
  const current = () => generation === useAuthStore.getState().sessionGeneration;
  // Keep a distinct marker even after resolution. A callback from an earlier
  // render must not reopen a write panel after this order has been checked.
  const [confirmation, setConfirmation] = useState<Record<string, { phase?: Confirmation }>>({});
  const latest = useRef(confirmation);
  const unresolved = Object.entries(confirmation).filter(([, entry]) => entry.phase);
  const isCurrentOrder = (id: string) => current() && latest.current[id] === confirmation[id];
  const canRead = () => useAuthStore.getState().user?.permissions.includes('orders:read');
  const canWrite = (id: string) => isCurrentOrder(id) && canRead() && !confirmation[id]?.phase;
  const inFlight = useRef(new Set<string>());
  const listing = useRef<Map<string, Order | null> | null>(null);
  const focusNotice = useRef<string | null>(null);
  const focusOrder = useRef<string | null>(null);

  const user = useAuthStore((s) => s.user);
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const handledCollectIdRef = useRef<string | null>(null);
  const collectReturnPathRef = useRef<string | null>(null);
  const [orders, setOrders] = useState<Order[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [actionLoading, setActionLoading] = useState<string | null>(null);

  // Phase 5: payment modal state
  const [payModalOrder, setPayModalOrder] = useState<Order | null>(null);
  const [fulfillment, setFulfillment] = useState<{ id: string; generation: number } | null>(null);
  const [picking, setPicking] = useState<{ id: string; generation: number } | null>(null);
  const fulfillmentInFlight = useRef(false);
  const [negotiating, setNegotiating] = useState<Order | null>(null);

  // H3: Payment actions require payments:create (matching backend POST /orders/{id}/pay).
  // Draft replacement/negotiation retain orders:update; each state action has its own capability.
  // Role-name shortcuts are NOT used as authorization truth; the backend permission
  // set is the sole source of truth (admin works because it is granted payments:create).
  const hasUpdatePermission = user?.permissions.includes('orders:update') ?? false;
  const hasConfirmPermission = user?.permissions.includes('orders:confirm') ?? false;
  const hasShipPermission = user?.permissions.includes('orders:ship') ?? false;
  const hasCancelPermission = user?.permissions.includes('orders:cancel') ?? false;
  const hasReturnPermission = user?.permissions.includes('orders:return') ?? false;
  const hasCreatePermission = user?.permissions.includes('orders:create') ?? false;
  const hasPayPermission = user?.permissions.includes('payments:create') ?? false;
  const hasNegotiationPermission = hasUpdatePermission && Boolean(user?.permissions.includes('pricing:write'));

  const load = useCallback(async () => {
    // Preserve any newer per-order checks while this page of results is in flight.
    const checked = new Map<string, Order | null>();
    listing.current = checked;
    setLoading(true);
    setError(null);
    try {
      const res = await orderService.getAll(1, 50);
      if (listing.current !== checked) return;
      const rows = res.data.data.items.filter(row => !checked.has(row.id));
      for (const order of checked.values()) if (order) rows.unshift(order);
      setOrders(rows);
    } catch (error) {
      if (listing.current !== checked) return;
      if (isAxiosError(error) && error.response?.status === 403) {
        setError('Your role cannot view sales. Ask the Owner if you need access.');
      } else if (isAxiosError(error) && !error.response && error.code === 'ERR_NETWORK') {
        setError('Could not reach the server. Check your connection and retry.');
      } else {
        setError('Could not load orders. Retry, or contact support if the problem persists.');
      }
    } finally {
      if (listing.current === checked) {
        listing.current = null;
        setLoading(false);
      }
    }
  }, []);

  useEffect(() => { load(); }, [load]);

  const updateConfirmation = (id: string, phase?: Confirmation) => {
    latest.current = { ...latest.current, [id]: { phase } };
    setConfirmation(latest.current);
    // Invalidate same-order dialogs, including one opened before the POST.
    setNegotiating(panel => panel?.id === id ? null : panel);
    setPicking(panel => panel?.id === id ? null : panel);
    setFulfillment(panel => panel?.id === id ? null : panel);
    setPayModalOrder(panel => panel?.id === id ? null : panel);
  };

  const handleConfirm = async (id: string) => {
    if (!canWrite(id) || !useAuthStore.getState().user?.permissions.includes('orders:confirm') ||
        inFlight.current.has(id)) return;
    inFlight.current.add(id);
    updateConfirmation(id, 'sending');
    try {
      await orderService.confirm(id);
      if (!current()) return;
      updateConfirmation(id);
      useToastStore.getState().addToast({
        type: 'success',
        title: 'Order Confirmed',
        message: `Order ${id.slice(0, 8)}... has been confirmed.`,
      });
      await load();
    } catch (error) {
      if (!current()) return;
      const response = isAxiosError(error) ? error.response : undefined;
      if (isCancel(error) || (response && response.status < 500)) {
        updateConfirmation(id);
      } else {
        const busy = response?.status === 503 && response.data?.code === 'ORDER_CONFIRMATION_BUSY';
        focusNotice.current = id;
        updateConfirmation(id, busy ? 'busy' : 'unknown');
      }
    } finally {
      inFlight.current.delete(id);
    }
  };

  const checkStatus = async (id: string) => {
    if (!isCurrentOrder(id) || !user || !canRead() || !confirmation[id]?.phase || inFlight.current.has(id)) return;
    inFlight.current.add(id);
    updateConfirmation(id, 'checking');
    try {
      const { data } = await orderService.getById(id, 'check-confirmation');
      if (!current()) return;
      const order = data.data;
      if (!data.success || order?.id !== id || !user.tenant_id || order.wholesaler_id !== user.tenant_id ||
          !Object.prototype.hasOwnProperty.call(ALLOWED_TRANSITIONS, order.status) ||
          !useAuthStore.getState().user?.permissions.includes('orders:read')) {
        throw new Error('Order unavailable');
      }
      // The original order can have moved beyond the first 50 rows.
      listing.current?.set(id, order);
      focusOrder.current = id;
      setOrders(rows => [order, ...rows.filter(row => row.id !== id)]);
      updateConfirmation(id);
    } catch {
      if (!current()) return;
      listing.current?.set(id, null);
      setOrders(rows => rows.filter(row => row.id !== id));
      updateConfirmation(id, 'unavailable');
    } finally {
      inFlight.current.delete(id);
    }
  };

  const handleCancel = async (id: string) => {
    if (!canWrite(id) || !useAuthStore.getState().user?.permissions.includes('orders:cancel')) return;
    if (!window.confirm(`Are you sure you want to cancel Order #${id.slice(0, 8)}? This cannot be undone.`)) return;

    setActionLoading(id);
    try {
      await orderService.cancel(id);
      useToastStore.getState().addToast({
        type: 'success',
        title: 'Order Cancelled',
        message: `Order #${id.slice(0, 8)} has been cancelled.`,
      });
      await load();
    } catch {
      // Error toast handled by global interceptor
    } finally {
      setActionLoading(null);
    }
  };

  // Phase 5: structured payment recording via modal
  const handlePaySubmit = async (data: PayOrderData, idempotencyKey: string) => {
    if (!payModalOrder || !canWrite(payModalOrder.id) ||
        !useAuthStore.getState().user?.permissions.includes('payments:create')) return;
    const orderId = payModalOrder.id;
    setActionLoading(orderId);
    try {
      const res = await orderService.pay(orderId, data, idempotencyKey);
      const resp = res.data.data;
      useToastStore.getState().addToast({
        type: 'success',
        title: 'Payment Recorded',
        message: buildPaymentSuccessMessage(resp, payModalOrder.currency, orderId),
      });
      setPayModalOrder(null);
      const returnPath = collectReturnPathRef.current;
      collectReturnPathRef.current = null;
      if (returnPath) {
        navigate(buildFinanceCollectionReturnPath(returnPath, orderId));
      } else {
        await load();
      }
    } catch {
      // Error toast handled by global interceptor -- leave modal open so user can retry
    } finally {
      setActionLoading(null);
    }
  };

  const handleFulfill = async () => {
    const session = useAuthStore.getState();
    if (!fulfillment || !canWrite(fulfillment.id) || fulfillmentInFlight.current || actionLoading ||
        fulfillment.generation !== session.sessionGeneration ||
        !session.user?.permissions.includes('orders:ship')) return;
    const { id } = fulfillment;
    fulfillmentInFlight.current = true;
    setFulfillment(null);
    setActionLoading(id);
    try {
      await orderService.fulfill(id);
      useToastStore.getState().addToast({
        type: 'success',
        title: 'Order Fulfilled',
        message: `Order ${id.slice(0, 8)}... fulfilled. Inventory deducted.`,
      });
      await load();
    } catch {
      // Error toast handled by global interceptor
    } finally {
      fulfillmentInFlight.current = false;
      setActionLoading(null);
    }
  };

  const handleReturn = async (id: string) => {
    if (!canWrite(id) || !useAuthStore.getState().user?.permissions.includes('orders:return')) return;
    if (!window.confirm('Are you sure you want to process a full return for this order? This will reverse ledger entries.')) return;
    setActionLoading(id);
    try {
      await orderService.returnOrder(id);
      useToastStore.getState().addToast({
        type: 'success',
        title: 'Order Returned',
        message: `Order ${id.slice(0, 8)}... has been returned. Refund entries posted.`,
      });
      await load();
    } catch {
      // Error toast handled by global interceptor
    } finally {
      setActionLoading(null);
    }
  };

  const canConfirm = (status: OrderStatus) =>
    ALLOWED_TRANSITIONS[status]?.includes('confirmed');

  const canCancelOrder = (status: OrderStatus) =>
    ALLOWED_TRANSITIONS[status]?.includes('cancelled');

  /** Phase 5: can record settlement, or collect exposure on paid credit orders. */
  const canPay = (status: OrderStatus) =>
    ALLOWED_TRANSITIONS[status]?.includes('paid') || status === 'partially_paid' || status === 'paid';

  const canFulfill = (status: OrderStatus) =>
    ALLOWED_TRANSITIONS[status]?.includes('fulfilled');

  const canReturn = (status: OrderStatus) =>
    ALLOWED_TRANSITIONS[status]?.includes('returned');

  const [payRemaining, setPayRemaining] = useState<number | null>(null);
  const [payAllowCreditSale, setPayAllowCreditSale] = useState(false);

  const handleOpenPayModal = useCallback(async (order: Order) => {
    const marker = confirmation[order.id];
    const owns = () => generation === useAuthStore.getState().sessionGeneration &&
      !marker?.phase && latest.current[order.id] === marker &&
      useAuthStore.getState().user?.permissions.includes('payments:create');
    if (!owns()) return;
    // Fetch prior payments to compute true remaining settlement/exposure.
    try {
      const res = await paymentService.getByOrder(order.id);
      if (!owns()) return;
      const items = res.data.data.items;
      const modalState = calculatePaymentModalState(order, items);
      if (modalState.remainingAmount <= 0) {
        useToastStore.getState().addToast({
          type: 'error',
          title: 'Nothing to Collect',
          message: `Order ${order.id.slice(0, 8)}... has no remaining balance.`,
        });
        return;
      }
      setPayRemaining(modalState.remainingAmount);
      setPayAllowCreditSale(modalState.allowCreditSale);
      setPayModalOrder(order);
    } catch {
      if (!owns()) return;
      useToastStore.getState().addToast({
        type: 'error',
        title: 'Payment History Unavailable',
        message: 'Could not verify the remaining balance. Retry before recording payment.',
      });
    }
  }, [confirmation, generation]);

  useEffect(() => {
    const collectOrderId = searchParams.get('collect');
    const returnTo = searchParams.get('returnTo');
    if (!collectOrderId || loading || payModalOrder || handledCollectIdRef.current === collectOrderId) return;

    // Consume the param exactly once before opening the existing payment flow.
    handledCollectIdRef.current = collectOrderId;
    if (latest.current[collectOrderId]?.phase) {
      setSearchParams({}, { replace: true });
      return;
    }

    if (returnTo === 'finance') {
      const ALLOWED_TABS = ['all', 'credit_receivable', 'unpaid_order'] as const;
      const rawTab = searchParams.get('financeTab');
      const rawPage = searchParams.get('financePage');
      const financeTab = rawTab && (ALLOWED_TABS as readonly string[]).includes(rawTab) ? rawTab : null;
      const financePage = rawPage && Number.isInteger(Number(rawPage)) && Number(rawPage) > 0 ? Number(rawPage) : null;
      const params = new URLSearchParams();
      if (financeTab && financeTab !== 'all') params.set('tab', financeTab);
      if (financePage && financePage !== 1) params.set('page', String(financePage));
      collectReturnPathRef.current = params.toString() ? `/finance?${params.toString()}` : '/finance';
    } else {
      collectReturnPathRef.current = null;
    }

    setSearchParams({}, { replace: true });

    // Fast path: order already in loaded rows
    const order = orders.find((o) => o.id === collectOrderId);
    if (order) {
      if (hasPayPermission && canPay(order.status)) {
        void handleOpenPayModal(order);
      } else {
        useToastStore.getState().addToast({
          type: 'error',
          title: 'Cannot Record Payment',
          message: !hasPayPermission
            ? 'You do not have permission to record payments.'
            : `Order ${collectOrderId.slice(0, 8)}... is not payable (status: ${order.status}).`,
        });
      }
      return;
    }

    // Fallback: fetch the specific order when it is outside the current page.
    const generation = useAuthStore.getState().sessionGeneration;
    const marker = latest.current[collectOrderId];
    const owns = () => generation === useAuthStore.getState().sessionGeneration &&
      latest.current[collectOrderId] === marker;
    (async () => {
      try {
        const res = await orderService.getById(collectOrderId);
        if (!owns()) return;
        const fetched = res.data.data;
        if (fetched.id !== collectOrderId) return;
        if (hasPayPermission && canPay(fetched.status)) {
          void handleOpenPayModal(fetched);
        } else {
          useToastStore.getState().addToast({
            type: 'error',
            title: 'Cannot Record Payment',
            message: !hasPayPermission
              ? 'You do not have permission to record payments.'
              : `Order ${collectOrderId.slice(0, 8)}... is not payable (status: ${fetched.status}).`,
          });
        }
      } catch {
        if (!owns()) return;
        useToastStore.getState().addToast({
          type: 'error',
          title: 'Order Not Found',
          message: `Could not load order ${collectOrderId.slice(0, 8)}... for collection.`,
        });
      }
    })();
  }, [searchParams, loading, payModalOrder, orders, hasPayPermission, setSearchParams, handleOpenPayModal]);

  const canInvoice = (status: OrderStatus) => {
    const noInvoice: OrderStatus[] = ['draft', 'cancelled', 'voided'];
    return !noInvoice.includes(status);
  };

  const handleDownloadInvoice = async (orderId: string) => {
    try {
      const res = await financeService.getInvoice(orderId);
      const invoice = res.data.data;
      const blob = new Blob([JSON.stringify(invoice, null, 2)], { type: 'application/json' });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = `${invoice.invoice_number}.json`;
      a.click();
      URL.revokeObjectURL(url);
      useToastStore.getState().addToast({
        type: 'success',
        title: 'Invoice Downloaded',
        message: `Downloaded ${invoice.invoice_number}`,
      });
    } catch {
      // Error toast handled by global interceptor
    }
  };

  if (Object.keys(confirmation).length && !user?.permissions.includes('orders:read')) {
    return <p role="alert">Your role cannot view sales. Ask the Owner if you need access.</p>;
  }

  return (
    <div>
      <PageHeader
        title="Sales"
        description={loading ? 'Loading orders...' : `${orders.length} order${orders.length !== 1 ? 's' : ''} found`}
        action={
          <div className="flex flex-wrap items-center gap-3">
            <CsvExportButton kind="orders" />
            <button onClick={load} disabled={loading} className="btn-secondary text-sm">
              Refresh
            </button>
            <button
              onClick={() => navigate('/orders/new')}
              className="btn-primary text-sm"
              disabled={!hasCreatePermission}
              title={!hasCreatePermission ? "Permission Denied" : undefined}
            >
              Create Order
            </button>
          </div>
        }
      />

      {unresolved.map(([id, { phase }]) => phase !== 'sending' && (
        <section key={id} aria-label={`Confirmation for order ${id}`}
          tabIndex={-1}
          ref={node => {
            if (node && focusNotice.current === id) {
              focusNotice.current = null;
              node.focus();
            }
          }}
          className="mt-4 flex flex-wrap items-center justify-between gap-3 rounded-lg border border-amber-300 bg-amber-50 p-4 text-sm text-amber-950">
          <div className="min-w-0" role="status">
            <p className="break-all font-medium">Order #{id}</p>
            <p className="mt-1">
              {phase === 'busy' && 'Confirmation is busy. Check this order’s status before trying again.'}
              {phase === 'unknown' && 'We couldn’t verify the result. Check this order’s status.'}
              {phase === 'checking' && 'Checking this order’s status…'}
              {phase === 'unavailable' && 'We couldn’t check this order. Check your access and try again.'}
            </p>
          </div>
          <button type="button" className="btn-secondary text-sm"
            disabled={phase === 'checking' || !user?.permissions.includes('orders:read')}
            onClick={() => void checkStatus(id)}>Check order status</button>
        </section>
      ))}

      {loading && <TableSkeleton />}
      {error && (
        <div className="mt-6 flex items-center gap-3 rounded-md bg-red-50 px-4 py-3 text-sm text-red-700">
          <span>{error}</span>
          <button
            onClick={load}
            disabled={loading}
            className="inline-flex items-center gap-1 rounded-md bg-red-100 px-2 py-1 text-xs font-medium text-red-800 hover:bg-red-200"
          >
            Retry
          </button>
        </div>
      )}

      {!loading && !error && orders.length === 0 && !unresolved.length && (
        <EmptyState
          icon={ClipboardDocumentListIcon}
          title="Ready to make your first sale?"
          description="Create an order to get started. Add products and customers first, then come back here to record sales."

        />
      )}

      {!loading && !error && orders.length > 0 && (
        <div className="mt-6">
          <p id="sales-scroll-help" className="mb-2 text-sm text-gray-600 lg:sr-only">
            Scroll across the table to see each order’s total and actions.
          </p>
          <div role="region" aria-label="Sales orders" aria-describedby="sales-scroll-help" tabIndex={0}
            className="overflow-x-auto rounded-lg border border-gray-200 bg-white focus-visible:outline focus-visible:outline-2 focus-visible:outline-primary-600">
          <table className="min-w-full divide-y divide-gray-200">
            <thead className="bg-gray-50">
              <tr>
                <th scope="col" className="px-6 py-3 text-left text-xs font-medium uppercase tracking-wider text-gray-500">
                  Order ID
                </th>
                <th scope="col" className="px-6 py-3 text-left text-xs font-medium uppercase tracking-wider text-gray-500">
                  Status
                </th>
                <th scope="col" className="px-6 py-3 text-left text-xs font-medium uppercase tracking-wider text-gray-500">
                  Customer
                </th>
                <th scope="col" className="px-6 py-3 text-left text-xs font-medium uppercase tracking-wider text-gray-500">
                  Date
                </th>
                <th scope="col" className="px-6 py-3 text-left text-xs font-medium uppercase tracking-wider text-gray-500">
                  Total
                </th>
                <th scope="col" className="px-6 py-3 text-right text-xs font-medium uppercase tracking-wider text-gray-500">
                  Actions
                </th>
              </tr>
            </thead>
            <tbody className="divide-y divide-gray-200">
              {orders.map((o) => (
                <tr key={o.id} className="hover:bg-gray-50">
                  <th scope="row" tabIndex={-1} ref={node => {
                    if (node && focusOrder.current === o.id) {
                      focusOrder.current = null;
                      node.focus();
                    }
                  }} className="whitespace-nowrap px-3 py-4 text-left text-sm font-medium text-gray-900 sm:px-6">
                    {o.id.slice(0, 8)}
                  </th>
                  <td className="whitespace-nowrap px-6 py-4">
                    {confirmation[o.id]?.phase && confirmation[o.id].phase !== 'sending'
                      ? <span className="text-amber-800">Check status</span>
                      : <StatusBadge status={o.status} />}
                  </td>
                  <td className="min-w-28 max-w-56 break-words px-3 py-4 text-sm text-gray-700 sm:px-6">
                    {o.retailer_name ?? 'Customer not available'}
                  </td>
                  <td className="whitespace-nowrap px-6 py-4 text-sm text-gray-500">
                    {new Date(o.created_at).toLocaleDateString()}
                  </td>
                  <td className="whitespace-nowrap px-6 py-4 text-sm text-gray-500">
                    {formatMoney(o.total_amount, o.currency)}
                    {user?.permissions.includes('finance:read') && ['confirmed', 'partially_paid'].includes(o.status) && (
                      <Link className="block text-primary-700 underline" to="/finance">
                        Find #{o.id.slice(0, 8)} in Finance receivables
                      </Link>
                    )}
                  </td>
                  <td className="whitespace-nowrap px-6 py-4 text-right text-sm font-medium">
                    <div className="flex justify-end gap-2">
                      {hasNegotiationPermission && <button className="text-amber-700" onClick={async () => {
                        try {
                          const { data } = await orderService.getById(o.id);
                          if (user?.tenant_id && isCurrentOrder(o.id) && canRead() && data.data?.id === o.id &&
                              data.data.wholesaler_id === user.tenant_id) setNegotiating(data.data);
                        } catch { /* Global interceptor reports read failures. */ }
                      }}>Negotiated prices</button>}
                      {!confirmation[o.id]?.phase && o.status === 'draft' && hasCreatePermission && hasUpdatePermission && <Link
                        className="text-amber-700" to={`/orders/create?replace=${o.id}&retailer=${o.retailer_id}`}>
                        Review quote / replace draft
                      </Link>}
                      {canConfirm(o.status) && (
                        <button
                          onClick={() => handleConfirm(o.id)}
                          disabled={!!actionLoading || !hasConfirmPermission || !!confirmation[o.id]?.phase}
                          title={!hasConfirmPermission ? "Permission Denied" : undefined}
                          className="text-blue-600 hover:text-blue-900 disabled:opacity-50 disabled:cursor-not-allowed"
                        >
                          Confirm
                        </button>
                      )}
                      {isOrderListPaymentActionVisible(o.status) && (
                        <button
                          onClick={() => handleOpenPayModal(o)}
                          disabled={!hasPayPermission || !!confirmation[o.id]?.phase}
                          title={!hasPayPermission ? "Permission Denied" : "Record Payment"}
                          className="text-green-600 hover:text-green-900 disabled:opacity-50 disabled:cursor-not-allowed"
                        >
                          Record Payment
                        </button>
                      )}
                      {hasShipPermission && ['draft', 'confirmed', 'partially_paid'].includes(o.status) &&
                        <span className="text-sm text-gray-500">Fulfillment is available once the order is marked Paid.</span>}
                      {hasShipPermission && ['confirmed', 'partially_paid', 'paid'].includes(o.status) && (
                        <button type="button" className="text-primary-700"
                          disabled={!!confirmation[o.id]?.phase}
                          onClick={() => canWrite(o.id) && setPicking({ id: o.id, generation })}>
                          Pick sealed cases
                        </button>
                      )}
                      {canFulfill(o.status) && !hasShipPermission &&
                        <span className="text-sm text-gray-500">Ask someone with fulfillment access to ship this order.</span>}
                      {canFulfill(o.status) && (
                        <button
                          onClick={() => canWrite(o.id) && setFulfillment({ id: o.id, generation })}
                          disabled={!!actionLoading || !hasShipPermission || !!confirmation[o.id]?.phase}
                          title={!hasShipPermission ? 'Your role cannot fulfill orders' : undefined}
                          className="text-emerald-600 hover:text-emerald-900 disabled:opacity-50 disabled:cursor-not-allowed"
                        >
                          Fulfill
                        </button>
                      )}
                      {canCancelOrder(o.status) && (
                        <button
                          onClick={() => handleCancel(o.id)}
                          disabled={!!actionLoading || !hasCancelPermission || !!confirmation[o.id]?.phase}
                          title={!hasCancelPermission ? "Permission Denied" : undefined}
                          className="text-red-600 hover:text-red-900 disabled:opacity-50 disabled:cursor-not-allowed"
                        >
                          Cancel
                        </button>
                      )}
                      {canReturn(o.status) && (
                        <button
                          onClick={() => handleReturn(o.id)}
                          disabled={!!actionLoading || !hasReturnPermission || !!confirmation[o.id]?.phase}
                          title={!hasReturnPermission ? "Permission Denied" : undefined}
                          className="text-amber-600 hover:text-amber-900 disabled:opacity-50 disabled:cursor-not-allowed"
                        >
                          Return
                        </button>
                      )}
                      {canInvoice(o.status) && (
                        <button
                          onClick={() => handleDownloadInvoice(o.id)}
                          className="text-gray-600 hover:text-gray-900"
                          title="Download Invoice"
                        >
                          Invoice
                        </button>
                      )}
                      {/* DC-12R1-S3-S2B-I2C-I2: printable order (Contract A, cashier). */}
                      <Link
                        to={`/orders/${o.id}/print`}
                        className="inline-flex items-center gap-1 text-gray-600 hover:text-gray-900"
                        title="Print order"
                      >
                        <PrinterIcon className="h-4 w-4" />
                        Print
                      </Link>
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          </div>
        </div>
      )}

      {picking && !confirmation[picking.id]?.phase && picking.generation === useAuthStore.getState().sessionGeneration && hasShipPermission && (
        <PackSplitModal key={picking.id} orderId={picking.id} onClose={() => setPicking(null)} />
      )}
      {fulfillment && !confirmation[fulfillment.id]?.phase && <Modal open onClose={() => setFulfillment(null)} title="Fulfill order">
        <p>Fulfilling order #{fulfillment.id.slice(0, 8)} deducts its items from inventory.</p>
        <div className="mt-4 flex justify-end gap-2">
          <button type="button" className="btn-secondary" onClick={() => setFulfillment(null)}>Keep order unchanged</button>
          <button type="button" className="btn-primary" disabled={!hasShipPermission || Boolean(actionLoading)}
            onClick={() => void handleFulfill()}>Confirm fulfillment</button>
        </div>
      </Modal>}
      {/* Phase 5: Payment recording modal */}
      {negotiating && hasNegotiationPermission && <Modal open onClose={() => setNegotiating(null)} title={`Negotiated prices - ${negotiating.id.slice(0, 8)}`}>
        <OrderNegotiationPanel key={negotiating.id} orderId={negotiating.id} items={negotiating.items} currency={negotiating.currency} draft={!confirmation[negotiating.id]?.phase && negotiating.status === 'draft'} />
      </Modal>}
      {payModalOrder && !confirmation[payModalOrder.id]?.phase && (
        <PaymentRecordModal
          open={!!payModalOrder}
          onClose={() => {
            setPayModalOrder(null);
            setPayAllowCreditSale(false);
          }}
          onSubmit={handlePaySubmit}
          {...paymentModalBindings(payModalOrder, payRemaining)}
          allowCreditSale={payAllowCreditSale}
          loading={actionLoading === payModalOrder.id}
        />
      )}
    </div>
  );
}
