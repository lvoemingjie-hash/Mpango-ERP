import { api } from '@/services/api';
import type { ApiResponse } from '@/types/api';
import type { RetailerPriceListData, RetailerPriceView, SetPriceRequest, SetPriceResponse } from '@/types/pricing';

export type OrderReference = Pick<RetailerPriceView, 'sku_id' | 'retailer_id' | 'sku_code' | 'price' | 'currency' | 'price_source' | 'unorderable_reason'> & {
  order_reference?: boolean;
  in_stock?: boolean;
  available_after_opening_case?: boolean;
};

type PricesFor<T> = T extends string[] ? { items: OrderReference[]; total: number } : RetailerPriceListData;

export const pricingService = {
  getPrices: <T extends string[] | undefined = undefined>(retailerId: string, page = 1, size = 50, orderSkus?: T) =>
    api.get<ApiResponse<PricesFor<T>>>('/pricing/prices', {
      params: { retailer_id: retailerId, page, size, ...(orderSkus?.length ? { order_skus: orderSkus.join(',') } : {}) },
    }),

  setPrice: (data: SetPriceRequest) =>
    api.put<ApiResponse<SetPriceResponse>>('/pricing/prices', data),

  setBasePrice: (skuId: string, price: string, expected_revision: number, config?: { localPricingFeedback: true }) =>
    api.put(`/pricing/base-prices/${skuId}`, { price, expected_revision }, config),
};
