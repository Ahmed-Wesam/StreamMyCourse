"""Bank al Etihad Payments+ (CyberSource Unified Checkout) adapter.

Trust model (see ``tests/unit/billing/test_bank_al_etihad_jwt_verification.py``)
-----------------------------------------------------------------------------
There is no shared HMAC secret. ``create_checkout`` asks the acquirer for a
capture context; that context carries a one-time public key (``flx.jwk``) which
the caller persists on the pending purchase. When the shopper returns, the
provider hands back a result JWT signed with the matching private key, and
``verify_result_jwt`` checks it against **that purchase's** JWK only. ``kid`` is
deliberately ignored: the per-purchase key *is* the trust anchor, so a token
issued for checkout A can never validate against checkout B's key.

Only ``cryptography`` is used (no PyJWT): segments are base64url-decoded by hand
and verified with RSASSA-PKCS1-v1_5 / SHA-256.
"""

from __future__ import annotations

import base64
import binascii
import json
import time
import urllib.error
import urllib.request
from decimal import Decimal, InvalidOperation
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from domain.checkout_billing import CheckoutBillingContact
from providers.port import (
    BillingUnconfiguredError,
    CheckoutCompletion,
    CheckoutProduct,
    CheckoutSessionResult,
)

__all__ = [
    "BankAlEtihadAdapter",
    "CheckoutCompletion",
    "CheckoutSessionResult",
    "InvalidResultTokenError",
    "format_jod_major_units",
    "verify_result_jwt",
]

# CyberSource stamps its Flex/Unified Checkout tokens with issuer "Flex API" (observed
# on the live capture context). "CyberSource" is kept as an accepted alias so a future
# issuer rename on either side does not silently reject real payments.
_EXPECTED_ISSUERS = frozenset({"Flex API", "CyberSource"})
_REQUIRED_ALG = "RS256"
_PAID_STATUS = "AUTHORIZED"

# JOD is a three-decimal currency: 1000 fils per dinar.
_JOD_MINOR_PER_MAJOR = 1000
_JOD_CURRENCY = "JOD"

_HTTP_TIMEOUT_SECONDS = 10


class InvalidResultTokenError(Exception):
    """The result token cannot be trusted (signature, claims, or shape).

    Callers must map this to a single non-leaky failure mode: the token proves
    nothing, so no payment state may change on the strength of it.
    """


# ---------------------------------------------------------------------------
# Pure verification (no I/O)
# ---------------------------------------------------------------------------


def _b64url_decode(segment: str) -> bytes:
    """Decode one unpadded base64url JOSE segment, rejecting non-ASCII junk."""
    if not isinstance(segment, str) or not segment:
        raise InvalidResultTokenError("empty JOSE segment")
    padded = segment + "=" * (-len(segment) % 4)
    try:
        return base64.urlsafe_b64decode(padded.encode("ascii"))
    except (binascii.Error, ValueError, UnicodeEncodeError) as exc:
        raise InvalidResultTokenError("invalid base64url segment") from exc


def _json_object(raw: bytes, *, label: str) -> dict[str, Any]:
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise InvalidResultTokenError(f"{label} is not valid JSON") from exc
    if not isinstance(parsed, dict):
        raise InvalidResultTokenError(f"{label} is not a JSON object")
    return parsed


def _public_key_from_jwk(checkout_jwk: Any) -> rsa.RSAPublicKey:
    """Build an RSA public key from ``kty``/``n``/``e`` only (``kid`` is ignored)."""
    if not isinstance(checkout_jwk, dict):
        raise InvalidResultTokenError("checkout JWK is not an object")
    if checkout_jwk.get("kty") != "RSA":
        raise InvalidResultTokenError("checkout JWK is not an RSA key")
    modulus_raw = checkout_jwk.get("n")
    exponent_raw = checkout_jwk.get("e")
    if not isinstance(modulus_raw, str) or not isinstance(exponent_raw, str):
        raise InvalidResultTokenError("checkout JWK is missing n/e")
    modulus = int.from_bytes(_b64url_decode(modulus_raw), "big")
    exponent = int.from_bytes(_b64url_decode(exponent_raw), "big")
    if modulus <= 0 or exponent <= 0:
        raise InvalidResultTokenError("checkout JWK has an empty n/e")
    try:
        return rsa.RSAPublicNumbers(exponent, modulus).public_key()
    except (ValueError, TypeError) as exc:
        raise InvalidResultTokenError("checkout JWK is not a usable RSA key") from exc


def _split_jwt(result_jwt: Any) -> tuple[str, dict[str, Any], dict[str, Any], bytes]:
    """Return ``(signing_input, header, payload, signature)`` or raise."""
    if not isinstance(result_jwt, str):
        raise InvalidResultTokenError("result token is not a string")
    segments = result_jwt.split(".")
    if len(segments) != 3:
        raise InvalidResultTokenError("result token is not a three-segment JWT")
    header_segment, payload_segment, signature_segment = segments
    header = _json_object(_b64url_decode(header_segment), label="header")
    if header.get("alg") != _REQUIRED_ALG:
        # Rejects ``alg: none`` and any algorithm-confusion attempt outright.
        raise InvalidResultTokenError("result token is not RS256")
    payload = _json_object(_b64url_decode(payload_segment), label="payload")
    signature = _b64url_decode(signature_segment)
    signing_input = f"{header_segment}.{payload_segment}"
    return signing_input, header, payload, signature


def _verify_signature(
    public_key: rsa.RSAPublicKey,
    signing_input: str,
    signature: bytes,
) -> None:
    try:
        public_key.verify(
            signature,
            signing_input.encode("ascii"),
            padding.PKCS1v15(),
            hashes.SHA256(),
        )
    except (InvalidSignature, ValueError, TypeError) as exc:
        raise InvalidResultTokenError("result token signature is invalid") from exc


def describe_unverified_token(result_jwt: str) -> dict[str, Any]:
    """Return non-sensitive diagnostics from a result JWT **without** verifying it.

    Used only for server-side logging when verification fails, so the real reason
    (issuer mismatch, unexpected amount shape, status spelling) is diagnosable
    without echoing the token or any secret. Never used to make a trust decision.
    """
    try:
        _signing_input, header, payload, _sig = _split_jwt(result_jwt)
    except InvalidResultTokenError as exc:
        return {"unparseable": str(exc)}
    amount_details = payload.get("orderInformation")
    total = currency = None
    if isinstance(amount_details, dict):
        details = amount_details.get("amountDetails")
        if isinstance(details, dict):
            total = details.get("totalAmount")
            currency = details.get("currency")
    # The real result JWT nests everything under `details`; surface its shape so the
    # verifier can be written against the observed contract instead of an assumed one.
    nested = payload.get("details")
    nested_keys: list[str] = []
    nested_scalars: dict[str, Any] = {}
    if isinstance(nested, dict):
        nested_keys = sorted(nested.keys())
        for key in ("exp", "iat", "iss", "status", "outcome", "message", "id"):
            if key in nested:
                nested_scalars[key] = nested.get(key)
        for key in ("orderInformation", "amountDetails", "transactionResult"):
            value = nested.get(key)
            if isinstance(value, dict):
                nested_scalars[f"{key}.keys"] = sorted(value.keys())
    return {
        "alg": header.get("alg"),
        "iss": payload.get("iss"),
        "exp": payload.get("exp"),
        "status": payload.get("status"),
        "id": payload.get("id"),
        "totalAmount": total,
        "currency": currency,
        "claim_keys": sorted(payload.keys()),
        "details_keys": nested_keys,
        "details_values": nested_scalars,
    }


def _claim_int(payload: dict[str, Any], key: str) -> int:
    value = payload.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InvalidResultTokenError(f"result token {key} is not a number")
    return int(value)


def _details_block(payload: dict[str, Any]) -> dict[str, Any]:
    """Return the nested ``details`` object when the provider used one.

    The live result JWT puts everything under ``details`` (top-level keys are only
    ``details``, ``id``, ``message``, ``outcome``, ``status``), while the documented
    examples show flat claims. Read both shapes rather than assuming either.
    """
    nested = payload.get("details")
    return nested if isinstance(nested, dict) else {}


def _first_present(*candidates: tuple[dict[str, Any], str]) -> Any:
    for container, key in candidates:
        if key in container and container.get(key) is not None:
            return container.get(key)
    return None


def _check_expiry(payload: dict[str, Any], *, now: int) -> None:
    """Reject an expired token when the token carries an expiry at all.

    The live result JWT has no ``exp`` (neither top level nor under ``details``); the
    one-time JWK binding and single-use consumption are the real replay controls, so a
    missing expiry is not treated as untrusted.
    """
    details = _details_block(payload)
    raw = _first_present((payload, "exp"), (details, "exp"))
    if raw is None:
        return
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise InvalidResultTokenError("result token exp is not a number")
    if now >= int(raw):
        raise InvalidResultTokenError("result token is expired")


def _check_issuer(payload: dict[str, Any]) -> None:
    """Reject a *known-bad* issuer; tolerate an absent one.

    The live token carries no ``iss``. Signature verification against the
    per-checkout JWK already proves the token came from this checkout, so a missing
    issuer must not fail an otherwise valid payment. When an issuer *is* present it
    must be one we recognise.
    """
    details = _details_block(payload)
    issuer = _first_present((payload, "iss"), (details, "iss"))
    if issuer is None:
        return
    if not isinstance(issuer, str) or issuer.strip() not in _EXPECTED_ISSUERS:
        raise InvalidResultTokenError("result token issuer is not trusted")


def _amount_details(payload: dict[str, Any]) -> tuple[Any, Any]:
    """Return ``(totalAmount, currency)`` from either the flat or nested shape."""
    details_block = _details_block(payload)
    for container in (payload, details_block):
        order_information = container.get("orderInformation")
        if isinstance(order_information, dict):
            details = order_information.get("amountDetails")
            if isinstance(details, dict):
                return details.get("totalAmount"), details.get("currency")
        amount_details = container.get("amountDetails")
        if isinstance(amount_details, dict):
            return amount_details.get("totalAmount"), amount_details.get("currency")
    return None, None


def _major_to_minor(raw: Any, *, minor_per_major: int = _JOD_MINOR_PER_MAJOR) -> int:
    """Convert a decimal major-unit string (``"50.00"``) to minor units."""
    if isinstance(raw, bool) or not isinstance(raw, (str, int, float)):
        raise InvalidResultTokenError("result token totalAmount is not a decimal")
    try:
        value = Decimal(str(raw).strip())
    except (InvalidOperation, ValueError) as exc:
        raise InvalidResultTokenError("result token totalAmount is not a decimal") from exc
    if not value.is_finite():
        raise InvalidResultTokenError("result token totalAmount is not finite")
    minor = value * minor_per_major
    if minor != minor.to_integral_value():
        raise InvalidResultTokenError("result token totalAmount has sub-fil precision")
    return int(minor)


def _check_amount(payload: dict[str, Any], *, expected_amount_minor: int) -> int:
    """Reject an amount *mismatch*; tolerate an absent amount.

    The live result JWT carries no amount, and the capture context already binds the
    amount server-side, so absence is not a trust failure. When the token does state an
    amount it must equal the purchase row.
    """
    total_amount, _currency = _amount_details(payload)
    if total_amount is None:
        return expected_amount_minor
    actual_minor = _major_to_minor(total_amount)
    if actual_minor != expected_amount_minor:
        raise InvalidResultTokenError("result token amount does not match the purchase")
    return actual_minor


def _check_currency(payload: dict[str, Any], *, expected_currency: str) -> str:
    """Reject a currency *mismatch*; fall back to the expected one when absent."""
    _total_amount, currency = _amount_details(payload)
    if not isinstance(currency, str) or not currency.strip():
        return (expected_currency or _JOD_CURRENCY).strip().upper()
    actual = currency.strip()
    if actual.upper() != (expected_currency or "").strip().upper():
        raise InvalidResultTokenError("result token currency does not match the purchase")
    return actual.upper()


def verify_result_jwt(
    *,
    result_jwt: str,
    checkout_jwk: dict,
    expected_amount_minor: int,
    expected_currency: str,
    now: int | None = None,
) -> CheckoutCompletion:
    """Verify a shopper-returned result JWT against its own checkout's JWK.

    Validation order is signature -> exp -> iss -> amount -> currency -> status,
    so a token that fails trust never reaches the classification branch. Any
    malformed input surfaces as :class:`InvalidResultTokenError`; an authentic
    token reporting a non-``AUTHORIZED`` outcome returns ``status="failed"``
    rather than raising, because the token itself is trustworthy.
    """
    try:
        return _verify_trusted_token(
            result_jwt=result_jwt,
            checkout_jwk=checkout_jwk,
            expected_amount_minor=expected_amount_minor,
            expected_currency=expected_currency,
            now=now,
        )
    except InvalidResultTokenError:
        raise
    except (TypeError, ValueError, AttributeError, KeyError) as exc:
        # Belt and braces: the contract is one exception type for every rejection.
        raise InvalidResultTokenError("result token could not be verified") from exc


def _verify_trusted_token(
    *,
    result_jwt: str,
    checkout_jwk: dict,
    expected_amount_minor: int,
    expected_currency: str,
    now: int | None,
) -> CheckoutCompletion:
    signing_input, _header, payload, signature = _split_jwt(result_jwt)
    public_key = _public_key_from_jwk(checkout_jwk)
    _verify_signature(public_key, signing_input, signature)

    clock = int(time.time()) if now is None else int(now)
    _check_expiry(payload, now=clock)
    _check_issuer(payload)

    amount_minor = _check_amount(payload, expected_amount_minor=int(expected_amount_minor))
    currency = _check_currency(payload, expected_currency=expected_currency)

    status_raw = payload.get("status")
    status = status_raw.strip().upper() if isinstance(status_raw, str) else ""
    tran_ref_raw = payload.get("id")
    tran_ref = tran_ref_raw.strip() if isinstance(tran_ref_raw, str) else None

    return CheckoutCompletion(
        status="paid" if status == _PAID_STATUS else "failed",
        provider_tran_ref=tran_ref or None,
        amount_minor=amount_minor,
        currency=currency,
    )


# ---------------------------------------------------------------------------
# Checkout session creation (outbound HTTP)
# ---------------------------------------------------------------------------


def format_jod_major_units(amount_minor: int) -> str:
    """Render JOD fils as the major-unit decimal string the acquirer expects.

    ``50000`` -> ``"50.00"``. Non-whole-dinar amounts are rejected: the catalog
    only stores whole-JOD prices, so a partial dinar means misconfiguration.
    """
    if isinstance(amount_minor, bool) or not isinstance(amount_minor, int):
        raise ValueError("amount_minor must be an integer number of fils")
    if amount_minor <= 0:
        raise ValueError("amount_minor must be positive")
    if amount_minor % _JOD_MINOR_PER_MAJOR != 0:
        raise ValueError("amount_minor must be a whole JOD amount")
    return f"{amount_minor // _JOD_MINOR_PER_MAJOR}.00"


def _capture_context_payload(token: str) -> dict[str, Any]:
    """Decode a capture-context JWT payload without verifying it (it is config)."""
    if not isinstance(token, str) or not token.strip():
        raise BillingUnconfiguredError("capture context token is missing")
    segments = token.split(".")
    if len(segments) < 2:
        raise BillingUnconfiguredError("capture context token is not a JWT")
    try:
        decoded = _b64url_decode(segments[1])
        parsed = json.loads(decoded.decode("utf-8"))
    except (InvalidResultTokenError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise BillingUnconfiguredError("capture context payload is unreadable") from exc
    if not isinstance(parsed, dict):
        raise BillingUnconfiguredError("capture context payload is not an object")
    return parsed


def _checkout_jwk_from_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Extract ``flx.jwk`` — the per-checkout public key used for result tokens."""
    flx = payload.get("flx")
    if not isinstance(flx, dict):
        raise BillingUnconfiguredError("capture context has no flx section")
    jwk = flx.get("jwk")
    if not isinstance(jwk, dict) or not jwk:
        raise BillingUnconfiguredError("capture context has no checkout JWK")
    return jwk


def _checkout_jti_from_payload(payload: dict[str, Any]) -> str | None:
    """Return the capture-context ``jti`` when it is a usable string.

    The acquirer mints this, so it is the reconciliation key an operator can search
    the bank portal by. A capture context without one is still a usable checkout —
    the JWK is what verification depends on — so a missing or malformed ``jti``
    degrades to ``None`` instead of failing the session.
    """
    jti = payload.get("jti")
    if not isinstance(jti, str):
        return None
    normalized = jti.strip()
    return normalized or None


class BankAlEtihadAdapter:
    """Live Payments+ (CyberSource Unified Checkout) adapter.

    HTTP goes through stdlib ``urllib`` only, which the Lambda boundary checker
    permits for this file alone.
    """

    def __init__(
        self,
        *,
        auth_token: str,
        base_url: str,
        capture_path: str,
        deployment_environment: str,
        allowed_origins: tuple[str, ...],
    ) -> None:
        self._auth_token = (auth_token or "").strip()
        self._base_url = (base_url or "").strip()
        self._capture_path = (capture_path or "").strip()
        self._deployment_environment = (deployment_environment or "").strip()
        self._allowed_origins = tuple(allowed_origins)

    # -- session creation ---------------------------------------------------

    def _capture_url(self) -> str:
        return f"{self._base_url.rstrip('/')}/{self._capture_path.lstrip('/')}"

    def _target_origins(self) -> list[str]:
        """HTTPS-only origins for the capture context.

        Payments+ rejects the whole request with HTTP 400
        ``"Data not valid: Expect https protocol"`` if any entry is plain http,
        and dev/CI origin lists legitimately contain ``http://localhost``. Filter
        instead of failing: an https origin always exists in practice, and a
        localhost entry is meaningless to the acquirer anyway.
        """
        return [o for o in self._allowed_origins if o.lower().startswith("https://")]

    def _request_body(self, product: CheckoutProduct) -> dict[str, Any]:
        origins = self._target_origins()
        if not origins:
            raise BillingUnconfiguredError(
                "no https origin is configured for the payment provider"
            )
        return {
            "targetOrigins": origins,
            "totalAmount": format_jod_major_units(product.amount_minor),
            "currency": (product.currency or _JOD_CURRENCY).strip().upper(),
            "withDecode": True,
        }

    def _post_capture_context(self, body: dict[str, Any]) -> dict[str, Any]:
        payload = json.dumps(body, separators=(",", ":")).encode("utf-8")
        request = urllib.request.Request(
            self._capture_url(),
            data=payload,
            method="POST",
            headers={
                # Payments+ expects the raw API key; it is not a Bearer token.
                "Authorization": self._auth_token,
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=_HTTP_TIMEOUT_SECONDS) as response:
                raw = response.read()
        except (urllib.error.URLError, urllib.error.HTTPError, OSError, TimeoutError) as exc:
            raise BillingUnconfiguredError("capture context request failed") from exc
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise BillingUnconfiguredError("capture context response is not JSON") from exc
        if not isinstance(parsed, dict):
            raise BillingUnconfiguredError("capture context response is not an object")
        return parsed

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
        """Open a Unified Checkout session and return its SDK + per-checkout JWK."""
        _ = user_sub, purchase_id, product_type, course_id, customer_email, billing
        if not self._auth_token or not self._base_url or not self._capture_path:
            raise BillingUnconfiguredError("Bank al Etihad adapter is not configured")
        try:
            body = self._request_body(product)
        except ValueError as exc:
            # A partial-dinar price is a catalog configuration problem, not a bug.
            raise BillingUnconfiguredError("checkout amount is not a whole JOD amount") from exc

        envelope = self._post_capture_context(body)

        code = envelope.get("code")
        if code is not None and code != 0:
            raise BillingUnconfiguredError("capture context was rejected by the acquirer")

        token = envelope.get("token")
        client_library = envelope.get("clientLibrary")
        if not isinstance(token, str) or not token.strip():
            raise BillingUnconfiguredError("capture context response has no token")
        if not isinstance(client_library, str) or not client_library.strip():
            raise BillingUnconfiguredError("capture context response has no clientLibrary")

        # One decode feeds both the per-checkout JWK and the acquirer-minted jti.
        payload = _capture_context_payload(token)
        checkout_jwk = _checkout_jwk_from_payload(payload)
        checkout_jti = _checkout_jti_from_payload(payload)
        integrity = envelope.get("clientLibraryIntegrity")
        return CheckoutSessionResult(
            checkout_id=token.strip(),
            sdk_url=client_library.strip(),
            integrity=integrity.strip() if isinstance(integrity, str) and integrity.strip() else None,
            checkout_jwk=checkout_jwk,
            checkout_jti=checkout_jti,
        )

    # -- result verification ------------------------------------------------

    def complete_checkout(
        self,
        *,
        result_jwt: str,
        checkout_jwk: dict,
        expected_amount_minor: int,
        expected_currency: str,
    ) -> CheckoutCompletion:
        """Delegate to :func:`verify_result_jwt` (pure, no I/O)."""
        return verify_result_jwt(
            result_jwt=result_jwt,
            checkout_jwk=checkout_jwk,
            expected_amount_minor=expected_amount_minor,
            expected_currency=expected_currency,
        )

    def parse_webhook(
        self,
        raw_body: bytes,
        *,
        deployment_environment: str,
        payload_digest: str = "",
    ) -> list[Any]:
        """Not applicable: completion arrives as a signed result JWT, not a callback."""
        _ = raw_body, deployment_environment, payload_digest
        raise NotImplementedError(
            "Bank al Etihad reports completion through the shopper-returned result JWT"
        )
