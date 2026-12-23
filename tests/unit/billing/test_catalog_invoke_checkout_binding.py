"""Slice G — catalog invoke helpers for the Bank al Etihad checkout binding."""

from __future__ import annotations

import io
import json
from typing import Any, Dict, List
from unittest.mock import MagicMock

import pytest

from billing._imports import catalog_invoke
from catalog_invoke import CatalogInvokeError

_CATALOG_ARN = "arn:aws:lambda:eu-west-1:123456789012:function:catalog"
_USER_SUB = "student-sub-binding-1"
_PURCHASE_ID = "c0000000-0000-4000-8000-000000000001"
_JWK = {"kty": "RSA", "n": "abc", "e": "AQAB"}


class _FakeLambdaClient:
    """Records invoke payloads and replays a canned Lambda response."""

    def __init__(self, *, function_error: str | None = None) -> None:
        self.payloads: List[Dict[str, Any]] = []
        self._function_error = function_error

    def invoke(self, *, FunctionName: str, InvocationType: str, Payload: bytes) -> Dict[str, Any]:  # noqa: N803
        assert FunctionName == _CATALOG_ARN
        assert InvocationType == "RequestResponse"
        self.payloads.append(json.loads(Payload.decode("utf-8")))
        response: Dict[str, Any] = {
            "StatusCode": 200,
            "Payload": io.BytesIO(json.dumps({"stored": True}).encode("utf-8")),
        }
        if self._function_error is not None:
            response["FunctionError"] = self._function_error
        return response


def _patch_client(monkeypatch: pytest.MonkeyPatch, client: _FakeLambdaClient) -> None:
    monkeypatch.setattr(catalog_invoke.boto3, "client", lambda _name: client)


def test_persist_sends_op_and_jwk(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _FakeLambdaClient()
    _patch_client(monkeypatch, client)

    result = catalog_invoke.invoke_checkout_binding_persist(
        user_sub=_USER_SUB,
        purchase_id=_PURCHASE_ID,
        checkout_jwk=_JWK,
        catalog_lambda_arn=_CATALOG_ARN,
    )

    assert result == {"stored": True}
    assert client.payloads == [
        {
            "internal": "billing.checkout_binding",
            "userSub": _USER_SUB,
            "op": "persist",
            "purchaseId": _PURCHASE_ID,
            "checkoutJwk": _JWK,
        }
    ]


def test_load_sends_op_without_jwk(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _FakeLambdaClient()
    _patch_client(monkeypatch, client)

    catalog_invoke.invoke_checkout_binding_load(
        user_sub=_USER_SUB,
        purchase_id=_PURCHASE_ID,
        catalog_lambda_arn=_CATALOG_ARN,
    )

    assert client.payloads == [
        {
            "internal": "billing.checkout_binding",
            "userSub": _USER_SUB,
            "op": "load",
            "purchaseId": _PURCHASE_ID,
        }
    ]


def test_consume_sends_op_without_jwk(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _FakeLambdaClient()
    _patch_client(monkeypatch, client)

    catalog_invoke.invoke_checkout_binding_consume(
        user_sub=_USER_SUB,
        purchase_id=_PURCHASE_ID,
        catalog_lambda_arn=_CATALOG_ARN,
    )

    assert client.payloads == [
        {
            "internal": "billing.checkout_binding",
            "userSub": _USER_SUB,
            "op": "consume",
            "purchaseId": _PURCHASE_ID,
        }
    ]


def test_persist_catalog_value_error_surfaces_as_catalog_invoke_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Catalog raises ValueError -> Lambda FunctionError -> caller must not proceed."""
    client = _FakeLambdaClient(function_error="Unhandled")
    _patch_client(monkeypatch, client)

    with pytest.raises(CatalogInvokeError):
        catalog_invoke.invoke_checkout_binding_persist(
            user_sub=_USER_SUB,
            purchase_id=_PURCHASE_ID,
            checkout_jwk=_JWK,
            catalog_lambda_arn=_CATALOG_ARN,
        )


def test_binding_helpers_do_not_log_the_jwk(monkeypatch: pytest.MonkeyPatch) -> None:
    """A JWK is key material: only the op and identifiers may reach the logs."""
    client = _FakeLambdaClient(function_error="Unhandled")
    _patch_client(monkeypatch, client)
    log_calls: List[str] = []
    monkeypatch.setattr(
        catalog_invoke.logger,
        "error",
        lambda fmt, *args, **_kw: log_calls.append(str(fmt) % args if args else str(fmt)),
    )

    with pytest.raises(CatalogInvokeError):
        catalog_invoke.invoke_checkout_binding_persist(
            user_sub=_USER_SUB,
            purchase_id=_PURCHASE_ID,
            checkout_jwk=_JWK,
            catalog_lambda_arn=_CATALOG_ARN,
        )

    assert log_calls, "the failing invoke should log once"
    assert all("abc" not in message for message in log_calls)
    assert all(_PURCHASE_ID not in message for message in log_calls)


def test_rollback_helper_still_best_effort(monkeypatch: pytest.MonkeyPatch) -> None:
    """Guardrail: the rollback path stays non-raising so it can run inside error paths."""
    _patch_client(monkeypatch, MagicMock(side_effect=RuntimeError("boom")))

    catalog_invoke.invoke_billing_checkout_rollback(
        user_sub=_USER_SUB,
        product_type="course",
        course_id="b0000000-0000-4000-8000-000000000001",
        catalog_lambda_arn=_CATALOG_ARN,
    )
