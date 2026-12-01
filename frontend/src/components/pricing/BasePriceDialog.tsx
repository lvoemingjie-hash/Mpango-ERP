import { useEffect, useRef, useState } from 'react';
import { isAxiosError } from 'axios';
import { Modal } from '@/components/ui/Modal';
import { pricingService } from '@/services/pricingService';
import { skuService } from '@/services/skuService';
import { useAuthStore } from '@/stores/authStore';

interface Props {
  skuId: string;
  skuCode: string;
  customerName: string;
  generation: number;
  onClose: () => void;
  onSaved: () => void;
}

export function basePriceErrorMessage(error: unknown, saving: boolean): string {
  if (isAxiosError(error)) {
    const { status, data } = error.response ?? {};
    if (status === 409 && data?.code === 'PRICE_VERSION_CONFLICT') {
      return 'Another change updated this SKU price. Reload the current price before saving again.';
    }
    if (status === 409) return 'The price change conflicts with the current SKU data. Reload before retrying.';
    if (status === 403) return 'Your role cannot perform this pricing action. Ask the Owner if you need access.';
    if (status === 401) return 'Your session expired. Sign in again before editing prices.';
    if (status === 404) return 'This SKU is no longer available.';
    if (status === 400 || status === 422) return 'Enter a valid positive base price for this SKU.';
    if (!error.response && error.code === 'ERR_NETWORK') {
      return 'Could not reach the server. Check your connection and reload the price before retrying.';
    }
  }
  return saving ? 'Could not confirm the price save. Reload the current price before retrying.'
    : 'Could not load the current price. Retry, or contact support if the problem persists.';
}

export function BasePriceDialog({ skuId, skuCode, customerName, generation, onClose, onSaved }: Props) {
  const [revision, setRevision] = useState<number | null>(null);
  const [value, setValue] = useState('');
  const [error, setError] = useState('');
  const [reload, setReload] = useState(0);
  const [busy, setBusy] = useState(false);
  const saving = useRef(false);
  const mounted = useRef(false);

  useEffect(() => {
    let current = true;
    mounted.current = true;
    setRevision(null);
    setError('');
    void skuService.getByCode(skuCode, { localPricingFeedback: true }).then(({ data }) => {
      if (!current || useAuthStore.getState().sessionGeneration !== generation) return;
      const sku = data.data;
      if (sku.id !== skuId || sku.sku_code !== skuCode || !sku.is_active ||
          typeof sku.pricing_revision !== 'number' || !Number.isSafeInteger(sku.pricing_revision) ||
          sku.pricing_revision < 0) {
        setError('Could not verify the selected SKU. Return to the quote and select the item again.');
        return;
      }
      setRevision(sku.pricing_revision);
      setValue(sku.base_price == null ? '' : String(sku.base_price));
    }).catch(failure => {
      if (current && useAuthStore.getState().sessionGeneration === generation) setError(basePriceErrorMessage(failure, false));
    });
    return () => { current = false; mounted.current = false; };
  }, [skuCode, skuId, generation, reload]);

  async function save() {
    if (saving.current || revision === null || useAuthStore.getState().sessionGeneration !== generation) return;
    saving.current = true;
    setBusy(true);
    setError('');
    try {
      const response = await pricingService.setBasePrice(skuId, value, revision, { localPricingFeedback: true });
      if (response.data?.success !== true || response.data.data?.sku_id !== skuId) {
        throw new Error('PRICE_SAVE_IDENTITY_UNVERIFIED');
      }
      if (mounted.current && useAuthStore.getState().sessionGeneration === generation) onSaved();
    } catch (failure) {
      if (mounted.current && useAuthStore.getState().sessionGeneration === generation) {
        setRevision(null);
        setError(basePriceErrorMessage(failure, true));
      }
    } finally {
      saving.current = false;
      if (mounted.current) setBusy(false);
    }
  }

  const close = () => { if (!saving.current) onClose(); };
  return <Modal open onClose={close} title="Pricing">
    <p>Base price for SKU <strong>{skuCode}</strong>.</p>
    <p className="mt-2 text-sm text-gray-600">
      Saved base prices apply to this SKU. The quote for {customerName} still uses any applicable customer override.
    </p>
    {error && <p role="alert" className="mt-3 text-red-700">{error}</p>}
    {revision === null && !error && <p role="status">Loading the current base price…</p>}
    {error && revision === null && <button type="button" className="btn-secondary mt-3"
      onClick={() => { setError(''); setReload(n => n + 1); }}>Reload current price</button>}
    <form className="mt-3 space-y-3" onSubmit={event => { event.preventDefault(); void save(); }}>
      <label className="block">Base price
        <input className="input-field mt-1" inputMode="decimal" required maxLength={40} value={value}
          disabled={busy || revision === null} onChange={event => setValue(event.target.value)} />
      </label>
      <div className="flex flex-wrap justify-end gap-2">
        <button type="button" className="btn-secondary" disabled={busy} onClick={close}>Back to quote</button>
        <button className="btn-primary" disabled={busy || revision === null}>Save base price and return</button>
      </div>
    </form>
  </Modal>;
}
