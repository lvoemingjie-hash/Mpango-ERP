import { useState } from 'react';
import { Outlet } from 'react-router-dom';
import { useAuthStore } from '@/stores/authStore';

// Component tests below the layout supply its verified outlet. The integrated
// layout tests in RecoveryVisibility cover the real asynchronous gate.
export function VerifiedOrderPortal() {
  const [denied, setDenied] = useState(false);
  const { user, retailerPortalCode } = useAuthStore();
  const identity = {
    context: { user_id: user?.id, tenant_id: user?.tenant_id },
    supplier: { code: retailerPortalCode, id: user?.tenant_id },
    retailer: { id: 'fixture-retailer' },
    binding: { id: 'fixture-binding', status: 'active' },
  };
  return <Outlet context={denied ? null : { identity, deny: () => setDenied(true) }} />;
}
