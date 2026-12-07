import type { AxiosError } from 'axios';
import { useEffect, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { PageHeader } from '@/components/layout/PageHeader';
import { Pagination } from '@/components/ui/Pagination';
import { inventoryService } from '@/services/inventoryService';
import { useAuthStore } from '@/stores/authStore';
import type { ApiErrorResponse, PaginatedData } from '@/types/api';
import type { OpeningStockPreview, OpeningStockReceipt, StockView } from '@/types/inventory';

const refusals: Record<string, string> = {
  OPENING_STOCK_SOLO_MODE_REQUIRED: 'Direct opening stock is for Owners operating without other enabled employees. For team stock requests, configure an eligible approver other than the requester.',
  OWNER_DIRECT_DISABLED: 'Your active approval policy does not allow direct opening stock.',
  OPENING_STOCK_ALREADY_RECORDED: 'Opening stock was already recorded for this SKU. Check the inventory logs.',
  OPENING_STOCK_HISTORY_PRESENT: 'This SKU’s stock or selling unit has changed since it was created. It is no longer eligible for first opening stock.',
  OPENING_STOCK_HISTORY_UNVERIFIED: 'The first stock for this SKU cannot be verified. Opening stock was not recorded.',
  OPENING_STOCK_CONTINUITY_UNVERIFIED: 'This SKU’s opening eligibility could not be carried forward after a restart or restore.',
  SELLABLE_UNIT_NOT_FOUND: 'This SKU is no longer available in this workspace.',
  STOCK_CHANGED: 'Stock has changed. Review the current details before trying again.',
  POLICY_CHANGED: 'The approval policy has changed. Review the current details before trying again.',
  OPENING_STOCK_AUTHORITY_CHANGED: 'Employee or Owner settings changed. Review the current details before trying again.',
  OPENING_STOCK_BUSY: 'Stock or workspace settings are being updated. Try again when the other change finishes.',
  INVALID_ADJUSTMENT_QUANTITY: 'Enter a positive quantity with at most two decimal places.',
  OPENING_STOCK_REASON_REQUIRED: 'Enter a reason for this opening count.',
  IDEMPOTENCY_KEY_CONFLICT: 'This confirmation does not match the original recording. Check the inventory logs.',
};

function errorCode(error: unknown) {
  const data = (error as AxiosError<ApiErrorResponse & { code?: string; detail?: { code?: string } }>).response?.data;
  return data?.code ?? data?.error?.code ?? data?.detail?.code ?? '';
}

export function OpeningStockPage() {
  const generation = useAuthStore(s => s.sessionGeneration);
  return <OpeningStockForm key={generation} />;
}

function OpeningStockForm() {
  const [page, setPage] = useState(1);
  const [stock, setStock] = useState<PaginatedData<StockView> | null>(null);
  const [stockFailed, setStockFailed] = useState(false);
  const [loadAttempt, setLoadAttempt] = useState(0);
  const [sku, setSku] = useState('');
  const [quantity, setQuantity] = useState('');
  const [reason, setReason] = useState('');
  const [review, setReview] = useState<{ snapshot: OpeningStockPreview; reason: string; key: string } | null>(null);
  const [receipt, setReceipt] = useState<OpeningStockReceipt | null>(null);
  const [error, setError] = useState<{ code: string; message: string } | null>(null);
  const [busy, setBusy] = useState(false);
  const [uncertain, setUncertain] = useState(false);
  const reviewHeading = useRef<HTMLHeadingElement>(null);

  useEffect(() => {
    let current = true;
    void inventoryService.getStocks(page).then(res => {
      if (current) setStock(res.data.data);
    }).catch(() => { if (current) setStockFailed(true); });
    return () => { current = false; };
  }, [page, loadAttempt]);

  useEffect(() => { if (review) reviewHeading.current?.focus(); }, [review]);

  function showRefusal(err: unknown, fallback: string) {
    const code = errorCode(err);
    setError({ code, message: refusals[code] ?? fallback });
  }

  async function preview() {
    if (busy || !sku || !quantity.trim() || !reason.trim()) return;
    setBusy(true);
    setError(null);
    try {
      const snapshot = await inventoryService.previewOpening(sku, quantity.trim());
      if (snapshot.sku_id !== sku) throw new Error('Preview SKU mismatch');
      setReview({ snapshot, reason: reason.trim(), key: crypto.randomUUID() });
    } catch (err) {
      showRefusal(err, 'Could not check opening stock for this SKU. Please try again.');
    } finally { setBusy(false); }
  }

  async function post() {
    if (!review || busy) return;
    const { snapshot, reason, key } = review;
    setBusy(true);
    setError(null);
    try {
      setReceipt(await inventoryService.postOpening(snapshot.sku_id, {
        quantity: snapshot.quantity, reason, expected_stock_revision: snapshot.stock_revision,
        expected_policy_version: snapshot.policy_version, expected_authz_revision: snapshot.authz_revision,
      }, key));
      setReview(null);
    } catch (err) {
      const status = (err as AxiosError).response?.status;
      if (errorCode(err) === 'OPENING_STOCK_BUSY') {
        setError({ code: 'OPENING_STOCK_BUSY', message: 'Another change is in progress. Retry this same confirmation.' });
      } else if (status && [400, 401, 403, 404, 409, 422].includes(status)) {
        setReview(null);
        setUncertain(false);
        showRefusal(err, 'Opening stock was refused. Check the current details.');
      } else {
        setUncertain(true);
        setError({ code: '', message: 'Could not confirm the result. Retry this same confirmation or check the inventory logs.' });
      }
    } finally { setBusy(false); }
  }

  return <main className="mx-auto max-w-3xl space-y-4">
    <Link to="/" className="text-sm text-primary-700 underline">Back to Home</Link>
    <PageHeader title="Owner opening stock" description="Record the first stock count for an eligible new SKU." />

    {error && <div role="alert" className="space-y-2 rounded bg-amber-50 p-3 text-amber-900">
      <p>{error.message}</p>
      {['OPENING_STOCK_SOLO_MODE_REQUIRED', 'OWNER_DIRECT_DISABLED'].includes(error.code) &&
        <Link to="/settings/stock-approval" className="inline-block underline">Stock approval settings</Link>}
      {['OPENING_STOCK_ALREADY_RECORDED', 'IDEMPOTENCY_KEY_CONFLICT'].includes(error.code) &&
        <Link to="/inventory/logs" className="inline-block underline">View inventory logs</Link>}
    </div>}

    {receipt ? <section className="space-y-3 rounded-xl border bg-white p-4">
      <p role="status" className="font-semibold">Opening stock recorded: {receipt.sku_code} · {receipt.quantity_before} → {receipt.quantity_after} {receipt.unit} at posting.</p>
      <p>No independent review. The reason is saved in the inventory logs.</p>
      <Link to="/inventory/logs" className="text-primary-700 underline">View inventory logs</Link>
    </section> : review ? <section className="space-y-4 rounded-xl border bg-white p-4" aria-labelledby="opening-confirmation">
      <h2 id="opening-confirmation" ref={reviewHeading} tabIndex={-1} className="text-lg font-semibold">Confirm opening stock</h2>
      <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-2 text-sm">
        <dt>SKU</dt><dd className="break-words font-medium">{review.snapshot.sku_code}</dd>
        <dt>Selling unit</dt><dd>{review.snapshot.unit} (pack of {review.snapshot.package_quantity})</dd>
        <dt>Increase</dt><dd>+{review.snapshot.quantity}</dd>
        <dt>On hand</dt><dd>{review.snapshot.quantity_on_hand} → {review.snapshot.quantity_after}</dd>
        <dt>Reason</dt><dd className="break-words">{review.reason}</dd>
      </dl>
      <p className="rounded bg-amber-50 p-3 text-sm text-amber-900">No one else is reviewing this. You are recording it directly, and your business is responsible for its accuracy.</p>
      <div className="flex flex-wrap gap-3">
        <button className="btn-primary" disabled={busy} onClick={() => void post()}>
          {busy ? 'Recording…' : uncertain ? 'Retry same confirmation' : 'Record opening stock'}
        </button>
        {uncertain ? <Link to="/inventory/logs" className="self-center text-primary-700 underline">View inventory logs</Link> :
          <button className="btn-secondary" disabled={busy} onClick={() => setReview(null)}>Edit details</button>}
      </div>
    </section> : <section className="space-y-4 rounded-xl border bg-white p-4">
      {stockFailed ? <div role="alert">Could not load stock. <button type="button" className="text-primary-700 underline"
        onClick={() => { setStockFailed(false); setLoadAttempt(n => n + 1); }}>Retry</button></div> :
        !stock ? <p role="status">Loading stock…</p> : stock.items.length === 0 ?
          <p>No SKUs on this page. <Link to="/skus" className="text-primary-700 underline">View products and pack sizes</Link></p> :
          <form className="space-y-4" onSubmit={e => { e.preventDefault(); void preview(); }}>
            <label className="block">SKU<select className="input-field mt-1 block w-full" disabled={busy} required value={sku}
              onChange={e => { setSku(e.target.value); setError(null); }}>
              <option value="">Select a SKU</option>
              {stock.items.map(item => <option key={item.sku_id} value={item.sku_id}>{item.sku_name} · {item.sku_code}</option>)}
            </select></label>
            <label className="block">Quantity to add<input className="input-field mt-1 block w-full" disabled={busy} required
              inputMode="decimal" maxLength={64} value={quantity} onChange={e => setQuantity(e.target.value)} /></label>
            <label className="block">Reason<textarea className="input-field mt-1 block w-full" disabled={busy} required
              maxLength={1000} value={reason} onChange={e => setReason(e.target.value)} /></label>
            <button className="btn-primary" disabled={busy || !sku || !quantity.trim() || !reason.trim()}>
              {busy ? 'Checking…' : 'Review opening stock'}
            </button>
          </form>}
      {stock && !busy && <Pagination page={page} totalPages={stock.pagination.pages} onPageChange={next => {
        setStock(null); setSku(''); setError(null); setPage(next);
      }} />}
    </section>}
  </main>;
}
