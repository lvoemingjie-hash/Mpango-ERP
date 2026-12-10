import { useEffect, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { AxiosError } from 'axios';
import { staffService } from '@/services/staffService';
import type { StaffMember, StaffTemplateKey } from '@/types/staff';

const field='w-full rounded-lg border border-gray-300 px-3 py-2 text-base';
const button='rounded-lg bg-primary-600 px-4 py-3 font-medium text-white disabled:opacity-50';

type StaffAction = { kind: 'create'; email: string } | { kind: 'invite' };
type StaffErrorBody = { code?: string; details?: { validation_errors?: { loc?: unknown }[] } };

function staffActionFailure(error: unknown, action?: StaffAction): string {
  const response = error instanceof AxiosError ? error.response : undefined;
  const body: StaffErrorBody | undefined = response?.data;
  if (response?.status === 403) {
    return body?.code === 'OWNER_REAUTHENTICATION_REQUIRED'
      ? 'Access denied. Your current Owner password was not accepted. Enter it again to request an invitation.'
      : 'Access denied. You do not have permission to manage employees.';
  }
  if (action?.kind === 'create' && response?.status === 422 && body?.code === 'VALIDATION_ERROR') {
    const issues = body.details?.validation_errors;
    const emailRejected = Array.isArray(issues) && issues.some((issue) => {
      const loc = issue?.loc;
      return Array.isArray(loc) && loc.length === 2 && loc[0] === 'body' && loc[1] === 'email';
    });
    if (emailRejected) {
      return /\.test$/i.test(action.email.trim())
        ? '.test domains are reserved. Enter an employee email address that can receive email, then try again.'
        : 'The employee email address is invalid. Check it and enter an address that can receive email.';
    }
  }
  if (body?.code === 'STALE_STAFF_VERSION') {
    return 'The employee record changed. Reload it before trying again.';
  }
  if (action?.kind === 'invite') {
    return 'Invitation could not be confirmed. Check the employee record before trying again.';
  }
  return 'Action not completed. Check the employee details before trying again.';
}

// "No invitation sent yet" and "send request accepted" are both stored as 'invited', and the
// list cannot tell them apart. The row therefore never claims an invitation; only the Owner's
// own successful send (see the invitation form) says that a request was accepted.
function employmentLabel(state: StaffMember['employment_state']) {
  return state === 'invited' ? 'Pending activation' : state;
}

export function StaffPage() {
  const [members,setMembers]=useState<StaffMember[]>([]);
  const [email,setEmail]=useState('');
  const [name,setName]=useState('');
  const [job,setJob]=useState<StaffTemplateKey>('sales');
  const [adopt,setAdopt]=useState(false);
  const [busy,setBusy]=useState(false);
  const [message,setMessage]=useState('');
  const [invite,setInvite]=useState<StaffMember|null>(null);
  const [recovery,setRecovery]=useState<StaffMember|null>(null);
  const [password,setPassword]=useState('');
  const key=useRef(crypto.randomUUID());
  async function load(){ setMembers((await staffService.list()).items); }
  useEffect(()=>{let active=true; void staffService.list().then(data=>{if(active)setMembers(data.items);}).catch(()=>{if(active)setMessage('Unable to load employees. Refresh your session.');});return()=>{active=false;};},[]);
  async function act(action:()=>Promise<unknown>,success:string,context?:StaffAction){
    setBusy(true);setMessage('');
    try {
      await action();
      setMessage(success);
      try { await load(); }
      catch { setMessage(`${success} Reload the page to see the current employee list.`); }
    } catch (error) { setMessage(staffActionFailure(error,context)); }
    finally{setBusy(false);setPassword('');}
  }
  async function requestRecovery(member:StaffMember){
    if(busy)return;
    setBusy(true);setMessage('');
    try{
      // Recovery does not change employment/version/roles. Do not let an
      // unrelated follow-up list read hide an already-confirmed 202.
      await staffService.requestRecovery(member,password);setRecovery(null);
      setMessage('Recovery request accepted. The employee must use their own email link within 15 minutes. Delivery to their inbox is not confirmed. Employment and permissions are unchanged.');
    }catch(error){
      const body:unknown=error instanceof AxiosError?error.response?.data:undefined;
      const code=body&&typeof body==='object'&&'code' in body&&typeof body.code==='string'?body.code:'';
      const messages:Record<string,string>={
        OWNER_REAUTHENTICATION_REQUIRED:'Your current Owner password was not accepted. No recovery request was accepted.',
        STAFF_RECOVERY_RESEND_TOO_SOON:'Wait at least 60 seconds between recovery requests. Only the latest accepted link works.',
        STALE_STAFF_VERSION:'The employee record changed. Reload the current record before requesting recovery.',
        STAFF_RECOVERY_NOT_ELIGIBLE:'This employee is not currently eligible for password recovery. Recovery cannot restore employment.',
      };
      setMessage(messages[code]||'Recovery request could not be confirmed. Refresh current permissions and employee details before retrying; inbox delivery is not confirmed.');
    }finally{setBusy(false);setPassword('');}
  }
  return <main className="mx-auto max-w-4xl space-y-6 p-4 sm:p-6">
    <header><p className="text-sm text-gray-500">Team access</p><h1 className="text-2xl font-semibold">Employees</h1>
      <p className="mt-2 text-gray-600">You manage employment and roles. Employees prove their own identity and keep their own passwords.</p>
      <Link className="mt-3 inline-block text-primary-700 underline" to="/users/roles">Edit job permissions</Link></header>
    {message&&<p role="status" className="rounded-lg bg-gray-100 p-3">{message}</p>}
    <form className="space-y-4 rounded-xl border border-gray-200 bg-white p-4" onSubmit={e=>{e.preventDefault();void act(async()=>{
      await staffService.create({email,full_name:name,template_key:job,adopt_existing:adopt},key.current);
      key.current=crypto.randomUUID();setEmail('');setName('');setAdopt(false);
    },'Employee created. No invitation has been sent yet. Send an invitation to their own email below.',{kind:'create',email});}}>
      <h2 className="text-lg font-semibold">Add employee</h2>
      <label className="block">Full name<input required maxLength={255} className={field} value={name} onChange={e=>setName(e.target.value)}/></label>
      <label className="block">Employee email<input required type="email" autoComplete="off" className={field} value={email} onChange={e=>setEmail(e.target.value)}/></label>
      <label className="block">Job<select className={field} value={job} onChange={e=>setJob(e.target.value as StaffTemplateKey)}><option value="warehouse">Warehouse</option><option value="sales">Sales</option><option value="finance">Finance</option></select></label>
      <label className="flex items-start gap-3"><input type="checkbox" className="mt-1" checked={adopt} onChange={e=>setAdopt(e.target.checked)}/><span>I explicitly approve converting an existing local non-customer account to this managed job.</span></label>
      <button className={button} disabled={busy}>Create pending employee</button>
    </form>
    <section className="space-y-3" aria-label="Employees">
      {members.length===0&&<p className="text-gray-500">No managed employees yet. Your Owner identity is protected separately.</p>}
      {members.map(member=><article key={member.id} className="min-w-0 space-y-3 rounded-xl border border-gray-200 bg-white p-4">
        <div><h2 className="font-semibold">{member.full_name||member.email}</h2><p className="break-all text-sm text-gray-600">{member.email}</p></div>
        <p className="text-sm">{employmentLabel(member.employment_state)} · {member.credential_state==='ready'?'Identity verified':'Waiting for employee proof'} · version {member.version}</p>
        <label className="block">Current job<select className={field} value={member.template_key} disabled={busy} onChange={e=>void act(()=>staffService.edit(member,{template_key:e.target.value as StaffTemplateKey}),'Role updated. Current permissions apply to new requests.')}><option value="warehouse">Warehouse</option><option value="sales">Sales</option><option value="finance">Finance</option></select></label>
        <div className="flex flex-wrap gap-3">
          {member.employment_state!=='disabled'&&<button className={button} disabled={busy} onClick={()=>{setInvite(member);setRecovery(null);setPassword('');}}>Send invitation</button>}
          {member.employment_state==='active'&&member.credential_state==='ready'&&member.is_active&&
            <button className={button} disabled={busy} onClick={()=>{setRecovery(member);setInvite(null);setPassword('');}}>Send password recovery</button>}
          <button disabled={busy} className="rounded-lg border px-4 py-3" onClick={()=>void act(()=>staffService.edit(member,{is_active:member.employment_state==='disabled'}),member.employment_state==='disabled'?'Employment restored. A fresh invitation and employee proof are still required.':'Employment disabled. Unused invitations revoked.')}>
            {member.employment_state==='disabled'?'Restore employment':'Disable employment'}</button>
        </div>
        {invite?.id===member.id&&<form className="space-y-3 border-t pt-3" onSubmit={e=>{e.preventDefault();void act(async()=>{await staffService.invite(member,password);setInvite(null);},'Invitation request accepted. The employee must use the link from their own mailbox. Inbox delivery is not confirmed. No credential link is available to you.',{kind:'invite'});}}>
          <label className="block">Your current Owner password<input required type="password" autoComplete="current-password" className={field} value={password} onChange={e=>setPassword(e.target.value)}/></label>
          <button className={button} disabled={busy}>Confirm email invitation</button>
          <button type="button" className="ml-3 underline" onClick={()=>{setInvite(null);setPassword('');}}>Cancel</button>
        </form>}
        {recovery?.id===member.id&&<form className="space-y-3 border-t pt-3" onSubmit={e=>{e.preventDefault();void requestRecovery(member);}}>
          <p>You can request a link; only the employee can choose their new password. Resend after 60 seconds; only the latest link works.</p>
          <label className="block">Your current Owner password<input required maxLength={256} type="password" autoComplete="current-password" className={field} value={password} onChange={e=>setPassword(e.target.value)}/></label>
          <button className={button} disabled={busy}>Confirm password recovery request</button>
          <button type="button" className="ml-3 underline" onClick={()=>{setRecovery(null);setPassword('');}}>Cancel</button>
        </form>}
      </article>)}
    </section>
  </main>;
}
