import { clearPending, matchesReplacement, readPending, replacementRoute, retentionError, savePending, type PendingOperation } from '@/utils/pendingClientOperation';
import { referenceNote, useCatalogScope } from '@/utils/catalogReference';
import { isAxiosError } from 'axios';
import { useState, useEffect, useLayoutEffect, useRef } from 'react';
import { useNavigate, useLocation, useSearchParams } from 'react-router-dom';
import { PlusIcon, ShoppingBagIcon, TrashIcon } from '@heroicons/react/24/outline';
import { orderService } from '@/services/orderService';
import { retailerService, type RetailerWithBinding } from '@/services/retailerService';
import { skuService, type SKU } from '@/services/skuService';
import { pricingService, type OrderReference } from '@/services/pricingService';
import { inventoryService } from '@/services/inventoryService';
import { useAuthStore } from '@/stores/authStore';
import { PageHeader } from '@/components/layout/PageHeader';
import type { WholesalerOrderItemCreate } from '@/types/order';
import { BasePriceDialog } from '@/components/pricing/BasePriceDialog';
import { can } from '@/utils/permissions';
import { QuoteConsent } from '@/components/pricing/QuoteConsent';
import { formatMoney } from '@/utils/printFormat';

interface OrderLineItem {
  reference?: OrderReference;
  sellable_unit_id: string;
  sku_code: string;
  name: string;
  quantity: number;
  price?: string | null;
  stock?: number;
  priceUpdated?: boolean;
}

type Saved = Exclude<PendingOperation, { kind: 'declare' }>;
type Target = {
  id: string; retailer: string; name: string; binding: string;
  scope: string; saved: Saved | null;
};

export function CreateOrderPage() {
  const [params] = useSearchParams();
  const location = useLocation();
  const authority = useCatalogScope();
  const { accessToken, user } = useAuthStore();
  if (!replacementRoute(params, true)) return <p role="alert">Select a draft from Sales.</p>;
  const target = params.get('replace');
  if (!target) return <MerchantOrder key={authority} />;
  if (!accessToken || !user?.id || !user.tenant_id || !user.tenant_schema ||
      !can(user, 'orders:create') || !can(user, 'orders:update') ||
      !can(user, 'orders:read') || !can(user, 'retailers:read')) {
    return <p role="alert">You do not have permission to replace this draft.</p>;
  }
  const retailer = params.get('retailer')!;
  const scope = JSON.stringify([user.id, user.tenant_id, user.tenant_schema, 'merchant-replace', target]);
  return <MerchantReplacement key={JSON.stringify([authority, location.key, target, retailer])}
    id={target} tenant={user.tenant_id} retailer={retailer} scope={scope} />;
}

function MerchantReplacement({ id, tenant, retailer, scope }: {
  id: string; tenant: string; retailer: string; scope: string;
}) {
  const [target, setTarget] = useState<Target | null>(null);
  const [error, setError] = useState('');
  useEffect(() => {
    let active = true;
    async function verify() {
      const { value, error } = readPending(scope, 'replace');
      if (error || value?.kind === 'declare') throw new Error(retentionError);
      const [source, bindings] = await Promise.all([orderService.getById(id), retailerService.getBindings()]);
      const order = source.data.data;
      const matches = bindings.data.data.items.filter(({ retailer: customer, binding }) =>
        customer?.id === retailer && binding.wholesaler_id === tenant &&
        binding.retailer_id === retailer && binding.status === 'active');
      const binding = matches[0]?.binding.id;
      if (matches.length !== 1 || !binding || order.id !== id || order.wholesaler_id !== tenant ||
          order.retailer_id !== retailer || (order.status !== 'draft' && !(value && order.status === 'cancelled')) ||
          (value && (value.relationship?.binding !== binding || value.relationship.retailer !== retailer))) {
        throw new Error('Draft or relationship changed');
      }
      if (active) setTarget({ id, retailer, name: matches[0].retailer!.name, binding, scope, saved: value });
    }
    void verify().catch(() => {
      if (active) setError('Cannot verify this draft or an earlier request. Check Sales before continuing.');
    });
    return () => { active = false; };
  }, [id, tenant, retailer, scope]);
  if (error) return <p role="alert">{error}</p>;
  return target ? <MerchantOrder target={target} /> : <p>Checking the original draft…</p>;
}

function MerchantOrder({ target }: { target?: Target }) {
  const navigate = useNavigate();
  const replacing = target?.id;
  const original = useRef(target?.saved ?? null);
  const mounted = useRef(true);
  useLayoutEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  const user = useAuthStore((s) => s.user);
  const hasCreatePermission = user?.permissions.includes('orders:create') || user?.roles.includes('admin');

  // Form State
  const [retailerId, setRetailerId] = useState<string>(target?.retailer || '');
  const [items, setItems] = useState<OrderLineItem[]>(() =>
    target?.saved?.quote.lines.map(line => ({
      sellable_unit_id: line.sku_id, sku_code: line.sku_code, name: line.product_name, quantity: line.quantity,
    })) ?? []);
  const [notes, setNotes] = useState(target?.saved?.body.notes || '');
  const [priceItem, setPriceItem] = useState<{ item: OrderLineItem; retailerId: string; generation: number } | null>(null);
  const [priceUpdate, setPriceUpdate] = useState(0);
  const [quoteLocked, setQuoteLocked] = useState(Boolean(target?.saved));
  const [accepted, setAccepted] = useState(target?.saved?.quote);
  const [storageFailed, setStorageFailed] = useState(false);
  const sessionGeneration = useAuthStore(s => s.sessionGeneration);
  const current = () => {
    const state = useAuthStore.getState();
    return mounted.current && !!state.accessToken && sessionGeneration === state.sessionGeneration &&
      user?.id === state.user?.id && user?.tenant_id === state.user?.tenant_id &&
      can(state.user, 'orders:create') && can(state.user, 'orders:update') &&
      can(state.user, 'orders:read') && can(state.user, 'retailers:read');
  };
  const canReadInventory = can(user, 'inventory:read');
  const canEditBasePrice = can(user, 'skus:read') && can(user, 'pricing:write');


  // UI State
  const [currency, setCurrency] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  // Data State
  const [retailers, setRetailers] = useState<RetailerWithBinding[]>([]);
  const [loadingRetailers, setLoadingRetailers] = useState(true);
  const customer = retailers.find(row => row.retailer.id === retailerId)?.retailer;

  // Picker State
  const [showPicker, setShowPicker] = useState(false);
  const [skus, setSkus] = useState<SKU[]>([]);
  const [denied, setDenied] = useState(false);
  const [prices, setPrices] = useState<Record<string, OrderReference>>({});
  const [stocks, setStocks] = useState<Record<string, number>>({});
  const [loadingProducts, setLoadingProducts] = useState(false);
  const [productsFailed, setProductsFailed] = useState(false);
  const [searchQuery, setSearchQuery] = useState('');

  // 1. Load retailers on mount
  useEffect(() => {
    async function loadRetailers() {
      try {
        const res = await retailerService.getAll(1, 100);
        setRetailers(res.data.data.items);
      } catch (err) {
        setError('Failed to load customers.');
      } finally {
        setLoadingRetailers(false);
      }
    }
    if (!target) void loadRetailers();
  }, [target]);

  useEffect(() => {
    if (!showPicker || !retailerId) return;

    let active = true;
    setLoadingProducts(true);
    setProductsFailed(false);
    setStocks({});
    setPrices({});
    setSkus([]);

    async function loadProducts() {
      try {
        const skusRes = await skuService.getAll(1, 50, searchQuery, true);
        const visible = skusRes.data.data.items;
        if (!active || !visible.length) return;
        const [pricesRes, stocksRes] = await Promise.all([
          pricingService.getPrices(retailerId, 1, 100, visible.map(s => s.id)),
          // Inventory visibility is optional for sales. The API still enforces it.
          canReadInventory ? inventoryService.getStocks(1, 100).catch(() => null) : null,
        ]);
        if (!active) return;

        const refs: OrderReference[] = pricesRes.data.data.items;
        if (refs.some(p => p.retailer_id !== retailerId)) throw new Error('Customer changed');
        setSkus(visible);
        setPrices(Object.fromEntries(refs.map(p => [p.sku_id, p])));
        setCurrency(refs[0]?.currency || null);
        if (stocksRes) {
          setStocks(Object.fromEntries(stocksRes.data.data.items.map(s => [s.sku_code, s.quantity_on_hand])));
        }
      } catch (error) {
        if (active && isAxiosError(error) && [401, 403].includes(error.response?.status ?? 0)) {
          setDenied(true);
        }
        if (active) setProductsFailed(true);
      } finally {
        if (active) setLoadingProducts(false);
      }
    }

    void loadProducts();
    return () => { active = false; };
  }, [showPicker, retailerId, searchQuery, canReadInventory, sessionGeneration]);

  // If retailer changes, clear items (prices might be different)
  useEffect(() => {
    if (!target) setItems([]);
  }, [retailerId, target]);

  const addProduct = (sku: SKU) => {
    const reference = prices[sku.id];
    if (reference && (reference.retailer_id !== retailerId || reference.sku_code !== sku.sku_code ||
        reference.in_stock === false || (reference.order_reference && !reference.price))) return;
    const existing = items.find((i) => i.sellable_unit_id === sku.id);
    if (existing) {
      setItems(items.map((i) =>
        i.sellable_unit_id === sku.id
          ? { ...i, quantity: i.quantity + 1 }
          : i
      ));
    } else {
      setItems([...items, {
        sellable_unit_id: sku.id,
        sku_code: sku.sku_code,
        name: sku.name,
        quantity: 1,
        reference,
        price: reference?.price || null,
        stock: canReadInventory ? stocks[sku.sku_code] : undefined
      }]);
    }
    setShowPicker(false);
  };

  const updateQuantity = (sellableUnitId: string, quantity: number) => {
    if (quantity <= 0) {
      setItems(items.filter((i) => i.sellable_unit_id !== sellableUnitId));
    } else {
      setItems(items.map((i) =>
        i.sellable_unit_id === sellableUnitId ? { ...i, quantity } : i
      ));
    }
  };

  const removeItem = (sellableUnitId: string) => {
    setItems(items.filter((i) => i.sellable_unit_id !== sellableUnitId));
  };

  const formatCurrency = (amount: string) => formatMoney(amount, currency);
  const orderItems: WholesalerOrderItemCreate[] = items.map(i => ({
    sellable_unit_id: i.sellable_unit_id, sku_code: i.sku_code, quantity: i.quantity,
  }));

  if (denied) return <p role="alert">Customer prices unavailable. Verify your access before continuing.</p>;
  if (storageFailed) return <p role="alert">Unable to retain or verify the original request. Check Sales before continuing.</p>;

  return (
    <div>
      <PageHeader
        title={target ? 'Replace draft' : 'Create Order'}
        description="Create an order manually on behalf of a customer."
      />

      {target && <p className="break-all font-medium">Original draft #{target.id}</p>}
      <div className="mt-6 max-w-3xl space-y-6">
        {error && (
          <div className="rounded-md bg-red-50 p-4">
            <div className="flex">
              <div className="ml-3">
                <h3 className="text-sm font-medium text-red-800">Order Validation Failed</h3>
                <div className="mt-2 text-sm text-red-700">
                  <p>{error}</p>
                </div>
              </div>
            </div>
          </div>
        )}

        {/* 1. Retailer Selection */}
        <div className="rounded-lg border border-gray-200 bg-white p-6 shadow-sm">
          <h3 className="text-lg font-medium text-gray-900 mb-4">Customer</h3>
          <div>
            <label htmlFor="retailer" className="block text-sm font-medium text-gray-700">
              Select Customer
            </label>
            <select
              id="retailer"
              value={retailerId}
              onChange={(e) => {
                if (target || quoteLocked) return;
                setItems([]); setPrices({}); setSkus([]); setShowPicker(false);
                setRetailerId(e.target.value);
              }}
              className="mt-1 block w-full rounded-md border-gray-300 py-2 pl-3 pr-10 text-base focus:border-primary-500 focus:outline-none focus:ring-primary-500 sm:text-sm"
              disabled={Boolean(target) || loadingRetailers || quoteLocked}
            >
              <option value="">Select a customer...</option>
              {target && <option value={target.retailer}>{target.name}</option>}
              {retailers.map((r) => (
                <option key={r.retailer.id} value={r.retailer.id}>
                  {r.retailer.name} {r.retailer.phone ? `(${r.retailer.phone})` : ''}
                </option>
              ))}
            </select>
          </div>
        </div>

        {/* 2. Order Items */}
        <div className="rounded-lg border border-gray-200 bg-white p-6 shadow-sm">
          <div className="flex items-center justify-between mb-4">
            <h3 className="text-lg font-medium text-gray-900">Order Items</h3>
            <button
              type="button"
              onClick={() => setShowPicker(true)}
              disabled={!retailerId || quoteLocked}
              className="inline-flex items-center gap-x-1.5 rounded-md bg-primary-50 px-3 py-2 text-sm font-semibold text-primary-600 shadow-sm hover:bg-primary-100 disabled:opacity-50 disabled:cursor-not-allowed"
            >
              <PlusIcon className="-ml-0.5 h-5 w-5" aria-hidden="true" />
              Add Product
            </button>
          </div>

          {accepted && <p className="text-sm text-amber-800">Original accepted prices. Result pending verification, not a live quote or a confirmed order.</p>}
          {items.length === 0 ? (
            <p className="text-sm text-gray-500 text-center py-4 border-2 border-dashed border-gray-200 rounded-lg">
              {retailerId ? 'Click "Add Product" to start building the order.' : 'Select a customer first to add products.'}
            </p>
          ) : (
            <ul className="divide-y divide-gray-200">
              {items.map((item) => (
                <li key={item.sellable_unit_id} className="flex py-4">
                  <div className="ml-3 flex flex-1 flex-col">
                    <div>
                      <div className="flex justify-between text-base font-medium text-gray-900">
                        <h3>{item.name}</h3>
                        <p className="ml-4">
                          {!accepted && item.price && item.reference && <span className="block text-xs">{referenceNote(item.reference)}</span>}
                          {accepted ? formatMoney(accepted.lines.find(line => line.sku_id === item.sellable_unit_id)!.unit_price, accepted.currency)
                            : item.price ? formatCurrency(item.price) : <span className="text-sm text-gray-600">
                            {item.priceUpdated ? 'Review the server quote for the updated price' : 'No Price'}
                          </span>}
                        </p>
                      </div>
                      <p className="mt-1 text-sm text-gray-500 font-mono">{item.sku_code}</p>
                      {canEditBasePrice && customer && (
                        <button type="button" className="mt-2 text-sm text-primary-700 underline" disabled={quoteLocked}
                          onClick={() => setPriceItem({ item, retailerId, generation: sessionGeneration })}>Open Pricing for {item.sku_code}</button>
                      )}
                    </div>
                    <div className="flex flex-1 items-end justify-between text-sm">
                      <div className="flex items-center gap-3">
                        <div className="flex items-center rounded-md border border-gray-300">
                          <button
                            type="button"
                            className="px-2 py-1 text-gray-600 hover:bg-gray-50 rounded-l-md"
                            disabled={quoteLocked} onClick={() => updateQuantity(item.sellable_unit_id, item.quantity - 1)}
                          >-</button>
                          <span className="px-2 py-1 text-center min-w-[2.5rem] font-medium border-x border-gray-300">
                            {item.quantity}
                          </span>
                          <button
                            type="button"
                            className="px-2 py-1 text-gray-600 hover:bg-gray-50 rounded-r-md"
                            disabled={quoteLocked} onClick={() => updateQuantity(item.sellable_unit_id, item.quantity + 1)}
                          >+</button>
                        </div>
                        {!accepted && canReadInventory && item.stock !== undefined && (
                          <span className={`text-xs ${!item.reference?.available_after_opening_case && item.quantity > item.stock ? 'text-red-600 font-medium' : 'text-gray-500'}`}>
                            {item.reference?.available_after_opening_case ? 'Available after case opening' : item.stock + ' in stock'}
                          </span>
                        )}
                      </div>

                      <div className="flex">
                        <button
                          type="button"
                          disabled={quoteLocked} onClick={() => removeItem(item.sellable_unit_id)}
                          className="font-medium text-red-600 hover:text-red-500 flex items-center"
                        >
                          <TrashIcon className="h-4 w-4 mr-1" />
                          Remove
                        </button>
                      </div>
                    </div>
                  </div>
                </li>
              ))}
            </ul>
          )}
        </div>

        {/* 3. Notes & Summary */}
        <div className="rounded-lg border border-gray-200 bg-white p-6 shadow-sm space-y-4">
          <div>
            <label htmlFor="notes" className="block text-sm font-medium text-gray-700">
              Order Notes
            </label>
            <div className="mt-1">
              <textarea
                id="notes" disabled={quoteLocked}
                rows={3}
                className="block w-full rounded-md border-gray-300 shadow-sm focus:border-primary-500 focus:ring-primary-500 sm:text-sm"
                value={notes}
                onChange={(e) => { if (!quoteLocked) setNotes(e.target.value); }}
                placeholder="Optional notes for this order"
              />
            </div>
          </div>

          {!accepted && <div className="border-t border-gray-200 pt-4">
            <div className="flex justify-between text-base font-medium text-gray-900">
              <p>Estimated Total</p>
              <p>Review the server quote below</p>
            </div>
            <p className="mt-0.5 text-sm text-gray-500">
              Pricing is validated server-side. Errors will be shown if prices are missing or stock is insufficient.
            </p>
          </div>}

          <div className="pt-4 flex justify-end gap-3">
            <button
              type="button"
              onClick={() => navigate('/orders')}
              className="rounded-md border border-gray-300 bg-white py-2 px-4 text-sm font-medium text-gray-700 shadow-sm hover:bg-gray-50"
            >
              Cancel
            </button>
            <QuoteConsent
              catalogOrder
              canSubmit={target ? current : undefined}
              initialPending={target?.saved}
              onPendingChange={target ? pending => {
                if (!current()) throw new Error('Access changed');
                if (!pending) {
                  if (original.current) clearPending(original.current);
                  original.current = null;
                  return;
                }
                const saved: Saved = {
                  version: 1, kind: 'replace', key: pending.key, scope: target.scope, quote: pending.quote,
                  relationship: { retailer: retailerId, binding: target.binding },
                  body: { items: orderItems, ...(notes && { notes }), quote_token: pending.quote.quote_token },
                };
                try { savePending(saved); }
                catch (error) { setStorageFailed(true); throw error; }
                original.current = saved;
              } : undefined}
              key={retailerId + ':' + priceUpdate}
              intent={JSON.stringify({ replacing, retailerId, orderItems, notes })}
              onLockChange={locked => {
                setQuoteLocked(locked);
                setAccepted(locked ? original.current?.quote : undefined);
              }}
              disabled={!items.length || !retailerId || !hasCreatePermission}
              replacing={Boolean(replacing)}
              preview={async () => {
                try {
                  const quote = (await orderService.preview({
                    retailer_id: retailerId, items: orderItems, ...(replacing && { replaces_order_id: replacing }),
                  })).data.data;
                  if (target && (!current() || !matchesReplacement(quote, target.id, orderItems))) {
                    throw new Error('The quote does not match this draft. Review the original order.');
                  }
                  return quote;
                } catch (error) {
                  if (isAxiosError(error)) {
                    const { status, data } = error.response ?? {};
                    if (status === 401 || status === 403) setDenied(true);
                    if (status === 409 && data?.code === 'BASE_PRICE_REQUIRED') {
                      const selection = items.length === 1 ? `SKU ${items[0].sku_code}` : 'One of the selected SKUs';
                      throw new Error(`${selection} is missing a base price. Open Pricing on the affected SKU, or ask someone with pricing access. Then review the server quote again.`);
                    }
                    if (status === 422 && data?.code === 'QUOTE_DUPLICATE_LINE') {
                      throw new Error('The same SKU occurs more than once. Combine its quantities on one line, then review the quote again.');
                    }
                  }
                  throw error;
                }
              }}
              submit={async (quote, key) => {
                if (target) {
                  const saved = original.current;
                  const stored = readPending(target.scope, 'replace');
                  if (!current() || !saved || saved.key !== key || quote.quote_token !== saved.body.quote_token ||
                      stored.error || JSON.stringify(stored.value) !== JSON.stringify(saved)) {
                    setStorageFailed(true);
                    throw new Error(retentionError);
                  }
                  const response = await orderService.replaceDraft(target.id, {
                    ...saved.body, retailer_id: target.retailer, notes: saved.body.notes ?? null,
                  }, key).catch(error => {
                    if ([401, 403].includes(error.response?.status)) setDenied(true);
                    throw error;
                  });
                  const result = response.data.data;
                  if (!current() || !result.id || result.replaces_order_id !== target.id ||
                      result.retailer_id !== target.retailer || result.wholesaler_id !== user?.tenant_id) {
                    throw new Error('Check the result in Sales');
                  }
                  clearPending(saved);
                  original.current = null;
                } else {
                  await orderService.create({ retailer_id: retailerId, items: orderItems, notes: notes || null, quote_token: quote.quote_token }, key);
                }
                navigate('/orders');
              }}
            />
          </div>
        </div>
      </div>

      {priceItem && customer && canEditBasePrice && priceItem.retailerId === retailerId &&
        priceItem.generation === sessionGeneration && (
        <BasePriceDialog key={sessionGeneration + ':' + priceItem.item.sellable_unit_id}
          skuId={priceItem.item.sellable_unit_id} skuCode={priceItem.item.sku_code} customerName={customer.name}
          generation={priceItem.generation} onClose={() => setPriceItem(null)} onSaved={() => {
            setItems(current => current.map(item => item.sellable_unit_id === priceItem.item.sellable_unit_id
              ? { ...item, price: null, priceUpdated: true } : item));
            setPriceUpdate(current => current + 1);
            setPriceItem(null);
          }} />
      )}
      {/* Product Picker Modal */}
      {showPicker && (
        <div className="fixed inset-0 z-10 flex items-center justify-center bg-black/40">
          <div className="w-full max-w-2xl rounded-lg bg-white p-6 shadow-xl max-h-[80vh] flex flex-col">
            <div className="mb-4 flex items-center justify-between border-b pb-4">
              <h2 className="text-lg font-medium text-gray-900">Select Product</h2>
              <button onClick={() => setShowPicker(false)} className="text-gray-400 hover:text-gray-500">
                <span className="sr-only">Close</span>
                &times;
              </button>
            </div>

            <div className="mb-4">
              <input
                type="text"
                placeholder="Search SKUs..."
                className="w-full rounded-md border-gray-300 shadow-sm focus:border-primary-500 focus:ring-primary-500 sm:text-sm"
                value={searchQuery}
                onChange={(e) => setSearchQuery(e.target.value)}
              />
            </div>

            <div className="flex-1 overflow-y-auto">
              {loadingProducts ? (
                <div className="text-center py-4 text-gray-500">Loading products...</div>
              ) : productsFailed ? (
                <div role="alert" className="text-center py-4 text-red-700">Could not load products or prices. Close and reopen the product picker to try again.</div>
              ) : skus.length === 0 ? (
                <div className="text-center py-4 text-gray-500">No products found.</div>
              ) : (
                <ul className="divide-y divide-gray-200">
                  {skus.map((sku) => {
                    const reference = prices[sku.id];
                    const price = reference?.price;
                    const blocked = ((reference?.order_reference && !price) ||
                      reference?.in_stock === false);
                    const stock = canReadInventory ? stocks[sku.sku_code] : undefined;

                    return (
                      <li key={sku.id} className="py-4 flex justify-between items-center hover:bg-gray-50 px-2 rounded-md">
                        <div className="flex items-center gap-3">
                          <div className="flex h-10 w-10 flex-shrink-0 items-center justify-center rounded-lg bg-gray-100">
                            <ShoppingBagIcon className="h-5 w-5 text-gray-400" />
                          </div>
                          <div>
                            <p className="text-sm font-medium text-gray-900">{sku.name}</p>
                            <div className="flex items-center gap-2 mt-0.5 text-xs">
                              <span className="text-gray-500 font-mono">{sku.sku_code}</span>
                              <span className="text-gray-500">{sku.package_quantity} {sku.unit}</span>
                              {stock !== undefined && (
                                <>
                                  <span className="text-gray-300">&bull;</span>
                                  <span className={reference?.available_after_opening_case || stock > 0 ? 'text-green-600' : 'text-red-600'}>{reference?.in_stock === false ? 'Out of stock' : reference?.available_after_opening_case ? 'Available after case opening' : stock + ' in stock'}</span>
                                </>
                              )}
                            </div>
                          </div>
                        </div>
                        <div className="flex items-center gap-4">
                          <div className="text-right">
                            {reference && <span className="block text-xs">{referenceNote(reference)}</span>}
                            {price ? (
                              <span className="text-sm font-medium text-gray-900">{formatCurrency(price)}</span>
                            ) : (
                              <span className="text-sm font-medium text-red-600">{blocked ? 'Unavailable' : 'No price set'}</span>
                            )}
                          </div>
                          <button
                            type="button"
                            disabled={blocked}
                            onClick={() => addProduct(sku)}
                            className="rounded border border-gray-300 bg-white px-2.5 py-1.5 text-xs font-medium text-gray-700 shadow-sm hover:bg-gray-50 focus:outline-none"
                          >
                            Add
                          </button>
                        </div>
                      </li>
                    );
                  })}
                </ul>
              )}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
