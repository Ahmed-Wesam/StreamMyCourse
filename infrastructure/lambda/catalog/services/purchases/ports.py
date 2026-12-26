"""Ports for purchase-based course access (RS-5)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

from services.course_management.ports import CourseCatalogRepositoryPort

if TYPE_CHECKING:
    from services.course_management.models import Course
    from services.purchases.models import BundleOffer, PurchaseRecord


class PurchaseRepositoryPort(Protocol):
    def has_paid_course_purchase(self, user_sub: str, course_id: str) -> bool: ...

    def has_paid_bundle(self, user_sub: str) -> bool: ...

    def get_bundle_offer(self) -> "BundleOffer | None": ...

    def set_bundle_price(self, amount_minor: int) -> None: ...

    def set_course_price(self, course_id: str, amount_minor: int) -> bool: ...

    def get_course_price_for_checkout(self, course_id: str) -> "dict[str, object] | None": ...

    def list_purchases_for_user(self, user_sub: str) -> "list[PurchaseRecord]": ...

    def has_checkout_blocking_ownership(
        self,
        user_sub: str,
        *,
        product_type: str,
        course_id: str | None,
    ) -> bool: ...

    def delete_stale_pending_checkout(
        self,
        user_sub: str,
        *,
        product_type: str,
        course_id: str | None,
        ttl_minutes: int,
    ) -> None:
        """Delete TTL-expired pending rows, never one that reached the acquirer.

        Rows with ``checkout_jwk`` or ``checkout_consumed_at`` set are kept: they are
        the only record of a possible charge.
        """
        ...

    def has_fresh_pending_checkout(
        self,
        user_sub: str,
        *,
        product_type: str,
        course_id: str | None,
        ttl_minutes: int,
    ) -> bool: ...

    def get_purchase_status_for_user(self, user_sub: str, purchase_id: str) -> str | None: ...

    def delete_pending_checkout(
        self,
        user_sub: str,
        *,
        product_type: str,
        course_id: str | None,
    ) -> None:
        """Roll back a pending reservation, never one that reached the acquirer.

        Rows with ``checkout_jwk`` or ``checkout_consumed_at`` set are kept: a student
        holding a live payment form (another tab) must not lose it, and a charge must
        stay reconcilable.
        """
        ...

    def reserve_pending_checkout(
        self,
        user_sub: str,
        *,
        product_type: str,
        course_id: str | None,
        amount_minor: int,
        currency: str,
        ttl_minutes: int,
        provider: str = "bank_al_etihad",
    ) -> str: ...

    def persist_checkout_binding_for_user(
        self,
        user_sub: str,
        purchase_id: str,
        checkout_jwk: dict,
        checkout_jti: str | None = None,
    ) -> str | None:
        """Append one binding row per capture context; ``None`` when the purchase is not the caller's.

        Also evicts every unconsumed binding past the per-purchase cap, which is what
        bounds signature-verify work per ``checkout-complete``.
        """
        ...

    def get_checkout_bindings_for_user(
        self,
        user_sub: str,
        purchase_id: str,
    ) -> dict | None:
        """Unconsumed bindings newest-first plus amount/currency/status/consumed; ``None`` if foreign.

        Also carries the legacy ``checkout_jwk`` key (the ``purchases.checkout_jwk``
        mirror) when one exists, so a billing edge deployed *before* this catalog can
        still verify during a catalog-first deploy window. Read-only compatibility.
        """
        ...

    def consume_checkout_binding_for_user(
        self,
        user_sub: str,
        purchase_id: str,
        binding_id: str,
    ) -> bool:
        """Claim exactly one binding; ``True`` only for the first caller."""
        ...

    def settle_checkout_purchase_for_user(
        self,
        user_sub: str,
        purchase_id: str,
    ) -> bool:
        """Flip the purchase-level settle guard; ``True`` only for the first callback."""
        ...


class CourseAccessPort(Protocol):
    """Purchase-based access for RS-5+ consumers (bootstrap adapter, course_management)."""

    def has_course_access(
        self,
        user_sub: str,
        course_id: str,
        role: str,
        *,
        course: "Course | None" = None,
    ) -> bool: ...

    def bypasses_module_lock(
        self,
        user_sub: str,
        course_id: str,
        role: str,
        *,
        course: "Course | None" = None,
    ) -> bool: ...


__all__ = [
    "CourseAccessPort",
    "CourseCatalogRepositoryPort",
    "PurchaseRepositoryPort",
]
