"""Bank al Etihad Payments+ adapter contract (checkout creation + JWK extraction).

These tests pin the *wire* contract of ``create_checkout``: the acquirer expects a
capture-context request with ``withDecode``, a raw ``Authorization`` API key (no
``Bearer`` prefix), and amounts in major units. The response envelope is either an
error (``code != 0``) or a token + SDK library; the SDK library is what the SPA
loads and the token's ``flx.jwk`` is the per-checkout public key the purchase row
must remember.

No test performs real network I/O: ``urllib.request.urlopen`` is replaced with a
recorder that replays a canned response.
"""

from __future__ import annotations

import base64
import json
from typing import Any, Dict, List, Tuple

import pytest

from domain.checkout_billing import CheckoutBillingContact
from providers.bank_al_etihad_adapter import (
    BankAlEtihadAdapter,
    InvalidResultTokenError,
    format_jod_major_units,
)
from providers.port import (
    BillingUnconfiguredError,
    CheckoutProduct,
    CheckoutSessionResult,
    PaymentProviderPort,
)

_BASE_URL = "https://bankaletihad.example.com"
_CAPTURE_PATH = "/payments/v1/capture-contexts"
_AUTH_TOKEN = "raw-api-key-value"
_ORIGIN = "https://researchspectrum.org"
_CHECKOUT_JWK: Dict[str, Any] = {
    "kty": "RSA",
    "n": "sXchKf0e2Q",
    "e": "AQAB",
    "kid": "flx-checkout-1",
}
# The acquirer mints this on its side, so it is the one reconciliation key we can
# persist without claiming anything about what reaches the authorization.
_CHECKOUT_JTI = "5b1e0f8a-3c1d-4f77-9a10-0d2e6b7c8a91"
_JTI_ABSENT = object()
_BILLING = CheckoutBillingContact(
    given_name="Ada",
    surname="Student",
    street="1 King Hussein St",
    city="Amman",
    state="Amman",
    postcode="11118",
    country="JO",
)


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _capture_context_token(
    *,
    jwk: Dict[str, Any] | None = _CHECKOUT_JWK,
    jti: Any = _CHECKOUT_JTI,
) -> str:
    """Unsigned JWT-shaped capture context (it is configuration, not a claim set)."""
    payload: Dict[str, Any] = {"iss": "CyberSource", "ctx": "capture"}
    if jwk is not None:
        payload["flx"] = {"jwk": jwk}
    if jti is not _JTI_ABSENT:
        payload["jti"] = jti
    header = _b64url(json.dumps({"alg": "RS256", "typ": "JWT"}).encode("utf-8"))
    body = _b64url(json.dumps(payload).encode("utf-8"))
    return f"{header}.{body}."


class _FakeResponse:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *_exc: Any) -> bool:
        return False


def _install_urlopen(
    monkeypatch: pytest.MonkeyPatch,
    response_body: Dict[str, Any] | bytes,
) -> List[Tuple[str, Dict[str, str], Any]]:
    """Replace ``urllib.request.urlopen``; return the recorded calls."""
    import urllib.request

    calls: List[Tuple[str, Dict[str, str], Any]] = []
    raw = (
        response_body
        if isinstance(response_body, bytes)
        else json.dumps(response_body).encode("utf-8")
    )

    def _fake_urlopen(request: Any, *args: Any, **kwargs: Any) -> _FakeResponse:
        _ = args, kwargs
        calls.append((request.full_url, dict(request.headers), request.data))
        return _FakeResponse(raw)

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)
    return calls


def _adapter(**overrides: Any) -> BankAlEtihadAdapter:
    params: Dict[str, Any] = {
        "auth_token": _AUTH_TOKEN,
        "base_url": _BASE_URL,
        "capture_path": _CAPTURE_PATH,
        "deployment_environment": "dev",
        "allowed_origins": (_ORIGIN,),
    }
    params.update(overrides)
    return BankAlEtihadAdapter(**params)


def _product(amount_minor: int = 150_000) -> CheckoutProduct:
    return CheckoutProduct(amount_minor=amount_minor, currency="JOD", description="bundle")


def _create(adapter: BankAlEtihadAdapter, *, amount_minor: int = 150_000) -> CheckoutSessionResult:
    return adapter.create_checkout(
        user_sub="student-sub-1",
        purchase_id="c0000000-0000-4000-8000-000000000001",
        product_type="bundle",
        course_id=None,
        product=_product(amount_minor),
        customer_email="student@example.com",
        billing=_BILLING,
    )


def _header(headers: Dict[str, str], name: str) -> str:
    target = name.lower()
    for key, value in headers.items():
        if key.lower() == target:
            return str(value)
    raise AssertionError(f"missing header {name!r} in {sorted(headers)}")


def _envelope(**overrides: Any) -> Dict[str, Any]:
    body: Dict[str, Any] = {
        "code": 0,
        "token": _capture_context_token(),
        "clientLibrary": "https://bankaletihad.example.com/uc/sdk.js",
        "clientLibraryIntegrity": "sha384-capture-context",
    }
    body.update(overrides)
    return body


def test_sends_with_decode_and_raw_authorization(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _install_urlopen(monkeypatch, _envelope())

    _create(_adapter(), amount_minor=150_000)

    assert len(calls) == 1
    url, headers, payload = calls[0]
    assert url == f"{_BASE_URL}{_CAPTURE_PATH}"

    body = json.loads(payload.decode("utf-8"))
    assert body["withDecode"] is True
    assert body["totalAmount"] == "150.00"
    assert body["currency"] == "JOD"
    assert body["targetOrigins"] == [_ORIGIN]

    # The API key travels raw; a ``Bearer`` prefix would be rejected by the acquirer.
    authorization = _header(headers, "Authorization")
    assert authorization == _AUTH_TOKEN
    assert "bearer" not in authorization.lower()
    assert _header(headers, "Content-Type") == "application/json"
    assert _header(headers, "Accept") == "application/json"


def test_treats_200_with_code_1_as_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_urlopen(monkeypatch, _envelope(code=1))

    with pytest.raises(BillingUnconfiguredError):
        _create(_adapter())


@pytest.mark.parametrize(
    ("base_url", "capture_path"),
    [
        (_BASE_URL, "/payments/v1/capture-contexts"),
        (_BASE_URL, "payments/v1/capture-contexts"),
        ("https://bankaletihad.example.com/", "v1/uc/capture-contexts"),
    ],
)
def test_maps_test_and_prod_paths(
    monkeypatch: pytest.MonkeyPatch,
    base_url: str,
    capture_path: str,
) -> None:
    calls = _install_urlopen(monkeypatch, _envelope())

    _create(_adapter(base_url=base_url, capture_path=capture_path))

    # The configured capture path is used verbatim (only the joining slash is normalized).
    expected = f"{base_url.rstrip('/')}/{capture_path.lstrip('/')}"
    assert calls[0][0] == expected
    assert expected.endswith(capture_path.lstrip("/"))


def test_rejects_missing_client_library(monkeypatch: pytest.MonkeyPatch) -> None:
    envelope = _envelope()
    envelope.pop("clientLibrary")
    _install_urlopen(monkeypatch, envelope)

    with pytest.raises(BillingUnconfiguredError):
        _create(_adapter())


def test_extracts_jwk_from_capture_context(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_urlopen(monkeypatch, _envelope())

    session = _create(_adapter())

    assert session.checkout_jwk == _CHECKOUT_JWK
    assert session.sdk_url == "https://bankaletihad.example.com/uc/sdk.js"
    assert session.integrity == "sha384-capture-context"
    assert session.checkout_id == _envelope()["token"]


def test_surfaces_checkout_jti_from_capture_context(monkeypatch: pytest.MonkeyPatch) -> None:
    """``jti`` is minted by the acquirer, so an operator can search their portal by it.

    Unlike a merchant reference we might send, this value is guaranteed to exist on
    the acquirer's side; it is the reconciliation key the runbook relies on.
    """
    _install_urlopen(monkeypatch, _envelope())

    session = _create(_adapter())

    assert session.checkout_jti == _CHECKOUT_JTI


@pytest.mark.parametrize("jti", [_JTI_ABSENT, None, 42, {"nested": True}, ["list"]])
def test_checkout_jti_is_none_when_absent_or_not_a_string(
    monkeypatch: pytest.MonkeyPatch,
    jti: Any,
) -> None:
    """A capture context without a usable ``jti`` is still a usable checkout."""
    _install_urlopen(monkeypatch, _envelope(token=_capture_context_token(jti=jti)))

    session = _create(_adapter())

    assert session.checkout_jti is None
    assert session.checkout_jwk == _CHECKOUT_JWK


def test_rejects_capture_context_without_jwk(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_urlopen(
        monkeypatch,
        _envelope(token=_capture_context_token(jwk=None)),
    )

    with pytest.raises(BillingUnconfiguredError):
        _create(_adapter())


@pytest.mark.parametrize(
    ("amount_minor", "expected"),
    [
        (50_000, "50.00"),
        (150_000, "150.00"),
        (1_000, "1.00"),
    ],
)
def test_formats_jod_major_units(amount_minor: int, expected: str) -> None:
    assert format_jod_major_units(amount_minor) == expected


def test_rejects_partial_dinar_amount(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _install_urlopen(monkeypatch, _envelope())

    with pytest.raises(BillingUnconfiguredError):
        _create(_adapter(), amount_minor=50_500)
    assert calls == []


def test_adapter_satisfies_neutral_port() -> None:
    adapter: PaymentProviderPort = _adapter()
    assert isinstance(adapter, PaymentProviderPort)


def test_complete_checkout_delegates_to_verification() -> None:
    """``complete_checkout`` is pure verification: untrusted tokens never reach HTTP."""
    adapter = _adapter()

    with pytest.raises(InvalidResultTokenError):
        adapter.complete_checkout(
            result_jwt="not-a-jwt",
            checkout_jwk=_CHECKOUT_JWK,
            expected_amount_minor=50_000,
            expected_currency="JOD",
        )


def test_drops_non_https_origins_from_capture_context() -> None:
    """Payments+ rejects the whole request when any origin is plain http.

    The acquirer answers HTTP 400 "Data not valid: Expect https protocol", which
    surfaced as a 503 billing_unconfigured on dev because the dev origin list
    legitimately contains http://localhost. Only https origins may be sent.
    """
    from providers.port import CheckoutProduct

    adapter = _adapter(
        allowed_origins=(
            "https://researchspectrum.org",
            "http://localhost:5173",
            "http://localhost:5174",
            "https://teach.researchspectrum.org",
        )
    )
    body = adapter._request_body(
        CheckoutProduct(amount_minor=150_000, currency="JOD", description="bundle")
    )
    assert body["targetOrigins"] == [
        "https://researchspectrum.org",
        "https://teach.researchspectrum.org",
    ]


def test_rejects_when_no_https_origin_is_configured() -> None:
    """With only local http origins there is nothing the acquirer will accept."""
    from providers.port import BillingUnconfiguredError, CheckoutProduct

    adapter = _adapter(allowed_origins=("http://localhost:5173",))
    with pytest.raises(BillingUnconfiguredError):
        adapter._request_body(
            CheckoutProduct(amount_minor=150_000, currency="JOD", description="bundle")
        )