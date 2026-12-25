import { api } from '@/services/api';
import type { ApiResponse, PaginatedData } from '@/types/api';
import type { Order, WholesalerOrderCreateRequest } from '@/types/order';
import type { OrderPrintView } from '@/types/print';
import type { ServerQuote } from '@/types/pricing';

export type PaymentMethod = 'cash' | 'transfer' | 'credit';

export interface PayOrderData {
  method: PaymentMethod;
  amount: number;
  transaction_id?: string;
}

export interface PayOrderResponse {
  order_id: string;
  status: string;
  payment_id?: string;
  payment_amount?: string;
  payment_method?: string;
}

export interface PackSplitLine {
  group_id: string;
  case_code: string;
  bottle_code: string;
  cases_opened: number;
  bottles_per_case: number;
}

export const orderService = {
  getAll: (page = 1, size = 50, status?: string) =>
    api.get<ApiResponse<PaginatedData<Order>>>('/orders', {
      params: { page, size, ...(status ? { status } : {}) },
    }),

  getById: (id: string, purpose?: 'check-confirmation') =>
    api.get<ApiResponse<Order>>(`/orders/${id}`, purpose === 'check-confirmation'
      ? { confirmationFeedback: true, headers: { 'Cache-Control': 'no-cache' } }
      : undefined),

  preview: (data: Omit<WholesalerOrderCreateRequest, 'quote_token' | 'notes'> & { replaces_order_id?: string }) =>
    api.post<ApiResponse<ServerQuote>>('/orders/quote', data),

  create: (data: WholesalerOrderCreateRequest, key: string) =>
    api.post<ApiResponse<Order>>('/orders', data, { headers: { 'X-Idempotency-Key': key } }),

  replaceDraft: (id: string, data: WholesalerOrderCreateRequest, key: string) =>
    api.post<ApiResponse<Order>>(`/orders/${id}/replace-draft`, data, { headers: { 'X-Idempotency-Key': key } }),

  confirm: (id: string) =>
    api.post<ApiResponse<{ order_id: string; status: string }>>(`/orders/${id}/confirm`, undefined, { confirmationFeedback: true }),

  cancel: (id: string) =>
    api.post<ApiResponse<{ order_id: string; status: string }>>(`/orders/${id}/cancel`),

  /** DC-11D: structured payment data with explicit idempotency header. */
  pay: (id: string, paymentData: PayOrderData, idempotencyKey: string) =>
    api.post<ApiResponse<PayOrderResponse>>(
      `/orders/${id}/pay`,
      paymentData,
      { headers: { 'X-Idempotency-Key': idempotencyKey } },
    ),

  getPackSplit: (id: string) =>
    api.get<ApiResponse<PackSplitLine[]>>(`/orders/${id}/pack-split`),

  recordPackSplit: (id: string, splits: Pick<PackSplitLine, 'group_id' | 'cases_opened'>[]) =>
    api.post<ApiResponse<unknown>>(`/orders/${id}/pack-split`, { splits }),

  fulfill: (id: string) =>
    api.post<ApiResponse<{ order_id: string; status: string }>>(`/orders/${id}/fulfill`),

  returnOrder: (id: string) =>
    api.post<ApiResponse<{ order_id: string; status: string }>>(`/orders/${id}/return`),

  /**
   * DC-12R1-S3-S2B-I2C-I2 (Contract A, cashier/wholesaler side): read-only
   * printable order document. Server-authoritative; no client recomputation.
   */
  getPrint: (id: string) =>
    api.get<ApiResponse<OrderPrintView>>(`/orders/${encodeURIComponent(id)}/print`),
};
