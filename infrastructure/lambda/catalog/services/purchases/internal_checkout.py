"""Direct Lambda invoke handler for billing.checkout with productType (RS-5)."""

from __future__ import annotations

from typing import Any, Dict

from services.purchases.checkout_service import PurchaseCheckoutService


def _user_sub_from_event(event: Dict[str, Any]) -> str:
    return str(event.get("userSub") or event.get("user_sub") or "").strip()


def _product_type_from_event(event: Dict[str, Any]) -> str:
    return str(event.get("productType") or event.get("product_type") or "").strip().lower()


def _course_id_from_event(event: Dict[str, Any]) -> str | None:
    raw = event.get("courseId") or event.get("course_id")
    if raw is None:
        return None
    value = str(raw).strip()
    return value or None


def handle_internal_purchase_checkout(
    event: Dict[str, Any],
    *,
    checkout_service: PurchaseCheckoutService,
) -> Dict[str, Any]:
    user_sub = _user_sub_from_event(event)
    product_type = _product_type_from_event(event)
    course_id = _course_id_from_event(event)
    if not user_sub:
        raise ValueError("userSub is required for billing.checkout")
    if product_type not in ("course", "bundle"):
        raise ValueError("productType must be course or bundle for purchase checkout")
    if product_type == "course" and not course_id:
        raise ValueError("courseId is required when productType is course")
    return checkout_service.run_purchase_checkout_precheck(
        user_sub,
        product_type=product_type,
        course_id=course_id,
    )


def _purchase_id_from_event(event: Dict[str, Any]) -> str:
    return str(event.get("purchaseId") or event.get("purchase_id") or "").strip()


def handle_internal_purchase_checkout_status(
    event: Dict[str, Any],
    *,
    checkout_service: PurchaseCheckoutService,
) -> Dict[str, Any]:
    user_sub = _user_sub_from_event(event)
    purchase_id = _purchase_id_from_event(event)
    if not user_sub:
        raise ValueError("userSub is required for billing.checkout_status")
    if not purchase_id:
        raise ValueError("purchaseId is required for billing.checkout_status")
    return checkout_service.get_purchase_status(
        user_sub,
        purchase_id=purchase_id,
    )


def handle_internal_purchase_rollback(
    event: Dict[str, Any],
    *,
    checkout_service: PurchaseCheckoutService,
) -> Dict[str, Any]:
    user_sub = _user_sub_from_event(event)
    product_type = _product_type_from_event(event)
    course_id = _course_id_from_event(event)
    if not user_sub:
        raise ValueError("userSub is required for billing.rollback_checkout")
    if product_type not in ("course", "bundle"):
        raise ValueError("productType must be course or bundle for purchase rollback")
    checkout_service.rollback_purchase_checkout_precheck(
        user_sub,
        product_type=product_type,
        course_id=course_id if product_type == "course" else None,
    )
    return {"rolledBack": True}


_CHECKOUT_BINDING_OPS = frozenset({"persist", "load", "consume", "settle"})


def _op_from_event(event: Dict[str, Any]) -> str:
    return str(event.get("op") or "").strip().lower()


def _checkout_jwk_from_event(event: Dict[str, Any]) -> Dict[str, Any]:
    raw = event.get("checkoutJwk") or event.get("checkout_jwk")
    if not isinstance(raw, dict) or not raw:
        raise ValueError("checkoutJwk is required for billing.checkout_binding persist")
    return raw


def _checkout_jti_from_event(event: Dict[str, Any]) -> str | None:
    """Optional acquirer-minted capture-context id; anything unusable becomes ``None``."""
    raw = event.get("checkoutJti") or event.get("checkout_jti")
    if not isinstance(raw, str):
        return None
    normalized = raw.strip()
    return normalized or None


def _binding_id_from_event(event: Dict[str, Any]) -> str:
    return str(event.get("bindingId") or event.get("binding_id") or "").strip()


def handle_internal_checkout_binding(
    event: Dict[str, Any],
    *,
    checkout_service: PurchaseCheckoutService,
) -> Dict[str, Any]:
    """Bank al Etihad per-checkout JWK bindings: ``persist`` / ``load`` / ``consume`` / ``settle``.

    The billing edge owns no database connection, so it round-trips the
    capture-context JWKs through the catalog here. Every op is scoped to
    ``userSub``; ``consume`` names one binding row and is a single conditional
    UPDATE so a replayed ``checkout-complete`` callback cannot verify twice;
    ``settle`` flips the purchase-level guard that produces ``409 already_completed``.
    """
    user_sub = _user_sub_from_event(event)
    purchase_id = _purchase_id_from_event(event)
    op = _op_from_event(event)
    if not user_sub:
        raise ValueError("userSub is required for billing.checkout_binding")
    if not purchase_id:
        raise ValueError("purchaseId is required for billing.checkout_binding")
    if op not in _CHECKOUT_BINDING_OPS:
        raise ValueError(
            "op must be one of persist, load, consume, settle for billing.checkout_binding"
        )

    if op == "persist":
        return checkout_service.persist_checkout_binding(
            user_sub,
            purchase_id=purchase_id,
            checkout_jwk=_checkout_jwk_from_event(event),
            checkout_jti=_checkout_jti_from_event(event),
        )
    if op == "consume":
        binding_id = _binding_id_from_event(event)
        if not binding_id:
            raise ValueError("bindingId is required for billing.checkout_binding consume")
        return checkout_service.consume_checkout_binding(
            user_sub,
            purchase_id=purchase_id,
            binding_id=binding_id,
        )
    if op == "settle":
        return checkout_service.settle_checkout_purchase(
            user_sub,
            purchase_id=purchase_id,
        )
    return checkout_service.load_checkout_bindings(
        user_sub,
        purchase_id=purchase_id,
    )
