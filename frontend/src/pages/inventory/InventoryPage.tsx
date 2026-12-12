import { isAxiosError } from 'axios';
import { useEffect, useState, useCallback } from 'react';
import { inventoryService } from '@/services/inventoryService';
import { Badge } from '@/components/ui/Badge';
import type { StockView } from '@/types/inventory';

import { PageHeader } from '@/components/layout/PageHeader';
import { EmptyState } from '@/components/ui/EmptyState';
import { useAuthStore } from '@/stores/authStore';
import { can } from '@/utils/permissions';
import { Link } from 'react-router-dom';
import { CardGridSkeleton } from '@/components/skeletons/CardGridSkeleton';
import { CubeIcon, ExclamationTriangleIcon } from '@heroicons/react/24/outline';
import { CsvExportButton } from '@/components/ui/CsvExportButton';

export function InventoryPage() {
  const user = useAuthStore((s) => s.user);
  const [stocks, setStocks] = useState<StockView[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const hasUpdatePermission = can(user,'inventory:adjustments:request');

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const res = await inventoryService.getStocks(1, 50);
      setStocks(res.data.data.items);
    } catch (error) {
      if (isAxiosError(error) && error.response?.status === 403) {
        setError('You do not have permission to view stock. Ask the Owner if you need access.');
      } else if (isAxiosError(error) && !error.response && error.code === 'ERR_NETWORK') {
        setError('Could not reach the server. Check your connection and try again.');
      } else {
        setError('Could not load stock levels. Retry, or contact support if the problem persists.');
      }
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => { load(); }, [load]);

  return (
    <div>
      <PageHeader
        title="Stock"
        description={loading ? 'Loading stock...' : `${stocks.length} SKU${stocks.length !== 1 ? 's' : ''} in stock`}
        action={
          <div className="flex flex-wrap gap-2">
            <CsvExportButton kind="inventory" />
            <Link to="/inventory/logs" className="btn-secondary text-sm">
              View Logs
            </Link>
            <button onClick={load} disabled={loading} className="btn-secondary text-sm">
              Refresh
            </button>
          </div>
        }
      />

      {loading && <CardGridSkeleton />}
      {error && (
        <div role="alert" className="mt-6 flex items-center gap-3 rounded-md bg-red-50 px-4 py-3 text-sm text-red-700">
          <span>{error}</span>
          <button
            onClick={load}
            className="inline-flex items-center gap-1 rounded-md bg-red-100 px-2 py-1 text-xs font-medium text-red-800 hover:bg-red-200"
          >
            Retry
          </button>
        </div>
      )}

      {!loading && !error && stocks.length === 0 && (
        <EmptyState
          icon={CubeIcon}
          title="No stock yet"
          description="Your warehouse is empty. Add products first, then stock levels will appear here as you create orders or adjust inventory."
          action={
            <Link to="/skus" className="btn-primary text-sm">
              Go to Products
            </Link>
          }
        />
      )}

      {!loading && !error && stocks.length > 0 && (
        <div className="mt-6 grid grid-cols-1 gap-6 sm:grid-cols-2 lg:grid-cols-3">
          {stocks.map((s) => (
            <div
              key={s.sku_id}
              className="relative flex flex-col justify-between rounded-xl border border-gray-200 bg-white p-6 shadow-sm transition-shadow hover:shadow-md"
            >
              <div>
                <div className="mb-4 flex items-start justify-between">
                  <div>
                    <p className="font-semibold text-gray-900">{s.sku_name}</p>
                    <p className="text-xs font-mono text-gray-500">{s.sku_code}</p>
                  </div>
                  <Badge
                    variant={
                      s.quantity_available > 0
                        ? s.quantity_available < 10
                          ? 'yellow'
                          : 'green'
                        : 'red'
                    }
                  >
                    {s.quantity_available > 0
                      ? (s.quantity_available < 10 ? 'Low Stock' : 'In Stock')
                      : 'Out of Stock'}
                  </Badge>
                </div>
              </div>

              <div className="mt-4 flex items-center justify-between border-t border-gray-100 pt-4">
                <div>
                  <p className="text-xs text-gray-500">On Hand</p>
                  <p className="font-medium text-gray-900">{s.quantity_on_hand}</p>
                </div>
                <div>
                  <p className="text-xs text-gray-500">Reserved</p>
                  <p className="font-medium text-gray-900">{s.quantity_reserved}</p>
                </div>
                <div className="text-right">
                  <p className="text-xs text-gray-500">{s.orderable_quantity == null ? 'Available' : 'Unreserved on hand'}</p>
                  <div className="flex items-center justify-end gap-1">
                    <p className={`font-medium ${s.quantity_available < 10 ? 'text-red-600 font-bold' : 'text-gray-900'}`}>
                      {s.quantity_available}
                    </p>
                    {s.quantity_available < 10 && (
                      <ExclamationTriangleIcon className="h-4 w-4 text-red-500" title="Low Stock" />
                    )}
                  </div>
                </div>
              </div>
              {s.orderable_quantity != null && (
                <p className="mt-2 text-sm text-gray-700">Available to order: {s.orderable_quantity}</p>
              )}

              {hasUpdatePermission && (
                <div className="mt-4 border-t border-gray-100 pt-3 flex justify-end">
                  <Link
                    to={'/inventory/adjustments?sku='+encodeURIComponent(s.sku_id)}
                    className="text-sm font-medium text-primary-600 hover:text-primary-800"
                  >
                    Request adjustment
                  </Link>
                </div>
              )}
            </div>
          ))}
        </div>
      )}

    </div>
  );
}
