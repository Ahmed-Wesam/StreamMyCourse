"""Payment provider adapters.

Provider-neutral names are re-exported here; concrete adapters are imported from
their own modules (``providers.bank_al_etihad_adapter``,
``providers.mock_adapter``) so this package stays a thin facade over
``providers.port``.
"""

from providers.port import (
    BillingUnconfiguredError,
    CheckoutCompletion,
    CheckoutProduct,
    CheckoutSessionResult,
    PaymentProviderPort,
)

__all__ = [
    "BillingUnconfiguredError",
    "CheckoutCompletion",
    "CheckoutProduct",
    "CheckoutSessionResult",
    "PaymentProviderPort",
]
