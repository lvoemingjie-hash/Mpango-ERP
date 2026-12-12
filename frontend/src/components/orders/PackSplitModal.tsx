import { useEffect, useRef, useState } from 'react';
import { Modal } from '@/components/ui/Modal';
import { orderService, type PackSplitLine } from '@/services/orderService';
import { useAuthStore } from '@/stores/authStore';

export function PackSplitModal({ orderId, onClose }: { orderId: string; onClose: () => void }) {
  const generation = useAuthStore((state) => state.sessionGeneration);
  const canShip = useAuthStore((state) => state.user?.permissions.includes('orders:ship'));
  const [plan, setPlan] = useState<PackSplitLine[] | null>(null);
  const [message, setMessage] = useState('');
  const [saving, setSaving] = useState(false);
  const busy = useRef(false);
  const [request, setRequest] = useState(0);

  useEffect(() => {
    let current = true;
    orderService.getPackSplit(orderId).then(({ data }) => {
      if (current && useAuthStore.getState().sessionGeneration === generation) setPlan(data.data);
    }).catch(() => {
      if (current) setMessage('The picking plan could not be loaded.');
    });
    return () => { current = false; };
  }, [generation, orderId, request]);

  async function record() {
    if (!plan?.length || busy.current || !canShip || useAuthStore.getState().sessionGeneration !== generation) return;
    busy.current = true;
    setSaving(true);
    setMessage('');
    try {
      await orderService.recordPackSplit(orderId, plan.map(({ group_id, cases_opened }) => ({ group_id, cases_opened })));
      setPlan([]);
      setMessage('Case opening recorded. Fulfill the order separately when it is ready to ship.');
    } catch {
      setPlan(null);
      setMessage('The operation could not be confirmed. If you opened cases, check the recorded stock before opening any more.');
    } finally {
      busy.current = false;
      setSaving(false);
    }
  }

  return <Modal open onClose={() => { if (!busy.current) onClose(); }} title="Pick sealed cases">
    {message && <p role="status" className="text-sm text-gray-700">{message}</p>}
    {!plan && !message && <p className="text-sm">Loading the picking plan…</p>}
    {plan?.length === 0 && !message && <p className="text-sm">No sealed cases need opening for this order.</p>}
    {!!plan?.length && <>
      <p className="text-sm">Open the listed cases, then record the bottles you added to loose stock.</p>
      <ul className="my-3 space-y-2 text-sm">
        {plan.map((line) => <li key={line.group_id}>
          {line.cases_opened} × {line.case_code} → {line.cases_opened * line.bottles_per_case} × {line.bottle_code}
        </li>)}
      </ul>
    </>}
    <div className="mt-4 flex flex-wrap justify-end gap-2">
      <button type="button" className="btn-secondary" disabled={saving} onClick={onClose}>Close</button>
      {!plan && message && <button type="button" className="btn-secondary" onClick={() => {
        setMessage('');
        setRequest((value) => value + 1);
      }}>Reload picking plan</button>}
      {!!plan?.length && <button type="button" className="btn-primary" disabled={saving || !canShip}
        onClick={() => void record()}>Record opened cases</button>}
    </div>
  </Modal>;
}
