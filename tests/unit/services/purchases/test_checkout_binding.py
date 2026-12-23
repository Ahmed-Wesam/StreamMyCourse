"""Bank al Etihad Slice C: catalog internal ``billing.checkout_binding`` ops.

The billing edge Lambda has no database access, so it invokes the catalog with one
of three ops to move a per-checkout JWK through the purchase row:

* ``persist``  - store the capture-context JWK on the caller's pending purchase
* ``load``     - read the JWK plus amount/currency/consumed/status back
* ``consume``  - atomically claim the binding once (replay guard)

Every op is scoped to ``userSub``: a caller must never read or write another
student's checkout binding (IDOR guard), and ``consume`` must be a single
conditional ``UPDATE ... WHERE checkout_consumed_at IS NULL`` so two concurrent
``checkout-complete`` callbacks cannot both win.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, List, Optional, Sequence, Tuple
from unittest.mock import MagicMock, patch

import pytest

from services.purchases.checkout_service import PurchaseCheckoutService
from services.purchases.repo import PurchaseRdsRepository

USER_SUB = "student-sub"
OTHER_USER_SUB = "other-student-sub"
PURCHASE_ID = "c0000000-0000-4000-8000-000000000001"
CHECKOUT_JWK: dict[str, Any] = {
    "kty": "RSA",
    "n": "sXchKf0e2Q",
    "e": "AQAB",
    "kid": "flx-checkout-1",
}


@dataclass
class FakeCursor:
    executions: List[Tuple[str, Tuple[Any, ...]]] = field(default_factory=list)
    fetchone_results: List[Optional[Tuple[Any, ...]]] = field(default_factory=list)
    rowcount: int = 0

    def execute(self, sql: str, params: Sequence[Any] = ()) -> None:
        self.executions.append((sql, tuple(params)))

    def fetchone(self) -> Optional[Tuple[Any, ...]]:
        if self.fetchone_results:
            return self.fetchone_results.pop(0)
        return None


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


def _only_execution(conn: FakeConn) -> Tuple[str, Tuple[Any, ...]]:
    assert len(conn.cursor_obj.executions) == 1, conn.cursor_obj.executions
    return conn.cursor_obj.executions[0]


class TestPersistCheckoutBinding:
    def test_persist_stores_jwk_for_owned_purchase(self) -> None:
        svc, _repo, conn = _service()
        conn.cursor_obj.fetchone_results = [(PURCHASE_ID,)]

        result = svc.persist_checkout_binding(
            USER_SUB,
            purchase_id=PURCHASE_ID,
            checkout_jwk=CHECKOUT_JWK,
        )

        assert result == {"stored": True}
        sql, params = _only_execution(conn)
        compact = _sql_compact(sql)
        assert "update purchases" in compact
        assert "checkout_jwk" in compact
        assert "returning id" in compact
        assert "user_sub = %s" in compact
        # JWK travels as a JSON document bound to the jsonb column.
        assert json.loads(params[0]) == CHECKOUT_JWK
        assert PURCHASE_ID in params
        assert USER_SUB in params
        assert conn.committed == 1

    def test_persist_rejects_purchase_owned_by_another_user(self) -> None:
        """IDOR guard: the UPDATE is scoped to userSub, so a foreign row is a failure."""
        svc, _repo, conn = _service()
        conn.cursor_obj.fetchone_results = [None]

        with pytest.raises(ValueError, match="not found"):
            svc.persist_checkout_binding(
                OTHER_USER_SUB,
                purchase_id=PURCHASE_ID,
                checkout_jwk=CHECKOUT_JWK,
            )

        sql, params = _only_execution(conn)
        assert "user_sub = %s" in _sql_compact(sql)
        assert OTHER_USER_SUB in params

    def test_persist_and_consume_do_not_touch_reservation_ttl(self) -> None:
        """``updated_at`` is the pending-reservation TTL clock; binding ops must not move it."""
        svc, _repo, conn = _service()

        conn.cursor_obj.fetchone_results = [(PURCHASE_ID,)]
        svc.persist_checkout_binding(
            USER_SUB, purchase_id=PURCHASE_ID, checkout_jwk=CHECKOUT_JWK
        )
        persist_sql, _ = conn.cursor_obj.executions[-1]
        assert "updated_at" not in _sql_compact(persist_sql)

        conn.cursor_obj.fetchone_results = [(PURCHASE_ID,)]
        svc.consume_checkout_binding(USER_SUB, purchase_id=PURCHASE_ID)
        consume_sql, _ = conn.cursor_obj.executions[-1]
        assert "updated_at" not in _sql_compact(consume_sql)


class TestLoadCheckoutBinding:
    def test_load_returns_jwk_and_state_for_owner(self) -> None:
        svc, _repo, conn = _service()
        conn.cursor_obj.fetchone_results = [
            (CHECKOUT_JWK, 50_000, "JOD", "pending", False)
        ]

        result = svc.load_checkout_binding(USER_SUB, purchase_id=PURCHASE_ID)

        assert result == {
            "checkoutJwk": CHECKOUT_JWK,
            "amountMinor": 50_000,
            "currency": "JOD",
            "consumed": False,
            "status": "pending",
        }
        sql, params = _only_execution(conn)
        assert "select" in _sql_compact(sql)
        assert USER_SUB in params
        assert PURCHASE_ID in params

    def test_load_returns_not_found_for_other_user(self) -> None:
        svc, _repo, conn = _service()
        conn.cursor_obj.fetchone_results = [None]

        result = svc.load_checkout_binding(OTHER_USER_SUB, purchase_id=PURCHASE_ID)

        assert result == {"blockReason": "not_found"}
        assert "checkoutJwk" not in result
        _, params = _only_execution(conn)
        assert OTHER_USER_SUB in params

    def test_load_reports_consumed_flag(self) -> None:
        svc, _repo, conn = _service()
        conn.cursor_obj.fetchone_results = [(None, 150_000, "JOD", "paid", True)]

        result = svc.load_checkout_binding(USER_SUB, purchase_id=PURCHASE_ID)

        assert result == {
            "checkoutJwk": None,
            "amountMinor": 150_000,
            "currency": "JOD",
            "consumed": True,
            "status": "paid",
        }

    def test_load_normalizes_jsonb_returned_as_text(self) -> None:
        """Some drivers hand back ``jsonb`` as text; the edge must still get an object."""
        svc, _repo, conn = _service()
        conn.cursor_obj.fetchone_results = [
            (json.dumps(CHECKOUT_JWK), 50_000, "JOD", "pending", False)
        ]

        result = svc.load_checkout_binding(USER_SUB, purchase_id=PURCHASE_ID)

        assert result["checkoutJwk"] == CHECKOUT_JWK


class TestConsumeCheckoutBinding:
    def test_consume_succeeds_first_time(self) -> None:
        svc, _repo, conn = _service()
        conn.cursor_obj.fetchone_results = [(PURCHASE_ID,)]

        result = svc.consume_checkout_binding(USER_SUB, purchase_id=PURCHASE_ID)

        assert result == {"consumed": True}
        sql, params = _only_execution(conn)
        compact = _sql_compact(sql)
        assert "update purchases" in compact
        assert "checkout_consumed_at is null" in compact
        assert "returning id" in compact
        assert USER_SUB in params
        assert PURCHASE_ID in params
        assert conn.committed == 1

    def test_consume_returns_false_when_already_consumed(self) -> None:
        """Replay guard: the conditional UPDATE matches no row on the second attempt."""
        svc, _repo, conn = _service()
        conn.cursor_obj.fetchone_results = [None]

        result = svc.consume_checkout_binding(USER_SUB, purchase_id=PURCHASE_ID)

        assert result == {"consumed": False}
        sql, _ = _only_execution(conn)
        assert "checkout_consumed_at is null" in _sql_compact(sql)

    def test_consume_scopes_to_user_sub(self) -> None:
        svc, _repo, conn = _service()
        conn.cursor_obj.fetchone_results = [None]

        result = svc.consume_checkout_binding(OTHER_USER_SUB, purchase_id=PURCHASE_ID)

        assert result == {"consumed": False}
        sql, params = _only_execution(conn)
        compact = _sql_compact(sql)
        assert "user_sub = %s" in compact
        assert OTHER_USER_SUB in params
        # No read-then-write: a single conditional UPDATE, never a SELECT first.
        assert "select" not in compact


class TestCheckoutBindingHandlerValidation:
    def test_binding_requires_user_sub(self) -> None:
        from services.purchases.internal_checkout import handle_internal_checkout_binding

        mock_svc = MagicMock()
        with pytest.raises(ValueError, match="userSub"):
            handle_internal_checkout_binding(
                {"op": "load", "purchaseId": PURCHASE_ID},
                checkout_service=mock_svc,
            )
        mock_svc.load_checkout_binding.assert_not_called()

    def test_binding_requires_purchase_id(self) -> None:
        from services.purchases.internal_checkout import handle_internal_checkout_binding

        mock_svc = MagicMock()
        with pytest.raises(ValueError, match="purchaseId"):
            handle_internal_checkout_binding(
                {"op": "load", "userSub": USER_SUB},
                checkout_service=mock_svc,
            )
        mock_svc.load_checkout_binding.assert_not_called()

    def test_binding_rejects_unknown_op(self) -> None:
        from services.purchases.internal_checkout import handle_internal_checkout_binding

        with pytest.raises(ValueError, match="op"):
            handle_internal_checkout_binding(
                {"op": "delete", "userSub": USER_SUB, "purchaseId": PURCHASE_ID},
                checkout_service=MagicMock(),
            )


class TestCheckoutBindingHandlerDispatch:
    def test_persist_op_dispatches_to_service(self) -> None:
        from services.purchases.internal_checkout import handle_internal_checkout_binding

        mock_svc = MagicMock()
        mock_svc.persist_checkout_binding.return_value = {"stored": True}

        out = handle_internal_checkout_binding(
            {
                "op": "persist",
                "userSub": USER_SUB,
                "purchaseId": PURCHASE_ID,
                "checkoutJwk": CHECKOUT_JWK,
            },
            checkout_service=mock_svc,
        )

        assert out == {"stored": True}
        mock_svc.persist_checkout_binding.assert_called_once_with(
            USER_SUB,
            purchase_id=PURCHASE_ID,
            checkout_jwk=CHECKOUT_JWK,
        )

    def test_load_op_dispatches_to_service(self) -> None:
        from services.purchases.internal_checkout import handle_internal_checkout_binding

        mock_svc = MagicMock()
        mock_svc.load_checkout_binding.return_value = {"blockReason": "not_found"}

        out = handle_internal_checkout_binding(
            {"op": "load", "userSub": USER_SUB, "purchaseId": PURCHASE_ID},
            checkout_service=mock_svc,
        )

        assert out == {"blockReason": "not_found"}
        mock_svc.load_checkout_binding.assert_called_once_with(
            USER_SUB,
            purchase_id=PURCHASE_ID,
        )

    def test_consume_op_dispatches_to_service(self) -> None:
        from services.purchases.internal_checkout import handle_internal_checkout_binding

        mock_svc = MagicMock()
        mock_svc.consume_checkout_binding.return_value = {"consumed": True}

        out = handle_internal_checkout_binding(
            {"op": "consume", "userSub": USER_SUB, "purchaseId": PURCHASE_ID},
            checkout_service=mock_svc,
        )

        assert out == {"consumed": True}
        mock_svc.consume_checkout_binding.assert_called_once_with(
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
        }
        with patch("index._handle_internal_billing_event", return_value=expected) as mock:
            out = index.lambda_handler(event, None)

        mock.assert_called_once_with(event)
        assert out == expected

    def test_internal_event_router_accepts_checkout_binding(self) -> None:
        import index

        with patch("index._handle_internal_billing_event", return_value={"ok": True}) as mock:
            out = index._handle_internal_event(
                {
                    "internal": "billing.checkout_binding",
                    "op": "load",
                    "userSub": USER_SUB,
                    "purchaseId": PURCHASE_ID,
                }
            )

        mock.assert_called_once()
        assert out == {"ok": True}

    def test_billing_internal_handler_routes_binding_op(self) -> None:
        """``_handle_internal_billing_event`` must route the new op to its handler."""
        import index

        deps = MagicMock()
        event = {
            "internal": "billing.checkout_binding",
            "op": "consume",
            "userSub": USER_SUB,
            "purchaseId": PURCHASE_ID,
        }
        with patch.object(index, "load_config") as mock_cfg, patch.object(
            index, "warm_aws_deps_if_needed"
        ), patch.object(index, "get_cached_aws_deps", return_value=deps), patch(
            "services.purchases.internal_checkout.handle_internal_checkout_binding",
            return_value={"consumed": True},
        ) as mock_handler:
            mock_cfg.return_value.dsql_endpoint = "abc.dsql.eu-west-1.on.aws"

            out = index._handle_internal_billing_event(event)

        assert out == {"consumed": True}
        mock_handler.assert_called_once_with(
            event, checkout_service=deps.purchase_checkout_service
        )
