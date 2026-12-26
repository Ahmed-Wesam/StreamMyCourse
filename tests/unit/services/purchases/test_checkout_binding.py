"""Bank al Etihad Slice 2: one ``app.checkout_bindings`` row per capture context.

A second ``checkout-session`` for the same pending purchase used to overwrite the
row's single ``checkout_jwk``, so paying on the older form failed forever with
``400 invalid_result_token``. The JWK now lives in ``app.checkout_bindings`` — one
row per capture context — and the catalog drives it through
``billing.checkout_binding``:

* ``persist`` - insert a binding row for the caller's purchase (capped at 3)
* ``load``    - read the unconsumed bindings, newest first, plus the settle flag
* ``consume`` - mark exactly one binding consumed (replay guard)
* ``settle``  - flip ``purchases.checkout_consumed_at`` once (409 source of truth)

Every op is scoped to ``userSub`` through a join on ``purchases``: a foreign
purchase must be indistinguishable from a missing one.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, List, Optional, Sequence, Tuple
from unittest.mock import MagicMock

import pytest

from services.purchases.checkout_service import PurchaseCheckoutService
from services.purchases.repo import (
    MAX_UNCONSUMED_CHECKOUT_BINDINGS,
    PurchaseRdsRepository,
)

USER_SUB = "student-sub"
OTHER_USER_SUB = "other-student-sub"
PURCHASE_ID = "c0000000-0000-4000-8000-000000000001"
BINDING_ID = "d0000000-0000-4000-8000-000000000001"
OLDER_BINDING_ID = "d0000000-0000-4000-8000-000000000002"
FOURTH_BINDING_ID = "d0000000-0000-4000-8000-000000000004"
CHECKOUT_JWK: dict[str, Any] = {
    "kty": "RSA",
    "n": "sXchKf0e2Q",
    "e": "AQAB",
    "kid": "flx-checkout-1",
}
OLDER_CHECKOUT_JWK: dict[str, Any] = {**CHECKOUT_JWK, "kid": "flx-checkout-0"}
# Acquirer-minted capture-context id: the one reconciliation key guaranteed to exist
# on the bank's side (see plans/billing-charged-no-access-hardening.md, slice 0).
CHECKOUT_JTI = "5b1e0f8a-3c1d-4f77-9a10-0d2e6b7c8a91"
# Three covers two tabs plus one reload; the cap is what bounds verify work per request.
# Pinned as a literal on purpose: a silent change to the cap is a security change.
MAX_UNCONSUMED = 3


@dataclass
class FakeCursor:
    executions: List[Tuple[str, Tuple[Any, ...]]] = field(default_factory=list)
    fetchone_results: List[Optional[Tuple[Any, ...]]] = field(default_factory=list)
    fetchall_results: List[List[Tuple[Any, ...]]] = field(default_factory=list)
    rowcount: int = 0

    def execute(self, sql: str, params: Sequence[Any] = ()) -> None:
        self.executions.append((sql, tuple(params)))

    def fetchone(self) -> Optional[Tuple[Any, ...]]:
        if self.fetchone_results:
            return self.fetchone_results.pop(0)
        return None

    def fetchall(self) -> List[Tuple[Any, ...]]:
        if self.fetchall_results:
            return self.fetchall_results.pop(0)
        return []


@dataclass
class FakeConn:
    cursor_obj: FakeCursor = field(default_factory=FakeCursor)
    committed: int = 0
    rolled_back: int = 0
    autocommit: bool = True

    def cursor(self) -> FakeCursor:
        return self.cursor_obj

    def commit(self) -> None:
        self.committed += 1

    def rollback(self) -> None:
        self.rolled_back += 1


def _service() -> tuple[PurchaseCheckoutService, PurchaseRdsRepository, FakeConn]:
    conn = FakeConn()
    repo = PurchaseRdsRepository(lambda: conn, deployment_environment="dev")
    return PurchaseCheckoutService(repo), repo, conn


def _sql_compact(sql: str) -> str:
    return " ".join(sql.lower().split())


def _statements(conn: FakeConn, prefix: str) -> List[Tuple[str, Tuple[Any, ...]]]:
    return [
        (sql, params)
        for sql, params in conn.cursor_obj.executions
        if _sql_compact(sql).startswith(prefix)
    ]


def _only(conn: FakeConn, prefix: str) -> Tuple[str, Tuple[Any, ...]]:
    found = _statements(conn, prefix)
    assert len(found) == 1, f"expected exactly one {prefix!r} statement, got {found!r}"
    return found[0]


class TestPersistCheckoutBindingRow:
    def test_persist_inserts_a_binding_row_for_the_owned_purchase(self) -> None:
        svc, _repo, conn = _service()
        conn.cursor_obj.fetchone_results = [(BINDING_ID,), (PURCHASE_ID,)]

        result = svc.persist_checkout_binding(
            USER_SUB,
            purchase_id=PURCHASE_ID,
            checkout_jwk=CHECKOUT_JWK,
        )

        assert result == {"stored": True, "bindingId": BINDING_ID}
        sql, params = _only(conn, "insert into checkout_bindings")
        compact = _sql_compact(sql)
        # One row per capture context, scoped to the caller's own purchase.
        assert "checkout_jwk" in compact
        assert "user_sub = %s" in compact
        assert "returning id" in compact
        assert json.loads(params[0]) == CHECKOUT_JWK
        assert PURCHASE_ID in params
        assert USER_SUB in params
        assert conn.committed == 1

    def test_two_persists_create_two_binding_rows(self) -> None:
        """The bug: two tabs used to share one ``purchases.checkout_jwk`` cell."""
        svc, _repo, conn = _service()

        conn.cursor_obj.fetchone_results = [(BINDING_ID,), (PURCHASE_ID,)]
        first = svc.persist_checkout_binding(
            USER_SUB, purchase_id=PURCHASE_ID, checkout_jwk=CHECKOUT_JWK
        )
        conn.cursor_obj.fetchone_results = [(OLDER_BINDING_ID,), (PURCHASE_ID,)]
        second = svc.persist_checkout_binding(
            USER_SUB, purchase_id=PURCHASE_ID, checkout_jwk=OLDER_CHECKOUT_JWK
        )

        assert first == {"stored": True, "bindingId": BINDING_ID}
        assert second == {"stored": True, "bindingId": OLDER_BINDING_ID}
        inserts = _statements(conn, "insert into checkout_bindings")
        assert len(inserts) == 2, inserts
        # Each capture context keeps its own key: neither insert overwrites the other.
        assert json.loads(inserts[0][1][0]) == CHECKOUT_JWK
        assert json.loads(inserts[1][1][0]) == OLDER_CHECKOUT_JWK

    def test_persist_rejects_purchase_owned_by_another_user(self) -> None:
        """IDOR guard: the INSERT..SELECT is scoped to userSub, so a foreign row is a miss."""
        svc, _repo, conn = _service()
        conn.cursor_obj.fetchone_results = [None]

        with pytest.raises(ValueError, match="not found"):
            svc.persist_checkout_binding(
                OTHER_USER_SUB,
                purchase_id=PURCHASE_ID,
                checkout_jwk=CHECKOUT_JWK,
            )

        sql, params = _only(conn, "insert into checkout_bindings")
        assert "user_sub = %s" in _sql_compact(sql)
        assert OTHER_USER_SUB in params

    def test_persist_keeps_the_purchases_checkout_jwk_mirror(self) -> None:
        """Transitional mirror: the slice-1 delete guards still key on ``checkout_jwk``.

        Until ``0008`` drops the column, a pending row that reached the acquirer must
        keep ``checkout_jwk`` set or the TTL delete and the rollback delete could remove
        it again (and ``ON DELETE CASCADE`` would take its bindings with it).
        """
        svc, _repo, conn = _service()
        conn.cursor_obj.fetchone_results = [(BINDING_ID,), (PURCHASE_ID,)]

        svc.persist_checkout_binding(
            USER_SUB, purchase_id=PURCHASE_ID, checkout_jwk=CHECKOUT_JWK
        )

        sql, params = _only(conn, "update purchases")
        assert "checkout_jwk = %s::jsonb" in _sql_compact(sql)
        assert json.loads(params[0]) == CHECKOUT_JWK

    def test_persist_and_consume_do_not_touch_reservation_ttl(self) -> None:
        """``updated_at`` is the pending-reservation TTL clock; binding ops must not move it."""
        svc, _repo, conn = _service()

        conn.cursor_obj.fetchone_results = [(BINDING_ID,), (PURCHASE_ID,)]
        svc.persist_checkout_binding(
            USER_SUB, purchase_id=PURCHASE_ID, checkout_jwk=CHECKOUT_JWK
        )
        for sql, _params in conn.cursor_obj.executions:
            assert "updated_at" not in _sql_compact(sql)

        conn.cursor_obj.executions.clear()
        conn.cursor_obj.fetchone_results = [(BINDING_ID,)]
        svc.consume_checkout_binding(
            USER_SUB, purchase_id=PURCHASE_ID, binding_id=BINDING_ID
        )
        for sql, _params in conn.cursor_obj.executions:
            assert "updated_at" not in _sql_compact(sql)


class TestPersistCheckoutJti:
    """Slice 0: the acquirer-minted ``jti`` rides along with the JWK.

    ``purchases.cart_id`` is the unused column that is exactly "provider cart/session
    reference", so the jti is stored there without a migration.
    """

    def test_persist_stores_checkout_jti_in_cart_id(self) -> None:
        svc, _repo, conn = _service()
        conn.cursor_obj.fetchone_results = [(BINDING_ID,), (PURCHASE_ID,)]

        result = svc.persist_checkout_binding(
            USER_SUB,
            purchase_id=PURCHASE_ID,
            checkout_jwk=CHECKOUT_JWK,
            checkout_jti=CHECKOUT_JTI,
        )

        assert result == {"stored": True, "bindingId": BINDING_ID}
        sql, params = _only(conn, "update purchases")
        compact = _sql_compact(sql)
        assert "cart_id = coalesce(%s, cart_id)" in compact
        assert "checkout_jwk = %s::jsonb" in compact
        assert json.loads(params[0]) == CHECKOUT_JWK
        # jti follows the JWK document, matching the SET clause order.
        assert params[1] == CHECKOUT_JTI

    def test_persist_without_jti_leaves_cart_id_untouched(self) -> None:
        """``COALESCE(NULL, cart_id)`` keeps an earlier jti when a later call omits it."""
        svc, _repo, conn = _service()
        conn.cursor_obj.fetchone_results = [(BINDING_ID,), (PURCHASE_ID,)]

        svc.persist_checkout_binding(
            USER_SUB,
            purchase_id=PURCHASE_ID,
            checkout_jwk=CHECKOUT_JWK,
        )

        _sql, params = _only(conn, "update purchases")
        assert params[1] is None
        assert json.loads(params[0]) == CHECKOUT_JWK

    def test_persist_ignores_non_string_jti(self) -> None:
        """A malformed jti must not fail a checkout that already reached the acquirer."""
        svc, _repo, conn = _service()
        conn.cursor_obj.fetchone_results = [(BINDING_ID,), (PURCHASE_ID,)]

        svc.persist_checkout_binding(
            USER_SUB,
            purchase_id=PURCHASE_ID,
            checkout_jwk=CHECKOUT_JWK,
            checkout_jti={"not": "a string"},  # type: ignore[arg-type]
        )

        _sql, params = _only(conn, "update purchases")
        assert params[1] is None

    def test_persist_drops_jti_that_does_not_fit_cart_id(self) -> None:
        """``cart_id`` is ``VARCHAR(255)``; storing a longer id would raise *after* capture.

        That is precisely the charged-but-no-access path this work removes, so an
        over-long id is dropped rather than truncated — a truncated key cannot be
        searched in the bank portal.
        """
        svc, _repo, conn = _service()
        conn.cursor_obj.fetchone_results = [(BINDING_ID,), (PURCHASE_ID,)]

        svc.persist_checkout_binding(
            USER_SUB,
            purchase_id=PURCHASE_ID,
            checkout_jwk=CHECKOUT_JWK,
            checkout_jti="j" * 256,
        )

        _sql, params = _only(conn, "update purchases")
        assert params[1] is None
        assert json.loads(params[0]) == CHECKOUT_JWK

    def test_persist_keeps_jti_that_fits_cart_id(self) -> None:
        svc, _repo, conn = _service()
        conn.cursor_obj.fetchone_results = [(BINDING_ID,), (PURCHASE_ID,)]
        boundary = "j" * 255

        svc.persist_checkout_binding(
            USER_SUB,
            purchase_id=PURCHASE_ID,
            checkout_jwk=CHECKOUT_JWK,
            checkout_jti=boundary,
        )

        _sql, params = _only(conn, "update purchases")
        assert params[1] == boundary


class TestBindingCap:
    """Cap the unconsumed bindings per purchase so verify work per request is bounded.

    Each ``checkout-session`` inserts a row, so an unauthenticated-ish loop could
    otherwise make every ``checkout-complete`` verify hundreds of signatures.
    """

    def test_fourth_persist_supersedes_the_oldest_unconsumed_binding(self) -> None:
        svc, _repo, conn = _service()
        conn.cursor_obj.fetchone_results = [(FOURTH_BINDING_ID,), (PURCHASE_ID,)]

        svc.persist_checkout_binding(
            USER_SUB, purchase_id=PURCHASE_ID, checkout_jwk=CHECKOUT_JWK
        )

        delete_sql, delete_params = _only(conn, "delete from checkout_bindings")
        compact = _sql_compact(delete_sql)
        # Keep the newest N unconsumed rows; everything older is the eviction victim.
        assert "id not in (" in compact
        assert "order by created_at desc" in compact
        assert "limit %s" in compact
        assert "consumed_at is null" in compact
        assert delete_params == (PURCHASE_ID, PURCHASE_ID, MAX_UNCONSUMED)
        # The literal cap the plan fixes: three concurrent forms, newest kept.
        assert delete_params[2] == 3
        assert MAX_UNCONSUMED_CHECKOUT_BINDINGS == 3

    def test_persist_evicts_in_the_same_statement_as_the_keep_list(self) -> None:
        """One DELETE, not read-then-write: the unconsumed set is never over the cap."""
        svc, _repo, conn = _service()
        conn.cursor_obj.fetchone_results = [(FOURTH_BINDING_ID,), (PURCHASE_ID,)]

        svc.persist_checkout_binding(
            USER_SUB, purchase_id=PURCHASE_ID, checkout_jwk=CHECKOUT_JWK
        )

        assert len(_statements(conn, "delete from checkout_bindings")) == 1
        # Insert, mirror, evict — three statements, no separate cap SELECT.
        assert [s for s, _ in conn.cursor_obj.executions] and len(
            conn.cursor_obj.executions
        ) == 3
        assert _statements(conn, "select") == []

    def test_consumed_bindings_are_never_evicted(self) -> None:
        """A consumed row is the record of which form was redeemed: audit, not garbage."""
        svc, _repo, conn = _service()
        conn.cursor_obj.fetchone_results = [(FOURTH_BINDING_ID,), (PURCHASE_ID,)]

        svc.persist_checkout_binding(
            USER_SUB, purchase_id=PURCHASE_ID, checkout_jwk=CHECKOUT_JWK
        )

        delete_sql, _params = _only(conn, "delete from checkout_bindings")
        compact = _sql_compact(delete_sql)
        assert compact.count("consumed_at is null") == 2


class TestLoadCheckoutBindings:
    def test_load_returns_unconsumed_bindings_newest_first(self) -> None:
        svc, _repo, conn = _service()
        conn.cursor_obj.fetchone_results = [(50_000, "JOD", "pending", False, None)]
        conn.cursor_obj.fetchall_results = [
            [(OLDER_BINDING_ID, OLDER_CHECKOUT_JWK), (BINDING_ID, CHECKOUT_JWK)]
        ]

        result = svc.load_checkout_bindings(USER_SUB, purchase_id=PURCHASE_ID)

        assert result == {
            "bindings": [
                {"bindingId": OLDER_BINDING_ID, "checkoutJwk": OLDER_CHECKOUT_JWK},
                {"bindingId": BINDING_ID, "checkoutJwk": CHECKOUT_JWK},
            ],
            "amountMinor": 50_000,
            "currency": "JOD",
            "consumed": False,
            "status": "pending",
        }
        sql, params = _only(conn, "select b.id::text")
        compact = _sql_compact(sql)
        # Selection is scoped by the join on purchases, so a foreign purchase reads nothing.
        assert "join purchases p on p.id = b.purchase_id" in compact
        assert "p.user_sub = %s" in compact
        assert "b.consumed_at is null" in compact
        assert "order by b.created_at desc" in compact
        assert USER_SUB in params
        assert PURCHASE_ID in params
        assert MAX_UNCONSUMED in params

    def test_load_returns_not_found_for_other_user(self) -> None:
        svc, _repo, conn = _service()
        conn.cursor_obj.fetchone_results = [None]

        result = svc.load_checkout_bindings(OTHER_USER_SUB, purchase_id=PURCHASE_ID)

        assert result == {"blockReason": "not_found"}
        assert "bindings" not in result
        # A foreign purchase is indistinguishable from a missing one: no second query.
        assert len(conn.cursor_obj.executions) == 1
        _, params = _only(conn, "select")
        assert OTHER_USER_SUB in params

    def test_load_returns_empty_bindings_for_purchase_without_one(self) -> None:
        svc, _repo, conn = _service()
        conn.cursor_obj.fetchone_results = [(50_000, "JOD", "pending", False, None)]
        conn.cursor_obj.fetchall_results = [[]]

        result = svc.load_checkout_bindings(USER_SUB, purchase_id=PURCHASE_ID)

        assert result["bindings"] == []
        assert result["amountMinor"] == 50_000

    def test_load_reports_the_purchase_settle_flag(self) -> None:
        """``purchases.checkout_consumed_at`` stays the 409 source of truth."""
        svc, _repo, conn = _service()
        conn.cursor_obj.fetchone_results = [(150_000, "JOD", "paid", True, None)]
        conn.cursor_obj.fetchall_results = [[]]

        result = svc.load_checkout_bindings(USER_SUB, purchase_id=PURCHASE_ID)

        assert result == {
            "bindings": [],
            "amountMinor": 150_000,
            "currency": "JOD",
            "consumed": True,
            "status": "paid",
        }

    def test_load_reports_consumed_when_a_binding_was_redeemed_but_settle_did_not_finish(
        self,
    ) -> None:
        """A half-finished settle must still answer 409 on retry, not degrade to a 400.

        Sequence: ``checkout-complete`` consumes the binding, then the settle call fails.
        ``purchases.checkout_consumed_at`` is still NULL and no unconsumed binding remains,
        so without this the retry would look like a purchase that never had a form.
        """
        svc, _repo, conn = _service()
        conn.cursor_obj.fetchone_results = [(50_000, "JOD", "pending", False, None), (1,)]
        conn.cursor_obj.fetchall_results = [[]]

        result = svc.load_checkout_bindings(USER_SUB, purchase_id=PURCHASE_ID)

        assert result["bindings"] == []
        assert result["consumed"] is True
        check_sql, check_params = _only(conn, "select 1")
        # Deliberately *any* binding, not only a consumed one: a row whose JWK is
        # unusable is skipped while reading the list, and that purchase had a form too.
        assert "consumed_at is not null" not in _sql_compact(check_sql)
        assert check_params == (PURCHASE_ID,)

    def test_load_reports_consumed_when_bindings_exist_but_none_is_usable(self) -> None:
        """An unusable JWK must not turn a real form into a plain bad-token 400.

        The list read skips a row whose ``checkout_jwk`` is not an object, so the
        candidate list can be empty while the purchase did issue a form. Without the
        probe the caller would be told its token is simply wrong (400) instead of
        ``409 already_completed``.
        """
        svc, _repo, conn = _service()
        conn.cursor_obj.fetchone_results = [(50_000, "JOD", "pending", False, None), (1,)]
        conn.cursor_obj.fetchall_results = [[(BINDING_ID, None)]]

        result = svc.load_checkout_bindings(USER_SUB, purchase_id=PURCHASE_ID)

        assert result["bindings"] == []
        assert result["consumed"] is True

    def test_load_does_not_probe_consumed_bindings_when_one_is_still_unconsumed(self) -> None:
        """The extra probe is only for the empty-list case, not the hot path."""
        svc, _repo, conn = _service()
        conn.cursor_obj.fetchone_results = [(50_000, "JOD", "pending", False, None)]
        conn.cursor_obj.fetchall_results = [[(BINDING_ID, CHECKOUT_JWK)]]

        svc.load_checkout_bindings(USER_SUB, purchase_id=PURCHASE_ID)

        assert _statements(conn, "select 1") == []

    def test_load_returns_the_legacy_checkout_jwk_mirror(self) -> None:
        """Deploy-order compatibility (flaw 16): an *old* edge still reads ``checkoutJwk``.

        ``bindings`` and the ``settle`` op landed together, so a new edge pointed at an
        old catalog fails every completion with a hard ``503``. The reverse window — a
        catalog deployed before the edge — is survivable only if the catalog still
        answers the pre-``bindings`` shape, so the ``purchases.checkout_jwk`` mirror
        (which ``persist`` keeps writing) is returned alongside the list.
        """
        svc, _repo, conn = _service()
        conn.cursor_obj.fetchone_results = [
            (50_000, "JOD", "pending", False, CHECKOUT_JWK)
        ]
        conn.cursor_obj.fetchall_results = [[(BINDING_ID, CHECKOUT_JWK)]]

        result = svc.load_checkout_bindings(USER_SUB, purchase_id=PURCHASE_ID)

        assert result["checkoutJwk"] == CHECKOUT_JWK
        # The mirror rides on the existing user_sub-scoped read: no second query, and no
        # way to reach another student's key.
        state_sql, state_params = _only(conn, "select amount_minor")
        assert "checkout_jwk" in _sql_compact(state_sql)
        assert state_params == (PURCHASE_ID, USER_SUB, "dev")

    def test_load_omits_the_legacy_checkout_jwk_when_the_mirror_is_null(self) -> None:
        """No mirror means no key at all — never ``None`` under the legacy field name."""
        svc, _repo, conn = _service()
        conn.cursor_obj.fetchone_results = [(50_000, "JOD", "pending", False, None)]
        conn.cursor_obj.fetchall_results = [[]]

        result = svc.load_checkout_bindings(USER_SUB, purchase_id=PURCHASE_ID)

        assert "checkoutJwk" not in result

    def test_load_normalizes_jsonb_returned_as_text(self) -> None:
        """Some drivers hand back ``jsonb`` as text; the edge must still get an object."""
        svc, _repo, conn = _service()
        conn.cursor_obj.fetchone_results = [(50_000, "JOD", "pending", False, None)]
        conn.cursor_obj.fetchall_results = [[(BINDING_ID, json.dumps(CHECKOUT_JWK))]]

        result = svc.load_checkout_bindings(USER_SUB, purchase_id=PURCHASE_ID)

        assert result["bindings"] == [
            {"bindingId": BINDING_ID, "checkoutJwk": CHECKOUT_JWK}
        ]


class TestConsumeCheckoutBinding:
    def test_consume_marks_exactly_one_binding(self) -> None:
        svc, _repo, conn = _service()
        conn.cursor_obj.fetchone_results = [(BINDING_ID,)]

        result = svc.consume_checkout_binding(
            USER_SUB, purchase_id=PURCHASE_ID, binding_id=BINDING_ID
        )

        assert result == {"consumed": True}
        sql, params = _only(conn, "update checkout_bindings")
        compact = _sql_compact(sql)
        assert "consumed_at is null" in compact
        assert "id = %s::uuid" in compact
        assert "returning id" in compact
        assert params[0] == BINDING_ID
        assert USER_SUB in params
        assert conn.committed == 1

    def test_consume_returns_false_when_already_consumed(self) -> None:
        """Replay guard: the conditional UPDATE matches no row on the second attempt."""
        svc, _repo, conn = _service()
        conn.cursor_obj.fetchone_results = [None]

        result = svc.consume_checkout_binding(
            USER_SUB, purchase_id=PURCHASE_ID, binding_id=BINDING_ID
        )

        assert result == {"consumed": False}
        sql, _ = _only(conn, "update checkout_bindings")
        assert "consumed_at is null" in _sql_compact(sql)

    def test_consume_scopes_to_user_sub(self) -> None:
        svc, _repo, conn = _service()
        conn.cursor_obj.fetchone_results = [None]

        result = svc.consume_checkout_binding(
            OTHER_USER_SUB, purchase_id=PURCHASE_ID, binding_id=BINDING_ID
        )

        assert result == {"consumed": False}
        sql, params = _only(conn, "update checkout_bindings")
        compact = _sql_compact(sql)
        assert "user_sub = %s" in compact
        assert OTHER_USER_SUB in params
        # No read-then-write: the ownership check rides inside the single UPDATE
        # (``IN (SELECT ...)`` over purchases), so there is no separate SELECT to race.
        assert len(conn.cursor_obj.executions) == 1
        assert compact.startswith("update checkout_bindings")


class TestSettleCheckoutPurchase:
    def test_settle_flips_checkout_consumed_at_once(self) -> None:
        svc, _repo, conn = _service()
        conn.cursor_obj.fetchone_results = [(PURCHASE_ID,)]

        result = svc.settle_checkout_purchase(USER_SUB, purchase_id=PURCHASE_ID)

        assert result == {"settled": True}
        sql, params = _only(conn, "update purchases")
        compact = _sql_compact(sql)
        assert "checkout_consumed_at is null" in compact
        assert "returning id" in compact
        assert USER_SUB in params
        assert PURCHASE_ID in params

    def test_settle_returns_false_when_already_settled(self) -> None:
        svc, _repo, conn = _service()
        conn.cursor_obj.fetchone_results = [None]

        result = svc.settle_checkout_purchase(USER_SUB, purchase_id=PURCHASE_ID)

        assert result == {"settled": False}

    def test_settle_does_not_touch_reservation_ttl(self) -> None:
        svc, _repo, conn = _service()
        conn.cursor_obj.fetchone_results = [(PURCHASE_ID,)]

        svc.settle_checkout_purchase(USER_SUB, purchase_id=PURCHASE_ID)

        sql, _params = _only(conn, "update purchases")
        assert "updated_at" not in _sql_compact(sql)


class TestCheckoutBindingHandlerValidation:
    def test_binding_requires_user_sub(self) -> None:
        from services.purchases.internal_checkout import handle_internal_checkout_binding

        mock_svc = MagicMock()
        with pytest.raises(ValueError, match="userSub"):
            handle_internal_checkout_binding(
                {"op": "load", "purchaseId": PURCHASE_ID},
                checkout_service=mock_svc,
            )
        mock_svc.load_checkout_bindings.assert_not_called()

    def test_binding_requires_purchase_id(self) -> None:
        from services.purchases.internal_checkout import handle_internal_checkout_binding

        mock_svc = MagicMock()
        with pytest.raises(ValueError, match="purchaseId"):
            handle_internal_checkout_binding(
                {"op": "load", "userSub": USER_SUB},
                checkout_service=mock_svc,
            )
        mock_svc.load_checkout_bindings.assert_not_called()

    def test_binding_rejects_unknown_op(self) -> None:
        from services.purchases.internal_checkout import handle_internal_checkout_binding

        with pytest.raises(ValueError, match="op"):
            handle_internal_checkout_binding(
                {"op": "delete", "userSub": USER_SUB, "purchaseId": PURCHASE_ID},
                checkout_service=MagicMock(),
            )

    def test_consume_requires_binding_id(self) -> None:
        from services.purchases.internal_checkout import handle_internal_checkout_binding

        mock_svc = MagicMock()
        with pytest.raises(ValueError, match="bindingId"):
            handle_internal_checkout_binding(
                {"op": "consume", "userSub": USER_SUB, "purchaseId": PURCHASE_ID},
                checkout_service=mock_svc,
            )
        mock_svc.consume_checkout_binding.assert_not_called()


class TestCheckoutBindingHandlerDispatch:
    def test_persist_op_dispatches_to_service(self) -> None:
        from services.purchases.internal_checkout import handle_internal_checkout_binding

        mock_svc = MagicMock()
        mock_svc.persist_checkout_binding.return_value = {
            "stored": True,
            "bindingId": BINDING_ID,
        }

        out = handle_internal_checkout_binding(
            {
                "op": "persist",
                "userSub": USER_SUB,
                "purchaseId": PURCHASE_ID,
                "checkoutJwk": CHECKOUT_JWK,
            },
            checkout_service=mock_svc,
        )

        assert out == {"stored": True, "bindingId": BINDING_ID}
        mock_svc.persist_checkout_binding.assert_called_once_with(
            USER_SUB,
            purchase_id=PURCHASE_ID,
            checkout_jwk=CHECKOUT_JWK,
            checkout_jti=None,
        )

    def test_persist_op_threads_checkout_jti(self) -> None:
        """Slice 0: the edge sends the acquirer-minted ``jti``; the handler must forward it."""
        from services.purchases.internal_checkout import handle_internal_checkout_binding

        mock_svc = MagicMock()
        mock_svc.persist_checkout_binding.return_value = {"stored": True}

        handle_internal_checkout_binding(
            {
                "op": "persist",
                "userSub": USER_SUB,
                "purchaseId": PURCHASE_ID,
                "checkoutJwk": CHECKOUT_JWK,
                "checkoutJti": CHECKOUT_JTI,
            },
            checkout_service=mock_svc,
        )

        mock_svc.persist_checkout_binding.assert_called_once_with(
            USER_SUB,
            purchase_id=PURCHASE_ID,
            checkout_jwk=CHECKOUT_JWK,
            checkout_jti=CHECKOUT_JTI,
        )

    def test_persist_op_ignores_non_string_checkout_jti(self) -> None:
        from services.purchases.internal_checkout import handle_internal_checkout_binding

        mock_svc = MagicMock()
        mock_svc.persist_checkout_binding.return_value = {"stored": True}

        handle_internal_checkout_binding(
            {
                "op": "persist",
                "userSub": USER_SUB,
                "purchaseId": PURCHASE_ID,
                "checkoutJwk": CHECKOUT_JWK,
                "checkoutJti": 12345,
            },
            checkout_service=mock_svc,
        )

        mock_svc.persist_checkout_binding.assert_called_once_with(
            USER_SUB,
            purchase_id=PURCHASE_ID,
            checkout_jwk=CHECKOUT_JWK,
            checkout_jti=None,
        )

    def test_load_op_dispatches_to_service(self) -> None:
        from services.purchases.internal_checkout import handle_internal_checkout_binding

        mock_svc = MagicMock()
        mock_svc.load_checkout_bindings.return_value = {"blockReason": "not_found"}

        out = handle_internal_checkout_binding(
            {"op": "load", "userSub": USER_SUB, "purchaseId": PURCHASE_ID},
            checkout_service=mock_svc,
        )

        assert out == {"blockReason": "not_found"}
        mock_svc.load_checkout_bindings.assert_called_once_with(
            USER_SUB,
            purchase_id=PURCHASE_ID,
        )

    def test_consume_op_threads_binding_id(self) -> None:
        from services.purchases.internal_checkout import handle_internal_checkout_binding

        mock_svc = MagicMock()
        mock_svc.consume_checkout_binding.return_value = {"consumed": True}

        out = handle_internal_checkout_binding(
            {
                "op": "consume",
                "userSub": USER_SUB,
                "purchaseId": PURCHASE_ID,
                "bindingId": BINDING_ID,
            },
            checkout_service=mock_svc,
        )

        assert out == {"consumed": True}
        mock_svc.consume_checkout_binding.assert_called_once_with(
            USER_SUB,
            purchase_id=PURCHASE_ID,
            binding_id=BINDING_ID,
        )

    def test_settle_op_dispatches_to_service(self) -> None:
        from services.purchases.internal_checkout import handle_internal_checkout_binding

        mock_svc = MagicMock()
        mock_svc.settle_checkout_purchase.return_value = {"settled": True}

        out = handle_internal_checkout_binding(
            {"op": "settle", "userSub": USER_SUB, "purchaseId": PURCHASE_ID},
            checkout_service=mock_svc,
        )

        assert out == {"settled": True}
        mock_svc.settle_checkout_purchase.assert_called_once_with(
            USER_SUB,
            purchase_id=PURCHASE_ID,
        )


class TestCheckoutBindingIndexWiring:
    def test_checkout_binding_in_allowed_internal_set(self) -> None:
        import index

        assert index._INTERNAL_BILLING_CHECKOUT_BINDING == "billing.checkout_binding"
        assert "billing.checkout_binding" in index._INTERNAL_EVENTS

    def test_index_dispatches_checkout_binding(self) -> None:
        import index

        expected = {"consumed": True}
        event = {
            "internal": "billing.checkout_binding",
            "op": "consume",
            "userSub": USER_SUB,
            "purchaseId": PURCHASE_ID,
            "bindingId": BINDING_ID,
        }
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(index, "_handle_internal_billing_event", lambda evt: expected)
            out = index.lambda_handler(event, None)

        assert out == expected

    def test_internal_event_router_accepts_checkout_binding(self) -> None:
        import index

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(index, "_handle_internal_billing_event", lambda evt: {"ok": True})
            out = index._handle_internal_event(
                {
                    "internal": "billing.checkout_binding",
                    "op": "load",
                    "userSub": USER_SUB,
                    "purchaseId": PURCHASE_ID,
                }
            )

        assert out == {"ok": True}

    def test_billing_internal_handler_routes_binding_op(self) -> None:
        """``_handle_internal_billing_event`` must route the binding op to its handler."""
        import index

        deps = MagicMock()
        event = {
            "internal": "billing.checkout_binding",
            "op": "settle",
            "userSub": USER_SUB,
            "purchaseId": PURCHASE_ID,
        }
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(index, "load_config", lambda: MagicMock(dsql_endpoint="abc"))
            mp.setattr(index, "warm_aws_deps_if_needed", lambda _cfg: None)
            mp.setattr(index, "get_cached_aws_deps", lambda: deps)
            mp.setattr(
                "services.purchases.internal_checkout.handle_internal_checkout_binding",
                lambda evt, checkout_service: {"settled": True},
            )
            out = index._handle_internal_billing_event(event)

        assert out == {"settled": True}
