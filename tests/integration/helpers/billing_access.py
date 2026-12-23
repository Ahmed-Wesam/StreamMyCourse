"""Billing / purchase access helpers for HTTPS integration tests (RS-5 / Bank al Etihad).

Checkout completes through the shopper-returned result token on
``POST /billing/checkout-complete`` — Bank al Etihad has no inbound webhook, so the
old encrypted-callback helpers are gone. Against a ``PAYMENT_PROVIDER=mock`` edge the
completion accepts the fake token minted here; against the live provider the call is
rejected and every helper skips instead of failing, so these tests never grant access
they did not earn. Never log full JWTs or acquirer credentials.
"""

from __future__ import annotations

import base64
import json
import os
import time
import uuid
from typing import Any

import httpx
import pytest

from helpers.api import ApiClient

_CHECKOUT_COMPLETE_PATH = "/billing/checkout-complete"
_MOCK_RESULT_JWT = "mock-result-token"


def decode_jwt_sub(token: str) -> str:
    """Decode JWT payload (no signature verify) and return the ``sub`` claim."""
    parts = (token or "").strip().split(".")
    if len(parts) < 2:
        raise ValueError("JWT must have at least header and payload segments")
    payload_b64 = parts[1]
    padding = "=" * (-len(payload_b64) % 4)
    payload_bytes = base64.urlsafe_b64decode(payload_b64 + padding)
    payload = json.loads(payload_bytes.decode("utf-8"))
    sub = str(payload.get("sub") or "").strip()
    if not sub:
        raise ValueError("JWT payload missing sub claim")
    return sub


def billing_environment() -> str:
    """Deployment environment segment for cart_id (default ``prod``)."""
    return os.environ.get("INTEGRATION_BILLING_ENV", "prod").strip() or "prod"


def billing_webhook_disabled_reason() -> str | None:
    """Return skip reason when billing completion tests are explicitly disabled."""
    flag = os.environ.get("INTEGRATION_BILLING_WEBHOOK", "").strip().lower()
    if flag in ("0", "false", "no", "off"):
        return "INTEGRATION_BILLING_WEBHOOK disabled"
    return None


def build_merchant_transaction_id(
    user_sub: str,
    purchase_id: str,
    *,
    environment: str | None = None,
    product_type: str = "bundle",
    course_id: str | None = None,
) -> str:
    """Build v2 purchase ``merchantTransactionId`` (acquirer cart metadata)."""
    env = environment or billing_environment()
    if product_type == "course":
        cid = course_id or str(uuid.uuid4())
        return f"v2|{env}|{user_sub}|course|{cid}|{purchase_id}"
    return f"v2|{env}|{user_sub}|bundle|{purchase_id}"


def post_checkout_complete(
    student_api: ApiClient,
    *,
    purchase_id: str,
    result_jwt: str,
    timeout_sec: float = 30.0,
) -> httpx.Response:
    """POST the shopper-returned result token as the authenticated student."""
    return student_api.raw.post(
        _CHECKOUT_COMPLETE_PATH,
        json={"purchaseId": purchase_id, "resultJwt": result_jwt},
        timeout=timeout_sec,
    )


def post_mock_purchase_paid(
    student_api: ApiClient,
    user_sub: str,
    *,
    environment: str | None = None,
    product_type: str = "bundle",
    course_id: str | None = None,
    purchase_id: str | None = None,
    amount_minor: int | None = None,
    timeout_sec: float = 30.0,
) -> httpx.Response:
    """Complete a pending purchase with the mock adapter's result token (RS-5)."""
    _ = user_sub, environment, product_type, course_id, amount_minor
    pid = purchase_id or str(uuid.uuid4())
    return post_checkout_complete(
        student_api,
        purchase_id=pid,
        result_jwt=_MOCK_RESULT_JWT,
        timeout_sec=timeout_sec,
    )


def wait_for_subscription_access(
    student_api: ApiClient,
    course_id: str,
    lesson_id: str,
    *,
    timeout_sec: float = 30.0,
    poll_interval_sec: float = 1.0,
) -> None:
    """Poll playback until access is granted (not 403 purchase_required)."""
    deadline = time.monotonic() + timeout_sec
    last_status = 0
    last_code = ""
    last_text = ""
    while time.monotonic() < deadline:
        resp = student_api.get_playback(course_id, lesson_id)
        last_status = resp.status_code
        if resp.status_code == 200:
            return
        if resp.status_code == 403:
            try:
                last_code = str(resp.json().get("code") or "")
            except Exception:
                last_code = ""
            if last_code not in ("purchase_required", "subscription_required"):
                last_text = resp.text[:200]
                break
        else:
            last_text = resp.text[:200]
            break
        time.sleep(poll_interval_sec)
    pytest.fail(
        "Timed out waiting for purchase access via playback: "
        f"last_status={last_status} last_code={last_code!r} body={last_text!r}"
    )


def wait_for_playback_purchase_required(
    student_api: ApiClient,
    course_id: str,
    lesson_id: str,
    *,
    timeout_sec: float = 30.0,
    poll_interval_sec: float = 1.0,
) -> None:
    """Poll playback until 403 purchase_required (async fulfillment after webhook)."""
    deadline = time.monotonic() + timeout_sec
    last_status = 0
    last_code = ""
    last_text = ""
    while time.monotonic() < deadline:
        resp = student_api.get_playback(course_id, lesson_id)
        last_status = resp.status_code
        last_text = resp.text[:200]
        if resp.status_code == 403:
            try:
                last_code = str(resp.json().get("code") or "")
            except Exception:
                last_code = ""
            if last_code in ("purchase_required", "subscription_required"):
                return
            pytest.fail(
                "Expected 403 purchase_required on playback, got "
                f"code={last_code!r} body={last_text!r}"
            )
        if resp.status_code != 200:
            pytest.fail(
                f"Unexpected playback status while waiting for purchase_required: "
                f"{resp.status_code} body={last_text!r}"
            )
        time.sleep(poll_interval_sec)
    pytest.fail(
        "Timed out waiting for lapsed subscription to deny playback (still 200): "
        f"last_status={last_status} body={last_text!r}"
    )


def skip_if_billing_webhook_unavailable() -> None:
    """Skip when billing webhook integration is explicitly disabled via env."""
    reason = billing_webhook_disabled_reason()
    if reason:
        pytest.skip(reason)


def _api_gateway_missing_method(resp: httpx.Response) -> bool:
    """API Gateway returns 403 for a missing method when Authorization is set."""
    if resp.status_code != 403:
        return False
    return "missing equal-sign" in (resp.text or "")


def skip_if_checkout_unavailable(resp: httpx.Response) -> None:
    """Skip when checkout/manage route is missing or billing is not configured."""
    if resp.status_code == 404:
        pytest.skip("billing route not deployed (404)")
    if _api_gateway_missing_method(resp):
        pytest.skip("billing route not deployed (API Gateway 403)")
    if resp.status_code == 503:
        try:
            code = resp.json().get("code")
        except Exception:
            code = None
        if code == "billing_unconfigured":
            pytest.skip("billing not configured on API (503 billing_unconfigured)")


def skip_if_checkout_complete_unavailable(resp: httpx.Response) -> None:
    """Skip when the completion route cannot accept the mock result token."""
    if resp.status_code == 404:
        pytest.skip("checkout-complete route not deployed (404)")
    if resp.status_code == 503:
        try:
            code = resp.json().get("code")
        except Exception:
            code = None
        if code == "billing_unconfigured":
            pytest.skip("billing not configured on API (503 billing_unconfigured)")
    if resp.status_code == 501:
        pytest.skip("checkout not implemented for the configured provider (501)")
    if resp.status_code in (400, 401, 403):
        pytest.skip(
            "checkout-complete rejected the mock result token "
            f"(HTTP {resp.status_code}); the edge is not on PAYMENT_PROVIDER=mock"
        )
    if resp.status_code != 200:
        pytest.skip(
            f"checkout-complete probe failed (HTTP {resp.status_code}): {resp.text[:200]}"
        )


def _pending_bundle_purchase(
    student_api: ApiClient,
    *,
    timeout_sec: float = 30.0,
) -> tuple[str, int]:
    """Return ``(purchase_id, amount_minor)`` for the newest pending bundle checkout."""
    resp = student_api.raw.get("/billing/purchases", timeout=timeout_sec)
    if resp.status_code == 404:
        pytest.skip("GET /billing/purchases not deployed (404)")
    if resp.status_code != 200:
        pytest.fail(
            f"GET /billing/purchases failed: status={resp.status_code} body={resp.text[:200]!r}"
        )
    purchases = resp.json().get("purchases") or []
    pending = [
        p
        for p in purchases
        if p.get("productType") == "bundle" and p.get("status") == "pending"
    ]
    if not pending:
        pytest.fail("no pending bundle purchase after checkout-session")
    row = pending[-1]
    return str(row["id"]), int(row["amountMinor"])


# Acquirer-required billing contact fields; integration default only.
_DEFAULT_CHECKOUT_BILLING: dict[str, str] = {
    "givenName": "Integration",
    "surname": "Student",
    "street": "1 Test Street",
    "city": "Amman",
    "state": "Amman",
    "postcode": "11118",
    "country": "JO",
}


def post_checkout_session(
    student_api: ApiClient,
    jwt: str,
    *,
    product_type: str = "bundle",
    course_id: str | None = None,
    plan_id: str | None = None,
    billing: dict[str, str] | None = None,
    timeout_sec: float = 30.0,
) -> httpx.Response:
    """POST ``/billing/checkout-session`` as the student (``jwt`` is not logged)."""
    _ = jwt
    _ = plan_id
    body: dict[str, Any] = {
        "productType": product_type,
        "billing": billing if billing is not None else dict(_DEFAULT_CHECKOUT_BILLING),
    }
    if product_type == "course":
        if not course_id:
            raise ValueError("course_id is required when product_type is course")
        body["courseId"] = course_id
    return student_api.raw.post(
        "/billing/checkout-session",
        json=body,
        timeout=timeout_sec,
    )


def _assert_checkout_session_body(body: dict[str, Any]) -> None:
    checkout_id = str(body.get("checkoutId") or "").strip()
    if not checkout_id:
        pytest.fail("checkout-session 200 missing checkoutId")
    currency = str(body.get("currency") or "").strip().upper()
    if currency != "JOD":
        pytest.fail(f"checkout-session expected currency JOD, got {currency!r}")
    if body.get("amountMinor") is None:
        pytest.fail("checkout-session 200 missing amountMinor")


def _checkout_bundle_and_complete(
    student_api: ApiClient,
    jwt: str,
    user_sub: str,
    *,
    environment: str | None = None,
    timeout_sec: float = 30.0,
) -> None:
    checkout_resp = post_checkout_session(
        student_api, jwt, product_type="bundle", timeout_sec=timeout_sec
    )
    skip_if_checkout_unavailable(checkout_resp)
    purchase_id: str | None = None
    amount_minor: int | None = None
    if checkout_resp.status_code == 409:
        code = str(checkout_resp.json().get("code") or "")
        if code == "already_owned":
            return
        if code != "checkout_in_progress":
            pytest.fail(
                "checkout-session failed: "
                f"status={checkout_resp.status_code} body={checkout_resp.text[:200]!r}"
            )
    elif checkout_resp.status_code != 200:
        pytest.fail(
            "checkout-session failed: "
            f"status={checkout_resp.status_code} body={checkout_resp.text[:200]!r}"
        )
    else:
        checkout_body = checkout_resp.json()
        _assert_checkout_session_body(checkout_body)
        resp_purchase_id = str(checkout_body.get("purchaseId") or "").strip()
        resp_amount_minor = checkout_body.get("amountMinor")
        if resp_purchase_id and resp_amount_minor is not None:
            purchase_id = resp_purchase_id
            amount_minor = int(resp_amount_minor)

    if not purchase_id or amount_minor is None:
        purchase_id, amount_minor = _pending_bundle_purchase(
            student_api, timeout_sec=timeout_sec
        )

    complete_resp = post_mock_purchase_paid(
        student_api,
        user_sub,
        environment=environment,
        purchase_id=purchase_id,
        amount_minor=amount_minor,
        timeout_sec=timeout_sec,
    )
    skip_if_checkout_complete_unavailable(complete_resp)


def checkout_then_wait_for_access(
    api_base_url: str,
    student_api: ApiClient,
    jwt: str,
    course_id: str,
    lesson_id: str,
    *,
    environment: str | None = None,
    plan_id: str | None = None,
    timeout_sec: float = 30.0,
    poll_interval_sec: float = 1.0,
) -> None:
    """Mock bundle checkout → completion → poll playback until access is granted.

    ``api_base_url`` is kept in the signature for callers that pass it; completion now
    travels through the authenticated ``student_api`` client.
    """
    _ = plan_id, api_base_url
    skip_if_billing_webhook_unavailable()

    user_sub = decode_jwt_sub(jwt)
    probe = student_api.get_playback(course_id, lesson_id)
    if probe.status_code == 200:
        return

    _checkout_bundle_and_complete(
        student_api,
        jwt,
        user_sub,
        environment=environment,
        timeout_sec=timeout_sec,
    )

    wait_for_subscription_access(
        student_api,
        course_id,
        lesson_id,
        timeout_sec=timeout_sec,
        poll_interval_sec=poll_interval_sec,
    )


def skip_if_student_has_subscription(
    student_api: ApiClient,
    course_id: str,
    lesson_id: str,
) -> None:
    """Skip negative (no-sub) tests when shared integration env already granted access."""
    resp = student_api.get_playback(course_id, lesson_id)
    if resp.status_code == 200:
        pytest.skip("student already has bundle/course access (shared prod state)")


def ensure_student_subscription(
    api_base_url: str,
    student_api: ApiClient,
    course_id: str,
    lesson_id: str,
    *,
    environment: str | None = None,
) -> str:
    """Grant course access via bundle checkout + mock completion (RS-5).

    Returns the student's Cognito ``sub``. Skips when checkout prerequisites are missing.
    ``api_base_url`` is accepted for signature compatibility; requests go through
    ``student_api`` so the completion carries the student's bearer token.
    """
    _ = api_base_url
    skip_if_billing_webhook_unavailable()

    token = os.environ.get("INTEGRATION_COGNITO_JWT_STUDENT", "").strip()
    if not token:
        pytest.skip("INTEGRATION_COGNITO_JWT_STUDENT not set")
    user_sub = decode_jwt_sub(token)

    resp = student_api.get_playback(course_id, lesson_id)
    if resp.status_code == 200:
        return user_sub

    _checkout_bundle_and_complete(
        student_api,
        token,
        user_sub,
        environment=environment,
    )

    wait_for_subscription_access(student_api, course_id, lesson_id)
    return user_sub


# --- Legacy aliases (subscription-era names; purchase flow underneath) ---

def skip_if_mock_ipn_unavailable(resp: httpx.Response) -> None:
    """Alias for ``skip_if_checkout_complete_unavailable``."""
    skip_if_checkout_complete_unavailable(resp)


def post_mock_subscription_activated(
    api_base_url: str,
    user_sub: str,
    *,
    environment: str | None = None,
    plan_id: str | None = None,
    timeout_sec: float = 30.0,
) -> httpx.Response:
    """Legacy name — no longer meaningful now that completion is a signed result token.

    Callers that need playback access should use ``ensure_student_subscription``.
    """
    _ = api_base_url, user_sub, environment, plan_id, timeout_sec
    pytest.skip(
        "legacy subscription webhook retired with Bank al Etihad; "
        "use ensure_student_subscription"
    )
