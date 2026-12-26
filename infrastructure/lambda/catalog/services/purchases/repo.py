"""PostgreSQL adapter for bundle_offers, purchases, and course prices (RS-5)."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any, Callable, Optional

try:  # pragma: no cover
    import psycopg2
except Exception:  # pragma: no cover
    psycopg2 = None  # type: ignore[assignment]

from services.common.db_tx import delete_in_batches, run_transaction
from services.purchases.amounts import DEFAULT_PURCHASE_CURRENCY, validate_whole_jod_fils
from services.purchases.models import BundleOffer, PurchaseRecord

logger = logging.getLogger(__name__)

ConnectionFactory = Callable[[], Any]

_HAS_PAID_COURSE_PURCHASE_SQL = """
SELECT 1 FROM purchases
WHERE user_sub = %s AND environment = %s
  AND product_type = 'course'
  AND course_id = %s::uuid
  AND status = 'paid'
LIMIT 1
"""

_HAS_PAID_BUNDLE_SQL = """
SELECT 1 FROM purchases
WHERE user_sub = %s AND environment = %s
  AND product_type = 'bundle'
  AND status = 'paid'
LIMIT 1
"""

_GET_BUNDLE_OFFER_SQL = """
SELECT amount_minor, currency
FROM bundle_offers
WHERE environment = %s AND active = TRUE
LIMIT 1
"""

_SET_BUNDLE_PRICE_SQL = """
UPDATE bundle_offers
SET amount_minor = %s, updated_at = NOW()
WHERE environment = %s
"""

_SET_COURSE_PRICE_SQL = """
UPDATE courses
SET price_amount_minor = %s, updated_at = NOW()
WHERE id = %s::uuid
"""

_GET_COURSE_PRICE_SQL = """
SELECT price_amount_minor
FROM courses
WHERE id = %s::uuid
LIMIT 1
"""

_LIST_PURCHASES_FOR_USER_SQL = """
SELECT id, product_type, course_id, status, amount_minor, currency, created_at
FROM purchases
WHERE user_sub = %s AND environment = %s
  AND status IN ('paid', 'pending', 'failed')
ORDER BY created_at DESC
"""

_HAS_FRESH_PENDING_CHECKOUT_SQL = """
SELECT 1 FROM purchases
WHERE user_sub = %s AND environment = %s
  AND status = 'pending'
  AND product_type = %s
  AND (
    (product_type = 'course' AND course_id = %s::uuid)
    OR (product_type = 'bundle' AND course_id IS NULL)
  )
  AND updated_at > (NOW() AT TIME ZONE 'UTC') - (INTERVAL '1 minute' * %s)
LIMIT 1
"""

# A still-fresh pending row for the same product is REUSED rather than blocking the
# shopper: a mistyped card, a failed 3DS challenge, or an abandoned form must not lock
# checkout for the whole TTL. The caller re-issues a capture context against this row.
_FRESH_PENDING_CHECKOUT_ID_SQL = """
SELECT id::text FROM purchases
WHERE user_sub = %s AND environment = %s
  AND status = 'pending'
  AND product_type = %s
  AND (
    (product_type = 'course' AND course_id = %s::uuid)
    OR (product_type = 'bundle' AND course_id IS NULL)
  )
  AND updated_at > (NOW() AT TIME ZONE 'UTC') - (INTERVAL '1 minute' * %s)
ORDER BY created_at DESC
LIMIT 1
"""

# Supersede a stale (TTL-expired) pending row so a new checkout can insert a fresh one.
# Guarded: a row with ``checkout_jwk`` has already been handed to the acquirer, and a
# row with ``checkout_consumed_at`` already settled, so either one is the only record of
# a real charge. Both are left in place (see ``_SET_CHECKOUT_JWK_FOR_USER_SQL`` below).
_DELETE_ABANDONED_CHECKOUT_SQL = """
DELETE FROM purchases
WHERE user_sub = %s AND environment = %s
  AND status = 'pending'
  AND product_type = %s
  AND (
    (product_type = 'course' AND course_id = %s::uuid)
    OR (product_type = 'bundle' AND course_id IS NULL)
  )
  AND checkout_jwk IS NULL
  AND checkout_consumed_at IS NULL
  AND updated_at <= (NOW() AT TIME ZONE 'UTC') - (INTERVAL '1 minute' * %s)
"""

_GET_PENDING_PURCHASE_FOR_USER_SQL = """
SELECT amount_minor, currency, status
FROM purchases
WHERE id = %s::uuid
  AND user_sub = %s
  AND environment = %s
  AND status = 'pending'
LIMIT 1
"""

_GET_PURCHASE_STATUS_FOR_USER_SQL = """
SELECT status
FROM purchases
WHERE id = %s::uuid
  AND user_sub = %s
  AND environment = %s
  AND status IN ('paid', 'pending', 'failed')
LIMIT 1
"""

# Rollback path: the billing edge calls this when it could not mint a capture context or
# persist the binding. Same guard as the TTL delete — never remove a row that reached the
# acquirer, or a live form in another tab loses its binding (and a paid charge its record).
_DELETE_PENDING_CHECKOUT_SQL = """
DELETE FROM purchases
WHERE user_sub = %s AND environment = %s
  AND status = 'pending'
  AND product_type = %s
  AND (
    (product_type = 'course' AND course_id = %s::uuid)
    OR (product_type = 'bundle' AND course_id IS NULL)
  )
  AND checkout_jwk IS NULL
  AND checkout_consumed_at IS NULL
"""

_INSERT_PENDING_COURSE_PURCHASE_SQL = """
INSERT INTO purchases (
    user_sub,
    environment,
    product_type,
    course_id,
    status,
    amount_minor,
    currency,
    provider
)
VALUES (%s, %s, 'course', %s::uuid, 'pending', %s, %s, %s)
RETURNING id::text
"""

_INSERT_PENDING_BUNDLE_PURCHASE_SQL = """
INSERT INTO purchases (
    user_sub,
    environment,
    product_type,
    course_id,
    status,
    amount_minor,
    currency,
    provider
)
VALUES (%s, %s, 'bundle', NULL, 'pending', %s, %s, %s)
RETURNING id::text
"""

_USER_SUB_FOR_UPDATE_SQL = """
SELECT user_sub FROM users WHERE user_sub = %s FOR UPDATE
"""

_DELETE_PURCHASES_FOR_USER_SQL = """
DELETE FROM purchases
WHERE id IN (
    SELECT id FROM purchases
    WHERE user_sub = %s
    LIMIT 1000
)
"""

# Bank al Etihad checkout bindings (Slice 2). The billing edge has no DB access, so
# these statements are its only window onto the per-checkout JWKs. Every one is
# scoped by ``user_sub`` — directly, or through a join on ``purchases`` — so a caller
# can never read or touch another student's binding, and a foreign purchase is
# indistinguishable from a missing one.
#
# **One row per capture context** (``app.checkout_bindings``, migration 0007). A second
# ``checkout-session`` for the same pending purchase used to overwrite the row's single
# ``purchases.checkout_jwk``, so paying on the older of two open forms failed forever
# with ``400 invalid_result_token``.
#
# ``purchases.checkout_jwk`` is still written here as a **mirror**, and is not dropped
# until 0008: both pending-delete statements (``_DELETE_ABANDONED_CHECKOUT_SQL`` for the
# TTL, ``_DELETE_PENDING_CHECKOUT_SQL`` for the edge's rollback) carry
# ``checkout_jwk IS NULL AND checkout_consumed_at IS NULL``. Once a JWK is stored the row
# has been handed to the acquirer and the student may already have paid, so **no code
# path deletes it** — and ``ON DELETE CASCADE`` would take its bindings with it. Such a
# row is the only record of a possible charge and the row a late ``purchase.paid``
# settles into; abandoned ones are left for the operator to reconcile (billing-ops
# runbook), never swept. Widening either delete past that guard is a
# charged-but-no-access regression.
#
# None of them touch ``updated_at``: that column is the pending-reservation TTL clock
# (``has_fresh_pending_checkout`` / ``delete_stale_pending_checkout``), and a binding
# read/write must not be able to extend or shorten a checkout reservation window.
#
# ``cart_id`` holds the acquirer-minted capture-context ``jti`` — the provider's own
# cart/session reference, which is the only reconciliation key we can prove exists on
# their side. ``COALESCE`` keeps a previously stored jti when a later persist has none
# (a reused pending row whose second capture context omitted it).
_SET_CHECKOUT_JWK_FOR_USER_SQL = """
UPDATE purchases
SET checkout_jwk = %s::jsonb,
    cart_id = COALESCE(%s, cart_id)
WHERE id = %s::uuid
  AND user_sub = %s
  AND environment = %s
RETURNING id::text
"""

# ``purchases.cart_id`` is VARCHAR(255). An over-long jti would raise on UPDATE, i.e.
# *after* the acquirer already minted a session — the charged-but-no-access path this
# work exists to remove. Drop such an id rather than truncating it: a truncated key
# cannot be searched in the bank portal, so it would be worse than useless.
_CART_ID_MAX_LENGTH = 255

# Cap on unconsumed bindings per purchase. Each ``checkout-session`` inserts one row, so
# without a cap a caller could inflate every ``checkout-complete`` into hundreds of
# signature verifications (cheap CPU amplification). Three covers realistic tab counts
# (two tabs plus one reload); a fourth concurrent form's token stops verifying, which is
# cosmetic (``400``) and not financial — the row stays settleable.
MAX_UNCONSUMED_CHECKOUT_BINDINGS = 3

# ``INSERT ... SELECT`` rather than ``INSERT ... VALUES``: the row is only created when
# the purchase is the caller's, in one statement, so there is no read-then-write window
# and no way to attach a binding to a foreign purchase.
_INSERT_CHECKOUT_BINDING_FOR_USER_SQL = """
INSERT INTO checkout_bindings (purchase_id, checkout_jwk)
SELECT id, %s::jsonb
FROM purchases
WHERE id = %s::uuid
  AND user_sub = %s
  AND environment = %s
RETURNING id::text
"""

# ``checkout_jwk`` is read only to keep an **older** edge working during a deploy that
# ships this catalog before the edge code (see the deploy ordering in
# ``scripts/deploy-backend.sh``): that edge knows the pre-``bindings`` ``load`` shape and
# verifies against a single ``checkoutJwk``. It is the same mirror ``persist`` writes, and
# the row is already scoped by ``user_sub``, so this exposes nothing new.
_GET_PURCHASE_CHECKOUT_STATE_FOR_USER_SQL = """
SELECT
    amount_minor,
    currency,
    status,
    (checkout_consumed_at IS NOT NULL) AS consumed,
    checkout_jwk
FROM purchases
WHERE id = %s::uuid
  AND user_sub = %s
  AND environment = %s
LIMIT 1
"""

# Newest first: ``checkout-complete`` tries the most recently issued form before older
# ones, and stops at the first match. ``id`` is only a tiebreaker so two rows created in
# the same instant still have a deterministic order (and therefore a deterministic
# eviction victim).
_LIST_UNCONSUMED_CHECKOUT_BINDINGS_SQL = """
SELECT b.id::text, b.checkout_jwk
FROM checkout_bindings b
JOIN purchases p ON p.id = b.purchase_id
WHERE b.purchase_id = %s::uuid
  AND p.user_sub = %s
  AND p.environment = %s
  AND b.consumed_at IS NULL
ORDER BY b.created_at DESC, b.id DESC
LIMIT %s
"""

# Everything past the newest ``MAX_UNCONSUMED_CHECKOUT_BINDINGS`` rows is evicted. Kept
# as a keep-list ``NOT IN (SELECT ... LIMIT n)`` rather than ``OFFSET``: Aurora DSQL
# documents ``ORDER BY``/``LIMIT`` and subqueries in ``DELETE ... WHERE`` but not
# ``OFFSET``, and this is the same shape ``_DELETE_PURCHASES_FOR_USER_SQL`` already runs.
_DELETE_SUPERSEDED_CHECKOUT_BINDINGS_SQL = """
DELETE FROM checkout_bindings
WHERE purchase_id = %s::uuid
  AND consumed_at IS NULL
  AND id NOT IN (
    SELECT id
    FROM checkout_bindings
    WHERE purchase_id = %s::uuid
      AND consumed_at IS NULL
    ORDER BY created_at DESC, id DESC
    LIMIT %s
  )
"""

# Only used when the unconsumed list came back empty: distinguishes "a form was issued for
# this purchase" (retry must not be told its token is simply bad) from "no form was ever
# persisted" (a genuine bad token). Deliberately *any* binding, not only a consumed one:
# rows whose JWK is unusable are skipped during the list read, and a purchase that had a
# form must still answer ``409`` rather than degrade to ``400``. Cheap, and only on that
# rare path.
_ANY_CHECKOUT_BINDING_SQL = """
SELECT 1
FROM checkout_bindings
WHERE purchase_id = %s::uuid
LIMIT 1
"""

# Single conditional UPDATE: whoever flips NULL -> NOW() wins, everyone else sees zero
# rows. Deliberately not read-then-write so concurrent ``checkout-complete`` callbacks
# cannot both consume the same binding.
#
# Ownership rides inside the statement as a plain ``IN (SELECT ...)`` — the same form
# ``_DELETE_PURCHASES_FOR_USER_SQL`` already runs on DSQL — so a binding id from another
# purchase, or another student's purchase, matches nothing with no extra round trip.
_CONSUME_CHECKOUT_BINDING_FOR_USER_SQL = """
UPDATE checkout_bindings
SET consumed_at = NOW()
WHERE consumed_at IS NULL
  AND id = %s::uuid
  AND purchase_id = %s::uuid
  AND purchase_id IN (
    SELECT id FROM purchases
    WHERE id = %s::uuid
      AND user_sub = %s
      AND environment = %s
  )
RETURNING id::text
"""

# The "this purchase settled once" guard, and the single source of truth for
# ``409 already_completed``: per-binding ``consumed_at`` says which form was redeemed,
# this says whether the purchase was settled at all.
_SETTLE_CHECKOUT_PURCHASE_SQL = """
UPDATE purchases
SET checkout_consumed_at = NOW()
WHERE checkout_consumed_at IS NULL
  AND user_sub = %s
  AND id = %s::uuid
  AND environment = %s
RETURNING id::text
"""


def _as_utc_aware(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _jsonb_to_dict(value: Any) -> dict[str, Any] | None:
    """Normalize a ``jsonb`` column to a dict (psycopg2 usually deserializes already)."""
    if value is None:
        return None
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


class PurchaseRdsRepository:
    """RDS adapter for purchase entitlements, pricing, and checkout precheck."""

    def __init__(
        self,
        conn_factory: ConnectionFactory,
        *,
        deployment_environment: str,
    ) -> None:
        self._conn_factory = conn_factory
        self._deployment_environment = (deployment_environment or "dev").strip().lower()
        self._conn: Optional[Any] = None

    def _connection(self) -> Any:
        if self._conn is None:
            self._conn = self._conn_factory()
        return self._conn

    def _execute(self, sql: str, params: tuple = ()) -> Any:
        try:
            conn = self._connection()
            cur = conn.cursor()
            cur.execute(sql, params)
            return cur
        except Exception as exc:
            if psycopg2 is not None and isinstance(exc, psycopg2.OperationalError):
                logger.warning("RDS connection lost, reconnecting and retrying once: %s", exc)
                self._conn = None
                conn = self._connection()
                cur = conn.cursor()
                cur.execute(sql, params)
                return cur
            conn = self._connection()
            conn.rollback()
            raise

    def _product_params(self, product_type: str, course_id: str | None) -> tuple[str, str | None]:
        normalized_type = (product_type or "").strip().lower()
        if normalized_type not in ("course", "bundle"):
            raise ValueError(f"invalid product_type: {product_type!r}")
        if normalized_type == "course":
            normalized_course = (course_id or "").strip()
            if not normalized_course:
                raise ValueError("course_id is required for course checkout")
            return normalized_type, normalized_course
        return normalized_type, None

    def has_paid_course_purchase(self, user_sub: str, course_id: str) -> bool:
        normalized_sub = (user_sub or "").strip()
        normalized_course = (course_id or "").strip()
        if not normalized_sub or not normalized_course:
            return False
        cur = self._execute(
            _HAS_PAID_COURSE_PURCHASE_SQL,
            (normalized_sub, self._deployment_environment, normalized_course),
        )
        return cur.fetchone() is not None

    def has_paid_bundle(self, user_sub: str) -> bool:
        normalized_sub = (user_sub or "").strip()
        if not normalized_sub:
            return False
        cur = self._execute(
            _HAS_PAID_BUNDLE_SQL,
            (normalized_sub, self._deployment_environment),
        )
        return cur.fetchone() is not None

    def get_bundle_offer(self) -> BundleOffer | None:
        cur = self._execute(_GET_BUNDLE_OFFER_SQL, (self._deployment_environment,))
        row = cur.fetchone()
        if row is None:
            return None
        amount_minor, currency = row
        return BundleOffer(amount_minor=int(amount_minor), currency=str(currency))

    def set_bundle_price(self, amount_minor: int) -> None:
        if amount_minor <= 0:
            raise ValueError("amount_minor must be positive")
        validate_whole_jod_fils(amount_minor)
        conn = self._connection()

        def body() -> None:
            cur = conn.cursor()
            cur.execute(
                _SET_BUNDLE_PRICE_SQL,
                (int(amount_minor), self._deployment_environment),
            )

        run_transaction(conn, body)

    def set_course_price(self, course_id: str, amount_minor: int) -> bool:
        normalized_course = (course_id or "").strip()
        if not normalized_course:
            return False
        if amount_minor <= 0:
            raise ValueError("amount_minor must be positive")
        validate_whole_jod_fils(amount_minor)
        conn = self._connection()

        def body() -> bool:
            cur = conn.cursor()
            cur.execute(
                _SET_COURSE_PRICE_SQL,
                (int(amount_minor), normalized_course),
            )
            return cur.rowcount > 0

        return run_transaction(conn, body)

    def get_course_price_for_checkout(self, course_id: str) -> dict[str, object] | None:
        normalized_course = (course_id or "").strip()
        if not normalized_course:
            return None
        cur = self._execute(_GET_COURSE_PRICE_SQL, (normalized_course,))
        row = cur.fetchone()
        if row is None:
            return None
        price_minor = row[0]
        if price_minor is None:
            return None
        return {
            "amount_minor": int(price_minor),
            "currency": DEFAULT_PURCHASE_CURRENCY,
            "course_id": normalized_course,
        }

    def list_purchases_for_user(self, user_sub: str) -> list[PurchaseRecord]:
        normalized_sub = (user_sub or "").strip()
        if not normalized_sub:
            return []
        cur = self._execute(
            _LIST_PURCHASES_FOR_USER_SQL,
            (normalized_sub, self._deployment_environment),
        )
        rows = cur.fetchall() or []
        records: list[PurchaseRecord] = []
        for row in rows:
            pid, product_type, course_id, status, amount_minor, currency, created_at = row
            records.append(
                PurchaseRecord(
                    id=str(pid),
                    product_type=str(product_type),
                    course_id=str(course_id) if course_id is not None else None,
                    status=str(status),
                    amount_minor=int(amount_minor),
                    currency=str(currency),
                    created_at=_as_utc_aware(created_at),
                )
            )
        return records

    def has_checkout_blocking_ownership(
        self,
        user_sub: str,
        *,
        product_type: str,
        course_id: str | None,
    ) -> bool:
        normalized_sub = (user_sub or "").strip()
        if not normalized_sub:
            return False
        ptype, cid = self._product_params(product_type, course_id)
        if ptype == "bundle":
            return self.has_paid_bundle(normalized_sub)
        if self.has_paid_bundle(normalized_sub):
            return True
        assert cid is not None
        return self.has_paid_course_purchase(normalized_sub, cid)

    def delete_stale_pending_checkout(
        self,
        user_sub: str,
        *,
        product_type: str,
        course_id: str | None,
        ttl_minutes: int,
    ) -> None:
        normalized_sub = (user_sub or "").strip()
        if not normalized_sub or ttl_minutes <= 0:
            return
        ptype, cid = self._product_params(product_type, course_id)
        conn = self._connection()

        def body() -> None:
            cur = conn.cursor()
            cur.execute(
                _DELETE_ABANDONED_CHECKOUT_SQL,
                (
                    normalized_sub,
                    self._deployment_environment,
                    ptype,
                    cid,
                    ttl_minutes,
                ),
            )

        run_transaction(conn, body)

    def has_fresh_pending_checkout(
        self,
        user_sub: str,
        *,
        product_type: str,
        course_id: str | None,
        ttl_minutes: int,
    ) -> bool:
        normalized_sub = (user_sub or "").strip()
        if not normalized_sub or ttl_minutes <= 0:
            return False
        ptype, cid = self._product_params(product_type, course_id)
        cur = self._execute(
            _HAS_FRESH_PENDING_CHECKOUT_SQL,
            (
                normalized_sub,
                self._deployment_environment,
                ptype,
                cid,
                ttl_minutes,
            ),
        )
        return cur.fetchone() is not None

    def get_purchase_status_for_user(self, user_sub: str, purchase_id: str) -> str | None:
        normalized_sub = (user_sub or "").strip()
        pid = (purchase_id or "").strip()
        if not normalized_sub or not pid:
            return None
        cur = self._execute(
            _GET_PURCHASE_STATUS_FOR_USER_SQL,
            (pid, normalized_sub, self._deployment_environment),
        )
        row = cur.fetchone()
        if row is None:
            return None
        return str(row[0])

    def get_pending_purchase_for_user(
        self,
        user_sub: str,
        purchase_id: str,
    ) -> dict[str, Any] | None:
        normalized_sub = (user_sub or "").strip()
        pid = (purchase_id or "").strip()
        if not normalized_sub or not pid:
            return None
        cur = self._execute(
            _GET_PENDING_PURCHASE_FOR_USER_SQL,
            (pid, normalized_sub, self._deployment_environment),
        )
        row = cur.fetchone()
        if row is None:
            return None
        return {
            "amount_minor": int(row[0]),
            "currency": str(row[1]),
            "status": str(row[2]),
        }

    def delete_pending_checkout(
        self,
        user_sub: str,
        *,
        product_type: str,
        course_id: str | None,
    ) -> None:
        normalized_sub = (user_sub or "").strip()
        if not normalized_sub:
            return
        ptype, cid = self._product_params(product_type, course_id)
        conn = self._connection()

        def body() -> None:
            cur = conn.cursor()
            cur.execute(
                _DELETE_PENDING_CHECKOUT_SQL,
                (normalized_sub, self._deployment_environment, ptype, cid),
            )

        run_transaction(conn, body)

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
    ) -> tuple[str, str | None]:
        """Atomically supersede stale pending, reuse fresh pending, or insert pending row.

        Returns ``(status, purchase_id)`` where *status* is ``already_owned`` or
        ``reserved`` and *purchase_id* is always set for ``reserved`` - either a newly
        inserted row or an existing fresh pending row that should be reused.
        """
        normalized_sub = (user_sub or "").strip()
        if not normalized_sub:
            raise ValueError("user_sub is required for pending reservation")
        if amount_minor <= 0:
            raise ValueError("amount_minor must be positive")
        if ttl_minutes <= 0:
            raise ValueError("ttl_minutes must be positive")
        ptype, cid = self._product_params(product_type, course_id)
        conn = self._connection()

        def body() -> tuple[str, str | None]:
            cur = conn.cursor()
            cur.execute(_USER_SUB_FOR_UPDATE_SQL, (normalized_sub,))
            cur.execute(
                _DELETE_ABANDONED_CHECKOUT_SQL,
                (
                    normalized_sub,
                    self._deployment_environment,
                    ptype,
                    cid,
                    ttl_minutes,
                ),
            )
            cur.execute(
                _FRESH_PENDING_CHECKOUT_ID_SQL,
                (
                    normalized_sub,
                    self._deployment_environment,
                    ptype,
                    cid,
                    ttl_minutes,
                ),
            )
            existing = cur.fetchone()
            if existing is not None:
                # Reuse: hand back the same pending row so the caller can issue a new
                # capture context. Prevents the 409 wall after a declined card or an
                # abandoned form, while keeping one pending row per user+product.
                return ("reserved", str(existing[0]))
            cur.execute(
                _HAS_PAID_BUNDLE_SQL,
                (normalized_sub, self._deployment_environment),
            )
            if cur.fetchone() is not None:
                return ("already_owned", None)
            if ptype == "course":
                assert cid is not None
                cur.execute(
                    _HAS_PAID_COURSE_PURCHASE_SQL,
                    (normalized_sub, self._deployment_environment, cid),
                )
                if cur.fetchone() is not None:
                    return ("already_owned", None)
                cur.execute(
                    _INSERT_PENDING_COURSE_PURCHASE_SQL,
                    (
                        normalized_sub,
                        self._deployment_environment,
                        cid,
                        int(amount_minor),
                        str(currency),
                        provider,
                    ),
                )
            else:
                cur.execute(
                    _INSERT_PENDING_BUNDLE_PURCHASE_SQL,
                    (
                        normalized_sub,
                        self._deployment_environment,
                        int(amount_minor),
                        str(currency),
                        provider,
                    ),
                )
            row = cur.fetchone()
            if row is None:
                raise RuntimeError("pending purchase insert did not return id")
            return ("reserved", str(row[0]))

        return run_transaction(conn, body)

    def delete_purchases_for_user(self, user_sub: str) -> int:
        return delete_in_batches(
            self._connection(),
            _DELETE_PURCHASES_FOR_USER_SQL,
            (user_sub,),
        )

    # --- Bank al Etihad checkout bindings (Slice 2) ------------------------

    def persist_checkout_binding_for_user(
        self,
        user_sub: str,
        purchase_id: str,
        checkout_jwk: dict[str, Any],
        checkout_jti: str | None = None,
    ) -> str | None:
        """Append one binding row for the caller's own purchase; return its id.

        Returns ``None`` when no purchase matched (unknown purchase *or* a purchase
        owned by someone else) so the caller can fail closed without leaking which of
        the two it was.

        Three statements in one transaction: insert the binding, keep
        ``purchases.checkout_jwk`` as the mirror the pending-delete guards read, and
        evict every unconsumed binding past ``MAX_UNCONSUMED_CHECKOUT_BINDINGS``
        (newest kept). The eviction is what bounds signature-verify work per
        ``checkout-complete``, so it is part of the write, not a background sweep.
        """
        normalized_sub = (user_sub or "").strip()
        pid = (purchase_id or "").strip()
        if not normalized_sub or not pid:
            return None
        normalized_jti = checkout_jti.strip() if isinstance(checkout_jti, str) else ""
        if len(normalized_jti) > _CART_ID_MAX_LENGTH:
            logger.warning(
                "checkout_jti_too_long purchase_id=%s length=%s",
                pid,
                len(normalized_jti),
            )
            normalized_jti = ""
        conn = self._connection()

        def body() -> str | None:
            cur = conn.cursor()
            cur.execute(
                _INSERT_CHECKOUT_BINDING_FOR_USER_SQL,
                (
                    json.dumps(checkout_jwk),
                    pid,
                    normalized_sub,
                    self._deployment_environment,
                ),
            )
            inserted = cur.fetchone()
            if inserted is None:
                # Unknown purchase or another student's: nothing was written.
                return None
            cur.execute(
                _SET_CHECKOUT_JWK_FOR_USER_SQL,
                (
                    json.dumps(checkout_jwk),
                    normalized_jti or None,
                    pid,
                    normalized_sub,
                    self._deployment_environment,
                ),
            )
            # Keep the newest MAX_UNCONSUMED bindings; evict the rest. One statement, so
            # there is no window where the set is larger than the cap.
            cur.execute(
                _DELETE_SUPERSEDED_CHECKOUT_BINDINGS_SQL,
                (pid, pid, MAX_UNCONSUMED_CHECKOUT_BINDINGS),
            )
            return str(inserted[0])

        return run_transaction(conn, body)

    def get_checkout_bindings_for_user(
        self,
        user_sub: str,
        purchase_id: str,
    ) -> dict[str, Any] | None:
        """Read the unconsumed bindings (newest first) plus amount/currency/status/consumed.

        ``None`` means the purchase is unknown *or* belongs to someone else — the two
        are deliberately indistinguishable. The join on ``purchases`` is what enforces
        that, so a foreign purchase reads no bindings at all.

        ``checkout_jwk`` is the legacy single-key mirror, returned alongside ``bindings``
        so an **older** edge — one that predates the ``bindings`` list and the ``settle``
        op — still verifies during a catalog-first deploy window. ``None`` when the mirror
        is NULL; the caller omits the key then, so no ``None`` ever reaches the edge.
        """
        normalized_sub = (user_sub or "").strip()
        pid = (purchase_id or "").strip()
        if not normalized_sub or not pid:
            return None
        cur = self._execute(
            _GET_PURCHASE_CHECKOUT_STATE_FOR_USER_SQL,
            (pid, normalized_sub, self._deployment_environment),
        )
        row = cur.fetchone()
        if row is None:
            return None
        amount_minor, currency, status, consumed, mirror_jwk = row
        cur.execute(
            _LIST_UNCONSUMED_CHECKOUT_BINDINGS_SQL,
            (
                pid,
                normalized_sub,
                self._deployment_environment,
                MAX_UNCONSUMED_CHECKOUT_BINDINGS,
            ),
        )
        bindings: list[dict[str, Any]] = []
        for binding_row in cur.fetchall() or []:
            binding_id, checkout_jwk = binding_row
            parsed_jwk = _jsonb_to_dict(checkout_jwk)
            if parsed_jwk is None:
                # A row without a usable key can verify nothing; skip it rather than
                # handing the edge an object it would have to reject.
                continue
            bindings.append({"binding_id": str(binding_id), "checkout_jwk": parsed_jwk})
        already_consumed = False
        if not bindings and not consumed:
            # Nothing usable left to verify but the purchase is not settled. Two cases,
            # both of which must not degrade to a bad-token ``400``:
            #   * a binding was redeemed and the settle step did not finish -> ``409``;
            #   * bindings exist but their JWK is unusable (skipped above) -> a form was
            #     issued, so the caller must not be told its token is simply wrong.
            cur.execute(_ANY_CHECKOUT_BINDING_SQL, (pid,))
            already_consumed = cur.fetchone() is not None
        result: dict[str, Any] = {
            "bindings": bindings,
            "amount_minor": int(amount_minor),
            "currency": str(currency),
            "status": str(status),
            "consumed": bool(consumed) or already_consumed,
        }
        legacy_jwk = _jsonb_to_dict(mirror_jwk)
        if legacy_jwk is not None:
            # Additive, read-only compatibility for an edge that predates ``bindings``.
            result["checkout_jwk"] = legacy_jwk
        return result

    def consume_checkout_binding_for_user(
        self,
        user_sub: str,
        purchase_id: str,
        binding_id: str,
    ) -> bool:
        """Atomically claim one binding; ``True`` only for the first caller."""
        normalized_sub = (user_sub or "").strip()
        pid = (purchase_id or "").strip()
        bid = (binding_id or "").strip()
        if not normalized_sub or not pid or not bid:
            return False
        conn = self._connection()

        def body() -> bool:
            cur = conn.cursor()
            cur.execute(
                _CONSUME_CHECKOUT_BINDING_FOR_USER_SQL,
                (
                    bid,
                    pid,
                    pid,
                    normalized_sub,
                    self._deployment_environment,
                ),
            )
            return cur.fetchone() is not None

        return run_transaction(conn, body)

    def settle_checkout_purchase_for_user(
        self,
        user_sub: str,
        purchase_id: str,
    ) -> bool:
        """Flip the purchase-level settle guard; ``True`` only for the first callback.

        This stays the single source of truth for ``409 already_completed``: per-binding
        ``consumed_at`` records which form was redeemed, this records that the purchase
        settled at all.
        """
        normalized_sub = (user_sub or "").strip()
        pid = (purchase_id or "").strip()
        if not normalized_sub or not pid:
            return False
        conn = self._connection()

        def body() -> bool:
            cur = conn.cursor()
            cur.execute(
                _SETTLE_CHECKOUT_PURCHASE_SQL,
                (normalized_sub, pid, self._deployment_environment),
            )
            return cur.fetchone() is not None

        return run_transaction(conn, body)
