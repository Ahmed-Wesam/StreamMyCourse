"""Bank al Etihad Payments+ (CyberSource Unified Checkout) result-JWT trust contract.

RED slice: this file pins the API that ``providers/bank_al_etihad_adapter.py`` must
expose once it is implemented. It imports the module under test at collection time,
so it is expected to fail with ``ModuleNotFoundError`` until that slice lands.

Why the contract looks like this
--------------------------------
The launch trust mechanism is **JWK-bound** JWT verification, not a shared HMAC
secret: ``checkout-session`` receives a capture context containing ``flx.jwk``
(a one-time public key), the purchase row persists that JWK, and
``checkout-complete`` verifies the returned result JWT's RS256 signature against
**that purchase's** key. The binding guarantee under test is therefore:

    a valid result JWT issued for purchase A must NOT verify against purchase B's JWK

Every rejection path raises one specific exception (``InvalidResultTokenError``)
so the controller can map "untrusted token" to a single, non-leaky failure mode.
Amounts are compared in minor units (JOD fils, 1000 per JOD): a JWT
``totalAmount`` of ``"50.00"`` JOD equals ``expected_amount_minor=50000``.
"""

from __future__ import annotations

import base64
import json
from functools import lru_cache
from typing import Any

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from providers.bank_al_etihad_adapter import (
    CheckoutCompletion,
    InvalidResultTokenError,
    verify_result_jwt,
)

_ISSUER = "Flex API"
# The live capture context from Bank al Etihad stamps iss="Flex API"; "CyberSource" is
# kept as an accepted alias. Both are covered below.
# Fixed clock: every test passes ``now=`` so nothing depends on the wall clock.
_NOW = 1_797_000_000
_EXP = _NOW + 300
_TOTAL_AMOUNT = "50.00"
_CURRENCY = "JOD"
_EXPECTED_AMOUNT_MINOR = 50_000
_TXN_ID = "76406322771491323955899488"


# ---------------------------------------------------------------------------
# Helpers: RSA keys, JWK encoding, hand-rolled RS256 JWTs
# ---------------------------------------------------------------------------


@lru_cache(maxsize=None)
def _private_key(label: str) -> rsa.RSAPrivateKey:
    """Distinct, reusable 2048-bit RSA key per label (one per simulated checkout)."""
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _b64url(raw: bytes) -> str:
    """Base64url without padding, as JOSE requires."""
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _int_to_b64url(value: int) -> str:
    length = max(1, (value.bit_length() + 7) // 8)
    return _b64url(value.to_bytes(length, "big"))


def _public_jwk(private_key: rsa.RSAPrivateKey, *, kid: str) -> dict[str, Any]:
    """Render the public half as the ``flx.jwk`` shape from a capture context."""
    numbers = private_key.public_key().public_numbers()
    return {
        "kty": "RSA",
        "n": _int_to_b64url(numbers.n),
        "e": _int_to_b64url(numbers.e),
        "kid": kid,
    }


def _claims(
    *,
    status: str = "AUTHORIZED",
    total_amount: str = _TOTAL_AMOUNT,
    currency: str = _CURRENCY,
    issuer: str = _ISSUER,
    exp: int = _EXP,
    iat: int = _NOW,
    txn_id: str = _TXN_ID,
) -> dict[str, Any]:
    """CyberSource-ish payment result payload."""
    return {
        "iss": issuer,
        "exp": exp,
        "iat": iat,
        "status": status,
        "id": txn_id,
        "orderInformation": {
            "amountDetails": {"totalAmount": total_amount, "currency": currency}
        },
    }


def _sign_jwt(
    private_key: rsa.RSAPrivateKey,
    payload: dict[str, Any],
    *,
    kid: str,
    alg: str = "RS256",
) -> str:
    """Build ``header.payload.signature`` with a real RS256 signature."""
    header = {"alg": alg, "typ": "JWT", "kid": kid}
    signing_input = ".".join(
        (
            _b64url(json.dumps(header, separators=(",", ":")).encode("utf-8")),
            _b64url(json.dumps(payload, separators=(",", ":")).encode("utf-8")),
        )
    )
    signature = private_key.sign(
        signing_input.encode("ascii"),
        padding.PKCS1v15(),
        hashes.SHA256(),
    )
    return f"{signing_input}.{_b64url(signature)}"


def _verify(
    result_jwt: str,
    checkout_jwk: dict[str, Any],
    *,
    expected_amount_minor: int = _EXPECTED_AMOUNT_MINOR,
    expected_currency: str = _CURRENCY,
) -> CheckoutCompletion:
    """Call the contract under test with an explicit, fixed clock."""
    return verify_result_jwt(
        result_jwt=result_jwt,
        checkout_jwk=checkout_jwk,
        expected_amount_minor=expected_amount_minor,
        expected_currency=expected_currency,
        now=_NOW,
    )


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------


def test_accepts_valid_authorized_jwt() -> None:
    # Arrange: one checkout, its JWK, and a result JWT signed by the matching key.
    key = _private_key("checkout-a")
    jwk = _public_jwk(key, kid="flx-a")
    token = _sign_jwt(key, _claims(status="AUTHORIZED"), kid="flx-a")

    # Act
    completion = _verify(token, jwk)

    # Assert
    assert isinstance(completion, CheckoutCompletion)
    assert completion.status == "paid"
    assert completion.provider_tran_ref == _TXN_ID
    assert completion.amount_minor == _EXPECTED_AMOUNT_MINOR
    assert completion.currency == _CURRENCY


# ---------------------------------------------------------------------------
# Signature trust
# ---------------------------------------------------------------------------


def test_rejects_forged_jwt() -> None:
    # Arrange: attacker signs plausible claims with their own key, not the checkout's.
    checkout_key = _private_key("checkout-a")
    jwk = _public_jwk(checkout_key, kid="flx-a")
    attacker_key = _private_key("attacker")
    forged = _sign_jwt(attacker_key, _claims(), kid="flx-a")

    # Act / Assert
    with pytest.raises(InvalidResultTokenError):
        _verify(forged, jwk)


def test_rejects_result_jwt_signed_by_another_checkouts_key() -> None:
    # Arrange: purchase A's result token presented alongside purchase B's JWK.
    key_a = _private_key("purchase-a")
    key_b = _private_key("purchase-b")
    token_a = _sign_jwt(key_a, _claims(), kid="flx-a")
    jwk_b = _public_jwk(key_b, kid="flx-b")

    # Act / Assert: the per-checkout key binding must fail closed.
    with pytest.raises(InvalidResultTokenError):
        _verify(token_a, jwk_b)

    # Sanity: the same token is accepted against its own checkout's JWK, so the
    # rejection above is caused by the key binding and not by the claims.
    assert _verify(token_a, _public_jwk(key_a, kid="flx-a")).status == "paid"


# ---------------------------------------------------------------------------
# Claim validation
# ---------------------------------------------------------------------------


def test_rejects_expired_jwt() -> None:
    # Arrange: signed by the right key, but expired well before the fixed clock.
    key = _private_key("checkout-a")
    jwk = _public_jwk(key, kid="flx-a")
    expired = _sign_jwt(key, _claims(exp=_NOW - 600, iat=_NOW - 900), kid="flx-a")

    # Act / Assert
    with pytest.raises(InvalidResultTokenError):
        _verify(expired, jwk)


def test_rejects_wrong_issuer() -> None:
    # Arrange: correctly signed, but issued by someone other than CyberSource.
    key = _private_key("checkout-a")
    jwk = _public_jwk(key, kid="flx-a")
    token = _sign_jwt(key, _claims(issuer="EvilCorp"), kid="flx-a")

    # Act / Assert
    with pytest.raises(InvalidResultTokenError):
        _verify(token, jwk)


def test_rejects_amount_mismatch() -> None:
    # Arrange: valid signature, but the shopper was charged more than expected.
    key = _private_key("checkout-a")
    jwk = _public_jwk(key, kid="flx-a")
    token = _sign_jwt(key, _claims(total_amount="60.00"), kid="flx-a")

    # Act / Assert
    with pytest.raises(InvalidResultTokenError):
        _verify(token, jwk, expected_amount_minor=50_000)


def test_rejects_currency_mismatch() -> None:
    # Arrange: valid signature and amount digits, but a different currency.
    key = _private_key("checkout-a")
    jwk = _public_jwk(key, kid="flx-a")
    token = _sign_jwt(key, _claims(currency="USD"), kid="flx-a")

    # Act / Assert
    with pytest.raises(InvalidResultTokenError):
        _verify(token, jwk, expected_currency="JOD")


# ---------------------------------------------------------------------------
# Status classification (trusted token, non-success outcome)
# ---------------------------------------------------------------------------


def test_declined_status_is_not_paid() -> None:
    # Arrange: authentic token reporting a decline.
    key = _private_key("checkout-a")
    jwk = _public_jwk(key, kid="flx-a")
    token = _sign_jwt(key, _claims(status="DECLINED"), kid="flx-a")

    # Act
    completion = _verify(token, jwk)

    # Assert: reports failure rather than raising, and keeps the provider reference.
    assert completion.status == "failed"
    assert completion.provider_tran_ref == _TXN_ID


def test_authentication_failed_is_not_paid() -> None:
    # Arrange: authentic token where 3-D Secure / authentication did not complete.
    key = _private_key("checkout-a")
    jwk = _public_jwk(key, kid="flx-a")
    token = _sign_jwt(key, _claims(status="AUTHENTICATION_FAILED"), kid="flx-a")

    # Act
    completion = _verify(token, jwk)

    # Assert
    assert completion.status == "failed"
    assert completion.provider_tran_ref == _TXN_ID


# ---------------------------------------------------------------------------
# Robustness
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "malformed",
    [
        "",
        "garbage",
        "not-a-jwt-at-all",
        "aaa.bbb",
        "aaa.bbb.ccc",
    ],
)
def test_malformed_jwt_rejected(malformed: str) -> None:
    # Arrange
    jwk = _public_jwk(_private_key("checkout-a"), kid="flx-a")

    # Act / Assert: never an unhandled exception type.
    with pytest.raises(InvalidResultTokenError):
        _verify(malformed, jwk)


def test_rejects_alg_none_token() -> None:
    # Arrange: unsigned token claiming success (classic JWT algorithm confusion).
    jwk = _public_jwk(_private_key("checkout-a"), kid="flx-a")
    header = _b64url(
        json.dumps({"alg": "none", "typ": "JWT"}, separators=(",", ":")).encode("utf-8")
    )
    payload = _b64url(json.dumps(_claims(), separators=(",", ":")).encode("utf-8"))

    # Act / Assert
    with pytest.raises(InvalidResultTokenError):
        _verify(f"{header}.{payload}.", jwk)


def test_accepts_both_documented_issuers() -> None:
    """Bank al Etihad stamps iss="Flex API"; "CyberSource" is an accepted alias.

    A real card payment cleared 3DS but was rejected because the verifier required
    exactly "CyberSource", which the live tokens never carry.
    """
    key = _private_key("issuer-alias")
    jwk = _public_jwk(key, kid="k1")
    for issuer in ("Flex API", "CyberSource"):
        token = _sign_jwt(key, _claims(issuer=issuer), kid="k1")
        completion = _verify(token, jwk)
        assert completion.status == "paid"


def test_rejects_an_unknown_issuer() -> None:
    key = _private_key("issuer-unknown")
    jwk = _public_jwk(key, kid="k1")
    token = _sign_jwt(key, _claims(issuer="Some Other Issuer"), kid="k1")
    with pytest.raises(InvalidResultTokenError):
        _verify(token, jwk)

def test_accepts_the_live_result_shape_with_details_only() -> None:
    """The real result JWT nests everything under `details` and has no exp/iss/amount.

    Observed from a live payment that cleared 3DS:
        claim_keys: [details, id, message, outcome, status]
        status: AUTHORIZED
    A missing exp/iss/amount must not reject an otherwise valid payment: the per-checkout
    JWK binding and single-use consumption are the replay controls.
    """
    key = _private_key("live-shape")
    jwk = _public_jwk(key, kid="k1")
    payload = {
        "id": "7980574726906489404008",
        "message": "Successful",
        "outcome": "AUTHORIZED",
        "status": "AUTHORIZED",
        "details": {"transactionId": "7980574726906489404008"},
    }
    completion = _verify(_sign_jwt(key, payload, kid="k1"), jwk)
    assert completion.status == "paid"
    assert completion.provider_tran_ref == "7980574726906489404008"


def test_live_shape_with_mismatched_amount_is_still_rejected() -> None:
    """Tolerating an absent amount must not tolerate a wrong one."""
    key = _private_key("live-shape-amount")
    jwk = _public_jwk(key, kid="k1")
    payload = {
        "id": "txn-1",
        "status": "AUTHORIZED",
        "details": {
            "orderInformation": {"amountDetails": {"totalAmount": "999.00", "currency": "JOD"}}
        },
    }
    with pytest.raises(InvalidResultTokenError):
        _verify(_sign_jwt(key, payload, kid="k1"), jwk)


def test_live_shape_with_matching_amount_is_accepted() -> None:
    key = _private_key("live-shape-ok")
    jwk = _public_jwk(key, kid="k1")
    payload = {
        "id": "txn-2",
        "status": "AUTHORIZED",
        "details": {
            "orderInformation": {"amountDetails": {"totalAmount": "50.00", "currency": "JOD"}}
        },
    }
    completion = _verify(_sign_jwt(key, payload, kid="k1"), jwk)
    assert completion.status == "paid"
    assert completion.amount_minor == _EXPECTED_AMOUNT_MINOR


def test_live_shape_declined_status_is_not_paid() -> None:
    key = _private_key("live-shape-declined")
    jwk = _public_jwk(key, kid="k1")
    payload = {"id": "txn-3", "status": "DECLINED", "details": {}}
    completion = _verify(_sign_jwt(key, payload, kid="k1"), jwk)
    assert completion.status == "failed"


def test_live_shape_still_requires_a_valid_signature() -> None:
    """Relaxing the claims must not weaken the signature check."""
    signing_key = _private_key("live-signer")
    other_key = _private_key("live-other")
    jwk = _public_jwk(other_key, kid="k1")
    payload = {"id": "txn-4", "status": "AUTHORIZED", "details": {}}
    with pytest.raises(InvalidResultTokenError):
        _verify(_sign_jwt(signing_key, payload, kid="k1"), jwk)