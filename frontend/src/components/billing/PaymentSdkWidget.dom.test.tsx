/**
 * @vitest-environment jsdom
 */
import { act, cleanup, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { PaymentSdkWidget } from './PaymentSdkWidget'

const SDK_URL = 'https://sdk.example.test/unified-checkout.js'
const INTEGRITY = 'sha384-test-integrity'
const CHECKOUT_TOKEN = 'capture-context-token'

type ShowOptions = { containers: { paymentSelection: string } }

type ShowMock = (options: ShowOptions) => Promise<string>

function findInjectedScript(): HTMLScriptElement | null {
  return document.querySelector<HTMLScriptElement>(`script[src="${SDK_URL}"]`)
}

/** jsdom never fetches external scripts, so drive the SDK load event by hand. */
async function dispatchSdkLoad(): Promise<void> {
  const script = findInjectedScript()
  expect(script).toBeTruthy()
  await act(async () => {
    script!.dispatchEvent(new Event('load'))
    await Promise.resolve()
  })
}

function stubAccept(up: Record<string, unknown>) {
  const unifiedPayments = vi.fn(() => up)
  const accept = vi.fn(() => ({ unifiedPayments }))
  vi.stubGlobal('Accept', accept)
  return { accept, unifiedPayments }
}

/**
 * The bank's guide documents `Accept(...)` and `accept.unifiedPayments()` as awaitable.
 * The real SDK returns promises; a synchronous stub hides that difference entirely.
 */
function stubAsyncAccept(up: Record<string, unknown>) {
  const unifiedPayments = vi.fn(async () => up)
  const accept = vi.fn(async () => ({ unifiedPayments }))
  vi.stubGlobal('Accept', accept)
  return { accept, unifiedPayments }
}

function renderWidget(overrides?: {
  onComplete?: (resultJwt: string) => void
  onError?: (message: string) => void
}) {
  return render(
    <PaymentSdkWidget
      sdkUrl={SDK_URL}
      integrity={INTEGRITY}
      checkoutToken={CHECKOUT_TOKEN}
      onComplete={overrides?.onComplete ?? vi.fn()}
      onError={overrides?.onError ?? vi.fn()}
    />,
  )
}

describe('PaymentSdkWidget', () => {
  afterEach(() => {
    cleanup()
    vi.unstubAllGlobals()
    document.querySelectorAll(`script[src="${SDK_URL}"]`).forEach((node) => node.remove())
  })

  it('injects the SDK script from the server-provided URL with integrity and renders the container', () => {
    renderWidget()

    const script = findInjectedScript()
    expect(script).toBeTruthy()
    expect(script?.getAttribute('src')).toBe(SDK_URL)
    expect(script?.getAttribute('integrity')).toBe(INTEGRITY)
    expect(script?.getAttribute('crossorigin')).toBe('anonymous')
    expect(script?.async).toBe(true)
    expect(script?.parentElement).toBe(document.body)

    const container = screen.getByTestId('payment-sdk-container')
    expect(container.getAttribute('id')).toBe('payment-form')
  })

  it('runs Accept -> unifiedPayments -> show -> complete and reports the result token', async () => {
    const show = vi.fn<ShowMock>(async () => 'transient-token-1')
    const complete = vi.fn(async (transientToken: string) => `result-jwt:${transientToken}`)
    const { accept, unifiedPayments } = stubAccept({ show, complete })
    const onComplete = vi.fn()
    const onError = vi.fn()

    renderWidget({ onComplete, onError })
    await dispatchSdkLoad()

    await waitFor(() => {
      expect(onComplete).toHaveBeenCalledWith('result-jwt:transient-token-1')
    })
    expect(onError).not.toHaveBeenCalled()
    expect(accept).toHaveBeenCalledWith(CHECKOUT_TOKEN)
    expect(unifiedPayments).toHaveBeenCalledTimes(1)
    expect(show).toHaveBeenCalledWith({ containers: { paymentSelection: '#payment-form' } })
    expect(complete).toHaveBeenCalledWith('transient-token-1')
  })

  it('reports a clear error instead of throwing when complete() is unavailable', async () => {
    const show = vi.fn<ShowMock>(async () => 'transient-token-2')
    stubAccept({ show })
    const onComplete = vi.fn()
    const onError = vi.fn()

    renderWidget({ onComplete, onError })
    await dispatchSdkLoad()

    await waitFor(() => {
      expect(onError).toHaveBeenCalledTimes(1)
    })
    expect(onComplete).not.toHaveBeenCalled()
    expect(String(onError.mock.calls[0]?.[0])).toMatch(/support/i)
  })

  it('reports an error when show() rejects', async () => {
    const show = vi.fn<ShowMock>(async () => {
      throw new Error('sdk exploded')
    })
    stubAccept({ show, complete: vi.fn() })
    const onComplete = vi.fn()
    const onError = vi.fn()

    renderWidget({ onComplete, onError })
    await dispatchSdkLoad()

    await waitFor(() => {
      expect(onError).toHaveBeenCalledTimes(1)
    })
    expect(onComplete).not.toHaveBeenCalled()
    expect(typeof onError.mock.calls[0]?.[0]).toBe('string')
    expect(String(onError.mock.calls[0]?.[0]).length).toBeGreaterThan(0)
  })

  it('works when the SDK returns promises from Accept and unifiedPayments', async () => {
    // Regression: treating Accept/unifiedPayments as synchronous made `up.show` undefined,
    // so the first click rendered nothing and reported no error.
    const show = vi.fn<ShowMock>(async () => 'transient-token-async')
    const complete = vi.fn(async (transientToken: string) => `result-jwt:${transientToken}`)
    stubAsyncAccept({ show, complete })
    const onComplete = vi.fn()
    const onError = vi.fn()

    renderWidget({ onComplete, onError })
    await dispatchSdkLoad()

    await waitFor(() => {
      expect(onComplete).toHaveBeenCalledWith('result-jwt:transient-token-async')
    })
    expect(onError).not.toHaveBeenCalled()
    expect(show).toHaveBeenCalledWith({ containers: { paymentSelection: '#payment-form' } })
  })

  it('reports an error when Accept resolves to something without unifiedPayments', async () => {
    vi.stubGlobal('Accept', vi.fn(async () => ({})))
    const onError = vi.fn()

    renderWidget({ onError })
    await dispatchSdkLoad()

    await waitFor(() => {
      expect(onError).toHaveBeenCalledTimes(1)
    })
  })

  it('removes the injected SDK script on unmount', () => {    const { unmount } = renderWidget()
    const script = findInjectedScript()
    expect(script).toBeTruthy()

    unmount()

    expect(script?.isConnected).toBe(false)
    expect(findInjectedScript()).toBeNull()
  })
})
