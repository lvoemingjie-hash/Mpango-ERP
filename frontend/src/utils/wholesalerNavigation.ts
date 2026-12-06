import type { CurrentUserData } from '@/types/auth';

export const STOCK_ADJUSTMENT_SECTIONS = {
  request: 'request-stock-adjustment',
  list: 'stock-requests',
} as const;

/** Discoverability from the effective permissions returned by /auth/me. */
export function wholesalerNavigation(user: CurrentUserData | null) {
  const granted = (permission: string) => Boolean(
    user?.permissions?.includes(permission) && (user.staff_state == null || user.staff_state === 'active'),
  );
  const owner = user?.is_owner === true;
  const stock = granted('inventory:read');
  const products = granted('skus:read');
  const customers = granted('retailers:read');
  const payments = granted('payments:read');
  const adjustmentAccess = (permission: string) => owner || (user?.staff_state === 'active' && granted(permission));
  // The shared adjustment page loads the stock picker and the requests list.
  const stockRequests = stock && adjustmentAccess('inventory:adjustments:read');

  return {
    sales: granted('orders:read'),
    products,
    addProducts: products && granted('skus:create'),
    stock,
    finance: granted('finance:read'),
    payments,
    declarations: payments,
    confirmDeclarations: payments && granted('payments:confirm_declaration'),
    customers,
    inviteCustomers: granted('invitations:create'),
    // Pricing fetches the customer picker before it can read prices.
    pricing: customers && granted('pricing:read'),
    stockRequests,
    requestStock: stockRequests && adjustmentAccess('inventory:adjustments:request'),
    reviewStock: stockRequests && adjustmentAccess('inventory:adjustments:approve'),
    team: owner,
  };
}
