"""Billing edge environment configuration and provider factory."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Optional

from bank_al_etihad_secrets import (
    BankAlEtihadCredentials,
    load_bank_al_etihad_from_secret,
)
from cors import parse_allowed_origins
from providers.bank_al_etihad_adapter import BankAlEtihadAdapter
from providers.mock_adapter import MockPaymentAdapter
from providers.port import PaymentProviderPort

PROVIDER_BANK_AL_ETIHAD = "bank_al_etihad"
PROVIDER_MOCK = "mock"


def _env(name: str) -> str | None:
    raw = os.environ.get(name)
    if raw is None:
        return None
    stripped = raw.strip()
    return stripped or None


@dataclass(frozen=True)
class BillingEdgeConfig:
    deployment_environment: str
    payment_provider: str | None
    bank_al_etihad_auth_token: str | None
    bank_al_etihad_base_url: str | None
    bank_al_etihad_capture_path: str | None
    bank_al_etihad_secret_arn: str | None
    fulfillment_queue_url: str | None
    catalog_lambda_arn: str | None
    billing_shopper_result_url: str | None
    allowed_origins: tuple[str, ...]

    def provider_name(self) -> str:
        return (self.payment_provider or "").strip().lower()

    def wants_mock(self) -> bool:
        return self.provider_name() == PROVIDER_MOCK

    def has_inline_bank_al_etihad_credentials(self) -> bool:
        """True when env alone carries a complete credential set (no secret read)."""
        return bool(
            (self.bank_al_etihad_auth_token or "").strip()
            and (self.bank_al_etihad_base_url or "").strip()
            and (self.bank_al_etihad_capture_path or "").strip()
        )

    def is_configured(self) -> bool:
        return get_payment_provider(self) is not None


def load_billing_edge_config() -> BillingEdgeConfig:
    deployment = (_env("DEPLOYMENT_ENVIRONMENT") or "prod").lower()
    return BillingEdgeConfig(
        deployment_environment=deployment,
        payment_provider=_env("PAYMENT_PROVIDER"),
        bank_al_etihad_auth_token=_env("BANK_ALETIHAD_AUTH_TOKEN"),
        bank_al_etihad_base_url=_env("BANK_ALETIHAD_BASE_URL"),
        bank_al_etihad_capture_path=_env("BANK_ALETIHAD_CAPTURE_PATH"),
        bank_al_etihad_secret_arn=_env("BANK_ALETIHAD_SECRET_ARN"),
        fulfillment_queue_url=_env("FULFILLMENT_QUEUE_URL"),
        catalog_lambda_arn=_env("CATALOG_LAMBDA_ARN"),
        billing_shopper_result_url=_env("BILLING_SHOPPER_RESULT_URL"),
        allowed_origins=tuple(parse_allowed_origins(_env("ALLOWED_ORIGINS"))),
    )


def resolve_bank_al_etihad_credentials(
    cfg: BillingEdgeConfig,
) -> Optional[BankAlEtihadCredentials]:
    """Return Payments+ credentials, inline env first, then Secrets Manager.

    Inline env wins so a local run or a dev stack needs no AWS access; the secret
    is consulted only when ``BANK_ALETIHAD_SECRET_ARN`` is set (prod). Fields are
    merged per field, so routing can be pinned in the stack while only the token
    lives in Secrets Manager. ``None`` means "not configured" — never a partial
    credential set.
    """
    inline_token = (cfg.bank_al_etihad_auth_token or "").strip()
    inline_base_url = (cfg.bank_al_etihad_base_url or "").strip()
    inline_capture_path = (cfg.bank_al_etihad_capture_path or "").strip()

    if cfg.has_inline_bank_al_etihad_credentials():
        return BankAlEtihadCredentials(
            auth_token=inline_token,
            base_url=inline_base_url,
            capture_path=inline_capture_path,
        )

    loaded = (
        load_bank_al_etihad_from_secret(cfg.bank_al_etihad_secret_arn)
        if cfg.bank_al_etihad_secret_arn
        else None
    )

    auth_token = inline_token or (loaded.auth_token if loaded else "")
    base_url = inline_base_url or (loaded.base_url if loaded else None) or ""
    capture_path = inline_capture_path or (loaded.capture_path if loaded else None) or ""
    if not auth_token or not base_url or not capture_path:
        return None
    return BankAlEtihadCredentials(
        auth_token=auth_token,
        base_url=base_url,
        capture_path=capture_path,
    )


def get_payment_provider(cfg: BillingEdgeConfig) -> Optional[PaymentProviderPort]:
    """Build the adapter for the configured provider, or ``None`` when unconfigured.

    ``PAYMENT_PROVIDER=mock`` selects the fake adapter for dev/CI. Otherwise the
    live Bank al Etihad adapter needs a token plus base URL and capture path; when
    any of them is absent the caller returns 503 ``billing_unconfigured`` rather
    than silently falling back to a fake checkout.
    """
    if cfg.wants_mock():
        return MockPaymentAdapter()
    if cfg.provider_name() != PROVIDER_BANK_AL_ETIHAD:
        return None
    credentials = resolve_bank_al_etihad_credentials(cfg)
    if credentials is None:
        return None
    return BankAlEtihadAdapter(
        auth_token=credentials.auth_token,
        base_url=str(credentials.base_url),
        capture_path=str(credentials.capture_path),
        deployment_environment=cfg.deployment_environment,
        allowed_origins=cfg.allowed_origins,
    )

