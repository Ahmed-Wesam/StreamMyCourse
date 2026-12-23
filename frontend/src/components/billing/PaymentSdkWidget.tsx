import { useEffect, useRef } from 'react'

type PaymentSdkWidgetProps = {
  sdkUrl: string
  integrity: string
  checkoutToken: string
  onComplete: (resultJwt: string) => void
  onError: (message: string) => void
}

/** DOM id the provider SDK mounts its payment form into. */
const PAYMENT_CONTAINER_ID = 'payment-form'

const SDK_LOAD_ERROR_MESSAGE =
  'The secure payment form could not be loaded. Please refresh the page and try again.'

const PAYMENT_ERROR_MESSAGE =
  'The payment could not be completed. Please try again, or contact support if the problem continues.'

/** Shown when the merchant account is not provisioned for the completeMandate step. */
const COMPLETE_UNAVAILABLE_MESSAGE =
  'This payment could not be finalised because the payment provider has not enabled the final step for this account. Please contact support to complete your purchase.'

type UnifiedPaymentsShowOptions = {
  containers: { paymentSelection: string }
}

type UnifiedPayments = {
  show: (options: UnifiedPaymentsShowOptions) => Promise<unknown> | unknown
  /** Optional: absent when the merchant account is not provisioned for completeMandate. */
  complete?: (transientToken: string) => Promise<unknown> | unknown
}

/**
 * The bank's guide documents both `Accept(token)` and `accept.unifiedPayments()` as
 * awaitable (`const accept = await Accept(...)`, `const up = await accept.unifiedPayments()`).
 * Treating either as synchronous yields a promise whose `.show` is undefined, which is
 * why the first click "did nothing": no form rendered and no error surfaced.
 */
type AcceptCheckout = (
  checkoutToken: string,
) => Promise<{ unifiedPayments: () => Promise<UnifiedPayments> | UnifiedPayments }> | { unifiedPayments: () => Promise<UnifiedPayments> | UnifiedPayments }

declare global {
  interface Window {
    /** Injected by the bank's Unified Checkout SDK script; absent until that script loads. */
    Accept?: AcceptCheckout
  }
}

/**
 * Mounts the bank's Unified Checkout SDK — the script URL and SRI hash come from the server,
 * never from this bundle — and drives the checkout lifecycle:
 * `Accept(token).unifiedPayments().show()` → `complete(transientToken)`.
 *
 * The resolved value is the signed result JWT that the API verifies server-side.
 */
export function PaymentSdkWidget({ sdkUrl, integrity, checkoutToken, onComplete, onError }: PaymentSdkWidgetProps) {
  const callbacksRef = useRef({ onComplete, onError })

  useEffect(() => {
    callbacksRef.current = { onComplete, onError }
  })

  useEffect(() => {
    let cancelled = false
    const fail = (message: string) => {
      if (!cancelled) callbacksRef.current.onError(message)
    }

    if (!sdkUrl.trim() || !checkoutToken.trim()) {
      fail(SDK_LOAD_ERROR_MESSAGE)
      return
    }

    const runCheckout = async () => {
      try {
        const acceptFn = window.Accept
        if (typeof acceptFn !== 'function') {
          fail(SDK_LOAD_ERROR_MESSAGE)
          return
        }
        // Both calls are awaitable in the documented flow; awaiting is safe whether the
        // SDK returns a promise or a plain object.
        const accept = await acceptFn(checkoutToken)
        const up = await accept.unifiedPayments()
        const transientToken = await up.show({ containers: { paymentSelection: `#${PAYMENT_CONTAINER_ID}` } })
        if (cancelled) return
        if (typeof up.complete !== 'function') {
          fail(COMPLETE_UNAVAILABLE_MESSAGE)
          return
        }
        if (typeof transientToken !== 'string' || !transientToken.trim()) {
          fail(PAYMENT_ERROR_MESSAGE)
          return
        }
        const resultJwt = await up.complete(transientToken)
        if (cancelled) return
        callbacksRef.current.onComplete(String(resultJwt))
      } catch {
        fail(PAYMENT_ERROR_MESSAGE)
      }
    }

    const script = document.createElement('script')
    script.src = sdkUrl
    // The bank omits the SRI hash in some environments; only assert it when the server sent one.
    if (integrity?.trim()) {
      script.setAttribute('integrity', integrity)
    }
    script.setAttribute('crossorigin', 'anonymous')
    script.async = true

    const onLoad = () => {
      void runCheckout()
    }
    const onScriptError = () => {
      fail(SDK_LOAD_ERROR_MESSAGE)
    }
    script.addEventListener('load', onLoad)
    script.addEventListener('error', onScriptError)
    document.body.appendChild(script)

    return () => {
      cancelled = true
      script.removeEventListener('load', onLoad)
      script.removeEventListener('error', onScriptError)
      script.remove()
    }
  }, [checkoutToken, integrity, sdkUrl])

  return <div id={PAYMENT_CONTAINER_ID} data-testid="payment-sdk-container" />
}
