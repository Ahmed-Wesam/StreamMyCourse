"""Contract tests for scripts/revoke-purchase.py (operator refund revocation).

Nothing emits ``purchase.revoked`` for Bank al Etihad, so this script is the one
reviewed command that turns a refund in the bank portal into lost access. These
tests pin the refusals that keep it safe — no selector, both selectors, an
ambiguous tran ref, a row that is not ``paid``, a row with a NULL
``provider_tran_ref``, and a missing ``--confirm`` — and the exact event the
fulfillment worker consumes.

No AWS call and no DSQL connection is made: the lookup, the SQS sender, and the
endpoint/queue resolvers are injected into ``run``.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any, Optional

_ROOT = Path(__file__).resolve().parents[2]
_MODULE_PATH = _ROOT / "scripts" / "revoke-purchase.py"

_PURCHASE_ID = "11111111-1111-4111-8111-111111111111"
_COURSE_ID = "22222222-2222-4222-8222-222222222222"
_TRAN_REF = "TXN-9001"
_QUEUE_URL = "https://sqs.eu-west-1.amazonaws.com/111122223333/StreamMyCourse-BillingFulfillment-prod"

_ROW: dict[str, Any] = {
    "purchase_id": _PURCHASE_ID,
    "user_sub": "user-abc",
    "environment": "prod",
    "status": "paid",
    "amount_minor": 50_000,
    "currency": "JOD",
    "product_type": "course",
    "course_id": _COURSE_ID,
    "provider": "bank_al_etihad",
    "provider_tran_ref": _TRAN_REF,
}


def _load():
    assert _MODULE_PATH.is_file(), f"missing script (implement in Green slice): {_MODULE_PATH}"
    spec = importlib.util.spec_from_file_location("revoke_purchase", _MODULE_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    # Registered before execution: the module's frozen dataclass resolves its own
    # string annotations through ``sys.modules[cls.__module__]``.
    sys.modules["revoke_purchase"] = mod
    spec.loader.exec_module(mod)
    return mod


def _row(mod: Any, **overrides: Any) -> Any:
    return mod.PurchaseRow(**{**_ROW, **overrides})


class FakeLookup:
    """Stand-in for the DSQL lookup; records how the script selected a row."""

    def __init__(
        self,
        *,
        rows_by_id: Optional[list[Any]] = None,
        rows_by_tran: Optional[list[Any]] = None,
    ) -> None:
        self.rows_by_id = list(rows_by_id or [])
        self.rows_by_tran = list(rows_by_tran or [])
        self.id_calls: list[tuple[str, str]] = []
        self.tran_calls: list[tuple[str, str]] = []

    def find_by_purchase_id(self, purchase_id: str, environment: str) -> list[Any]:
        self.id_calls.append((purchase_id, environment))
        return list(self.rows_by_id)

    def find_by_tran_ref(self, tran_ref: str, environment: str) -> list[Any]:
        self.tran_calls.append((tran_ref, environment))
        return list(self.rows_by_tran)


def _run(
    mod: Any,
    args: list[str],
    lookup: FakeLookup,
    *,
    endpoint: str = "host.dsql.example",
    queue_url: str = _QUEUE_URL,
) -> tuple[int, list[tuple[str, Any]]]:
    sent: list[tuple[str, Any]] = []
    seen_factory_endpoints: list[str] = []

    def lookup_factory(resolved_endpoint: str) -> FakeLookup:
        seen_factory_endpoints.append(resolved_endpoint)
        return lookup

    def send_event(url: str, event: Any) -> str:
        sent.append((url, event))
        return "message-id-1"

    code = mod.run(
        args,
        lookup_factory=lookup_factory,
        send_event=send_event,
        endpoint_resolver=lambda _env: endpoint,
        queue_resolver=lambda _env: queue_url,
    )
    lookup.factory_endpoints = seen_factory_endpoints  # type: ignore[attr-defined]
    return code, sent


class TestRefusals:
    def test_refuses_without_confirm(self, capsys) -> None:
        mod = _load()
        lookup = FakeLookup(rows_by_id=[_row(mod)])

        code, sent = _run(mod, ["--purchase-id", _PURCHASE_ID], lookup)

        assert code != 0
        assert sent == []
        # The operator must see exactly what would have been revoked.
        out = capsys.readouterr().out
        assert _TRAN_REF in out
        assert _PURCHASE_ID in out

    def test_refuses_when_the_purchase_is_not_paid(self, capsys) -> None:
        mod = _load()
        lookup = FakeLookup(rows_by_id=[_row(mod, status="pending")])

        code, sent = _run(mod, ["--purchase-id", _PURCHASE_ID, "--confirm"], lookup)

        assert code != 0
        assert sent == []
        assert "pending" in capsys.readouterr().err

    def test_refuses_when_provider_tran_ref_is_empty(self, capsys) -> None:
        mod = _load()
        lookup = FakeLookup(rows_by_id=[_row(mod, provider_tran_ref=None)])

        code, sent = _run(mod, ["--purchase-id", _PURCHASE_ID, "--confirm"], lookup)

        assert code != 0
        assert sent == []
        # The worker raises "provider_tran_ref is required for purchase.revoked",
        # so the script must stop before that event can reach the DLQ.
        assert "provider_tran_ref" in capsys.readouterr().err

    def test_refuses_when_tran_ref_matches_more_than_one_row(self, capsys) -> None:
        mod = _load()
        lookup = FakeLookup(
            rows_by_tran=[
                _row(mod),
                _row(mod, purchase_id="33333333-3333-4333-8333-333333333333"),
            ]
        )

        code, sent = _run(mod, ["--tran-ref", _TRAN_REF, "--confirm"], lookup)

        assert code != 0
        assert sent == []
        err = capsys.readouterr().err
        assert "2" in err or "more than one" in err.lower()

    def test_refuses_when_the_purchase_is_not_found(self, capsys) -> None:
        mod = _load()
        lookup = FakeLookup()

        code, sent = _run(mod, ["--purchase-id", _PURCHASE_ID, "--confirm"], lookup)

        assert code != 0
        assert sent == []
        assert "not found" in capsys.readouterr().err.lower()

    def test_refuses_when_no_selector_is_given(self, capsys) -> None:
        mod = _load()
        lookup = FakeLookup(rows_by_id=[_row(mod)])

        code, sent = _run(mod, ["--confirm"], lookup)

        assert code != 0
        assert sent == []
        assert lookup.id_calls == [] and lookup.tran_calls == []
        assert "--purchase-id" in capsys.readouterr().err

    def test_refuses_when_both_selectors_are_given(self, capsys) -> None:
        mod = _load()
        lookup = FakeLookup(rows_by_id=[_row(mod)], rows_by_tran=[_row(mod)])

        code, sent = _run(
            mod,
            ["--purchase-id", _PURCHASE_ID, "--tran-ref", _TRAN_REF, "--confirm"],
            lookup,
        )

        assert code != 0
        assert sent == []
        assert lookup.id_calls == [] and lookup.tran_calls == []
        assert "--purchase-id" in capsys.readouterr().err

    def test_refuses_when_the_queue_cannot_be_resolved(self, capsys) -> None:
        mod = _load()
        lookup = FakeLookup(rows_by_id=[_row(mod)])

        code, sent = _run(
            mod, ["--purchase-id", _PURCHASE_ID, "--confirm"], lookup, queue_url=""
        )

        assert code != 0
        assert sent == []
        assert "queue" in capsys.readouterr().err.lower()

    def test_refuses_a_purchase_id_that_is_not_a_uuid(self, capsys) -> None:
        mod = _load()
        lookup = FakeLookup(rows_by_id=[_row(mod)])

        code, sent = _run(mod, ["--purchase-id", "not-a-uuid", "--confirm"], lookup)

        assert code != 0
        assert sent == []
        assert lookup.id_calls == []
        assert "uuid" in capsys.readouterr().err.lower()


class TestEvent:
    def test_emits_purchase_revoked_for_a_valid_row(self) -> None:
        mod = _load()
        lookup = FakeLookup(rows_by_tran=[_row(mod)])

        code, sent = _run(mod, ["--tran-ref", _TRAN_REF, "--confirm"], lookup)

        assert code == 0
        assert lookup.tran_calls == [(_TRAN_REF, "prod")]
        assert lookup.id_calls == []
        assert len(sent) == 1
        queue_url, event = sent[0]
        assert queue_url == _QUEUE_URL
        assert event.event_type == "purchase.revoked"
        assert event.provider == "bank_al_etihad"
        assert event.provider_event_id == f"bank_al_etihad:{_TRAN_REF}:revoked"
        assert event.environment == "prod"
        assert event.purchase_id == _PURCHASE_ID
        assert event.provider_tran_ref == _TRAN_REF
        assert event.user_sub == "user-abc"
        assert event.amount_minor == 50_000
        assert event.currency == "JOD"
        assert event.course_id == _COURSE_ID
        assert event.product_type == "course"

    def test_payload_digest_is_a_stable_non_secret_hash(self) -> None:
        mod = _load()
        digests: list[str] = []
        for _ in range(2):
            lookup = FakeLookup(rows_by_id=[_row(mod)])
            code, sent = _run(mod, ["--purchase-id", _PURCHASE_ID, "--confirm"], lookup)
            assert code == 0
            digests.append(sent[0][1].payload_digest)

        assert digests[0] == digests[1]
        assert len(digests[0]) == 64
        assert int(digests[0], 16) >= 0
        assert _TRAN_REF not in digests[0]
        assert _PURCHASE_ID not in digests[0]

    def test_queued_body_round_trips_through_the_worker_contract(self) -> None:
        mod = _load()
        lookup = FakeLookup(rows_by_id=[_row(mod)])
        code, sent = _run(mod, ["--purchase-id", _PURCHASE_ID, "--confirm"], lookup)
        assert code == 0
        event = sent[0][1]

        body = json.dumps(event.to_sqs_dict(), separators=(",", ":"))
        payload = json.loads(body)

        assert payload["event_type"] == "purchase.revoked"
        assert payload["provider_event_id"] == f"bank_al_etihad:{_TRAN_REF}:revoked"
        assert payload["provider_tran_ref"] == _TRAN_REF
        assert payload["schema_version"] == 1
        assert "resultJwt" not in body and "result_jwt" not in body

        restored = type(event).from_sqs_dict(payload)
        assert restored.purchase_id == _PURCHASE_ID
        assert restored.is_purchase_event() is True

    def test_resolves_the_environment_from_the_flag(self) -> None:
        mod = _load()
        lookup = FakeLookup(rows_by_id=[_row(mod, environment="dev")])

        code, sent = _run(
            mod, ["--purchase-id", _PURCHASE_ID, "--environment", "dev", "--confirm"], lookup
        )

        assert code == 0
        assert lookup.id_calls == [(_PURCHASE_ID, "dev")]
        assert sent[0][1].environment == "dev"

    def test_defaults_to_prod_and_passes_the_endpoint_to_the_factory(self) -> None:
        mod = _load()
        lookup = FakeLookup(rows_by_id=[_row(mod)])

        code, _sent = _run(mod, ["--purchase-id", _PURCHASE_ID, "--confirm"], lookup)

        assert code == 0
        assert lookup.id_calls == [(_PURCHASE_ID, "prod")]
        assert lookup.factory_endpoints == ["host.dsql.example"]  # type: ignore[attr-defined]

    def test_unresolved_dsql_endpoint_aborts_before_lookup(self, capsys) -> None:
        mod = _load()
        lookup = FakeLookup(rows_by_id=[_row(mod)])

        code, sent = _run(
            mod, ["--purchase-id", _PURCHASE_ID, "--confirm"], lookup, endpoint=""
        )

        assert code != 0
        assert sent == []
        assert lookup.id_calls == []
        assert "endpoint" in capsys.readouterr().err.lower()


class TestSqsSender:
    def test_send_event_puts_the_domain_event_on_the_queue(self) -> None:
        mod = _load()
        lookup = FakeLookup(rows_by_id=[_row(mod)])
        code, sent = _run(mod, ["--purchase-id", _PURCHASE_ID, "--confirm"], lookup)
        assert code == 0
        event = sent[0][1]

        class FakeSqs:
            def __init__(self) -> None:
                self.calls: list[dict[str, Any]] = []

            def send_message(self, **kwargs: Any) -> dict[str, Any]:
                self.calls.append(kwargs)
                return {"MessageId": "abc", "ResponseMetadata": {"HTTPStatusCode": 200}}

        client = FakeSqs()
        message_id = mod._send_event_to_queue(_QUEUE_URL, event, sqs_client=client)

        assert message_id == "abc"
        assert len(client.calls) == 1
        assert client.calls[0]["QueueUrl"] == _QUEUE_URL
        assert json.loads(client.calls[0]["MessageBody"])["event_type"] == "purchase.revoked"

    def test_send_event_fails_loudly_without_a_message_id(self) -> None:
        mod = _load()
        lookup = FakeLookup(rows_by_id=[_row(mod)])
        _code, sent = _run(mod, ["--purchase-id", _PURCHASE_ID, "--confirm"], lookup)
        event = sent[0][1]

        class FakeSqs:
            def send_message(self, **_kwargs: Any) -> dict[str, Any]:
                return {"ResponseMetadata": {"HTTPStatusCode": 200}}

        try:
            mod._send_event_to_queue(_QUEUE_URL, event, sqs_client=FakeSqs())
        except Exception as exc:  # noqa: BLE001 - the script must not report success
            assert "MessageId" in str(exc)
        else:  # pragma: no cover - reaching here means a silent failure
            raise AssertionError("expected a failure when SQS returns no MessageId")
