import { httpGet, httpPost } from './client'
import type {
  BundleOffer,
  CheckoutSessionResponse,
  CreateCheckoutSessionBody,
  PurchaseRecord,
  PurchasesListResponse,
} from './types'

/** Public bundle list price (GET /billing/bundle). */
export async function getBundle(): Promise<BundleOffer> {
  return httpGet<BundleOffer>('/billing/bundle')
}

/** Signed-in student's purchase history. */
export async function getPurchases(): Promise<PurchaseRecord[]> {
  const body = await httpGet<PurchasesListResponse>('/billing/purchases')
  return body.purchases ?? []
}

/** Start card checkout for a course or bundle (amount from server). */
export async function createCheckoutSession(
  params: CreateCheckoutSessionBody,
): Promise<CheckoutSessionResponse> {
  const body: Record<string, unknown> = { productType: params.productType }
  if (params.courseId) {
    body.courseId = params.courseId
  }
  if (params.billing) {
    body.billing = params.billing
  }
  return httpPost<CheckoutSessionResponse>('/billing/checkout-session', body)
}

/**
 * Report the provider's signed result token so the API can verify it and settle the purchase.
 * Returns the settled purchase status (`paid` / `failed`).
 */
export async function checkoutComplete(
  purchaseId: string,
  resultJwt: string,
): Promise<{ status: string }> {
  return httpPost<{ status: string }>('/billing/checkout-complete', { purchaseId, resultJwt })
}

/** Poll catalog purchase row status (pending / paid / failed). */
export async function getCheckoutStatus(
  purchaseId: string,
): Promise<{ status: string }> {
  return httpPost<{ status: string }>('/billing/checkout-status', { purchaseId })
}
