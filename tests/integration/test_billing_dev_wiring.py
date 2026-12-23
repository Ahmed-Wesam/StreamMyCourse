"""Dev-stage billing: Bank al Etihad checkout routes wired end to end.

These assert the *dev* environment mirrors prod for billing: its own
``StreamMyCourse-Payments-dev`` stack supplies the billing edge, the API stage
exposes the checkout routes behind the Cognito authorizer, and the schema carries
the per-checkout binding columns that make result-token verification possible.

Run against dev by pointing the usual integration env at the dev stack, e.g.::

    INTEGRATION_API_BASE_URL=https://<dev-api-id>.execute-api.eu-west-1.amazonaws.com/dev \\
    INTEGRATION_BILLING_ENV=dev \\
    ./scripts/run-local-integration-tests.sh tests/integration/test_billing_dev_wiring.py -q

Nothing here completes a payment: completion needs a signed result token from the
acquirer, so these are structural/wiring assertions plus the negative paths that
must hold whether or not the provider is live.
"""

from __future__ import annotations

import os

import httpx
import pytest

from helpers.api import ApiClient
from helpers.billing_access import (
    post_checkout_session,
    skip_if_checkout_unavailable,
    _DEFAULT_CHECKOUT_BILLING,
)

# Route the edge serves; its presence is what proves the billing edge is wired in.
_CHECKOUT_SESSION = "/billing/checkout-session"
_CHECKOUT_COMPLETE = "/billing/checkout-complete"
_CHECKOUT_STATUS = "/billing/checkout-status"

_BILLING_ROUTES = (_CHECKOUT_SESSION, _CHECKOUT_COMPLETE, _CHECKOUT_STATUS)


def _is_missing_route(resp: httpx.Response) -> bool:
    """True when API Gateway reports the method/resource does not exist.

    A deployed route behind the Cognito authorizer answers 403 with an *empty* body
    when called without a token — indistinguishable from a missing route by status
    alone, so this is only a weak signal. ``test_billing_route_is_deployed`` uses the
    authoritative API Gateway resource listing instead.
    """
    if resp.status_code == 404:
        return True
    if resp.status_code == 403 and "missing equal-sign" in (resp.text or ""):
        return True
    return False


def _deployed_billing_paths(api_base_url: str) -> set[str]:
    """Return the deployed ``/billing*`` resource paths for this stage.

    Authoritative check: reads API Gateway itself rather than inferring from HTTP
    status codes. Requires AWS credentials with ``apigateway:GetResources``.
    """
    rest_api_id = _rest_api_id_from_url(api_base_url)
    if not rest_api_id:
        pytest.skip(f"cannot derive REST API id from {api_base_url!r}")
    region = os.environ.get("INTEGRATION_AWS_REGION", "eu-west-1").strip() or "eu-west-1"
    try:
        import boto3

        client = boto3.client("apigateway", region_name=region)
        items = client.get_resources(restApiId=rest_api_id, limit=500).get("items") or []
    except Exception as exc:  # noqa: BLE001 - absence of creds is a skip, not a failure
        pytest.skip(f"cannot list API Gateway resources ({type(exc).__name__})")
    return {str(item.get("path") or "") for item in items}


def _rest_api_id_from_url(api_base_url: str) -> str:
    """Extract the REST API id from an ``execute-api`` URL (empty when not one)."""
    host = (api_base_url or "").split("//")[-1].split("/")[0]
    if ".execute-api." not in host:
        return ""
    return host.split(".")[0]


def _is_unauthorized(resp: httpx.Response) -> bool:
    """Deployed route behind the Cognito authorizer, called without a token."""
    if resp.status_code in (401, 403):
        return not _is_missing_route(resp)
    return False


def test_billing_routes_are_deployed_in_api_gateway(api_base_url: str) -> None:
    """Every billing checkout route must exist as an API Gateway resource.

    This is the authoritative wiring assertion: the API stage only gains these
    resources when the billing edge Lambda ARN is supplied (``HasBillingEdgeLambdaArn``).
    A missing resource means dev is not mirroring prod for billing.
    """
    deployed = _deployed_billing_paths(api_base_url)
    missing = [p for p in _BILLING_ROUTES if p not in deployed]
    assert not missing, (
        f"billing routes missing from the deployed API: {missing}. "
        f"Deployed /billing paths: {sorted(p for p in deployed if 'billing' in p)}. "
        "Deploy StreamMyCourse-Payments-{env} and pass BillingEdgeLambdaArn into the "
        "API stack, then re-deploy the API stage."
    )


@pytest.mark.parametrize("path", _BILLING_ROUTES)
def test_billing_route_requires_authentication(api_base_url: str, path: str) -> None:
    """Billing routes are Cognito-protected: an anonymous call must not be served."""
    with httpx.Client(base_url=api_base_url, timeout=30.0) as client:
        resp = client.post(path, json={})
    if _is_missing_route(resp):
        pytest.skip(f"{path} not deployed in this environment")
    assert _is_unauthorized(resp), (
        f"{path} answered HTTP {resp.status_code} without a token; expected 401/403. "
        f"body={resp.text[:200]!r}"
    )


def test_billing_environment_is_dev_when_targeting_dev(api_base_url: str) -> None:
    """Guard rail: a dev API URL must not be paired with the prod billing environment.

    Fulfillment writes ``purchases.environment`` from this value, so a mismatch would
    record dev payments as prod.
    """
    billing_env = os.environ.get("INTEGRATION_BILLING_ENV", "prod").strip().lower()
    host = (api_base_url or "").lower()
    looks_like_dev = "-dev" in host or host.endswith("/dev") or "/dev/" in host
    if looks_like_dev:
        assert billing_env == "dev", (
            "INTEGRATION_API_BASE_URL looks like the dev stage but "
            f"INTEGRATION_BILLING_ENV={billing_env!r}; set INTEGRATION_BILLING_ENV=dev"
        )


def test_checkout_complete_rejects_missing_fields(
    student_api: ApiClient,
) -> None:
    """The completion route validates its body before touching the provider."""
    resp = student_api.raw.post(_CHECKOUT_COMPLETE, json={}, timeout=30.0)
    skip_if_checkout_unavailable(resp)
    assert resp.status_code == 400, (
        "checkout-complete with an empty body must be a 400 invalid_request, "
        f"got {resp.status_code}: {resp.text[:200]!r}"
    )
    try:
        code = str(resp.json().get("code") or "")
    except Exception:  # pragma: no cover - defensive
        code = ""
    assert code == "invalid_request", f"expected code=invalid_request, got {code!r}"


def test_checkout_complete_rejects_forged_result_token(
    student_api: ApiClient,
) -> None:
    """A forged result token must be rejected, never fulfilled.

    This is the trust boundary: the route must answer 400 ``invalid_result_token``
    for a token that is not signed by the checkout's one-time key. A 200 here would
    mean free access.
    """
    checkout = post_checkout_session(
        student_api,
        os.environ.get("INTEGRATION_COGNITO_JWT_STUDENT", ""),
        product_type="bundle",
        billing=dict(_DEFAULT_CHECKOUT_BILLING),
    )
    skip_if_checkout_unavailable(checkout)
    if checkout.status_code == 409:
        pytest.skip(f"checkout not startable in this environment: {checkout.text[:120]!r}")
    if checkout.status_code != 200:
        pytest.skip(f"checkout-session unavailable: {checkout.status_code}")

    body = checkout.json()
    purchase_id = str(body.get("purchaseId") or "").strip()
    if not purchase_id:
        pytest.skip("checkout-session returned no purchaseId")

    forged = "eyJhbGciOiJSUzI1NiJ9.eyJzdGF0dXMiOiJBVVRIT1JJWkVEIn0.forged-signature"
    resp = student_api.raw.post(
        _CHECKOUT_COMPLETE,
        json={"purchaseId": purchase_id, "resultJwt": forged},
        timeout=30.0,
    )
    skip_if_checkout_unavailable(resp)
    if resp.status_code == 503:
        pytest.skip("billing not configured (503)")
    assert resp.status_code == 400, (
        "a forged result token must be rejected with 400, "
        f"got {resp.status_code}: {resp.text[:200]!r}"
    )
    try:
        code = str(resp.json().get("code") or "")
    except Exception:  # pragma: no cover - defensive
        code = ""
    assert code == "invalid_result_token", f"expected invalid_result_token, got {code!r}"

    # The purchase must remain pending: a rejected token must not consume the binding.
    status_resp = student_api.raw.post(
        _CHECKOUT_STATUS, json={"purchaseId": purchase_id}, timeout=30.0
    )
    if status_resp.status_code == 200:
        status = str(status_resp.json().get("status") or "").lower()
        assert status != "paid", "forged token must never mark the purchase paid"
