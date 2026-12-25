import { useAuthStore } from '@/stores/authStore';
import { can, CLIENT_PERMISSIONS } from '@/utils/permissions';
import type { CreateOrderRequest } from '@/types/client';
import type { ServerQuote } from '@/types/pricing';

// Browser retention is a recovery aid, never an authorization or replay verdict.
// The existing authenticated service and backend still own both decisions.
export type OperationKind = 'create' | 'replace' | 'declare';
export type DeclarationBody = { declared_amount: string; method: 'cash' | 'transfer'; transfer_reference?: string | null };
export type PendingOperation =
  | { version: 1; scope: string; kind: 'create' | 'replace'; key: string; body: CreateOrderRequest; quote: ServerQuote;
      relationship?: { retailer: string; binding: string } }
  | { version: 1; scope: string; kind: 'declare'; key: string; body: DeclarationBody; currency: 'KES' | 'UGX' | null };

export function operationScope(kind: OperationKind, target: string): string | null {
  const { accessToken, user, retailerPortalCode, tenantCode } = useAuthStore.getState();
  const portal = retailerPortalCode || tenantCode;
  if (!accessToken || !user?.id || !user.tenant_id || !user.tenant_schema || !portal || !target) return null;
  // Keep the original storage slot so a missing or changed relationship
  // cannot make a retained create look like an empty slot.
  return JSON.stringify([user.id, user.tenant_id, user.tenant_schema, portal, kind, target]);
}
export function ownsOperation(kind: OperationKind, target: string, scope: string | null, generation: number): boolean {
  const state = useAuthStore.getState();
  return scope !== null && scope === operationScope(kind, target) && generation === state.sessionGeneration
    && can(state.user, kind === 'declare' ? CLIENT_PERMISSIONS.PAYMENTS_DECLARE : CLIENT_PERMISSIONS.ORDERS_CREATE);
}
export const pendingStorageKey = (scope: string) => `mpango-pending:v1:${scope}`;
const object = (v: unknown): v is Record<string, unknown> => Boolean(v) && typeof v === 'object' && !Array.isArray(v);
const text = (v: unknown): v is string => typeof v === 'string' && v.trim().length > 0;
const keys = (v: Record<string, unknown>, allowed: string[]) => Object.keys(v).every(k => allowed.includes(k));
const decimal = (v: unknown): v is string => typeof v === 'string' && /^\d+(\.\d+)?$/.test(v);
const uuid = (v: unknown): v is string => typeof v === 'string' && /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i.test(v);
const currency = (v: unknown) => v === 'KES' || v === 'UGX';
const originalFields = ['quote_token', 'currency', 'country', 'total', 'expires_at', 'lines'];
const createFields = [...originalFields, 'signature_version', 'intent', 'reconsent_reason'];
const explicitSources = ['BASE_PRICE', 'RETAILER_OVERRIDE'];
const packSources = [...explicitSources, 'DERIVED_BASE_CASE', 'DERIVED_RETAILER_CASE'];
const reviewReasons = ['QUOTE_EXPIRED', 'PACKAGING_TERMS_CHANGED', 'ITEMS_OR_PRICES_CHANGED', 'QUOTE_TERMS_CHANGED'];

function validQuote(v: unknown, kind: 'create' | 'replace'): v is ServerQuote {
  if (!object(v) || !text(v.quote_token) || v.quote_token.length > 100000) return false;
  // The server verifies the signature. Here only check the envelope and purpose.
  if (keys(v, originalFields)) {
    // Original records have no projection metadata. Do not strip a newer
    // projection or interpret a versioned pack token as a legacy ordinary one.
    if (/^[a-z]+[0-9]+\./i.test(v.quote_token) && !/^s1\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$/.test(v.quote_token)) return false;
  } else if (kind === 'replace') {
    if (!keys(v, [...createFields, 'replaces_order_id']) || v.intent !== 'replace'
        || v.signature_version !== 'P3' || !text(v.replaces_order_id)
        || !/^p3\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$/.test(v.quote_token)
        || !(v.reconsent_reason === null || (text(v.reconsent_reason) && reviewReasons.includes(v.reconsent_reason)))) return false;
  } else {
    if (kind !== 'create' || !keys(v, createFields) || v.intent !== 'create'
        || (v.signature_version !== 'S1' && v.signature_version !== 'P2')
        || !v.quote_token.startsWith(v.signature_version.toLowerCase() + '.')
        || !/^(s1|p2)\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$/.test(v.quote_token)
        || !(v.reconsent_reason === null || (text(v.reconsent_reason) && reviewReasons.includes(v.reconsent_reason)))) return false;
  }
  const sources = v.signature_version === 'P2' || v.signature_version === 'P3' ? packSources : explicitSources;
  return ((v.currency === 'KES' && v.country === 'KE') || (v.currency === 'UGX' && v.country === 'UG'))
    && decimal(v.total) && typeof v.expires_at === 'number' && Number.isSafeInteger(v.expires_at) && v.expires_at > 0
    && Array.isArray(v.lines) && v.lines.length > 0 && v.lines.every(l => object(l)
      && keys(l, ['sku_id','sku_code','product_name','quantity','unit','package_quantity','display_label','unit_price','subtotal','revision','source'])
      && ['sku_id','sku_code','product_name','unit','display_label'].every(k => text(l[k]))
      && text(l.source) && sources.includes(l.source)
      && typeof l.quantity === 'number' && Number.isSafeInteger(l.quantity) && l.quantity > 0
      && decimal(l.package_quantity) && /[1-9]/.test(l.package_quantity) && decimal(l.unit_price) && decimal(l.subtotal)
      && typeof l.revision === 'number' && Number.isSafeInteger(l.revision) && l.revision >= 0);
}

// Compare the persisted request with the accepted projection by SKU, not
// position. The server may sort lines differently from the selection.
function matchesCreate(quote: ServerQuote, items: unknown[]): boolean {
  if (items.length !== quote.lines.length) return false;
  const remaining = new Map(quote.lines.map(line => [line.sku_id, line]));
  if (remaining.size !== items.length) return false;
  const amount = quote.currency === 'KES' ? /^\d{1,10}\.\d{2}$/ : /^\d{1,10}$/;
  if (!amount.test(quote.total)) return false;
  let total = 0n;
  for (const item of items) {
    if (!object(item) || !text(item.sellable_unit_id)) return false;
    const line = remaining.get(item.sellable_unit_id);
    if (!line || line.quantity !== item.quantity || (item.sku_code !== undefined && line.sku_code !== item.sku_code)
        || !amount.test(line.unit_price) || !amount.test(line.subtotal)) return false;
    remaining.delete(line.sku_id);
    const subtotal = BigInt(line.subtotal.replace('.', ''));
    if (subtotal <= 0n || BigInt(line.unit_price.replace('.', '')) * BigInt(line.quantity) !== subtotal) return false;
    total += subtotal;
  }
  return total === BigInt(quote.total.replace('.', ''));
}

// The verified portal and the Sales entry validate URL syntax before mounting
// the editor. Compare the server's public projection without decoding a token.
export function matchesReplacement(quote: ServerQuote, target: string, items: unknown[]) {
  return validQuote(quote, 'replace') && quote.signature_version === 'P3'
    && quote.replaces_order_id === target && matchesCreate(quote, items);
}

export function replacementRoute(params: URLSearchParams, merchant: boolean) {
  const ids = params.getAll('replace');
  const retailers = params.getAll('retailer');
  if (Array.from(params.keys()).some(k => !['replace', 'retailer', 'w'].includes(k))) return false;
  if (!ids.length) return !retailers.length;
  return ids.length === 1 && uuid(ids[0]) && ids[0] === ids[0].toLowerCase()
    && (merchant ? retailers.length === 1 && uuid(retailers[0]) : !retailers.length);
}

function valid(v: unknown, scope: string, kind: OperationKind): v is PendingOperation {
  if (!object(v) || v.version !== 1 || v.scope !== scope || v.kind !== kind || !uuid(v.key) || !object(v.body)) return false;
  const b = v.body;
  if (kind === 'declare') return keys(v, ['version','scope','kind','key','body','currency'])
    && (currency(v.currency) || v.currency === null)
    && keys(b, ['declared_amount','method','transfer_reference']) && decimal(b.declared_amount)
    && (b.method === 'cash' || b.method === 'transfer')
    && (b.transfer_reference === undefined || b.transfer_reference === null || typeof b.transfer_reference === 'string');
  const allowed = ['version','scope','kind','key','body','quote'];
  if ('relationship' in v) {
    const r = v.relationship;
    if (!object(r) || !keys(r, ['retailer','binding']) || !text(r.retailer) || !text(r.binding)) return false;
    allowed.push('relationship');
  }
  return keys(v, allowed) && validQuote(v.quote, kind)
    && keys(b, ['items','notes','quote_token']) && b.quote_token === v.quote.quote_token
    && (b.notes === undefined || typeof b.notes === 'string') && Array.isArray(b.items) && b.items.length > 0
    && b.items.every(i => object(i) && keys(i, ['sellable_unit_id','sku_code','quantity'])
      && text(i.sellable_unit_id) && (i.sku_code === undefined || text(i.sku_code))
      && typeof i.quantity === 'number' && Number.isSafeInteger(i.quantity) && i.quantity > 0)
    && (kind === 'create' ? matchesCreate(v.quote, b.items)
      : v.quote.signature_version === 'P3'
        ? 'relationship' in v && matchesReplacement(v.quote, JSON.parse(scope).at(-1), b.items)
        : !('relationship' in v));
}
export const retentionError = 'The original request cannot be safely retained or read in this browser. Do not submit another copy. Reopen this tab or contact support to check the result.';
export function readPending(scope: string | null, kind: OperationKind): { value: PendingOperation | null; error: string } {
  if (!scope) return { value: null, error: 'Sign in to the correct supplier portal before continuing.' };
  try {
    const raw = sessionStorage.getItem(pendingStorageKey(scope));
    if (raw === null) return { value: null, error: '' };
    const value: unknown = JSON.parse(raw);
    if (!valid(value, scope, kind)) throw new Error('Invalid retained request');
    return { value, error: '' };
  } catch { return { value: null, error: retentionError }; }
}
export function savePending(value: PendingOperation): void {
  // Serialize a snapshot so subsequent editor changes cannot mutate the body.
  const raw = JSON.stringify(value);
  if (!valid(JSON.parse(raw), value.scope, value.kind)) throw new Error('Invalid request');
  const key = pendingStorageKey(value.scope);
  const existing = sessionStorage.getItem(key);
  if (existing !== null && existing !== raw) throw new Error('An original request already exists');
  sessionStorage.setItem(key, raw);
  if (sessionStorage.getItem(key) !== raw) throw new Error('Request was not retained');
}
export function clearPending(value: PendingOperation): void {
  const key = pendingStorageKey(value.scope);
  // Never erase a different operation that acquired this slot.
  const raw = sessionStorage.getItem(key);
  if (raw !== null && raw !== JSON.stringify(value)) throw new Error('Request changed');
  sessionStorage.removeItem(key);
  if (sessionStorage.getItem(key) !== null) throw new Error('Request was not cleared');
}
