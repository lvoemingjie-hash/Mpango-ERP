import { useEffect, useRef, useState } from 'react';
import { Modal } from '@/components/ui/Modal';
import { catalogProductService, type CatalogProduct, type CaseBottleBinding } from '@/services/catalogProductService';
import { useAuthStore } from '@/stores/authStore';

export function CaseBottleBindingModal({ product, onClose }: { product: CatalogProduct; onClose: () => void }) {
  const generation = useAuthStore((state) => state.sessionGeneration);
  const [pairs, setPairs] = useState<CaseBottleBinding[] | null>(null);
  const [caseId, setCaseId] = useState('');
  const [bottleId, setBottleId] = useState('');
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  const busy = useRef(false);
  useEffect(() => {
    let current = true;
    catalogProductService.listCaseBottleBindings(product.id).then(({ data }) => {
      if (current) setPairs(data.data);
    }).catch(() => {
      if (current) setError('Could not load the existing bindings.');
    });
    return () => { current = false; };
  }, [product.id]);

  const available = product.sellable_units.filter((unit) => unit.is_active && pairs &&
    !pairs.some((pair) => pair.case_sku_id === unit.id || pair.bottle_sku_id === unit.id));
  const cases = available.filter((unit) => unit.unit.trim().toLowerCase() === 'box' &&
    Number.isInteger(Number(unit.package_quantity)) && Number(unit.package_quantity) > 1);
  const bottles = available.filter((unit) => unit.unit.trim().toLowerCase() === 'bottle' && Number(unit.package_quantity) === 1);
  const label = (id: string) => product.sellable_units.find((unit) => unit.id === id)?.sku_code ?? id;

  async function link() {
    const auth = useAuthStore.getState();
    if (busy.current || !pairs || !caseId || !bottleId || !auth.user?.is_owner || auth.sessionGeneration !== generation) return;
    busy.current = true;
    setSaving(true);
    setError('');
    try {
      const { data } = await catalogProductService.linkCaseAndBottle(product.id, caseId, bottleId);
      setPairs([...pairs, data.data]);
      setCaseId('');
      setBottleId('');
    } catch {
      setError('The SKUs could not be linked. Check the pack definitions and whether either SKU has an open reservation.');
    } finally {
      setSaving(false);
      busy.current = false;
    }
  }

  return <Modal open onClose={() => { if (!busy.current) onClose(); }} title="Link sealed cases and loose bottles">
    <p className="text-sm text-gray-700">{product.name}</p>
    {error && <p role="alert" className="mt-2 text-sm text-red-700">{error}</p>}
    {!pairs && !error && <p className="mt-2 text-sm">Loading bindings…</p>}
    {pairs?.map((pair) => <p key={pair.id} className="mt-2 text-sm">
      {label(pair.case_sku_id)} contains {pair.bottles_per_case} × {label(pair.bottle_sku_id)}.
    </p>)}
    {pairs && (!cases.length || !bottles.length) && <p className="mt-2 text-sm">Add an unlinked box SKU and bottle SKU to make another binding.</p>}
    {!!cases.length && !!bottles.length && <>
      <p className="mt-2 text-sm text-gray-700">Linking keeps current counts and fixes the pack size for these SKUs.</p>
      <div className="mt-3 grid gap-3">
        <label className="text-sm">Sealed case SKU
          <select className="input-field block w-full" value={caseId} onChange={(event) => setCaseId(event.target.value)}>
            <option value="">Select a sealed case</option>
            {cases.map((unit) => <option key={unit.id} value={unit.id}>{unit.sku_code} · {unit.package_quantity} bottles</option>)}
          </select>
        </label>
        <label className="text-sm">Loose bottle SKU
          <select className="input-field block w-full" value={bottleId} onChange={(event) => setBottleId(event.target.value)}>
            <option value="">Select a loose bottle</option>
            {bottles.map((unit) => <option key={unit.id} value={unit.id}>{unit.sku_code}</option>)}
          </select>
        </label>
      </div>
    </>}
    <div className="mt-4 flex justify-end gap-2">
      <button type="button" className="btn-secondary" disabled={saving} onClick={onClose}>Close</button>
      {!!cases.length && !!bottles.length && <button type="button" className="btn-primary"
        disabled={!caseId || !bottleId || saving} onClick={() => void link()}>Link these SKUs</button>}
    </div>
  </Modal>;
}
