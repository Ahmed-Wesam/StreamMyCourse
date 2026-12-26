"""Purchase checkout precheck (internal catalog invoke; no provider HTTP)."""

from __future__ import annotations

from typing import Any, Dict, Optional

from services.purchases.amounts import DEFAULT_PURCHASE_CURRENCY
from services.purchases.repo import PurchaseRdsRepository

BlockReason = Optional[str]  # None | already_owned

# A pending row is reused while fresh, so this only bounds how long an abandoned
# checkout lingers before it is superseded. Kept short: the shopper should never wait
# out a timer to retry a mistyped card.
INCOMPLETE_CHECKOUT_TTL_MINUTES = 10


class PurchaseCheckoutService:
    """Gate order: ownership block → reuse-or-reserve pending purchase with TTL."""

    def __init__(self, purchase_repo: PurchaseRdsRepository) -> None:
        self._repo = purchase_repo

    def run_purchase_checkout_precheck(
        self,
        user_sub: str,
        *,
        product_type: str,
        course_id: str | None = None,
    ) -> Dict[str, Any]:
        normalized_type = (product_type or "").strip().lower()
        if normalized_type not in ("course", "bundle"):
            raise ValueError(f"unsupported productType: {product_type!r}")

        if self._repo.has_checkout_blocking_ownership(
            user_sub,
            product_type=normalized_type,
            course_id=course_id,
        ):
            return {"blockReason": "already_owned"}

        if normalized_type == "course":
            product = self._repo.get_course_price_for_checkout(str(course_id or ""))
            if product is None:
                raise ValueError(f"course not found or has no price: {course_id!r}")
        else:
            offer = self._repo.get_bundle_offer()
            if offer is None:
                raise ValueError("bundle offer not configured for this environment")
            product = {
                "amount_minor": offer.amount_minor,
                "currency": offer.currency,
                "product_type": "bundle",
            }

        reservation_status, purchase_id = self._repo.reserve_pending_checkout(
            user_sub,
            product_type=normalized_type,
            course_id=course_id if normalized_type == "course" else None,
            amount_minor=int(product["amount_minor"]),
            currency=str(product.get("currency") or DEFAULT_PURCHASE_CURRENCY),
            ttl_minutes=INCOMPLETE_CHECKOUT_TTL_MINUTES,
        )
        if reservation_status == "already_owned":
            return {"blockReason": "already_owned"}
        if purchase_id:
            product = {**product, "purchase_id": purchase_id}
        return {"blockReason": None, "product": product}

    def get_purchase_status(
        self,
        user_sub: str,
        *,
        purchase_id: str,
    ) -> Dict[str, Any]:
        status = self._repo.get_purchase_status_for_user(user_sub, purchase_id)
        if status is None:
            return {"blockReason": "not_found"}
        return {"status": status}

    def rollback_purchase_checkout_precheck(
        self,
        user_sub: str,
        *,
        product_type: str,
        course_id: str | None = None,
    ) -> None:
        """Remove pending reservation when edge could not return a redirect URL."""
        normalized_type = (product_type or "").strip().lower()
        self._repo.delete_pending_checkout(
            user_sub,
            product_type=normalized_type,
            course_id=course_id if normalized_type == "course" else None,
        )

    # --- Bank al Etihad checkout bindings (Slice 2) ------------------------
    #
    # The billing edge cannot reach the database, so it drives the per-checkout
    # JWKs through these four calls. All of them are keyed on ``user_sub``: the
    # repo filters on it, so an unknown purchase and a purchase owned by a
    # different student are indistinguishable (no IDOR, no existence leak).

    def persist_checkout_binding(
        self,
        user_sub: str,
        *,
        purchase_id: str,
        checkout_jwk: dict[str, Any],
        checkout_jti: str | None = None,
    ) -> Dict[str, Any]:
        """Append one binding row for the caller's pending purchase.

        ``checkout_jti`` is the acquirer-minted capture-context id; it is stored on the
        purchase so a stranded charge can be reconciled by hand. It is optional — a
        capture context without one still yields a usable checkout.
        """
        if not isinstance(checkout_jwk, dict) or not checkout_jwk:
            raise ValueError("checkoutJwk is required for billing.checkout_binding")
        binding_id = self._repo.persist_checkout_binding_for_user(
            user_sub,
            purchase_id,
            checkout_jwk,
            checkout_jti=checkout_jti if isinstance(checkout_jti, str) else None,
        )
        if not binding_id:
            raise ValueError("purchase not found for this user")
        return {"stored": True, "bindingId": binding_id}

    def load_checkout_bindings(
        self,
        user_sub: str,
        *,
        purchase_id: str,
    ) -> Dict[str, Any]:
        """Return the unconsumed bindings (newest first) plus checkout state.

        ``not_found`` covers a foreign purchase: the caller must not be able to tell it
        apart from a purchase that does not exist.

        ``checkoutJwk`` is the legacy single-key field, carried only when the
        ``purchases.checkout_jwk`` mirror still holds one. It exists so an edge deployed
        *before* this catalog keeps working during a catalog-first deploy window; the
        key is omitted rather than sent as ``None`` when there is no mirror.
        """
        loaded = self._repo.get_checkout_bindings_for_user(user_sub, purchase_id)
        if loaded is None:
            return {"blockReason": "not_found"}
        result: Dict[str, Any] = {
            "bindings": [
                {
                    "bindingId": binding["binding_id"],
                    "checkoutJwk": binding["checkout_jwk"],
                }
                for binding in loaded["bindings"]
            ],
            "amountMinor": loaded["amount_minor"],
            "currency": loaded["currency"],
            "consumed": loaded["consumed"],
            "status": loaded["status"],
        }
        legacy_jwk = loaded.get("checkout_jwk")
        if isinstance(legacy_jwk, dict) and legacy_jwk:
            result["checkoutJwk"] = legacy_jwk
        return result

    def consume_checkout_binding(
        self,
        user_sub: str,
        *,
        purchase_id: str,
        binding_id: str,
    ) -> Dict[str, Any]:
        """Claim exactly one binding; a replay gets ``{"consumed": False}``."""
        consumed = self._repo.consume_checkout_binding_for_user(
            user_sub, purchase_id, binding_id
        )
        return {"consumed": consumed}

    def settle_checkout_purchase(
        self,
        user_sub: str,
        *,
        purchase_id: str,
    ) -> Dict[str, Any]:
        """Settle the purchase once; a second callback gets ``{"settled": False}``."""
        settled = self._repo.settle_checkout_purchase_for_user(user_sub, purchase_id)
        return {"settled": settled}
