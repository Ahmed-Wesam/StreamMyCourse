/**
 * @vitest-environment jsdom
 */
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const billingApi = vi.hoisted(() => ({
  checkoutComplete: vi.fn(),
  createCheckoutSession: vi.fn(),
  getBundle: vi.fn(),
  getPurchases: vi.fn(),
}))

const catalogApi = vi.hoisted(() => ({
  getCourse: vi.fn(),
  listPublishedCourses: vi.fn(),
}))

const sessionApi = vi.hoisted(() => ({
  hasSignedInIdToken: vi.fn(),
}))

vi.mock('../lib/api/billing', async (importOriginal) => {
  const mod = await importOriginal<typeof import('../lib/api/billing')>()
  return {
    ...mod,
    checkoutComplete: (...args: unknown[]) => billingApi.checkoutComplete(...args),
    createCheckoutSession: (...args: unknown[]) => billingApi.createCheckoutSession(...args),
    getBundle: (...args: unknown[]) => billingApi.getBundle(...args),
    getPurchases: (...args: unknown[]) => billingApi.getPurchases(...args),
  }
})

vi.mock('../lib/api/public-catalog', async (importOriginal) => {
  const mod = await importOriginal<typeof import('../lib/api/public-catalog')>()
  return {
    ...mod,
    listPublishedCourses: (...args: unknown[]) => catalogApi.listPublishedCourses(...args),
  }
})

vi.mock('../lib/api/catalog', async (importOriginal) => {
  const mod = await importOriginal<typeof import('../lib/api/catalog')>()
  return {
    ...mod,
    getCourse: (...args: unknown[]) => catalogApi.getCourse(...args),
  }
})

vi.mock('../lib/api/session', () => ({
  hasSignedInIdToken: () => sessionApi.hasSignedInIdToken(),
}))

import CheckoutPage from './CheckoutPage'
import { ApiError } from '../lib/api/client'

const SDK_URL = 'https://sdk.example.test/unified-checkout.js'
const SDK_INTEGRITY = 'sha384-mock'

function renderCheckout(path: string) {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <Routes>
        <Route path="/checkout" element={<CheckoutPage />} />
        <Route path="/login" element={<div data-testid="login-page" />} />
        <Route path="/billing/result" element={<div data-testid="billing-result-page" />} />
      </Routes>
    </MemoryRouter>,
  )
}

const publishedCourses = [
  { id: 'c1', title: 'Research Methodology', description: 'd', amountMinor: 50_000 },
  { id: 'c2', title: 'Statistics & SPSS', description: 'd', amountMinor: 50_000 },
  { id: 'c3', title: 'Scientific Writing', description: 'd', amountMinor: 50_000 },
  { id: 'c4', title: 'Systematic Reviews & Meta-Analysis', description: 'd', amountMinor: 50_000 },
]

const mockPaymentSession = {
  checkoutId: 'capture-context-token',
  integrity: SDK_INTEGRITY,
  sdkUrl: SDK_URL,
  shopperResultUrl: 'https://student.example.com/billing/result',
  purchaseId: 'purchase-1',
  amountMinor: 150_000,
  currency: 'JOD',
}

async function fillCheckoutForm() {
  fireEvent.change(await screen.findByLabelText(/^First name/i), { target: { value: 'Ada' } })
  fireEvent.change(screen.getByLabelText(/^Surname/i), { target: { value: 'Lovelace' } })
  fireEvent.change(screen.getByLabelText(/^Street address/i), { target: { value: '1 Analytical Engine Rd' } })
  fireEvent.change(screen.getByLabelText(/^City/i), { target: { value: 'Amman' } })
  fireEvent.change(screen.getByLabelText(/^State \/ region/i), { target: { value: 'Amman' } })
  fireEvent.change(screen.getByLabelText(/^Postcode/i), { target: { value: '11118' } })
  fireEvent.change(screen.getByLabelText(/^Country/i), { target: { value: 'JO' } })
  fireEvent.click(screen.getByLabelText(/Terms & Conditions/i))
  fireEvent.click(screen.getByLabelText(/Privacy Policy/i))
  fireEvent.click(screen.getByLabelText(/Refund Policy/i))
}

/** jsdom never fetches external scripts, so drive the SDK load event by hand. */
async function dispatchSdkLoad(): Promise<void> {
  // The widget appends the script inside a useEffect, so it may not exist on the first
  // tick under parallel load. Wait for it rather than reading synchronously.
  const script = await waitFor(() => {
    const node = document.querySelector<HTMLScriptElement>(`script[src="${SDK_URL}"]`)
    expect(node).toBeTruthy()
    return node!
  })
  await act(async () => {
    script.dispatchEvent(new Event('load'))
    await Promise.resolve()
  })
}

function stubProviderSdk(resultJwt = 'result-jwt-1') {
  const complete = vi.fn(async () => resultJwt)
  const show = vi.fn(async () => 'transient-token-1')
  const unifiedPayments = vi.fn(() => ({ show, complete }))
  vi.stubGlobal('Accept', vi.fn(() => ({ unifiedPayments })))
  return { show, complete }
}

describe('CheckoutPage', () => {
  beforeEach(() => {
    billingApi.checkoutComplete.mockReset()
    billingApi.checkoutComplete.mockResolvedValue({ status: 'paid' })
    billingApi.createCheckoutSession.mockReset()
    billingApi.getBundle.mockReset()
    billingApi.getPurchases.mockReset()
    catalogApi.getCourse.mockReset()
    catalogApi.listPublishedCourses.mockReset()
    sessionApi.hasSignedInIdToken.mockReset()
    sessionApi.hasSignedInIdToken.mockResolvedValue(true)
    billingApi.getBundle.mockResolvedValue({ amountMinor: 150_000, currency: 'JOD' })
    billingApi.getPurchases.mockResolvedValue([])
    catalogApi.listPublishedCourses.mockResolvedValue(publishedCourses)
  })

  afterEach(() => {
    cleanup()
    vi.unstubAllGlobals()
    document.querySelectorAll(`script[src="${SDK_URL}"]`).forEach((node) => node.remove())
  })

  it('shows invalid link state when productType is missing', async () => {
    renderCheckout('/checkout')
    expect(await screen.findByText(/invalid/i)).toBeTruthy()
  })

  it('shows prototype checkout hero and no PayTabs wording', async () => {
    renderCheckout('/checkout?productType=bundle')

    expect(await screen.findByText('Secure Checkout')).toBeTruthy()
    expect(screen.getByRole('heading', { name: /Complete Your/i })).toBeTruthy()
    expect(document.body.textContent?.includes('PayTabs')).toBe(false)
    expect(document.body.textContent?.includes('HyperPay')).toBe(false)
  })

  it('loads bundle summary and mounts the provider SDK after checkout-session', async () => {
    billingApi.createCheckoutSession.mockResolvedValue(mockPaymentSession)

    renderCheckout('/checkout?productType=bundle')

    expect(await screen.findByText(/150/)).toBeTruthy()
    await fillCheckoutForm()
    fireEvent.click(screen.getByTestId('checkout-submit'))

    await waitFor(() => {
      expect(billingApi.createCheckoutSession).toHaveBeenCalledWith({
        productType: 'bundle',
        billing: {
          givenName: 'Ada',
          surname: 'Lovelace',
          street: '1 Analytical Engine Rd',
          city: 'Amman',
          state: 'Amman',
          postcode: '11118',
          country: 'JO',
        },
      })
    })

    expect(await screen.findByTestId('checkout-payment-widget')).toBeTruthy()
    const container = screen.getByTestId('payment-sdk-container')
    expect(container.getAttribute('id')).toBe('payment-form')
    const script = document.querySelector<HTMLScriptElement>(`script[src="${SDK_URL}"]`)
    expect(script).toBeTruthy()
    expect(script?.getAttribute('integrity')).toBe(SDK_INTEGRITY)
    expect(script?.getAttribute('crossorigin')).toBe('anonymous')
  })

  it('reports the result token to the API and moves to the billing result page', async () => {
    billingApi.createCheckoutSession.mockResolvedValue(mockPaymentSession)
    stubProviderSdk('result-jwt-1')

    renderCheckout('/checkout?productType=bundle')

    expect(await screen.findByText(/150/)).toBeTruthy()
    await fillCheckoutForm()
    fireEvent.click(screen.getByTestId('checkout-submit'))

    expect(await screen.findByTestId('checkout-payment-widget')).toBeTruthy()
    await dispatchSdkLoad()

    await waitFor(() => {
      expect(billingApi.checkoutComplete).toHaveBeenCalledWith('purchase-1', 'result-jwt-1')
    })
    expect(await screen.findByTestId('billing-result-page')).toBeTruthy()
  })

  it('surfaces an error and stays on checkout when completion fails', async () => {
    billingApi.createCheckoutSession.mockResolvedValue(mockPaymentSession)
    billingApi.checkoutComplete.mockRejectedValue(
      new ApiError('Invalid result token', 400, 'invalid_result_token'),
    )
    stubProviderSdk('bad-jwt')

    renderCheckout('/checkout?productType=bundle')

    expect(await screen.findByText(/150/)).toBeTruthy()
    await fillCheckoutForm()
    fireEvent.click(screen.getByTestId('checkout-submit'))

    expect(await screen.findByTestId('checkout-payment-widget')).toBeTruthy()
    await dispatchSdkLoad()

    const alert = await screen.findByTestId('checkout-payment-error')
    expect(alert.textContent).toMatch(/could not verify the payment result/i)
    expect(screen.queryByTestId('billing-result-page')).toBeNull()
  })

  it('prompts sign in when viewer is logged out', async () => {
    sessionApi.hasSignedInIdToken.mockResolvedValue(false)

    renderCheckout('/checkout?productType=bundle')

    expect(await screen.findByRole('button', { name: /Sign in to continue/i })).toBeTruthy()
    expect(screen.queryByTestId('checkout-submit')).toBeNull()
  })

  it('loads course checkout params', async () => {
    catalogApi.getCourse.mockResolvedValue({
      id: 'c2',
      title: 'Statistics & SPSS',
      description: 'd',
      status: 'PUBLISHED',
      amountMinor: 49_000,
    })

    renderCheckout('/checkout?productType=course&courseId=c2')

    await waitFor(() => {
      expect(document.querySelector('.hsc-product')?.textContent).toBe('Statistics & SPSS')
      expect(document.querySelector('.os-total-price')?.textContent).toMatch(/49/)
    })
  })
})
