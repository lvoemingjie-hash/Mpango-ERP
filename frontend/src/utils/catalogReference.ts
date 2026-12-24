import { useAuthStore } from '@/stores/authStore';

export const bottleBan = 'Bottles are not sold separately. Choose a sealed case.';

export function referenceNote(price: { price_source?: string | null; unorderable_reason?: string | null }) {
  if (price.unorderable_reason === 'BOTTLE_SALE_DISABLED') return bottleBan;
  if (price.unorderable_reason === 'BOTTLE_PRICE_NOT_EXACT') return 'An exact bottle price is required.';
  if (price.unorderable_reason === 'BOTTLE_PRICE_REQUIRED') return 'Bottle price unavailable.';
  if (price.price_source === 'DERIVED_BASE_CASE' || price.price_source === 'DERIVED_RETAILER_CASE') {
    return 'From case price';
  }
  return '';
}

// Remount read models when their authority changes, including a new login to the same shop.
export function useCatalogScope() {
  return useAuthStore(s => JSON.stringify([s.sessionGeneration, s.tenantCode, s.retailerPortalCode,
    s.user?.tenant_id, s.user?.id, s.user?.authz_revision, s.user?.roles, s.user?.permissions]));
}
