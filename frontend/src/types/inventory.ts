export interface StockView {
  sku_id: string;
  sku_code: string;
  sku_name: string;
  quantity_on_hand: number;
  quantity_reserved: number;
  quantity_available: number;
  orderable_quantity?: string | null;
  updated_at: string;
}

export interface AdjustmentPolicy {
  policy_version: number; owner_direct_enabled: boolean; approver_ids: string[];
}
export interface AdjustmentSnapshot {
  sku_id: string; sku_code: string; unit: string; package_quantity: string;
  stock_revision: number; policy_version: number; quantity_on_hand: string; quantity_reserved: string;
}
export interface StockAdjustment {
  id: string; requester_id: string; sellable_unit_id: string; delta: string;
  payload: AdjustmentSnapshot & {reason: string; reason_kind: string};
  policy_version: number; version: number; status: 'pending'|'approved_applied'|'rejected'|'withdrawn'|'applied_direct';
  result: null|{movement_id?:string; quantity_before?:string; quantity_after?:string; reason?:string};
  replayed: boolean;
}
export interface AdjustmentInput {
  sellable_unit_id: string; quantity_delta: string; reason_kind: string; reason: string;
  expected_stock_revision: number; expected_policy_version: number;
}

export type OpeningStockPreview = Omit<AdjustmentSnapshot, 'quantity_reserved'> & {
  quantity: string; quantity_after: string; authz_revision: number;
};

export interface OpeningStockPosting {
  quantity: string; reason: string;
  expected_stock_revision: number; expected_policy_version: number; expected_authz_revision: number;
}

export interface OpeningStockReceipt {
  sku_id: string; sku_code: string; unit: string; movement_id: string; actor_id: string;
  quantity: string; quantity_before: string; quantity_after: string;
  quantity_reserved: string; quantity_available: string; reason: string; recorded_at: string;
  independently_reviewed: false; replayed: boolean;
}
