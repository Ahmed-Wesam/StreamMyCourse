"""Billing edge Lambda — checkout session, checkout status, and checkout completion."""

from __future__ import annotations

import _vendor_bootstrap  # noqa: F401  # prepends Lambda vendored wheels to sys.path

import base64
import hashlib
import json
import logging
from typing import Any, Dict

from catalog_invoke import (
    CatalogInvokeError,
    invoke_billing_checkout,
    invoke_billing_checkout_rollback,
    invoke_billing_checkout_status,
    invoke_checkout_binding_consume,
    invoke_checkout_binding_load,
    invoke_checkout_binding_persist,
    invoke_checkout_purchase_settle,
)
from cors import pick_origin
from domain.checkout_billing import parse_checkout_billing
from domain.events import BillingDomainEvent
from edge_config import BillingEdgeConfig, get_payment_provider, load_billing_edge_config
from providers.bank_al_etihad_adapter import (
    InvalidResultTokenError,
    describe_unverified_token,
)
from providers.port import (
    BillingUnconfiguredError,
    CheckoutCompletion,
    CheckoutProduct,
    PaymentProviderPort,
)
from queue_shim import EnqueueError, enqueue_domain_events

logger = logging.getLogger(__name__)

_load_config = load_billing_edge_config
_get_payment_provider = get_payment_provider
_invoke_billing_checkout = invoke_billing_checkout
_invoke_billing_checkout_rollback = invoke_billing_checkout_rollback
_invoke_billing_checkout_status = invoke_billing_checkout_status
_invoke_checkout_binding_persist = invoke_checkout_binding_persist
_invoke_checkout_binding_load = invoke_checkout_binding_load
_invoke_checkout_binding_consume = invoke_checkout_binding_consume
_invoke_checkout_purchase_settle = invoke_checkout_purchase_settle
_enqueue_domain_events = enqueue_domain_events

_PROVIDER_NAME = "bank_al_etihad"

_MANAGE_CONFLICT_MESSAGES: Dict[str, str] = {
    "already_owned": "You already own this course or bundle",
    "not_found": "Purchase not found or not authorized",
    "amount_mismatch": "Payment amount does not match the pending purchase",
}

_BILLING_MANAGE_POST_PATHS = frozenset(
    {
        "/billing/checkout-session",
        "/billing/checkout-status",
        "/billing/checkout-complete",
    }
)

_BILLING_MANAGE_OPTIONS_PATHS = frozenset(
    {
        "/billing/checkout-session",
        "/billing/checkout-status",
        "/billing/checkout-complete",
    }
)

_CSP_API = "default-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"


def _request_origin(event: Dict[str, Any]) -> str:
    headers = event.get("headers") or {}
    if isinstance(headers, dict):
        return _header_lookup(headers, "Origin")
    return ""


def _json_response(
    status_code: int,
    body: Dict[str, Any],
    *,
    cors_origin: str | None = None,
) -> Dict[str, Any]:
    headers: Dict[str, str] = {
        "content-type": "application/json",
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Content-Security-Policy": _CSP_API,
        "Cache-Control": "no-store",
    }
    if cors_origin:
        headers["Access-Control-Allow-Origin"] = cors_origin
        headers["Access-Control-Allow-Methods"] = "POST,OPTIONS"
        headers["Access-Control-Allow-Headers"] = "Content-Type,Authorization"
        if cors_origin.startswith("https://"):
            headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return {
        "statusCode": status_code,
        "headers": headers,
        "body": json.dumps(body),
    }


def _error_response(
    status_code: int,
    code: str,
    message: str,
    *,
    cors_origin: str | None = None,
) -> Dict[str, Any]:
    return _json_response(status_code, {"code": code, "message": message}, cors_origin=cors_origin)


def _cors_origin_for_manage(event: Dict[str, Any], cfg: BillingEdgeConfig) -> str | None:
    return pick_origin(list(cfg.allowed_origins), _request_origin(event) or None)


def _manage_conflict_response(
    error_code: str,
    *,
    cors_origin: str | None = None,
) -> Dict[str, Any]:
    message = _MANAGE_CONFLICT_MESSAGES.get(
        error_code,
        "Checkout cannot proceed in the current state",
    )
    return _error_response(409, error_code, message, cors_origin=cors_origin)


def _options_response(event: Dict[str, Any], cfg: BillingEdgeConfig) -> Dict[str, Any]:
    cors_origin = _cors_origin_for_manage(event, cfg)
    response_headers: Dict[str, str] = {
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Content-Security-Policy": _CSP_API,
    }
    if cors_origin:
        response_headers["Access-Control-Allow-Origin"] = cors_origin
        response_headers["Access-Control-Allow-Methods"] = "POST,OPTIONS"
        response_headers["Access-Control-Allow-Headers"] = "Content-Type,Authorization"
        if cors_origin.startswith("https://"):
            response_headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return {
        "statusCode": 204,
        "headers": response_headers,
        "body": "",
    }


def _apigw_routing_path(event: Dict[str, Any]) -> str:
    rc = event.get("requestContext") or {}
    resource_path = rc.get("resourcePath")
    if isinstance(resource_path, str) and resource_path.startswith("/"):
        return resource_path
    path = event.get("path")
    if isinstance(path, str) and path.startswith("/"):
        return path
    raw = event.get("rawPath")
    if isinstance(raw, str) and raw.startswith("/"):
        return raw
    return "/"


def _header_lookup(headers: Dict[str, Any], name: str) -> str:
    if not isinstance(headers, dict):
        return ""
    target = name.lower()
    for key, value in headers.items():
        if isinstance(key, str) and key.lower() == target and value is not None:
            return str(value).strip()
    return ""


def _raw_body_bytes(event: Dict[str, Any]) -> bytes:
    body = event.get("body")
    if body is None:
        return b""
    if not isinstance(body, str):
        return b""
    if event.get("isBase64Encoded"):
        return base64.b64decode(body)
    return body.encode("utf-8")


def _claims_email(event: Dict[str, Any]) -> str:
    rc = event.get("requestContext") or {}
    authorizer = rc.get("authorizer") if isinstance(rc, dict) else {}
    if not isinstance(authorizer, dict):
        return ""
    claims = authorizer.get("claims")
    if isinstance(claims, dict):
        return str(claims.get("email") or "").strip()
    if isinstance(claims, str) and claims.strip():
        try:
            parsed = json.loads(claims)
            if isinstance(parsed, dict):
                return str(parsed.get("email") or "").strip()
        except json.JSONDecodeError:
            pass
    return ""


def _claims_sub(event: Dict[str, Any]) -> str:
    rc = event.get("requestContext") or {}
    authorizer = rc.get("authorizer") if isinstance(rc, dict) else {}
    if not isinstance(authorizer, dict):
        return ""
    claims = authorizer.get("claims")
    if isinstance(claims, dict):
        return str(claims.get("sub") or "").strip()
    if isinstance(claims, str) and claims.strip():
        try:
            parsed = json.loads(claims)
            if isinstance(parsed, dict):
                return str(parsed.get("sub") or "").strip()
        except json.JSONDecodeError:
            pass
    return str(authorizer.get("sub") or "").strip()


def _request_id(event: Dict[str, Any]) -> str:
    rc = event.get("requestContext") or {}
    if isinstance(rc, dict):
        rid = rc.get("requestId")
        if rid:
            return str(rid)
    return ""


def _checkout_id_prefix(checkout_id: str) -> str:
    normalized = (checkout_id or "").strip()
    if len(normalized) <= 16:
        return normalized
    return f"{normalized[:16]}…"


def _parse_checkout_product(
    product_payload: Any,
    *,
    product_type: str,
) -> tuple[CheckoutProduct, str, str | None] | None:
    if not isinstance(product_payload, dict):
        return None
    normalized_type = (product_type or "").strip().lower()
    if normalized_type not in ("course", "bundle"):
        return None
    amount_raw = product_payload.get("amount_minor")
    currency = str(product_payload.get("currency") or "").strip().upper()
    purchase_id = str(
        product_payload.get("purchase_id") or product_payload.get("purchaseId") or ""
    ).strip()
    course_id_raw = product_payload.get("course_id") or product_payload.get("courseId")
    course_id = str(course_id_raw).strip() if course_id_raw is not None else None
    if amount_raw is None or currency != "JOD" or not purchase_id:
        return None
    try:
        amount_minor = int(amount_raw)
    except (TypeError, ValueError):
        return None
    if amount_minor <= 0:
        return None
    description = normalized_type
    if normalized_type == "course" and course_id:
        description = f"course:{course_id}"
    return (
        CheckoutProduct(
            amount_minor=amount_minor,
            currency=currency,
            description=description,
        ),
        purchase_id,
        course_id if normalized_type == "course" else None,
    )


def _parse_checkout_request(
    raw: bytes,
) -> tuple[str, str | None, Any] | None:
    if not raw:
        return None
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    product_type = str(payload.get("productType") or payload.get("product_type") or "").strip().lower()
    if product_type not in ("course", "bundle"):
        return None
    course_id: str | None = None
    if product_type == "course":
        course_id = str(payload.get("courseId") or payload.get("course_id") or "").strip()
        if not course_id:
            return None
    try:
        billing = parse_checkout_billing(payload.get("billing"))
    except ValueError as exc:
        return ("__billing_error__", str(exc), None)
    return product_type, course_id, billing


def _parse_checkout_status_purchase_id(raw: bytes) -> str | None:
    """Return purchaseId when present; None when purchaseId is missing (incl. checkoutId-only)."""
    if not raw:
        return None
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    purchase_id = str(payload.get("purchaseId") or payload.get("purchase_id") or "").strip()
    if purchase_id:
        return purchase_id
    return None


def _handle_checkout(
    event: Dict[str, Any],
    provider: PaymentProviderPort,
    cfg: BillingEdgeConfig,
) -> Dict[str, Any]:
    cors = _cors_origin_for_manage(event, cfg)
    user_sub = _claims_sub(event)
    if not user_sub:
        return _error_response(401, "unauthorized", "Missing authenticated user", cors_origin=cors)

    raw = _raw_body_bytes(event)
    parsed_request = _parse_checkout_request(raw)
    if parsed_request is None:
        if raw:
            try:
                json.loads(raw.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                return _error_response(400, "invalid_request", "Invalid JSON body", cors_origin=cors)
        return _error_response(
            400,
            "invalid_request",
            "productType is required (course or bundle); courseId required for course",
            cors_origin=cors,
        )

    product_type, course_id, billing = parsed_request
    if product_type == "__billing_error__":
        return _error_response(400, "invalid_request", str(course_id or "Invalid billing"), cors_origin=cors)

    customer_email = _claims_email(event)
    if not customer_email:
        return _error_response(
            400,
            "invalid_request",
            "Authenticated user email is required for checkout",
            cors_origin=cors,
        )

    catalog_arn = str(cfg.catalog_lambda_arn or "").strip()
    if not catalog_arn:
        return _error_response(503, "billing_unconfigured", "Billing is not configured", cors_origin=cors)

    if not (cfg.billing_shopper_result_url or "").strip():
        return _error_response(503, "billing_unconfigured", "Billing is not configured", cors_origin=cors)

    try:
        precheck = _invoke_billing_checkout(
            user_sub=user_sub,
            product_type=product_type,
            course_id=course_id,
            catalog_lambda_arn=catalog_arn,
        )
    except CatalogInvokeError as exc:
        # A catalog-side failure (e.g. a foreign-key violation because the user row is
        # missing) is not "billing unconfigured"; log it so the real cause is visible.
        logger.error(
            "checkout_session_catalog_failed requestId=%s user_sub=%s reason=%s",
            _request_id(event),
            user_sub,
            str(exc) or type(exc).__name__,
        )
        return _error_response(503, "billing_unconfigured", "Billing is not configured", cors_origin=cors)

    block_reason = precheck.get("blockReason")
    if block_reason == "already_owned":
        logger.info(
            "checkout_session_blocked requestId=%s block_reason=already_owned product_type=%s",
            _request_id(event),
            product_type,
        )
        return _manage_conflict_response("already_owned", cors_origin=cors)

    parsed_product = _parse_checkout_product(
        precheck.get("product"),
        product_type=product_type,
    )
    if parsed_product is None:
        _invoke_billing_checkout_rollback(
            user_sub=user_sub,
            product_type=product_type,
            course_id=course_id,
            catalog_lambda_arn=catalog_arn,
        )
        return _error_response(503, "billing_unconfigured", "Billing is not configured", cors_origin=cors)

    checkout_product, purchase_id, product_course_id = parsed_product
    sale_course_id = course_id or product_course_id

    try:
        session = provider.create_checkout(
            user_sub=user_sub,
            purchase_id=purchase_id,
            product_type=product_type,
            course_id=sale_course_id,
            product=checkout_product,
            customer_email=customer_email,
            billing=billing,
        )
    except BillingUnconfiguredError as exc:
        # Log the reason: without it every provider-side failure (bad credentials,
        # acquirer 4xx, unreadable capture context) looks identical to a genuine
        # misconfiguration, and the caller only ever sees 503 billing_unconfigured.
        logger.error(
            "checkout_session_unconfigured requestId=%s purchase_id=%s reason=%s",
            _request_id(event),
            purchase_id,
            str(exc) or type(exc).__name__,
        )
        _invoke_billing_checkout_rollback(
            user_sub=user_sub,
            product_type=product_type,
            course_id=course_id,
            catalog_lambda_arn=catalog_arn,
        )
        return _error_response(503, "billing_unconfigured", "Billing is not configured", cors_origin=cors)
    except NotImplementedError:
        _invoke_billing_checkout_rollback(
            user_sub=user_sub,
            product_type=product_type,
            course_id=course_id,
            catalog_lambda_arn=catalog_arn,
        )
        return _error_response(501, "not_implemented", "Checkout is not implemented yet", cors_origin=cors)

    # Without the per-checkout JWK a later result token could never be verified,
    # so a session that carries no key is unusable: roll the reservation back
    # instead of handing the student a checkout we cannot complete.
    if not session.checkout_jwk:
        logger.error(
            "checkout_session_missing_jwk requestId=%s purchase_id=%s checkout_id_prefix=%s",
            _request_id(event),
            purchase_id,
            _checkout_id_prefix(session.checkout_id),
        )
        _invoke_billing_checkout_rollback(
            user_sub=user_sub,
            product_type=product_type,
            course_id=course_id,
            catalog_lambda_arn=catalog_arn,
        )
        return _error_response(503, "billing_unconfigured", "Billing is not configured", cors_origin=cors)

    try:
        persisted = _invoke_checkout_binding_persist(
            user_sub=user_sub,
            purchase_id=purchase_id,
            checkout_jwk=session.checkout_jwk,
            checkout_jti=session.checkout_jti,
            catalog_lambda_arn=catalog_arn,
        )
    except CatalogInvokeError:
        # ``persist`` raises ValueError catalog-side when the purchase is not the
        # caller's; treat any failure as "do not proceed" and release the row.
        logger.error(
            "checkout_binding_persist_failed requestId=%s purchase_id=%s checkout_id_prefix=%s",
            _request_id(event),
            purchase_id,
            _checkout_id_prefix(session.checkout_id),
        )
        _invoke_billing_checkout_rollback(
            user_sub=user_sub,
            product_type=product_type,
            course_id=course_id,
            catalog_lambda_arn=catalog_arn,
        )
        return _error_response(503, "billing_unconfigured", "Billing is not configured", cors_origin=cors)

    # Each ``checkout-session`` appends a binding, so two open tabs keep two
    # verifiable forms. The id is an opaque row id (not key material) and is the
    # only way an operator can tie a stored binding to this log line.
    binding_id = str(persisted.get("bindingId") or "").strip()

    logger.info(
        "checkout_session_created requestId=%s purchase_id=%s checkout_id_prefix=%s "
        "product_type=%s amount_minor=%s currency=%s checkout_jti=%s binding_id=%s",
        _request_id(event),
        purchase_id,
        _checkout_id_prefix(session.checkout_id),
        product_type,
        checkout_product.amount_minor,
        checkout_product.currency,
        session.checkout_jti,
        binding_id or None,
    )

    return _json_response(
        200,
        {
            "checkoutId": session.checkout_id,
            "integrity": session.integrity,
            "sdkUrl": session.sdk_url,
            "shopperResultUrl": cfg.billing_shopper_result_url,
            "purchaseId": purchase_id,
            "amountMinor": checkout_product.amount_minor,
            "currency": checkout_product.currency,
        },
        cors_origin=cors,
    )


def _handle_checkout_status(
    event: Dict[str, Any],
    _provider: PaymentProviderPort,
    cfg: BillingEdgeConfig,
) -> Dict[str, Any]:
    cors = _cors_origin_for_manage(event, cfg)
    user_sub = _claims_sub(event)
    if not user_sub:
        return _error_response(401, "unauthorized", "Missing authenticated user", cors_origin=cors)

    raw = _raw_body_bytes(event)
    purchase_id = _parse_checkout_status_purchase_id(raw)
    if not purchase_id:
        return _error_response(
            400,
            "invalid_request",
            "purchaseId is required",
            cors_origin=cors,
        )

    catalog_arn = str(cfg.catalog_lambda_arn or "").strip()
    if not catalog_arn:
        return _error_response(503, "billing_unconfigured", "Billing is not configured", cors_origin=cors)

    try:
        result = _invoke_billing_checkout_status(
            user_sub=user_sub,
            purchase_id=purchase_id,
            amount_minor=None,
            currency=None,
            catalog_lambda_arn=catalog_arn,
        )
    except CatalogInvokeError:
        return _error_response(503, "billing_unconfigured", "Billing is not configured", cors_origin=cors)

    block = result.get("blockReason")
    if block == "not_found":
        return _error_response(
            404,
            "not_found",
            _MANAGE_CONFLICT_MESSAGES["not_found"],
            cors_origin=cors,
        )
    if block in _MANAGE_CONFLICT_MESSAGES:
        return _manage_conflict_response(str(block), cors_origin=cors)
    if block:
        return _error_response(403, "forbidden", "Purchase not authorized", cors_origin=cors)

    status = result.get("status")
    if not isinstance(status, str) or not status.strip():
        return _error_response(503, "billing_unconfigured", "Billing is not configured", cors_origin=cors)

    logger.info(
        "checkout_status_catalog requestId=%s purchase_id=%s status=%s",
        _request_id(event),
        purchase_id,
        status,
    )
    return _json_response(200, {"status": status.strip()}, cors_origin=cors)


def _parse_checkout_complete_request(raw: bytes) -> tuple[str, str] | None:
    """Return ``(purchase_id, result_jwt)``; ``None`` when either is missing."""
    if not raw:
        return None
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    purchase_id = str(payload.get("purchaseId") or payload.get("purchase_id") or "").strip()
    result_jwt = str(payload.get("resultJwt") or payload.get("result_jwt") or "").strip()
    if not purchase_id or not result_jwt:
        return None
    return purchase_id, result_jwt


def _payload_digest(result_jwt: str) -> str:
    """Hash the result token so the queued event carries no reusable credential."""
    return hashlib.sha256(result_jwt.encode("utf-8")).hexdigest()


def _completion_event(
    *,
    completion: CheckoutCompletion,
    purchase_id: str,
    user_sub: str,
    result_jwt: str,
    environment: str,
) -> BillingDomainEvent:
    status = "paid" if completion.status == "paid" else "failed"
    tran_ref = completion.provider_tran_ref
    # Stable idempotency key for the fulfillment worker: a replayed callback for
    # the same transaction collapses; without a tran ref the purchase is the key.
    id_subject = tran_ref or purchase_id
    provider_event_id = f"{_PROVIDER_NAME}:{id_subject}:{status}"
    return BillingDomainEvent(
        event_type=f"purchase.{status}",
        provider=_PROVIDER_NAME,
        provider_event_id=provider_event_id,
        environment=environment,
        user_sub=user_sub,
        plan_id="",
        payload_digest=_payload_digest(result_jwt),
        purchase_id=purchase_id,
        amount_minor=completion.amount_minor,
        currency=completion.currency,
        provider_tran_ref=tran_ref,
    )


def _binding_candidates(raw: Any) -> list[tuple[str, dict]]:
    """Normalize the catalog ``bindings`` payload into ``(binding_id, jwk)`` pairs.

    Anything malformed is dropped rather than handed to the provider: a candidate
    without an id could not be consumed, and a candidate without a key can verify
    nothing.
    """
    if not isinstance(raw, list):
        return []
    candidates: list[tuple[str, dict]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        binding_id = str(item.get("bindingId") or "").strip()
        jwk = item.get("checkoutJwk")
        if binding_id and isinstance(jwk, dict) and jwk:
            candidates.append((binding_id, jwk))
    return candidates


def _verify_against_bindings(
    provider: PaymentProviderPort,
    *,
    candidates: list[tuple[str, dict]],
    result_jwt: str,
    expected_amount_minor: int,
    expected_currency: str,
    purchase_id: str,
    request_id: str,
    cors_origin: str | None,
) -> tuple[str, CheckoutCompletion] | dict[str, Any]:
    """Try each binding newest-first; return the first match or an error response.

    The SPA cannot name a binding, so selection is server-side. Two rules keep that
    safe and bounded:

    * **No oracle.** A token that verifies against no candidate produces exactly the
      same ``400 invalid_result_token`` as a single-binding mismatch — never a
      different code, message, or attempt count.
    * **Bounded work.** Only the candidates catalog returned are tried (it caps
      stored bindings at three), and the loop stops at the first success, so a
      request can never cost more than three signature verifications.

    Returns ``(binding_id, completion)`` on success, or a ready-made error response
    when the provider itself is unusable (``503`` / ``501``).
    """
    last_reason = ""
    for binding_id, checkout_jwk in candidates:
        try:
            completion = provider.complete_checkout(
                result_jwt=result_jwt,
                checkout_jwk=checkout_jwk,
                expected_amount_minor=expected_amount_minor,
                expected_currency=expected_currency,
            )
        except InvalidResultTokenError as exc:
            last_reason = str(exc) or type(exc).__name__
            continue
        except BillingUnconfiguredError:
            return _error_response(
                503, "billing_unconfigured", "Billing is not configured", cors_origin=cors_origin
            )
        except NotImplementedError:
            return _error_response(
                501, "not_implemented", "Checkout is not implemented yet", cors_origin=cors_origin
            )
        return binding_id, completion

    # One message for every rejection: signature, expiry, issuer, amount, and currency
    # all look identical to the caller so the token leaks nothing. The server log keeps
    # the reason plus the token's non-secret claims so a real decline can be diagnosed
    # without echoing the token.
    logger.warning(
        "checkout_complete_invalid_token requestId=%s purchase_id=%s reason=%s "
        "bindings_tried=%s claims=%s",
        request_id,
        purchase_id,
        last_reason or "no_binding",
        len(candidates),
        describe_unverified_token(result_jwt),
    )
    return _error_response(
        400,
        "invalid_result_token",
        "The payment result could not be verified",
        cors_origin=cors_origin,
    )


def _settle_enqueue_and_consume(
    *,
    user_sub: str,
    purchase_id: str,
    binding_id: str,
    catalog_lambda_arn: str,
    domain_event: BillingDomainEvent,
    queue_url: str,
    request_id: str,
    cors_origin: str | None,
) -> Dict[str, Any] | None:
    """Run the post-verification steps in the only safe order: settle → enqueue → consume.

    Each position is load-bearing, so this helper exists to make the order explicit and
    keep it from drifting:

    * **settle first.** It is the "this purchase settled once" guard that produces
      ``409 already_completed``. Enqueueing before it would let two concurrent tabs both
      enqueue a fulfillment event before the guard flips.
    * **enqueue second, consume last.** A failed SQS send then leaves the binding
      unconsumed, so the shopper's browser retry re-verifies and finishes the job. The
      reverse failure is safe too: if the enqueue succeeds and the consume claim is lost,
      the retry enqueues the *same* ``provider_event_id`` and the fulfillment worker
      collapses it via ``UNIQUE (provider, provider_event_id)``.

    Returns a ready-made error response, or ``None`` when the sequence completed and the
    caller should answer ``200``.
    """
    try:
        settled = _invoke_checkout_purchase_settle(
            user_sub=user_sub,
            purchase_id=purchase_id,
            catalog_lambda_arn=catalog_lambda_arn,
        )
    except CatalogInvokeError:
        return _error_response(503, "billing_unconfigured", "Billing is not configured", cors_origin=cors_origin)

    if settled.get("settled") is not True:
        # Another callback for this purchase already settled it (possibly on the other
        # tab's binding). One purchase, one fulfillment event.
        logger.info(
            "checkout_complete_already_settled requestId=%s purchase_id=%s binding_id=%s",
            request_id,
            purchase_id,
            binding_id,
        )
        return _error_response(
            409,
            "already_completed",
            "This checkout was already completed",
            cors_origin=cors_origin,
        )

    try:
        _enqueue_domain_events([domain_event], queue_url=queue_url)
    except EnqueueError:
        # The binding is deliberately still unconsumed, so the shopper's retry works:
        # this is recoverable by the browser, not only by an operator from the logs.
        logger.error(
            "checkout_complete_enqueue_failed requestId=%s purchase_id=%s event_type=%s "
            "provider_event_id=%s",
            request_id,
            purchase_id,
            domain_event.event_type,
            domain_event.provider_event_id,
        )
        return _error_response(
            500,
            "enqueue_failed",
            "Payment was verified but fulfillment could not be scheduled",
            cors_origin=cors_origin,
        )

    try:
        claimed = _invoke_checkout_binding_consume(
            user_sub=user_sub,
            purchase_id=purchase_id,
            binding_id=binding_id,
            catalog_lambda_arn=catalog_lambda_arn,
        )
    except CatalogInvokeError:
        return _error_response(503, "billing_unconfigured", "Billing is not configured", cors_origin=cors_origin)

    if claimed.get("consumed") is not True:
        # The purchase is settled and the event is enqueued; only this binding was already
        # redeemed. The event we just enqueued carries the same ``provider_event_id`` as
        # the winner's, so the worker records it once and grants once.
        logger.info(
            "checkout_complete_lost_race requestId=%s purchase_id=%s binding_id=%s",
            request_id,
            purchase_id,
            binding_id,
        )
        return _error_response(
            409,
            "already_completed",
            "This checkout was already completed",
            cors_origin=cors_origin,
        )

    return None


def _handle_checkout_complete(
    event: Dict[str, Any],
    provider: PaymentProviderPort,
    cfg: BillingEdgeConfig,
) -> Dict[str, Any]:
    """Verify the shopper-returned result JWT and enqueue the purchase outcome.

    Order is load → verify → settle → enqueue → consume. Verification happens before
    anything is consumed so a forged or stale token cannot burn a legitimate checkout;
    settle then flips the purchase-level guard before the enqueue so a replayed callback
    can never produce a second fulfillment event; the enqueue runs before the consume so a
    failed SQS send leaves the binding unconsumed and the browser retry can finish the job
    (see ``_settle_enqueue_and_consume`` for why each step sits where it does).

    The SPA sends only ``purchaseId`` + ``resultJwt``, so the binding is resolved
    **server-side**: every unconsumed binding for this purchase is tried newest-first and
    the first one that verifies wins. That is what makes two open tabs work — each form
    has its own key, and paying on either settles the purchase. The number of attempts is
    bounded (catalog caps stored bindings at three), so this cannot be used to amplify
    signature work per request.
    """
    cors = _cors_origin_for_manage(event, cfg)
    user_sub = _claims_sub(event)
    if not user_sub:
        return _error_response(401, "unauthorized", "Missing authenticated user", cors_origin=cors)

    parsed = _parse_checkout_complete_request(_raw_body_bytes(event))
    if parsed is None:
        return _error_response(
            400,
            "invalid_request",
            "purchaseId and resultJwt are required",
            cors_origin=cors,
        )
    purchase_id, result_jwt = parsed

    catalog_arn = str(cfg.catalog_lambda_arn or "").strip()
    if not catalog_arn:
        return _error_response(503, "billing_unconfigured", "Billing is not configured", cors_origin=cors)

    try:
        loaded = _invoke_checkout_binding_load(
            user_sub=user_sub,
            purchase_id=purchase_id,
            catalog_lambda_arn=catalog_arn,
        )
    except CatalogInvokeError:
        return _error_response(503, "billing_unconfigured", "Billing is not configured", cors_origin=cors)

    if loaded.get("blockReason") == "not_found":
        return _error_response(
            404,
            "not_found",
            _MANAGE_CONFLICT_MESSAGES["not_found"],
            cors_origin=cors,
        )
    if loaded.get("consumed") is True:
        logger.info(
            "checkout_complete_replay requestId=%s purchase_id=%s",
            _request_id(event),
            purchase_id,
        )
        return _error_response(
            409,
            "already_completed",
            "This checkout was already completed",
            cors_origin=cors,
        )

    amount_minor = loaded.get("amountMinor")
    currency = loaded.get("currency")
    if isinstance(amount_minor, bool) or not isinstance(amount_minor, int):
        return _error_response(503, "billing_unconfigured", "Billing is not configured", cors_origin=cors)
    if not isinstance(currency, str) or not currency.strip():
        return _error_response(503, "billing_unconfigured", "Billing is not configured", cors_origin=cors)

    candidates = _binding_candidates(loaded.get("bindings"))
    verified = _verify_against_bindings(
        provider,
        candidates=candidates,
        result_jwt=result_jwt,
        expected_amount_minor=amount_minor,
        expected_currency=currency,
        purchase_id=purchase_id,
        request_id=_request_id(event),
        cors_origin=cors,
    )
    if isinstance(verified, dict):
        # 503 / 501 / 400: an error response, already shaped for the caller.
        return verified
    binding_id, completion = verified

    status = "paid" if completion.status == "paid" else "failed"
    domain_event = _completion_event(
        completion=completion,
        purchase_id=purchase_id,
        user_sub=user_sub,
        result_jwt=result_jwt,
        environment=cfg.deployment_environment,
    )

    failure = _settle_enqueue_and_consume(
        user_sub=user_sub,
        purchase_id=purchase_id,
        binding_id=binding_id,
        catalog_lambda_arn=catalog_arn,
        domain_event=domain_event,
        queue_url=str(cfg.fulfillment_queue_url or ""),
        request_id=_request_id(event),
        cors_origin=cors,
    )
    if failure is not None:
        return failure

    logger.info(
        "checkout_complete_verified requestId=%s purchase_id=%s status=%s "
        "provider_event_id=%s amount_minor=%s currency=%s binding_id=%s",
        _request_id(event),
        purchase_id,
        status,
        domain_event.provider_event_id,
        completion.amount_minor,
        completion.currency,
        binding_id,
    )
    return _json_response(200, {"status": status}, cors_origin=cors)


def lambda_handler(event: Dict[str, Any], context: Any) -> Dict[str, Any]:
    """API Gateway proxy entry point."""
    logging.getLogger().setLevel(logging.INFO)
    _ = context

    cfg = _load_config()
    method = (event.get("httpMethod") or "").upper()
    path = _apigw_routing_path(event)

    if method == "OPTIONS" and path in _BILLING_MANAGE_OPTIONS_PATHS:
        return _options_response(event, cfg)

    provider = _get_payment_provider(cfg)

    if provider is None:
        if path in _BILLING_MANAGE_POST_PATHS:
            return _error_response(
                503,
                "billing_unconfigured",
                "Billing is not configured",
                cors_origin=_cors_origin_for_manage(event, cfg),
            )
        return _error_response(404, "not_found", "Not found")

    if method == "POST" and path == "/billing/checkout-session":
        return _handle_checkout(event, provider, cfg)
    if method == "POST" and path == "/billing/checkout-status":
        return _handle_checkout_status(event, provider, cfg)
    if method == "POST" and path == "/billing/checkout-complete":
        return _handle_checkout_complete(event, provider, cfg)

    return _error_response(404, "not_found", "Not found")
