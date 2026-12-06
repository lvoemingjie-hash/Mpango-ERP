import { isAxiosError } from 'axios';
import { useEffect, useRef, useState } from 'react';
import { Link, useLocation, useSearchParams } from 'react-router-dom';
import { inventoryService } from '@/services/inventoryService';
import { useAuthStore } from '@/stores/authStore';
import { can } from '@/utils/permissions';
import { STOCK_ADJUSTMENT_SECTIONS } from '@/utils/wholesalerNavigation';
import { normalizeApiError } from '@/utils/errorHandling';
import type { AdjustmentPolicy, AdjustmentSnapshot, StockAdjustment, StockView } from '@/types/inventory';

export function StockAdjustmentPage() {
  const user=useAuthStore(s=>s.user);
  const [stocks,setStocks]=useState<StockView[]>([]);
  const [rows,setRows]=useState<StockAdjustment[]>([]);
  const [requestsLoaded, setRequestsLoaded] = useState(false);
  const [canApprove,setCanApprove]=useState(false);
  const [approvalPolicy,setApprovalPolicy]=useState<{ generation: number; policy: AdjustmentPolicy } | null>(null);
  const sessionGeneration=useAuthStore(s=>s.sessionGeneration);
  const [params]=useSearchParams();
  const { hash } = useLocation();
  const requestHeading = useRef<HTMLHeadingElement>(null);
  const requestsHeading = useRef<HTMLHeadingElement>(null);
  const linkedSku=params.get('sku')||'';
  const [sku,setSku]=useState(linkedSku);
  const [snapshot,setSnapshot]=useState<AdjustmentSnapshot|null>(null);
  const [delta,setDelta]=useState('');
  const [reason,setReason]=useState('');
  const [rejectReasons,setRejectReasons]=useState<Record<string,string>>({});
  const retainedReasons=useRef<Record<string,string>>({});
  const [kind,setKind]=useState(linkedSku&&params.get('reason')==='gain'?'gain':'correction');
  const [direct,setDirect]=useState(false);
  const [busy,setBusy]=useState(false);
  const [error,setError]=useState('');
  const [message,setMessage]=useState('');
  const key=useRef(crypto.randomUUID());
  const decisions=useRef<Record<string,string>>({});
  const canRequest=can(user,'inventory:adjustments:request');
  async function load() {
    const [stock,response]=await Promise.all([inventoryService.getStocks(),inventoryService.getAdjustmentRequests()]);
    setStocks(stock.data.data.items);setRows(response.items);setCanApprove(response.can_approve);
    setRequestsLoaded(true);
  }
  useEffect(()=>{void load().catch(e=>setError(normalizeApiError(e)));},[]);
  useEffect(() => {
    if (hash === `#${STOCK_ADJUSTMENT_SECTIONS.request}`) requestHeading.current?.focus();
    if (hash === `#${STOCK_ADJUSTMENT_SECTIONS.list}`) requestsHeading.current?.focus();
  }, [hash, canRequest]);
  useEffect(() => {
    if (!user?.is_owner) return;
    let current = true;
    void inventoryService.getAdjustmentPolicy()
      .then(policy => { if (current) setApprovalPolicy({ generation: sessionGeneration, policy }); })
      .catch(() => { if (current) setApprovalPolicy(null); });
    return () => { current = false; };
  }, [user?.id, user?.is_owner, sessionGeneration]);

  async function refreshSnapshot() {
    if(!sku)return;
    setBusy(true);setSnapshot(null);setError('');
    try {
      const current = await inventoryService.getAdjustmentSnapshot(sku);
      if (current.sku_id !== sku) {
        setError('The stock snapshot did not match the selected SKU.');
        return;
      }
      setSnapshot(current);
      key.current=crypto.randomUUID();
    }
    catch(e){setError(normalizeApiError(e));}finally{setBusy(false);}
  }
  async function decide(row:StockAdjustment,action:'approve'|'reject'|'withdraw') {
    const rejectionReason=retainedReasons.current[row.id] || (rejectReasons[row.id] || '').trim();
    if(action==='reject'&&!rejectionReason)return;
    if(action==='reject')retainedReasons.current[row.id]=rejectionReason;
    setBusy(true);setError('');setMessage('');
    const lookup=row.id+':'+action;
    decisions.current[lookup]??=crypto.randomUUID();
    try {const result=await inventoryService.decideAdjustment(row,action,decisions.current[lookup],action==='reject'?rejectionReason:'');
      setMessage('Request '+result.status.replace(/_/g,' ')+'.');await load();}
    catch(e){setError(normalizeApiError(e));}finally{setBusy(false);}
  }
  const requesterPolicy = user?.is_owner && approvalPolicy?.generation === sessionGeneration
    ? approvalPolicy.policy : null;
  const otherApproverCount = requesterPolicy?.approver_ids.filter(id => id !== user?.id).length;
  const configuredGuidance = otherApproverCount === 0 ? 'No other approver is configured. Review Stock approval settings.'
    : otherApproverCount === 1 ? 'One other approver is configured. Check Stock approval settings for the name.'
    : 'Multiple other approvers are configured. Check Stock approval settings for the names.';
  return <main className="mx-auto max-w-3xl space-y-5 p-4 sm:p-6">
    <header className="space-y-3"><Link className="text-primary-700 underline" to="/inventory">Back to stock</Link>
      <h1 className="text-2xl font-semibold">Stock adjustment requests</h1>
      <p className="text-gray-600">Requests do not change stock. Another named approver must approve. Changed stock or policy requires withdrawal and a new request.</p>
      {user?.is_owner&&<Link className="inline-block text-primary-700 underline" to="/settings/stock-approval">Stock approval settings</Link>}
    </header>
    {error&&<p role="alert" className="break-words rounded bg-red-50 p-3 text-red-800">{error} No automatic retry was made. Reload current data before deciding what to do.</p>}
    {message&&<p role="status" className="rounded bg-green-50 p-3">{message}</p>}
    {canRequest&&<form className="space-y-4 rounded-xl border bg-white p-4" onSubmit={async e=>{e.preventDefault();if(!snapshot)return;
      setBusy(true);setError('');setMessage('');try {const result=await inventoryService.submitAdjustment({sellable_unit_id:sku,
        quantity_delta:delta,reason_kind:kind,reason,expected_stock_revision:snapshot.stock_revision,
        expected_policy_version:snapshot.policy_version},key.current,direct);
        setMessage(result.status==='applied_direct'?'Owner direct adjustment applied.':'Request submitted. Stock is unchanged until approval.');
        setSnapshot(null);setDelta('');setReason('');key.current=crypto.randomUUID();await load();
      } catch (err) {
        if (isAxiosError(err) && err.response?.status === 409 && err.response.data?.code === 'NO_ELIGIBLE_APPROVER') {
          setError('No eligible approver is available. Stock was not changed. Contact the Owner to confirm the approval setup.');
        } else {
          setError(normalizeApiError(err));
        }
      } finally {setBusy(false);}}}>
      <h2 id={STOCK_ADJUSTMENT_SECTIONS.request} ref={requestHeading} tabIndex={-1} className="text-lg font-semibold">Request stock adjustment</h2>
      <p className="text-sm text-gray-600">For inbound stock, choose Gain (+) and enter a positive quantity.</p>
      <label className="block">Product<select aria-label="Product" className="mt-1 min-h-12 w-full rounded border p-2" value={sku} disabled={busy}
        onChange={e=>{setSku(e.target.value);setSnapshot(null);}}><option value="">Select a product</option>
        {linkedSku && sku===linkedSku && !stocks.some(stock=>stock.sku_id===linkedSku) &&
          <option value={linkedSku}>{snapshot?.sku_code ?? 'Selected SKU — load its stock snapshot'}</option>}
        {stocks.map(s=><option key={s.sku_id} value={s.sku_id}>{s.sku_name} · {s.sku_code}</option>)}</select></label>
      <button type="button" disabled={busy||!sku} onClick={()=>void refreshSnapshot()} className="btn-secondary">Load current stock snapshot</button>
      {snapshot&&<div className="rounded bg-gray-50 p-3 text-sm"><p>Unit: {snapshot.unit} · Pack: {snapshot.package_quantity}<br/>
        On hand: {snapshot.quantity_on_hand} · Reserved: {snapshot.quantity_reserved}</p>
        <details className="mt-2"><summary className="cursor-pointer">Technical reference for support</summary>Stock revision {snapshot.stock_revision} · Policy {snapshot.policy_version}</details></div>}
      <label className="block">Reason type<select className="mt-1 min-h-12 w-full rounded border p-2" value={kind} disabled={busy} onChange={e=>setKind(e.target.value)}>
        <option value="correction">Correction (+ or -)</option><option value="loss">Loss (-)</option><option value="shrink">Shrinkage (-)</option><option value="gain">Gain (+)</option></select></label>
      <label className="block">Signed quantity<input className="mt-1 min-h-12 w-full rounded border p-2" inputMode="decimal" type="text" value={delta}
        disabled={busy} onChange={e=>setDelta(e.target.value)} required placeholder="-5.00 or 10.00"/></label>
      <p className="text-sm text-gray-600">Use a minus sign to remove stock and a plus sign or positive number to add stock. Quantity is in the displayed selling unit, at most two decimal places. It is never rounded.</p>
      <label className="block">Reason<textarea className="mt-1 w-full rounded border p-2" value={reason} maxLength={1000} required disabled={busy} onChange={e=>setReason(e.target.value)}/></label>
      {user?.is_owner&&<label className="flex min-h-12 items-center gap-3"><input type="checkbox" checked={direct} disabled={busy} onChange={e=>{setDirect(e.target.checked);key.current=crypto.randomUUID();}}/>
        Explicit Owner direct adjustment (if enabled)</label>}
      <button className="btn-primary w-full sm:w-auto" disabled={busy||!snapshot}>{busy?'Submitting…':direct?'Apply Owner direct adjustment':'Submit for approval'}</button>
    </form>}
    <div className="flex items-center justify-between gap-3"><h2 id={STOCK_ADJUSTMENT_SECTIONS.list} ref={requestsHeading} tabIndex={-1} className="text-lg font-semibold">Stock requests</h2><button className="btn-secondary" disabled={busy} onClick={()=>{setError('');void load().catch(e=>setError(normalizeApiError(e)));}}>Reload requests</button></div>
    {requestsLoaded && rows.length === 0 && <p>{user?.is_owner || canApprove
      ? 'No stock requests in this workspace yet.'
      : 'No stock requests to show yet. You can see only the requests you submit.'}</p>}
    <div className="space-y-4">{rows.map(row=><article key={row.id} className="space-y-3 rounded-xl border bg-white p-4">
      <div className="flex flex-wrap items-center justify-between gap-2"><h3 className="font-semibold">{row.payload.sku_code}</h3><span className="rounded bg-gray-100 px-2 py-1 text-sm">{row.status.replace(/_/g,' ')}</span></div>
      <p>{row.delta} {row.payload.unit} · pack {row.payload.package_quantity}</p><p className="break-words">{row.payload.reason}</p>
      {row.result?.quantity_after&&<p>Stock: {row.result.quantity_before} → {row.result.quantity_after}</p>}
      {row.status==='pending'&&<div className="flex flex-wrap gap-3">
        {row.requester_id===user?.id?<><p className="w-full text-sm text-gray-600">You cannot approve your own request.
          Stock stays unchanged until another eligible person approves.
          {' '}{requesterPolicy?.policy_version === row.policy_version && requesterPolicy
            ? configuredGuidance : 'Contact the Owner to confirm who can approve.'}
        </p><button className="btn-secondary" disabled={busy} onClick={()=>void decide(row,'withdraw')}>Withdraw</button></>:
          canApprove&&<><button className="btn-primary" disabled={busy} onClick={()=>void decide(row,'approve')}>Approve</button><label className="w-full text-sm">Rejection reason<input aria-label={`Rejection reason for ${row.payload.sku_code}`} className="mt-1 min-h-12 w-full rounded border p-2" maxLength={1000}
            value={rejectReasons[row.id]||''} disabled={busy||Boolean(retainedReasons.current[row.id])} onChange={e=>setRejectReasons(current=>({...current,[row.id]:e.target.value}))}/></label>
            <button className="btn-secondary" disabled={busy||!(rejectReasons[row.id]||'').trim()} onClick={()=>void decide(row,'reject')}>Reject</button></>}
      </div>}
    </article>)}</div>
  </main>;
}
