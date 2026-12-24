import { referenceNote, useCatalogScope } from '@/utils/catalogReference';
import { isAxiosError } from 'axios';
import { useState, useEffect } from 'react';
import { useNavigate, useSearchParams } from 'react-router-dom';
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

export function CreateOrderPage() {
  return <MerchantOrder key={useCatalogScope()} />;
}

function MerchantOrder() {
  const navigate = useNavigate();
  const [params] = useSearchParams();
  const replacing = params.get('replace');
  const user = useAuthStore((s) => s.user);
  const hasCreatePermission = user?.permissions.includes('orders:create') || user?.roles.includes('admin');

  // Form State
  const [retailerId, setRetailerId] = useState<string>(params.get('retailer') || '');
  const [items, setItems] = useState<OrderLineItem[]>([]);
  const [notes, setNotes] = useState('');
  const [priceItem, setPriceItem] = useState<{ item: OrderLineItem; retailerId: string; generation: number } | null>(null);
  const [priceUpdate, setPriceUpdate] = useState(0);
  const [quoteLocked, setQuoteLocked] = useState(false);
  const sessionGeneration = useAuthStore(s => s.sessionGeneration);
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
    loadRetailers();
  }, []);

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
          pricingService.getPrices(retailerId, 1, 100, replacing ? undefined : visible.map(s => s.id)),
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
        if (active && !replacing && isAxiosError(error) && [401, 403].includes(error.response?.status ?? 0)) {
          setDenied(true);
        }
        if (active) setProductsFailed(true);
      } finally {
        if (active) setLoadingProducts(false);
      }
    }

    void loadProducts();
    return () => { active = false; };
  }, [showPicker, retailerId, searchQuery, canReadInventory, sessionGeneration, replacing]);

  // If retailer changes, clear items (prices might be different)
  useEffect(() => {
    setItems([]);
  }, [retailerId]);

  const addProduct = (sku: SKU) => {
    const reference = prices[sku.id];
    if (reference && (reference.retailer_id !== retailerId || reference.sku_code !== sku.sku_code ||
        (!replacing && (reference.in_stock === false || (reference.order_reference && !reference.price))))) return;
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

  return (
    <div>
      <PageHeader
        title="Create Order"
        description="Create an order manually on behalf of a customer."
      />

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
                setItems([]); setPrices({}); setSkus([]); setShowPicker(false);
                setRetailerId(e.target.value);
              }}
              className="mt-1 block w-full rounded-md border-gray-300 py-2 pl-3 pr-10 text-base focus:border-primary-500 focus:outline-none focus:ring-primary-500 sm:text-sm"
              disabled={loadingRetailers || quoteLocked}
            >
              <option value="">Select a customer...</option>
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
              disabled={!retailerId}
              className="inline-flex items-center gap-x-1.5 rounded-md bg-primary-50 px-3 py-2 text-sm font-semibold text-primary-600 shadow-sm hover:bg-primary-100 disabled:opacity-50 disabled:cursor-not-allowed"
            >
              <PlusIcon className="-ml-0.5 h-5 w-5" aria-hidden="true" />
              Add Product
            </button>
          </div>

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
                          {item.price && item.reference && !replacing && <span className="block text-xs">{referenceNote(item.reference)}</span>}
                          {item.price ? formatCurrency(item.price) : <span className="text-sm text-gray-600">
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
                            onClick={() => updateQuantity(item.sellable_unit_id, item.quantity - 1)}
                          >-</button>
                          <span className="px-2 py-1 text-center min-w-[2.5rem] font-medium border-x border-gray-300">
                            {item.quantity}
                          </span>
                          <button
                            type="button"
                            className="px-2 py-1 text-gray-600 hover:bg-gray-50 rounded-r-md"
                            onClick={() => updateQuantity(item.sellable_unit_id, item.quantity + 1)}
                          >+</button>
                        </div>
                        {canReadInventory && item.stock !== undefined && (
                          <span className={`text-xs ${!item.reference?.available_after_opening_case && item.quantity > item.stock ? 'text-red-600 font-medium' : 'text-gray-500'}`}>
                            {item.reference?.available_after_opening_case ? 'Available after case opening' : item.stock + ' in stock'}
                          </span>
                        )}
                      </div>

                      <div className="flex">
                        <button
                          type="button"
                          onClick={() => removeItem(item.sellable_unit_id)}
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
                id="notes"
                rows={3}
                className="block w-full rounded-md border-gray-300 shadow-sm focus:border-primary-500 focus:ring-primary-500 sm:text-sm"
                value={notes}
                onChange={(e) => setNotes(e.target.value)}
                placeholder="Optional notes for this order"
              />
            </div>
          </div>

          <div className="border-t border-gray-200 pt-4">
            <div className="flex justify-between text-base font-medium text-gray-900">
              <p>Estimated Total</p>
              <p>Review the server quote below</p>
            </div>
            <p className="mt-0.5 text-sm text-gray-500">
              Pricing is validated server-side. Errors will be shown if prices are missing or stock is insufficient.
            </p>
          </div>

          <div className="pt-4 flex justify-end gap-3">
            <button
              type="button"
              onClick={() => navigate('/orders')}
              className="rounded-md border border-gray-300 bg-white py-2 px-4 text-sm font-medium text-gray-700 shadow-sm hover:bg-gray-50"
            >
              Cancel
            </button>
            <QuoteConsent
              catalogOrder={!replacing}
              key={retailerId + ':' + priceUpdate}
              intent={JSON.stringify({ retailerId, orderItems, notes })}
              onLockChange={setQuoteLocked}
              disabled={!items.length || !retailerId || !hasCreatePermission}
              replacing={Boolean(replacing)}
              preview={async () => {
                try {
                  return (await orderService.preview({ retailer_id: retailerId, items: orderItems })).data.data;
                } catch (error) {
                  if (isAxiosError(error)) {
                    const { status, data } = error.response ?? {};
                    if (!replacing && (status === 401 || status === 403)) setDenied(true);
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
                const data = { retailer_id: retailerId, items: orderItems, notes: notes || null, quote_token: quote.quote_token };
                if (replacing) await orderService.replaceDraft(replacing, data, key);
                else await orderService.create(data, key);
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
                    const blocked = !replacing && ((reference?.order_reference && !price) ||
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
                            {reference && !replacing && <span className="block text-xs">{referenceNote(reference)}</span>}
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
