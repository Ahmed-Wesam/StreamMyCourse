"""Mock payment adapter — no outbound HTTP (dev/CI only)."""

from __future__ import annotations

from domain.checkout_billing import CheckoutBillingContact
from domain.events import BillingDomainEvent
from providers.port import (
    CheckoutCompletion,
    CheckoutProduct,
    CheckoutSessionResult,
)

# Opaque checkout id kept stable so the student SPA contract does not churn here.
_MOCK_CHECKOUT_ID = "MOCK-CHECKOUT"
_MOCK_SDK_URL = "https://mock-checkout.invalid/v1/sdk.js?checkoutId=MOCK-CHECKOUT"

# Shape-only stand-in for the per-checkout capture-context JWK. The mock never
# verifies a signature, so the key material is irrelevant — it only has to be a
# non-empty object so the edge's "no JWK means no verification" guard passes.
MOCK_CHECKOUT_JWK: dict[str, str] = {
    "kty": "RSA",
    "n": "mock-modulus-not-a-real-key",
    "e": "AQAB",
}

# Deterministic stand-in for the acquirer-minted capture-context ``jti`` so tests can
# assert that the edge persists and logs it. The live adapter reads the real value
# out of the capture context; nothing here is trusted for verification.
MOCK_CHECKOUT_JTI = "MOCK-CHECKOUT-JTI"


class MockPaymentAdapter:
    """Fake payment provider for local runs and CI.

    Satisfies ``PaymentProviderPort`` without contacting an acquirer. Checkout
    creation returns a fixed session; ``complete_checkout`` always reports a paid
    outcome for the amount it was asked to verify.
    """

    def create_checkout(
        self,
        *,
        user_sub: str,
        purchase_id: str,
        product_type: str,
        course_id: str | None,
        product: CheckoutProduct,
        customer_email: str,
        billing: CheckoutBillingContact,
    ) -> CheckoutSessionResult:
        _ = user_sub, purchase_id, product_type, course_id, product, customer_email, billing
        return CheckoutSessionResult(
            checkout_id=_MOCK_CHECKOUT_ID,
            sdk_url=_MOCK_SDK_URL,
            integrity="sha384-mock",
            checkout_jwk=dict(MOCK_CHECKOUT_JWK),
            checkout_jti=MOCK_CHECKOUT_JTI,
        )

    def complete_checkout(
        self,
        *,
        result_jwt: str,
        checkout_jwk: dict,
        expected_amount_minor: int,
        expected_currency: str,
    ) -> CheckoutCompletion:
        _ = result_jwt, checkout_jwk
        return CheckoutCompletion(
            status="paid",
            provider_tran_ref=_MOCK_CHECKOUT_ID,
            amount_minor=int(expected_amount_minor),
            currency=(expected_currency or "").strip().upper() or None,
        )

    def parse_webhook(
        self,
        raw_body: bytes,
        *,
        deployment_environment: str,
        payload_digest: str = "",
    ) -> list[BillingDomainEvent]:
        _ = raw_body, deployment_environment, payload_digest
        raise NotImplementedError()
