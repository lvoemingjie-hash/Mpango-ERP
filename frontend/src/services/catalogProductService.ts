import { api } from '@/services/api';
import type { ApiResponse, PaginatedData } from '@/types/api';
import type { ProductImageMetadata } from '@/services/productImageService';

export interface SellableUnit {
  display_label?: string | null;
  base_price?: string | null;
  pricing_revision?: number;
  id: string;
  catalog_product_id: string;
  sku_code: string;
  unit: string;
  package_quantity: number;
  is_active: boolean;
  created_at: string;
  updated_at: string;
}

export interface CatalogProduct {
  image_revision?: number;
  image?: ProductImageMetadata | null;
  id: string;
  name: string;
  description: string | null;
  category: string | null;
  is_active: boolean;
  sellable_units: SellableUnit[];
  created_at: string;
  updated_at: string;
}

export interface SellableUnitInput {
  sku_code: string;
  unit: string;
  package_quantity: number;
  is_active?: boolean;
}

export interface CatalogProductCreateRequest {
  name: string;
  description?: string;
  category?: string;
  is_active?: boolean;
  sellable_units: SellableUnitInput[];
}

export interface CatalogProductUpdateRequest {
  name?: string;
  description?: string;
  category?: string;
  is_active?: boolean;
}

export interface SellableUnitUpdateRequest {
  display_label?: string | null;
  unit?: string;
  package_quantity?: number;
  is_active?: boolean;
}

export interface CaseBottleBinding {
  id: string;
  case_sku_id: string;
  bottle_sku_id: string;
  bottles_per_case: number;
}

export const catalogProductService = {
  listCaseBottleBindings: (productId: string) =>
    api.get<ApiResponse<CaseBottleBinding[]>>(`/catalog-products/${productId}/case-bottle-bindings`),
  linkCaseAndBottle: (productId: string, caseSkuId: string, bottleSkuId: string) =>
    api.post<ApiResponse<CaseBottleBinding>>(`/catalog-products/${productId}/case-bottle-bindings`, {
      case_sku_id: caseSkuId,
      bottle_sku_id: bottleSkuId,
    }),
  getAll: (page = 1, size = 50, q?: string, is_active?: boolean) =>
    api.get<ApiResponse<PaginatedData<CatalogProduct>>>('/catalog-products', {
      params: { page, size, ...(q ? { q } : {}), ...(is_active !== undefined ? { is_active } : {}) },
    }),
  create: (data: CatalogProductCreateRequest) =>
    api.post<ApiResponse<CatalogProduct>>('/catalog-products', data),
  update: (productId: string, data: CatalogProductUpdateRequest) =>
    api.put<ApiResponse<CatalogProduct>>(`/catalog-products/${productId}`, data),
  addSellableUnit: (productId: string, data: SellableUnitInput) =>
    api.post<ApiResponse<CatalogProduct>>(`/catalog-products/${productId}/sellable-units`, data),
  updateSellableUnit: (
    productId: string,
    sellableUnitId: string,
    data: SellableUnitUpdateRequest,
  ) => api.put<ApiResponse<CatalogProduct>>(
    `/catalog-products/${productId}/sellable-units/${sellableUnitId}`,
    data,
  ),
};
