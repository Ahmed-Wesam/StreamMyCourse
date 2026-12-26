"""P4 / W3-P4 / Slice G — billing_edge HTTP handler (session, status, completion)."""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Any, Dict

import pytest

from billing._imports import billing_handler
from catalog_invoke import CatalogInvokeError
from edge_config import BillingEdgeConfig
from providers.bank_al_etihad_adapter import InvalidResultTokenError
from providers.mock_adapter import MOCK_CHECKOUT_JTI, MOCK_CHECKOUT_JWK, MockPaymentAdapter
from providers.port import BillingUnconfiguredError, CheckoutCompletion, CheckoutSessionResult
from queue_shim import EnqueueError

_QUEUE_URL = "https://sqs.eu-west-1.amazonaws.com/1/test-queue"
_COURSE_ID = "b0000000-0000-4000-8000-000000000001"
_PURCHASE_ID = "c0000000-0000-4000-8000-000000000001"
_BINDING_ID = "d0000000-0000-4000-8000-000000000001"
_OLDER_BINDING_ID = "d0000000-0000-4000-8000-000000000002"
_USER_SUB = "student-sub-1"
_SHOPPER_RESULT_URL = "https://student.example.com/billing/result"
_RESULT_JWT = "header.payload.signature"
_CHECKOUT_BILLING = {
    "givenName": "Ada",
    "surname": "Student",
    "street": "1 King Hussein St",
    "city": "Amman",
    "state": "Amman",
    "postcode": "11118",
    "country": "JO",
}


def _edge_config(**overrides: Any) -> BillingEdgeConfig:
    base: Dict[str, Any] = {
        "deployment_environment": "dev",
        "payment_provider": "mock",
        "bank_al_etihad_auth_token": None,
        "bank_al_etihad_base_url": None,
        "bank_al_etihad_capture_path": None,
        "bank_al_etihad_secret_arn": None,
        "fulfillment_queue_url": _QUEUE_URL,
        "catalog_lambda_arn": "arn:aws:lambda:eu-west-1:1:function:catalog",
        "billing_shopper_result_url": _SHOPPER_RESULT_URL,
        "allowed_origins": ("https://researchspectrum.org",),
    }
    base.update(overrides)
    return BillingEdgeConfig(**base)


def _catalog_ok(**overrides: Any) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "blockReason": None,
        "product": {
            "amount_minor": 50_000,
            "currency": "JOD",
            "course_id": _COURSE_ID,
            "purchase_id": _PURCHASE_ID,
        },
    }
    payload.update(overrides)
    return payload


def _checkout_event(**overrides: Any) -> Dict[str, Any]:
    evt: Dict[str, Any] = {
        "httpMethod": "POST",
        "path": "/billing/checkout-session",
        "requestContext": {
            "resourcePath": "/billing/checkout-session",
            "stage": "dev",
            "authorizer": {
                "claims": {"sub": _USER_SUB, "email": "student@example.com"},
            },
        },
        "headers": {"content-type": "application/json"},
        "body": json.dumps(
            {
                "productType": "course",
                "courseId": _COURSE_ID,
                "billing": _CHECKOUT_BILLING,
            }
        ),
    }
    evt.update(overrides)
    return evt


def _checkout_complete_event(**overrides: Any) -> Dict[str, Any]:
    evt: Dict[str, Any] = {
        "httpMethod": "POST",
        "path": "/billing/checkout-complete",
        "requestContext": {
            "resourcePath": "/billing/checkout-complete",
            "requestId": "req-checkout-complete-1",
            "authorizer": {"claims": {"sub": _USER_SUB}},
        },
        "headers": {"content-type": "application/json"},
        "body": json.dumps({"purchaseId": _PURCHASE_ID, "resultJwt": _RESULT_JWT}),
    }
    evt.update(overrides)
    return evt


def _binding(binding_id: str, checkout_jwk: Dict[str, Any]) -> Dict[str, Any]:
    return {"bindingId": binding_id, "checkoutJwk": checkout_jwk}


def _loaded_bindings(**overrides: Any) -> Dict[str, Any]:
    """Catalog ``load`` result: unconsumed bindings newest-first plus the settle flag."""
    payload: Dict[str, Any] = {
        "bindings": [_binding(_BINDING_ID, MOCK_CHECKOUT_JWK)],
        "amountMinor": 50_000,
        "currency": "JOD",
        "consumed": False,
        "status": "pending",
    }
    payload.update(overrides)
    return payload


def _parse_body(resp: Dict[str, Any]) -> Dict[str, Any]:
    return json.loads(resp["body"])


def _patch_mock_checkout(
    monkeypatch: pytest.MonkeyPatch,
    *,
    persist_calls: list[Dict[str, Any]] | None = None,
    **config_overrides: Any,
) -> None:
    cfg = _edge_config(**config_overrides)
    recorded = persist_calls if persist_calls is not None else []
    monkeypatch.setattr(billing_handler, "_load_config", lambda: cfg)
    monkeypatch.setattr(
        billing_handler,
        "_get_payment_provider",
        lambda _cfg: MockPaymentAdapter(),
    )
    monkeypatch.setattr(
        billing_handler,
        "_invoke_checkout_binding_persist",
        lambda **kw: recorded.append(kw) or {"stored": True},
    )


class _RecordingProvider(MockPaymentAdapter):
    """Mock adapter that records ``complete_checkout`` and can force failures."""

    def __init__(
        self,
        *,
        completion: CheckoutCompletion | None = None,
        raises: Exception | None = None,
        session: CheckoutSessionResult | None = None,
    ) -> None:
        self.completion = completion or CheckoutCompletion(
            status="paid",
            provider_tran_ref="TRAN-1",
            amount_minor=50_000,
            currency="JOD",
        )
        self.raises = raises
        self.session = session
        self.complete_calls: list[Dict[str, Any]] = []

    def create_checkout(self, **kwargs: Any) -> CheckoutSessionResult:
        if self.session is not None:
            return self.session
        return super().create_checkout(**kwargs)

    def complete_checkout(
        self,
        *,
        result_jwt: str,
        checkout_jwk: dict,
        expected_amount_minor: int,
        expected_currency: str,
    ) -> CheckoutCompletion:
        self.complete_calls.append(
            {
                "result_jwt": result_jwt,
                "checkout_jwk": checkout_jwk,
                "expected_amount_minor": expected_amount_minor,
                "expected_currency": expected_currency,
            }
        )
        if self.raises is not None:
            raise self.raises
        return self.completion


def _patch_checkout_complete(
    monkeypatch: pytest.MonkeyPatch,
    *,
    provider: _RecordingProvider | None = None,
    load: Dict[str, Any] | None = None,
    consume: Dict[str, Any] | None = None,
    settle: Dict[str, Any] | None = None,
    enqueued: list[Any] | None = None,
    enqueue_error: bool = False,
    enqueue_failures: int = 0,
    call_order: list[str] | None = None,
) -> tuple[_RecordingProvider, list[Any], list[Dict[str, Any]]]:
    """Wire the checkout-complete collaborators.

    ``enqueue_error`` fails every SQS send; ``enqueue_failures`` fails only the first N,
    which is what a transient SQS outage followed by a browser retry looks like.
    ``call_order`` records the order the catalog/SQS steps ran in, so the settle → enqueue
    → consume invariant can be asserted directly instead of inferred.
    """
    active_provider = provider or _RecordingProvider()
    events: list[Any] = enqueued if enqueued is not None else []
    consume_calls: list[Dict[str, Any]] = []
    remaining_failures = {"n": enqueue_failures}
    order: list[str] = call_order if call_order is not None else []

    monkeypatch.setattr(billing_handler, "_load_config", lambda: _edge_config())
    monkeypatch.setattr(billing_handler, "_get_payment_provider", lambda _cfg: active_provider)
    monkeypatch.setattr(
        billing_handler,
        "_invoke_checkout_binding_load",
        lambda **kw: load if load is not None else _loaded_bindings(),
    )
    monkeypatch.setattr(
        billing_handler,
        "_invoke_checkout_binding_consume",
        lambda **kw: consume_calls.append(kw)
        or order.append("consume")
        or (consume if consume is not None else {"consumed": True}),
    )
    monkeypatch.setattr(
        billing_handler,
        "_invoke_checkout_purchase_settle",
        lambda **kw: order.append("settle") or (settle if settle is not None else {"settled": True}),
    )

    def _enqueue(events_arg: list[Any], *, queue_url: str) -> None:
        order.append("enqueue")
        if enqueue_error or remaining_failures["n"] > 0:
            remaining_failures["n"] -= 1
            raise EnqueueError("sqs down")
        assert queue_url == _QUEUE_URL
        events.extend(events_arg)

    monkeypatch.setattr(billing_handler, "_enqueue_domain_events", _enqueue)
    return active_provider, events, consume_calls


def test_checkout_status_returns_401_without_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_mock_checkout(monkeypatch)
    evt: Dict[str, Any] = {
        "httpMethod": "POST",
        "path": "/billing/checkout-status",
        "requestContext": {"resourcePath": "/billing/checkout-status"},
        "headers": {"content-type": "application/json"},
        "body": json.dumps({"purchaseId": _PURCHASE_ID}),
    }
    resp = billing_handler.lambda_handler(evt, None)
    assert resp["statusCode"] == 401
    assert _parse_body(resp)["code"] == "unauthorized"


def test_checkout_returns_503_billing_unconfigured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        billing_handler,
        "_load_config",
        lambda: _edge_config(payment_provider=None),
    )
    monkeypatch.setattr(billing_handler, "_get_payment_provider", lambda _cfg: None)

    resp = billing_handler.lambda_handler(_checkout_event(), None)
    assert resp["statusCode"] == 503
    assert _parse_body(resp)["code"] == "billing_unconfigured"


def test_checkout_returns_401_without_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_mock_checkout(monkeypatch)
    evt = _checkout_event()
    evt["requestContext"] = {"resourcePath": "/billing/checkout-session"}

    resp = billing_handler.lambda_handler(evt, None)
    assert resp["statusCode"] == 401
    assert _parse_body(resp)["code"] == "unauthorized"


def test_checkout_empty_body_returns_invalid_request(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_mock_checkout(monkeypatch)
    resp = billing_handler.lambda_handler(_checkout_event(body=""), None)
    assert resp["statusCode"] == 400
    assert _parse_body(resp)["code"] == "invalid_request"


def test_checkout_not_implemented_invokes_rollback(monkeypatch: pytest.MonkeyPatch) -> None:
    rollback_calls: list[str] = []

    class NotImplementedProvider(MockPaymentAdapter):
        def create_checkout(self, **kwargs: Any) -> Any:
            raise NotImplementedError()

    monkeypatch.setattr(billing_handler, "_load_config", lambda: _edge_config())
    monkeypatch.setattr(
        billing_handler,
        "_get_payment_provider",
        lambda _cfg: NotImplementedProvider(),
    )
    monkeypatch.setattr(
        billing_handler,
        "_invoke_billing_checkout",
        lambda **_kw: _catalog_ok(),
    )
    monkeypatch.setattr(
        billing_handler,
        "_invoke_billing_checkout_rollback",
        lambda *, user_sub, product_type, course_id, catalog_lambda_arn: rollback_calls.append(
            user_sub
        ),
    )

    resp = billing_handler.lambda_handler(_checkout_event(), None)
    assert resp["statusCode"] == 501
    assert rollback_calls == [_USER_SUB]


def test_checkout_session_failure_invokes_rollback(monkeypatch: pytest.MonkeyPatch) -> None:
    rollback_calls: list[str] = []

    class FailingProvider(MockPaymentAdapter):
        def create_checkout(self, **kwargs: Any) -> Any:
            raise BillingUnconfiguredError()

    monkeypatch.setattr(billing_handler, "_load_config", lambda: _edge_config())
    monkeypatch.setattr(
        billing_handler,
        "_get_payment_provider",
        lambda _cfg: FailingProvider(),
    )
    monkeypatch.setattr(
        billing_handler,
        "_invoke_billing_checkout",
        lambda **_kw: _catalog_ok(),
    )
    monkeypatch.setattr(
        billing_handler,
        "_invoke_billing_checkout_rollback",
        lambda *, user_sub, product_type, course_id, catalog_lambda_arn: rollback_calls.append(
            user_sub
        ),
    )

    resp = billing_handler.lambda_handler(_checkout_event(), None)
    assert resp["statusCode"] == 503
    assert rollback_calls == [_USER_SUB]


def test_checkout_mock_returns_session_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_mock_checkout(monkeypatch)
    monkeypatch.setattr(
        billing_handler,
        "_invoke_billing_checkout",
        lambda **_kw: _catalog_ok(),
    )

    resp = billing_handler.lambda_handler(_checkout_event(), None)
    assert resp["statusCode"] == 200
    body = _parse_body(resp)
    assert body["checkoutId"] == "MOCK-CHECKOUT"
    assert body["integrity"] == "sha384-mock"
    assert "sdk.js" in body["sdkUrl"]
    assert "widgetScriptUrl" not in body
    assert body["shopperResultUrl"] == _SHOPPER_RESULT_URL
    assert body["purchaseId"] == _PURCHASE_ID
    assert body["amountMinor"] == 50_000
    assert body["currency"] == "JOD"


def test_checkout_session_persists_jwk(monkeypatch: pytest.MonkeyPatch) -> None:
    persist_calls: list[Dict[str, Any]] = []
    _patch_mock_checkout(monkeypatch, persist_calls=persist_calls)
    monkeypatch.setattr(
        billing_handler,
        "_invoke_billing_checkout",
        lambda **_kw: _catalog_ok(),
    )

    resp = billing_handler.lambda_handler(_checkout_event(), None)

    assert resp["statusCode"] == 200
    assert len(persist_calls) == 1
    call = persist_calls[0]
    assert call["user_sub"] == _USER_SUB
    assert call["purchase_id"] == _PURCHASE_ID
    assert call["checkout_jwk"] == MOCK_CHECKOUT_JWK
    assert call["catalog_lambda_arn"] == "arn:aws:lambda:eu-west-1:1:function:catalog"


def test_checkout_session_persists_and_logs_checkout_jti(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Slice 0: the acquirer-minted ``jti`` must reach both the row and the log.

    It is the only reconciliation key guaranteed to exist on the acquirer's side,
    so an operator searching their portal needs it in CloudWatch too.
    """
    caplog.set_level(logging.INFO)
    persist_calls: list[Dict[str, Any]] = []
    _patch_mock_checkout(monkeypatch, persist_calls=persist_calls)
    monkeypatch.setattr(
        billing_handler,
        "_invoke_billing_checkout",
        lambda **_kw: _catalog_ok(),
    )

    resp = billing_handler.lambda_handler(_checkout_event(), None)

    assert resp["statusCode"] == 200
    assert len(persist_calls) == 1
    assert persist_calls[0]["checkout_jti"] == MOCK_CHECKOUT_JTI

    created = [
        record.getMessage()
        for record in caplog.records
        if "checkout_session_created" in record.getMessage()
    ]
    assert len(created) == 1
    line = created[0]
    assert f"checkout_jti={MOCK_CHECKOUT_JTI}" in line
    assert f"purchase_id={_PURCHASE_ID}" in line
    # The capture-context prefix is what ties the log line to the session itself.
    assert "checkout_id_prefix=MOCK-CHECKOUT" in line


def test_checkout_session_without_jti_still_persists_and_logs(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A capture context with no ``jti`` must not break checkout."""
    caplog.set_level(logging.INFO)
    persist_calls: list[Dict[str, Any]] = []
    session = CheckoutSessionResult(
        checkout_id="MOCK-CHECKOUT",
        sdk_url="https://mock-checkout.invalid/v1/sdk.js",
        integrity="sha384-mock",
        checkout_jwk=dict(MOCK_CHECKOUT_JWK),
        checkout_jti=None,
    )
    monkeypatch.setattr(billing_handler, "_load_config", lambda: _edge_config())
    monkeypatch.setattr(
        billing_handler,
        "_get_payment_provider",
        lambda _cfg: _RecordingProvider(session=session),
    )
    monkeypatch.setattr(
        billing_handler,
        "_invoke_billing_checkout",
        lambda **_kw: _catalog_ok(),
    )
    monkeypatch.setattr(
        billing_handler,
        "_invoke_checkout_binding_persist",
        lambda **kw: persist_calls.append(kw) or {"stored": True},
    )

    resp = billing_handler.lambda_handler(_checkout_event(), None)

    assert resp["statusCode"] == 200
    assert persist_calls[0]["checkout_jti"] is None
    created = [
        record.getMessage()
        for record in caplog.records
        if "checkout_session_created" in record.getMessage()
    ]
    assert len(created) == 1
    assert "checkout_jti=None" in created[0]


def test_checkout_session_fails_when_jwk_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    rollback_calls: list[str] = []
    persist_calls: list[Dict[str, Any]] = []
    jwkless = CheckoutSessionResult(
        checkout_id="MOCK-CHECKOUT",
        sdk_url="https://mock-checkout.invalid/v1/sdk.js",
        integrity="sha384-mock",
        checkout_jwk=None,
    )

    monkeypatch.setattr(billing_handler, "_load_config", lambda: _edge_config())
    monkeypatch.setattr(
        billing_handler,
        "_get_payment_provider",
        lambda _cfg: _RecordingProvider(session=jwkless),
    )
    monkeypatch.setattr(
        billing_handler,
        "_invoke_billing_checkout",
        lambda **_kw: _catalog_ok(),
    )
    monkeypatch.setattr(
        billing_handler,
        "_invoke_checkout_binding_persist",
        lambda **kw: persist_calls.append(kw) or {"stored": True},
    )
    monkeypatch.setattr(
        billing_handler,
        "_invoke_billing_checkout_rollback",
        lambda *, user_sub, product_type, course_id, catalog_lambda_arn: rollback_calls.append(
            user_sub
        ),
    )

    resp = billing_handler.lambda_handler(_checkout_event(), None)

    assert resp["statusCode"] == 503
    assert _parse_body(resp)["code"] == "billing_unconfigured"
    assert persist_calls == []
    assert rollback_calls == [_USER_SUB]


def test_checkout_session_persist_failure_invokes_rollback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rollback_calls: list[str] = []

    def _persist(**_kw: Any) -> Dict[str, Any]:
        raise CatalogInvokeError("catalog function error: Unhandled")

    monkeypatch.setattr(billing_handler, "_load_config", lambda: _edge_config())
    monkeypatch.setattr(
        billing_handler,
        "_get_payment_provider",
        lambda _cfg: MockPaymentAdapter(),
    )
    monkeypatch.setattr(
        billing_handler,
        "_invoke_billing_checkout",
        lambda **_kw: _catalog_ok(),
    )
    monkeypatch.setattr(billing_handler, "_invoke_checkout_binding_persist", _persist)
    monkeypatch.setattr(
        billing_handler,
        "_invoke_billing_checkout_rollback",
        lambda *, user_sub, product_type, course_id, catalog_lambda_arn: rollback_calls.append(
            user_sub
        ),
    )

    resp = billing_handler.lambda_handler(_checkout_event(), None)

    assert resp["statusCode"] == 503
    assert _parse_body(resp)["code"] == "billing_unconfigured"
    assert rollback_calls == [_USER_SUB]


def test_paytabs_webhook_route_is_gone(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_mock_checkout(monkeypatch)
    evt = {
        "httpMethod": "POST",
        "path": "/webhooks/payments/paytabs",
        "requestContext": {"resourcePath": "/webhooks/payments/paytabs"},
        "body": "{}",
    }
    resp = billing_handler.lambda_handler(evt, None)
    assert resp["statusCode"] == 404


def test_hyperpay_webhook_route_is_gone(monkeypatch: pytest.MonkeyPatch) -> None:
    """HyperPay webhooks were deleted; the route must not resurrect a handler."""
    _patch_mock_checkout(monkeypatch)
    evt = {
        "httpMethod": "POST",
        "path": "/webhooks/payments/hyperpay",
        "requestContext": {"resourcePath": "/webhooks/payments/hyperpay"},
        "headers": {"content-type": "application/json"},
        "body": "",
    }
    resp = billing_handler.lambda_handler(evt, None)
    assert resp["statusCode"] == 404
    assert _parse_body(resp)["code"] == "not_found"


# ---------------------------------------------------------------------------
# POST /billing/checkout-complete (Bank al Etihad result JWT)
# ---------------------------------------------------------------------------


def test_checkout_complete_requires_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    provider, events, _consume_calls = _patch_checkout_complete(monkeypatch)
    evt = _checkout_complete_event()
    evt["requestContext"] = {
        "resourcePath": "/billing/checkout-complete",
        "requestId": "req-checkout-complete-1",
    }

    resp = billing_handler.lambda_handler(evt, None)

    assert resp["statusCode"] == 401
    assert _parse_body(resp)["code"] == "unauthorized"
    assert provider.complete_calls == []
    assert events == []


@pytest.mark.parametrize(
    "body",
    [
        json.dumps({"purchaseId": _PURCHASE_ID}),
        json.dumps({"resultJwt": _RESULT_JWT}),
        json.dumps({"purchaseId": "", "resultJwt": _RESULT_JWT}),
        json.dumps({"purchaseId": _PURCHASE_ID, "resultJwt": "   "}),
        "not-json",
        "",
    ],
)
def test_checkout_complete_requires_purchase_id_and_result_jwt(
    monkeypatch: pytest.MonkeyPatch,
    body: str,
) -> None:
    provider, events, consume_calls = _patch_checkout_complete(monkeypatch)

    resp = billing_handler.lambda_handler(_checkout_complete_event(body=body), None)

    assert resp["statusCode"] == 400
    assert _parse_body(resp)["code"] == "invalid_request"
    assert provider.complete_calls == []
    assert events == []
    assert consume_calls == []


def test_checkout_complete_not_found_purchase(monkeypatch: pytest.MonkeyPatch) -> None:
    provider, events, consume_calls = _patch_checkout_complete(
        monkeypatch,
        load={"blockReason": "not_found"},
    )

    resp = billing_handler.lambda_handler(_checkout_complete_event(), None)

    assert resp["statusCode"] == 404
    assert _parse_body(resp)["code"] == "not_found"
    assert provider.complete_calls == []
    assert events == []
    assert consume_calls == []


def test_checkout_complete_already_settled_returns_409(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``purchases.checkout_consumed_at`` stays the single "settled once" source of truth."""
    provider, events, consume_calls = _patch_checkout_complete(
        monkeypatch,
        load=_loaded_bindings(consumed=True),
    )

    resp = billing_handler.lambda_handler(_checkout_complete_event(), None)

    assert resp["statusCode"] == 409
    assert _parse_body(resp)["code"] == "already_completed"
    assert provider.complete_calls == []
    assert events == []
    assert consume_calls == []


def test_checkout_complete_rejects_invalid_token(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = _RecordingProvider(raises=InvalidResultTokenError("signature is invalid"))
    _patched_provider, events, consume_calls = _patch_checkout_complete(
        monkeypatch,
        provider=provider,
    )

    resp = billing_handler.lambda_handler(_checkout_complete_event(), None)

    assert resp["statusCode"] == 400
    assert _parse_body(resp)["code"] == "invalid_result_token"
    # Non-leaky: neither the token nor adapter internals appear in the response.
    assert _RESULT_JWT not in resp["body"]
    assert "signature is invalid" not in resp["body"]
    assert len(provider.complete_calls) == 1
    assert events == []
    assert consume_calls == []


def test_checkout_complete_paid_enqueues_purchase_paid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider, events, consume_calls = _patch_checkout_complete(monkeypatch)

    resp = billing_handler.lambda_handler(_checkout_complete_event(), None)

    assert resp["statusCode"] == 200
    assert _parse_body(resp) == {"status": "paid"}

    assert len(provider.complete_calls) == 1
    verify_call = provider.complete_calls[0]
    assert verify_call["result_jwt"] == _RESULT_JWT
    assert verify_call["checkout_jwk"] == MOCK_CHECKOUT_JWK
    assert verify_call["expected_amount_minor"] == 50_000
    assert verify_call["expected_currency"] == "JOD"

    assert len(consume_calls) == 1
    assert consume_calls[0]["user_sub"] == _USER_SUB
    assert consume_calls[0]["purchase_id"] == _PURCHASE_ID
    assert consume_calls[0]["binding_id"] == _BINDING_ID
    assert consume_calls[0]["catalog_lambda_arn"] == "arn:aws:lambda:eu-west-1:1:function:catalog"

    assert len(events) == 1
    event = events[0]
    assert event.event_type == "purchase.paid"
    assert event.provider == "bank_al_etihad"
    assert event.provider_event_id == "bank_al_etihad:TRAN-1:paid"
    assert event.environment == "dev"
    assert event.user_sub == _USER_SUB
    assert event.plan_id == ""
    assert event.payload_digest == hashlib.sha256(_RESULT_JWT.encode("utf-8")).hexdigest()
    assert event.purchase_id == _PURCHASE_ID
    assert event.amount_minor == 50_000
    assert event.currency == "JOD"
    assert event.provider_tran_ref == "TRAN-1"


# ---------------------------------------------------------------------------
# Slice 2 — one binding per capture context, resolved server-side
# ---------------------------------------------------------------------------


class _JwkSelectiveProvider(_RecordingProvider):
    """Mock adapter whose token only verifies against the JWK that signed it.

    The real crypto is covered by ``test_bank_al_etihad_jwt_verification``; what these
    tests pin is the *selection*: which binding the edge tries, and which one it consumes.
    """

    def __init__(self, *, signing_jwk: Dict[str, Any], **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.signing_jwk = signing_jwk

    def complete_checkout(
        self,
        *,
        result_jwt: str,
        checkout_jwk: dict,
        expected_amount_minor: int,
        expected_currency: str,
    ) -> CheckoutCompletion:
        self.complete_calls.append(
            {
                "result_jwt": result_jwt,
                "checkout_jwk": checkout_jwk,
                "expected_amount_minor": expected_amount_minor,
                "expected_currency": expected_currency,
            }
        )
        if checkout_jwk != self.signing_jwk:
            raise InvalidResultTokenError("result token signature is invalid")
        return self.completion


def test_two_checkout_sessions_persist_two_bindings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The bug: a second tab used to overwrite the first tab's only JWK."""
    persist_calls: list[Dict[str, Any]] = []
    binding_ids = iter([_BINDING_ID, _OLDER_BINDING_ID])

    _patch_mock_checkout(monkeypatch, persist_calls=persist_calls)
    monkeypatch.setattr(
        billing_handler,
        "_invoke_billing_checkout",
        lambda **_kw: _catalog_ok(),
    )
    monkeypatch.setattr(
        billing_handler,
        "_invoke_checkout_binding_persist",
        lambda **kw: persist_calls.append(kw)
        or {"stored": True, "bindingId": next(binding_ids)},
    )

    first = billing_handler.lambda_handler(_checkout_event(), None)
    second = billing_handler.lambda_handler(_checkout_event(), None)

    assert first["statusCode"] == 200
    assert second["statusCode"] == 200
    assert len(persist_calls) == 2
    # Same pending purchase, two capture contexts, two bindings: nothing is overwritten.
    assert {call["purchase_id"] for call in persist_calls} == {_PURCHASE_ID}


def test_checkout_session_logs_the_binding_id(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The binding id is an opaque row id (not key material), so it is safe to log."""
    caplog.set_level(logging.INFO)
    _patch_mock_checkout(monkeypatch)
    monkeypatch.setattr(
        billing_handler,
        "_invoke_billing_checkout",
        lambda **_kw: _catalog_ok(),
    )
    monkeypatch.setattr(
        billing_handler,
        "_invoke_checkout_binding_persist",
        lambda **_kw: {"stored": True, "bindingId": _BINDING_ID},
    )

    resp = billing_handler.lambda_handler(_checkout_event(), None)

    assert resp["statusCode"] == 200
    created = [
        record.getMessage()
        for record in caplog.records
        if "checkout_session_created" in record.getMessage()
    ]
    assert len(created) == 1
    assert f"binding_id={_BINDING_ID}" in created[0]


def test_checkout_session_persist_without_binding_id_still_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An older catalog that returns only ``{"stored": true}`` must not break checkout."""
    _patch_mock_checkout(monkeypatch)
    monkeypatch.setattr(
        billing_handler,
        "_invoke_billing_checkout",
        lambda **_kw: _catalog_ok(),
    )

    resp = billing_handler.lambda_handler(_checkout_event(), None)

    assert resp["statusCode"] == 200
    assert _parse_body(resp)["purchaseId"] == _PURCHASE_ID


def test_checkout_complete_verifies_against_the_matching_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two open forms: the token is checked against each binding, newest first."""
    older_jwk = {**MOCK_CHECKOUT_JWK, "kid": "flx-checkout-older"}
    provider = _JwkSelectiveProvider(signing_jwk=older_jwk)
    _provider, events, consume_calls = _patch_checkout_complete(
        monkeypatch,
        provider=provider,
        load=_loaded_bindings(
            bindings=[
                _binding(_BINDING_ID, MOCK_CHECKOUT_JWK),
                _binding(_OLDER_BINDING_ID, older_jwk),
            ]
        ),
    )

    resp = billing_handler.lambda_handler(_checkout_complete_event(), None)

    assert resp["statusCode"] == 200
    assert _parse_body(resp) == {"status": "paid"}
    # Newest binding first, then the one that actually signed the token.
    assert [call["checkout_jwk"] for call in provider.complete_calls] == [
        MOCK_CHECKOUT_JWK,
        older_jwk,
    ]
    # Only the matched binding is consumed.
    assert len(consume_calls) == 1
    assert consume_calls[0]["binding_id"] == _OLDER_BINDING_ID
    assert len(events) == 1


def test_checkout_complete_stops_verifying_after_the_first_match(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bounded work: the newest binding matching means the older ones are never tried."""
    older_jwk = {**MOCK_CHECKOUT_JWK, "kid": "flx-checkout-older"}
    provider = _JwkSelectiveProvider(signing_jwk=MOCK_CHECKOUT_JWK)
    _provider, _events, consume_calls = _patch_checkout_complete(
        monkeypatch,
        provider=provider,
        load=_loaded_bindings(
            bindings=[
                _binding(_BINDING_ID, MOCK_CHECKOUT_JWK),
                _binding(_OLDER_BINDING_ID, older_jwk),
            ]
        ),
    )

    resp = billing_handler.lambda_handler(_checkout_complete_event(), None)

    assert resp["statusCode"] == 200
    assert len(provider.complete_calls) == 1
    assert consume_calls[0]["binding_id"] == _BINDING_ID


def test_checkout_complete_no_binding_matches_is_a_plain_bad_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No oracle: a token that verifies against nothing looks like any other bad token."""
    other_jwk = {**MOCK_CHECKOUT_JWK, "kid": "flx-checkout-other"}
    provider = _JwkSelectiveProvider(signing_jwk=other_jwk)
    _provider, events, consume_calls = _patch_checkout_complete(
        monkeypatch,
        provider=provider,
        load=_loaded_bindings(
            bindings=[
                _binding(_BINDING_ID, MOCK_CHECKOUT_JWK),
                _binding(_OLDER_BINDING_ID, {**MOCK_CHECKOUT_JWK, "kid": "flx-2"}),
            ]
        ),
    )

    resp = billing_handler.lambda_handler(_checkout_complete_event(), None)

    assert resp["statusCode"] == 400
    assert _parse_body(resp)["code"] == "invalid_result_token"
    # Byte-identical to the single-binding bad-token response.
    assert resp["body"] == json.dumps(
        {
            "code": "invalid_result_token",
            "message": "The payment result could not be verified",
        }
    )
    assert len(provider.complete_calls) == 2
    assert events == []
    assert consume_calls == []


def test_checkout_complete_without_any_binding_is_a_plain_bad_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A purchase that never persisted a binding cannot verify anything: same 400."""
    provider, events, consume_calls = _patch_checkout_complete(
        monkeypatch,
        load=_loaded_bindings(bindings=[]),
    )

    resp = billing_handler.lambda_handler(_checkout_complete_event(), None)

    assert resp["statusCode"] == 400
    assert _parse_body(resp)["code"] == "invalid_result_token"
    assert provider.complete_calls == []
    assert events == []
    assert consume_calls == []


def test_checkout_complete_second_settle_returns_409(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``purchases.checkout_consumed_at`` is the single "settled once" guard."""
    calls = {"load": 0}

    def _load(**_kw: Any) -> Dict[str, Any]:
        calls["load"] += 1
        # First callback: binding present, purchase unsettled. Second: already settled.
        if calls["load"] == 1:
            return _loaded_bindings()
        return _loaded_bindings(consumed=True, bindings=[])

    provider, events, _consume_calls = _patch_checkout_complete(monkeypatch)
    monkeypatch.setattr(billing_handler, "_invoke_checkout_binding_load", _load)

    first = billing_handler.lambda_handler(_checkout_complete_event(), None)
    second = billing_handler.lambda_handler(_checkout_complete_event(), None)

    assert first["statusCode"] == 200
    assert second["statusCode"] == 409
    assert _parse_body(second)["code"] == "already_completed"
    assert len(events) == 1
    assert len(provider.complete_calls) == 1


def test_checkout_complete_declined_enqueues_purchase_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    declined = CheckoutCompletion(
        status="failed",
        provider_tran_ref="TRAN-2",
        amount_minor=50_000,
        currency="JOD",
    )
    _provider, events, consume_calls = _patch_checkout_complete(
        monkeypatch,
        provider=_RecordingProvider(completion=declined),
    )

    resp = billing_handler.lambda_handler(_checkout_complete_event(), None)

    assert resp["statusCode"] == 200
    assert _parse_body(resp) == {"status": "failed"}
    assert len(consume_calls) == 1
    assert len(events) == 1
    event = events[0]
    assert event.event_type == "purchase.failed"
    assert event.provider_event_id == "bank_al_etihad:TRAN-2:failed"
    assert event.provider_tran_ref == "TRAN-2"


def test_checkout_complete_provider_tran_ref_missing_falls_back_to_purchase_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    no_ref = CheckoutCompletion(status="paid", provider_tran_ref=None)
    _provider, events, _consume_calls = _patch_checkout_complete(
        monkeypatch,
        provider=_RecordingProvider(completion=no_ref),
    )

    resp = billing_handler.lambda_handler(_checkout_complete_event(), None)

    assert resp["statusCode"] == 200
    assert len(events) == 1
    assert events[0].provider_event_id == f"bank_al_etihad:{_PURCHASE_ID}:paid"
    assert events[0].provider_tran_ref is None


def test_checkout_complete_lost_race_returns_409_after_enqueue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Slice 1: the enqueue now runs *before* the consume claim.

    Losing the consume race therefore still enqueues one event — the retry that lost is
    the same ``provider_event_id`` as the winner, so the worker's
    ``UNIQUE (provider, provider_event_id)`` collapses it. The caller still gets ``409``.
    """
    _provider, events, consume_calls = _patch_checkout_complete(
        monkeypatch,
        consume={"consumed": False},
    )

    resp = billing_handler.lambda_handler(_checkout_complete_event(), None)

    assert resp["statusCode"] == 409
    assert _parse_body(resp)["code"] == "already_completed"
    assert len(consume_calls) == 1
    assert len(events) == 1


def test_checkout_complete_lost_consume_race_enqueues_the_dedupable_event_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The duplicate enqueued by a losing consume claim must be the *same* event id.

    This is what makes the reversed failure safe: a retry that loses the consume race
    records one row, not a second fulfillment, because ``_insert_webhook_event`` uses
    ``ON CONFLICT (provider, provider_event_id) DO NOTHING``.
    """
    _provider, events, _consume_calls = _patch_checkout_complete(
        monkeypatch,
        consume={"consumed": False},
    )

    resp = billing_handler.lambda_handler(_checkout_complete_event(), None)
    assert resp["statusCode"] == 409

    # What a second callback for the same transaction would produce.
    _provider2, retry_events, _retry_consume = _patch_checkout_complete(monkeypatch)
    retry = billing_handler.lambda_handler(_checkout_complete_event(), None)

    assert retry["statusCode"] == 200
    assert len(events) == 1
    assert len(retry_events) == 1
    assert events[0].provider_event_id == retry_events[0].provider_event_id
    assert events[0].provider_event_id == "bank_al_etihad:TRAN-1:paid"


def test_checkout_complete_lost_settle_race_does_not_enqueue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A concurrent callback that already settled the purchase wins: 409, no second event.

    Slice 1 ordering constraint: ``settle`` stays *before* the enqueue, so a callback that
    loses the settle guard never enqueues and never consumes.
    """
    call_order: list[str] = []
    _provider, events, consume_calls = _patch_checkout_complete(
        monkeypatch,
        settle={"settled": False},
        call_order=call_order,
    )

    resp = billing_handler.lambda_handler(_checkout_complete_event(), None)

    assert resp["statusCode"] == 409
    assert _parse_body(resp)["code"] == "already_completed"
    assert call_order == ["settle"]
    assert consume_calls == []
    assert events == []


def test_checkout_complete_enqueue_failure_returns_500(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Slice 1 contract change: a failed enqueue no longer consumes the binding.

    Before this slice the binding was consumed *before* the SQS send, so a failed send
    left the purchase permanently unreachable from the browser (retry -> ``409``) and the
    event only replayable by an operator from CloudWatch. The binding must now stay
    unconsumed so the shopper's retry can finish the job.
    """
    call_order: list[str] = []
    _provider, events, consume_calls = _patch_checkout_complete(
        monkeypatch,
        enqueue_error=True,
        call_order=call_order,
    )

    resp = billing_handler.lambda_handler(_checkout_complete_event(), None)

    assert resp["statusCode"] == 500
    assert _parse_body(resp)["code"] == "enqueue_failed"
    assert call_order == ["settle", "enqueue"]
    assert consume_calls == []
    assert events == []


def test_checkout_complete_enqueue_failure_stays_retryable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Flaw 8: a transient SQS failure must be recoverable by the browser, not an operator.

    The first attempt fails at the enqueue (500). Because the binding was never consumed
    and the settle guard is the only thing already flipped, the shopper's retry re-verifies
    against the same binding, enqueues, and completes.
    """
    call_order: list[str] = []
    provider, events, consume_calls = _patch_checkout_complete(
        monkeypatch,
        enqueue_failures=1,
        call_order=call_order,
    )

    first = billing_handler.lambda_handler(_checkout_complete_event(), None)

    assert first["statusCode"] == 500
    assert _parse_body(first)["code"] == "enqueue_failed"
    assert consume_calls == []
    assert events == []

    retry = billing_handler.lambda_handler(_checkout_complete_event(), None)

    assert retry["statusCode"] == 200
    assert _parse_body(retry) == {"status": "paid"}
    # The retry consumed the very binding the failed attempt left untouched.
    assert len(consume_calls) == 1
    assert consume_calls[0]["binding_id"] == _BINDING_ID
    assert len(events) == 1
    assert events[0].provider_event_id == "bank_al_etihad:TRAN-1:paid"
    assert len(provider.complete_calls) == 2
    assert call_order == ["settle", "enqueue", "settle", "enqueue", "consume"]


def test_checkout_complete_orders_settle_then_enqueue_then_consume(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ordering invariant itself, pinned in one place.

    Only ``consume`` moved relative to the pre-slice-1 order. ``settle`` must stay ahead
    of the enqueue: it is the "settled once" guard, and enqueueing before it would let two
    concurrent tabs enqueue two fulfillment events before the guard flips.
    """
    call_order: list[str] = []
    _patch_checkout_complete(monkeypatch, call_order=call_order)

    resp = billing_handler.lambda_handler(_checkout_complete_event(), None)

    assert resp["statusCode"] == 200
    assert call_order == ["settle", "enqueue", "consume"]


def test_checkout_complete_route_is_registered(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_checkout_complete(monkeypatch)

    assert "/billing/checkout-complete" in billing_handler._BILLING_MANAGE_POST_PATHS
    assert "/billing/checkout-complete" in billing_handler._BILLING_MANAGE_OPTIONS_PATHS

    resp = billing_handler.lambda_handler(_checkout_complete_event(), None)

    assert resp["statusCode"] == 200
    assert _parse_body(resp) == {"status": "paid"}


def test_checkout_complete_options_is_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_checkout_complete(monkeypatch)

    resp = billing_handler.lambda_handler(
        {
            "httpMethod": "OPTIONS",
            "path": "/billing/checkout-complete",
            "requestContext": {"resourcePath": "/billing/checkout-complete"},
            "headers": {"Origin": "https://researchspectrum.org"},
        },
        None,
    )

    assert resp["statusCode"] == 204
    assert resp["headers"]["Access-Control-Allow-Origin"] == "https://researchspectrum.org"
