/** Retailer payment declaration submission (DC-12R1-S3-S2B-I2B). */
import { useCallback, useEffect, useRef, useState } from 'react';
import { useNavigate, useParams } from 'react-router-dom';
import { clientOrderService } from '@/services/clientOrderService';
import { submitDeclaration } from '@/services/declarationService';
import { can, CLIENT_PERMISSIONS } from '@/utils/permissions';
import { useAuthStore } from '@/stores/authStore';
import { operationScope, ownsOperation, readPending, savePending, clearPending, retentionError } from '@/utils/pendingClientOperation';
import type { PendingOperation } from '@/utils/pendingClientOperation';

/**
 * Fixed, status-derived public copy for a declaration submission failure
 * (DC-12R1-MVP-R0-R1 / WPR-003).
 *
 * Deliberately consults ONLY the coarse HTTP status (and a no-response /
 * network signal) — never the response body, ``data.message``, ``data.code``,
 * headers, schema names, internal ids, or the raw ``Error.message``. This
 * mirrors the established ``sanitizePrintError`` contract and guarantees a
 * malicious or verbose backend payload can never reach the declaration UI.
 */
function neutralDeclarationError(err: unknown): string {
  const status = (err as { response?: { status?: number } })?.response?.status;
  if (status === 401) return 'Your session has expired. Please sign in and try again.';
  if (status === 403) return 'You are not allowed to declare payments for this order.';
  if (status === 404) return 'This order is not available for declaration.';
  if (status === 409) return 'This declaration could not be processed. Please review and try again.';
  if (status !== undefined && status >= 400 && status < 500) {
    return 'We could not process your declaration. Please check your input and try again.';
  }
  // 5xx, network, timeout, or fully unknown — uniform neutral fallback.
  return 'We could not submit your declaration right now. Please try again later.';
}

const cancelledMessage = 'This order was cancelled. If you already paid, contact your supplier. Do not pay again.';

async function checkOrder(orderId: string) {
  const { data: { data: order } } = await clientOrderService.getById(orderId);
  if (order.id !== orderId || !['CREATED', 'CONFIRMED', 'DELIVERED', 'RETURNED', 'CANCELLED'].includes(order.status)) {
    throw new Error('Order unavailable');
  }
  return {
    cancelled: order.status === 'CANCELLED',
    currency: order.currency === 'KES' || order.currency === 'UGX' ? order.currency : null,
  };
}

export default function DeclarePaymentPage() {
  const { orderId = '' } = useParams<{ orderId: string }>();
  const auth = useAuthStore();
  const scope = operationScope('declare', orderId);
  const permitted = can(auth.user, CLIENT_PERMISSIONS.PAYMENTS_DECLARE) && can(auth.user, CLIENT_PERMISSIONS.ORDERS_READ);
  return <DeclarationForm key={`${scope}:${auth.sessionGeneration}:${permitted}`} orderId={orderId} scope={scope} generation={auth.sessionGeneration} />;
}

function DeclarationForm({ orderId, scope, generation }: { orderId: string; scope: string | null; generation: number }) {
  const navigate = useNavigate();
  const [retained] = useState(() => readPending(scope, 'declare'));
  const initial = retained.value?.kind === 'declare' ? retained.value : null;
  const [pending, setPending] = useState(initial);
  const original = useRef(initial);
  const mounted = useRef(true);
  const owns = useCallback(() => mounted.current && can(useAuthStore.getState().user, CLIENT_PERMISSIONS.ORDERS_READ)
    && ownsOperation('declare', orderId, scope, generation),
    [orderId, scope, generation]);
  const [verified, setVerified] = useState<Awaited<ReturnType<typeof checkOrder>> | null>(null);
  const [unavailable, setUnavailable] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const currency = verified?.currency;
  useEffect(() => {
    mounted.current = true;
    let active = true;
    if (owns()) checkOrder(orderId).then(order => {
      if (active && owns()) setVerified(order);
    }).catch(() => { if (active && owns()) setUnavailable(true); });
    return () => { active = false; mounted.current = false; };
  }, [orderId, attempt, owns]);
  const [amount, setAmount] = useState(initial?.body.declared_amount || '');
  const [method, setMethod] = useState<'cash' | 'transfer'>(initial?.body.method || 'cash');
  const [transferRef, setTransferRef] = useState(initial?.body.transfer_reference || '');
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [rejected, setRejected] = useState(false);
  const [completed, setCompleted] = useState(false);
  // Lazy initialization: a remount with a pending operation consumes no new key.
  const [initialKey] = useState(() => initial?.key || crypto.randomUUID());
  const idempotencyKeyRef = useRef(initialKey);
  const submittingRef = useRef(false);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (submittingRef.current || completed || !owns() || retained.error || !scope) return;
    if (unavailable || !verified || (verified.cancelled && !original.current)) return;
    if (!original.current && !currency) {
      setError('The order currency must be verified before a new declaration.'); return;
    }
    if (!original.current && (!/^\d+(\.\d+)?$/.test(amount) || !/[1-9]/.test(amount))) {
      setError('Enter a positive payment amount.'); return;
    }
    if (!original.current && method === 'transfer' && !transferRef.trim()) {
      setError('Enter the transfer reference from your payment record.'); return;
    }
    const saved: Extract<PendingOperation, { kind: 'declare' }> = original.current || {
      version: 1, scope, kind: 'declare', key: idempotencyKeyRef.current,
      currency: currency === 'KES' || currency === 'UGX' ? currency : null,
      body: { declared_amount: amount, method, ...(method === 'transfer' ? { transfer_reference: transferRef.trim() } : {}) },
    };
    submittingRef.current = true; setLoading(true); setError(''); setRejected(false);
    try {
      // The order may have been replaced since the form was opened.
      const current = await checkOrder(orderId).catch(() => null);
      if (!owns()) return;
      if (!current) { setUnavailable(true); return; }
      setVerified(current);
      if (!original.current) {
        if (current.cancelled || !current.currency || current.currency !== currency) return;
        try { savePending(saved); }
        catch { setError(retentionError); return; }
        original.current = saved; setPending(saved);
      }
      // Even legacy-currency recovery must reach the existing authenticated
      // backend with the original exact body. Browser state cannot approve it.
      const response = await submitDeclaration(orderId, saved.body, saved.key);
      if (!owns()) return;
      if (typeof response?.data?.id !== 'string' || !response.data.id.trim() || response.data.order_id !== orderId) throw new Error('Unverified response');
      setCompleted(true);
      try { clearPending(saved); }
      catch { setError('Declaration submitted. Local recovery data could not be cleared; open the order to check it before declaring again.'); return; }
      original.current = null; setPending(null);
      idempotencyKeyRef.current = crypto.randomUUID();
      navigate(`/client/orders/${orderId}`);
    } catch (err: unknown) {
      if (!owns()) return;
      const status = (err as { response?: { status?: number } })?.response?.status;
      if (status === 401 || status === 403 || status === 404) {
        setUnavailable(true); return;
      }
      const data = (err as { response?: { data?: { code?: string; error?: { code?: string } } } }).response?.data;
      if (status === 409 && (data?.code ?? data?.error?.code) === 'DECLARATION_ORDER_CANCELLED') {
        setVerified({ cancelled: true, currency: currency ?? null });
        setError(cancelledMessage); return;
      }
      setError(neutralDeclarationError(err));
      // Only explicit input rejection permits a user-chosen fresh operation.
      // A conflict, access failure or lost response never silently rotates it.
      setRejected(status === 400 || status === 422);
    } finally {
      submittingRef.current = false;
      if (mounted.current) setLoading(false);
    }
  };
  const startNew = () => {
    if (!owns() || !verified || verified.cancelled || unavailable || !original.current || !rejected) return;
    try { clearPending(original.current); }
    catch { setError(retentionError); return; }
    original.current = null; setPending(null); setRejected(false); setError('');
    idempotencyKeyRef.current = crypto.randomUUID();
  };
  const retryCheck = () => {
    setVerified(null); setUnavailable(false); setAttempt(n => n + 1);
  };
  if (!owns() || unavailable) {
    return <div role="alert">Unable to verify access to this order.
      {pending && <button type="button" disabled>Recover original declaration</button>}
      {owns() && <button type="button" onClick={retryCheck}>Check order access</button>}
    </div>;
  }
  // Never paint a retained body until the scoped GET has verified this order.
  if (!verified && pending) return <p role="status">Checking order access…</p>;
  if (verified?.cancelled) {
    return <div className="p-4 space-y-4">
      <p role="alert">{cancelledMessage}</p>
      {pending && !completed && error !== cancelledMessage && (
        <form onSubmit={handleSubmit}>
          <p>Check whether your original declaration was recorded. No new declaration can be made.</p>
          <button type="submit" disabled={loading} className="btn-primary">Recover original declaration</button>
        </form>
      )}
      {error && error !== cancelledMessage && <p>Could not verify the original declaration. Contact your supplier.</p>}
      <button type="button" onClick={() => navigate(`/client/orders/${orderId}`)}>View order</button>
    </div>;
  }
  const locked = !verified || Boolean(pending) || loading || completed;
  return (
    <div className="min-h-screen bg-gray-50 p-4">
      <h1 className="text-lg font-semibold text-gray-900 mb-4">Declare Payment</h1>
      <p className="text-sm text-gray-500 mb-4 break-all">Order: {orderId}</p>
      {verified && <p className="text-sm text-gray-600 mb-4">Record money you have already paid. Your supplier must verify receipt; a declaration is not a confirmed payment.</p>}
      {pending && !completed && <p role="status" className="mb-4 text-sm text-amber-800">The original declaration is retained in this tab. Its result needs checking. Recover it below without changing the amount or submitting another copy.</p>}
      {!currency && !pending && <p className="mb-3 text-sm text-amber-800">{verified ? 'Currency unavailable. Ask your supplier to verify this order.' : 'Checking order currency…'}
        <button type="button" disabled={!verified} onClick={retryCheck} className="ml-2 underline">Retry currency check</button></p>}
      <form onSubmit={handleSubmit} className="bg-white rounded-xl shadow p-6 space-y-4">
        {(error || retained.error) && <div role="alert" className="bg-red-50 text-red-700 text-sm p-3 rounded">{error || retained.error}</div>}
        <div>
          <label htmlFor="amount" className="block text-sm font-medium text-gray-700 mb-1">Amount ({pending ? pending.currency || 'currency unverified' : currency || 'currency unverified'})</label>
          <input id="amount" type="text" inputMode="decimal" required disabled={locked} value={amount} onChange={e => setAmount(e.target.value)}
            className="w-full rounded-lg border-gray-300 shadow-sm focus:border-indigo-500 focus:ring-indigo-500" />
        </div>
        <div>
          <label htmlFor="declaration-method" className="block text-sm font-medium text-gray-700 mb-1">Method</label>
          <select id="declaration-method" disabled={locked} value={method} onChange={e => setMethod(e.target.value as 'cash' | 'transfer')}
            className="w-full rounded-lg border-gray-300 shadow-sm focus:border-indigo-500 focus:ring-indigo-500">
            <option value="cash">Cash</option><option value="transfer">Transfer</option>
          </select>
        </div>
        {method === 'transfer' && <div>
          <label htmlFor="transfer-reference" className="block text-sm font-medium text-gray-700 mb-1">Transfer Reference</label>
          <input id="transfer-reference" type="text" required={!pending} disabled={locked} maxLength={128} value={transferRef} onChange={e => setTransferRef(e.target.value)}
            aria-describedby="transfer-reference-help" className="w-full rounded-lg border-gray-300 shadow-sm focus:border-indigo-500 focus:ring-indigo-500" />
          <p id="transfer-reference-help" className="mt-1 text-xs text-gray-500">Use the reference on your bank or mobile transfer record.</p>
        </div>}
        {!completed && <button type="submit" disabled={loading || !owns() || Boolean(retained.error) || (!pending && !currency)}
          className="w-full bg-indigo-600 text-white py-2 px-4 rounded-lg hover:bg-indigo-700 disabled:opacity-50">
          {loading ? 'Submitting...' : pending ? 'Recover original declaration' : 'Submit Declaration'}
        </button>}
        {rejected && <button type="button" onClick={startNew} className="btn-secondary">Edit rejected input and start a new declaration</button>}
        {completed && <button type="button" onClick={() => navigate(`/client/orders/${orderId}`)} className="btn-primary">View order and declarations</button>}
      </form>
    </div>
  );
}
