"""Payment provider port (neutral one-time checkout).

The port deliberately carries no acquirer vocabulary: a provider starts a hosted
checkout and later turns a shopper-returned result token into a neutral
``CheckoutCompletion``. Trust decisions (signature, amount, currency, status)
belong to the adapter that knows the provider's token format.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from domain.checkout_billing import CheckoutBillingContact


class BillingUnconfiguredError(Exception):
    """Raised when provider credentials or routes are missing (maps to 503)."""


@dataclass(frozen=True)
class CheckoutCompletion:
    """Outcome of a verified provider result token.

    ``status`` is ``paid`` or ``failed``. ``failed`` covers authentic tokens that
    report a non-success outcome (decline, abandoned 3-D Secure); adapters raise
    instead of returning when the token itself cannot be trusted.
    """

    status: str
    provider_tran_ref: str | None = None
    amount_minor: int | None = None
    currency: str | None = None


@dataclass(frozen=True)
class CheckoutSessionResult:
    """Hosted-checkout session handed to the student SPA.

    ``checkout_jwk`` is the one-time public key the provider published for this
    checkout (from its capture context). The caller persists it with the pending
    purchase so a result token can only be verified against the checkout that
    produced it.

    ``checkout_jti`` is the acquirer-minted id from that same capture context. It is
    not a merchant reference: we cannot prove any field we send reaches the
    authorization, so this is the one value guaranteed to exist on the acquirer's
    side. Persisting and logging it gives an operator a precise search key when a
    charge and a purchase row have to be reconciled by hand.
    """

    checkout_id: str
    sdk_url: str
    integrity: str | None = None
    checkout_jwk: dict | None = None
    checkout_jti: str | None = None


@dataclass(frozen=True)
class CheckoutProduct:
    amount_minor: int
    currency: str
    description: str


@runtime_checkable
class PaymentProviderPort(Protocol):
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
        """Start a hosted checkout for one pending purchase."""

    def complete_checkout(
        self,
        *,
        result_jwt: str,
        checkout_jwk: dict,
        expected_amount_minor: int,
        expected_currency: str,
    ) -> CheckoutCompletion:
        """Verify a shopper-returned result token against this checkout's JWK."""

    def parse_webhook(
        self,
        raw_body: bytes,
        *,
        deployment_environment: str,
        payload_digest: str = "",
    ) -> list[Any]:
        """Map a provider callback payload to neutral domain events (WS3)."""
