"""P4 / W3-P4 / Slice G — billing_edge HTTP handler (session, status, completion)."""

from __future__ import annotations

import hashlib
import json
from typing import Any, Dict

import pytest

from billing._imports import billing_handler
from catalog_invoke import CatalogInvokeError
from edge_config import BillingEdgeConfig
from providers.bank_al_etihad_adapter import InvalidResultTokenError
from providers.mock_adapter import MOCK_CHECKOUT_JWK, MockPaymentAdapter
from providers.port import BillingUnconfiguredError, CheckoutCompletion, CheckoutSessionResult
from queue_shim import EnqueueError

_QUEUE_URL = "https://sqs.eu-west-1.amazonaws.com/1/test-queue"
_COURSE_ID = "b0000000-0000-4000-8000-000000000001"
_PURCHASE_ID = "c0000000-0000-4000-8000-000000000001"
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


def _loaded_binding(**overrides: Any) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "checkoutJwk": MOCK_CHECKOUT_JWK,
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
    enqueued: list[Any] | None = None,
    enqueue_error: bool = False,
) -> tuple[_RecordingProvider, list[Any], list[Dict[str, Any]]]:
    active_provider = provider or _RecordingProvider()
    events: list[Any] = enqueued if enqueued is not None else []
    consume_calls: list[Dict[str, Any]] = []

    monkeypatch.setattr(billing_handler, "_load_config", lambda: _edge_config())
    monkeypatch.setattr(billing_handler, "_get_payment_provider", lambda _cfg: active_provider)
    monkeypatch.setattr(
        billing_handler,
        "_invoke_checkout_binding_load",
        lambda **kw: load if load is not None else _loaded_binding(),
    )
    monkeypatch.setattr(
        billing_handler,
        "_invoke_checkout_binding_consume",
        lambda **kw: consume_calls.append(kw) or (
            consume if consume is not None else {"consumed": True}
        ),
    )

    def _enqueue(events_arg: list[Any], *, queue_url: str) -> None:
        if enqueue_error:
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


def test_checkout_complete_already_consumed_returns_409(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider, events, consume_calls = _patch_checkout_complete(
        monkeypatch,
        load=_loaded_binding(consumed=True),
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


def test_checkout_complete_lost_race_does_not_enqueue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _provider, events, consume_calls = _patch_checkout_complete(
        monkeypatch,
        consume={"consumed": False},
    )

    resp = billing_handler.lambda_handler(_checkout_complete_event(), None)

    assert resp["statusCode"] == 409
    assert _parse_body(resp)["code"] == "already_completed"
    assert len(consume_calls) == 1
    assert events == []


def test_checkout_complete_enqueue_failure_returns_500(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_checkout_complete(monkeypatch, enqueue_error=True)

    resp = billing_handler.lambda_handler(_checkout_complete_event(), None)

    assert resp["statusCode"] == 500
    assert _parse_body(resp)["code"] == "enqueue_failed"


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
