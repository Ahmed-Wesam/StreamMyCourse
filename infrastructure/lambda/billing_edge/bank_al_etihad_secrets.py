"""Load Bank al Etihad (Payments+) credentials from Secrets Manager.

Prod keeps the Payments+ API key in Secrets Manager rather than in the Lambda's
environment, so a key rotation is a secret update instead of a stack update. The
secret is a JSON object::

    {"auth_token": "...", "base_url": "...", "capture_path": "..."}

Only ``auth_token`` is required; ``base_url`` and ``capture_path`` may live in the
secret, in the Lambda env, or be split between the two.

Failure is deliberately quiet: every problem (missing secret, unreadable JSON,
blank token, throttled API) resolves to ``None`` so the caller reports 503
``billing_unconfigured`` instead of failing a shopper's checkout with a 500. The
token is never logged, and neither is the secret id — an ARN identifies the
account and the key's purpose.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Optional

logger = logging.getLogger(__name__)

# Warm-Lambda cache: one Secrets Manager read per container per secret. Keyed by
# secret id so a redeploy that repoints BANK_ALETIHAD_SECRET_ARN is not served a
# stale key.
_CACHE: dict[str, "BankAlEtihadCredentials"] = {}


@dataclass(frozen=True)
class BankAlEtihadCredentials:
    """Payments+ API key plus the routing it is valid for."""

    auth_token: str
    base_url: str | None = None
    capture_path: str | None = None


def _optional_str(data: dict, key: str) -> str | None:
    value = data.get(key)
    if value is None:
        return None
    return str(value).strip() or None


def _error_code(exc: BaseException) -> str:
    """Return the botocore error code when available, else the exception type.

    Only the code is logged: ``str(exc)`` can echo request parameters, and the
    message is the one place a secret value could sneak into a log line.
    """
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        error = response.get("Error")
        if isinstance(error, dict):
            code = error.get("Code")
            if isinstance(code, str) and code.strip():
                return code.strip()
    return type(exc).__name__


def load_bank_al_etihad_from_secret(
    secret_id: str,
) -> Optional[BankAlEtihadCredentials]:
    """Fetch and parse the Payments+ secret, or ``None`` when unusable."""
    key = (secret_id or "").strip()
    if not key:
        return None
    if key in _CACHE:
        return _CACHE[key]

    try:
        import boto3
    except ImportError:
        logger.warning("boto3 unavailable; cannot load Bank al Etihad credentials")
        return None

    try:
        client = boto3.client("secretsmanager")
        response = client.get_secret_value(SecretId=key)
        raw = response.get("SecretString") or ""
        if not raw.strip():
            logger.warning(
                "Bank al Etihad secret is empty (id redacted); billing stays unconfigured"
            )
            return None
        data = json.loads(raw)
        if not isinstance(data, dict):
            logger.warning(
                "Bank al Etihad secret is not a JSON object (id redacted); "
                "billing stays unconfigured"
            )
            return None
        auth_token = str(data.get("auth_token") or "").strip()
        if not auth_token:
            logger.warning(
                "Bank al Etihad secret has no auth_token (id redacted); "
                "billing stays unconfigured"
            )
            return None
        creds = BankAlEtihadCredentials(
            auth_token=auth_token,
            base_url=_optional_str(data, "base_url"),
            capture_path=_optional_str(data, "capture_path"),
        )
        _CACHE[key] = creds
        return creds
    except Exception as exc:  # noqa: BLE001 - any failure means "not configured"
        logger.warning(
            "Failed to load Bank al Etihad secret (id redacted): %s", _error_code(exc)
        )
        return None


def clear_bank_al_etihad_secret_cache() -> None:
    """Test helper: drop the warm-container cache."""
    _CACHE.clear()
