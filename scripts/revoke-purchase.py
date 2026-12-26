#!/usr/bin/env python3
"""Operator entrypoint: revoke a refunded purchase by queueing ``purchase.revoked``.

Nothing emits ``purchase.revoked`` for Bank al Etihad — there is no refund webhook —
so a refund in the bank portal would otherwise leave course access intact. This
script is the one reviewed command that closes that gap: it resolves a single
``app.purchases`` row, and enqueues the same domain event the billing edge would
have produced, so the existing fulfillment worker applies the ``paid -> revoked``
transition.

Operator-only. Never wire this into a Lambda: it runs with the DSQL admin role and
is gated on ``--confirm``.

Refusals (all non-zero, nothing enqueued):

* neither ``--purchase-id`` nor ``--tran-ref``, or both;
* no row, or more than one row, matching the selector;
* ``status`` is not ``paid``;
* ``provider_tran_ref`` is NULL — the worker raises
  ``provider_tran_ref is required for purchase.revoked`` for a bound user, which
  would send this event straight to the DLQ;
* ``--confirm`` is absent (the resolved row is still printed, so the operator can
  check it before re-running).
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional, Protocol

_REPO_ROOT = Path(__file__).resolve().parents[1]
_CATALOG = _REPO_ROOT / "infrastructure" / "lambda" / "catalog"
_FULFILLMENT = _REPO_ROOT / "infrastructure" / "lambda" / "billing_fulfillment"
if str(_CATALOG) not in sys.path:
    sys.path.insert(0, str(_CATALOG))

from dsql_connect import connect  # noqa: E402

PROVIDER_NAME = "bank_al_etihad"
DSQL_USER_ADMIN = "admin"
_DEFAULT_REGION = "eu-west-1"
_DEFAULT_ENVIRONMENT = "prod"
_VALID_ENVIRONMENTS = ("prod", "dev")
# ``purchases.id`` is a UUID; rejecting a malformed value here keeps the operator
# from reading a psycopg2 ``InvalidTextRepresentation`` traceback.
_PURCHASE_ID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)

# The row fields this script needs; the same shape the operator summary prints.
_SELECT_ROW_SQL = """
SELECT id::text,
       user_sub,
       environment,
       status,
       amount_minor,
       currency,
       product_type,
       course_id::text,
       provider,
       provider_tran_ref
FROM purchases
WHERE {predicate}
"""

_BY_ID_PREDICATE = "id = %s::uuid AND environment = %s"
_BY_TRAN_REF_PREDICATE = "provider_tran_ref = %s AND environment = %s"

# Exit codes: 1 = usage/configuration error, 2 = refused on the resolved row.
_EXIT_USAGE = 1
_EXIT_REFUSED = 2

SendEvent = Callable[[str, Any], str]


@dataclass(frozen=True)
class PurchaseRow:
    purchase_id: str
    user_sub: str
    environment: str
    status: str
    amount_minor: int
    currency: str
    product_type: str
    course_id: Optional[str]
    provider: str
    provider_tran_ref: Optional[str]

    @classmethod
    def from_db_row(cls, row: Any) -> "PurchaseRow":
        return cls(
            purchase_id=str(row[0]),
            user_sub=str(row[1]),
            environment=str(row[2]),
            status=str(row[3]),
            amount_minor=int(row[4]),
            currency=str(row[5]),
            product_type=str(row[6]),
            course_id=str(row[7]) if row[7] is not None else None,
            provider=str(row[8]),
            provider_tran_ref=str(row[9]) if row[9] is not None else None,
        )


class PurchaseLookup(Protocol):
    """Read-only view of ``app.purchases`` for one deployment environment."""

    def find_by_purchase_id(self, purchase_id: str, environment: str) -> list[PurchaseRow]: ...

    def find_by_tran_ref(self, tran_ref: str, environment: str) -> list[PurchaseRow]: ...


def _load_domain_events() -> Any:
    """Import the fulfillment copy of the event type without touching ``sys.path``.

    The script must emit exactly the shape the worker parses, so it reuses the
    consumer's own module rather than a third transcription of the dataclass.
    """
    path = _FULFILLMENT / "domain_events.py"
    if not path.is_file():
        raise RuntimeError(f"billing fulfillment domain_events not found at {path}")
    name = "_revoke_domain_events"
    cached = sys.modules.get(name)
    if cached is not None:
        return cached
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load billing domain events from {path}")
    module = importlib.util.module_from_spec(spec)
    # Registered before execution so the frozen dataclass can resolve its own
    # annotations (``from __future__ import annotations`` + dataclasses).
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(name, None)
        raise
    return module


class _DsqlPurchaseLookup:
    """DSQL-backed lookup; admin credentials because this is an operator tool."""

    def __init__(self, endpoint: str) -> None:
        self._endpoint = endpoint

    def _query(self, predicate: str, params: tuple[Any, ...]) -> list[PurchaseRow]:
        conn = connect(DSQL_USER_ADMIN, self._endpoint)
        try:
            with conn.cursor() as cur:
                cur.execute(_SELECT_ROW_SQL.format(predicate=predicate), params)
                return [PurchaseRow.from_db_row(row) for row in cur.fetchall()]
        finally:
            conn.close()

    def find_by_purchase_id(self, purchase_id: str, environment: str) -> list[PurchaseRow]:
        return self._query(_BY_ID_PREDICATE, (purchase_id, environment))

    def find_by_tran_ref(self, tran_ref: str, environment: str) -> list[PurchaseRow]:
        return self._query(_BY_TRAN_REF_PREDICATE, (tran_ref, environment))


def _stack_output(stack_name: str, output_key: str, region: str) -> str:
    try:
        import boto3

        cf = boto3.client("cloudformation", region_name=region)
        resp = cf.describe_stacks(StackName=stack_name)
    except Exception:
        return ""
    for out in resp["Stacks"][0].get("Outputs", []):
        if out.get("OutputKey") == output_key:
            return (out.get("OutputValue") or "").strip()
    return ""


def _region() -> str:
    return os.environ.get("AWS_REGION", _DEFAULT_REGION).strip() or _DEFAULT_REGION


def resolve_dsql_endpoint(environment: str) -> str:
    """DSQL host for the target environment (env override, then stack output)."""
    host = os.environ.get("DSQL_ENDPOINT", "").strip()
    if host:
        return host
    return _stack_output(f"StreamMyCourse-Dsql-{environment}", "Endpoint", _region())


def resolve_fulfillment_queue_url(environment: str) -> str:
    """Fulfillment queue URL (env override, then the payments stack output)."""
    url = os.environ.get("FULFILLMENT_QUEUE_URL", "").strip()
    if url:
        return url
    return _stack_output(
        f"StreamMyCourse-Payments-{environment}",
        "BillingFulfillmentQueueUrl",
        _region(),
    )


def payload_digest(row: PurchaseRow) -> str:
    """Stable, non-secret digest of what this event asserts.

    The edge digests the result JWT, which this script never sees. Hashing the
    row's identity keeps the column meaningful (a replayed revocation for the
    same row is recognisable) without storing a credential or PII.
    """
    material = (
        f"{PROVIDER_NAME}:{row.environment}:{row.purchase_id}:"
        f"{row.provider_tran_ref}:revoked"
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def build_event(row: PurchaseRow, domain_events: Any) -> Any:
    tran_ref = (row.provider_tran_ref or "").strip()
    return domain_events.BillingDomainEvent(
        event_type="purchase.revoked",
        provider=PROVIDER_NAME,
        provider_event_id=f"{PROVIDER_NAME}:{tran_ref}:revoked",
        environment=row.environment,
        user_sub=row.user_sub,
        plan_id="",
        payload_digest=payload_digest(row),
        purchase_id=row.purchase_id,
        product_type=row.product_type,
        course_id=row.course_id,
        amount_minor=row.amount_minor,
        currency=row.currency,
        provider_tran_ref=tran_ref,
    )


def _send_event_to_queue(queue_url: str, event: Any, *, sqs_client: Any = None) -> str:
    """Send one domain event; a missing MessageId is a failure, not a success."""
    if not queue_url:
        raise RuntimeError("fulfillment queue URL is not configured")
    if sqs_client is None:
        import boto3

        sqs_client = boto3.client("sqs", region_name=_region())
    body = json.dumps(event.to_sqs_dict(), separators=(",", ":"))
    response = sqs_client.send_message(QueueUrl=queue_url, MessageBody=body)
    message_id = response.get("MessageId")
    if not message_id:
        raise RuntimeError("SQS SendMessage did not return MessageId")
    return str(message_id)


def _fail(message: str, *, code: int = _EXIT_USAGE) -> int:
    print(message, file=sys.stderr)
    return code


def _describe(row: PurchaseRow) -> list[str]:
    product = f"{row.product_type} {row.course_id or '(bundle)'}"
    return [
        f"  purchase_id:       {row.purchase_id}",
        f"  environment:       {row.environment}",
        f"  status:            {row.status}",
        f"  product:           {product}",
        f"  amount:            {row.amount_minor} {row.currency} (minor units)",
        f"  provider:          {row.provider}",
        f"  provider_tran_ref: {row.provider_tran_ref or '(none)'}",
        # Never print the full user_sub: an operator only needs to tell rows apart.
        f"  user_sub:          {row.user_sub[:8]}…",
    ]


def _select_row(
    *,
    lookup: PurchaseLookup,
    selector: tuple[str, str],
    environment: str,
) -> tuple[Optional[PurchaseRow], str]:
    """Return ``(row, "")`` or ``(None, reason)`` for exactly-one semantics.

    ``selector`` is ``("purchase_id" | "tran_ref", value)``; the caller has already
    guaranteed exactly one of them is present.
    """
    kind, value = selector
    if kind == "purchase_id":
        rows = lookup.find_by_purchase_id(value, environment)
    else:
        rows = lookup.find_by_tran_ref(value, environment)
    label = f"{kind}={value} in environment {environment}"

    if not rows:
        return None, f"purchase not found for {label}"
    if len(rows) > 1:
        return (
            None,
            f"{len(rows)} rows match {label}; refusing to guess — re-run with --purchase-id",
        )
    return rows[0], ""


def _validate_row(row: PurchaseRow) -> Optional[str]:
    """Return a refusal reason, or ``None`` when the row is safe to revoke."""
    if row.status != "paid":
        return f"refusing to revoke: status is {row.status!r}, expected 'paid'"
    if not (row.provider_tran_ref or "").strip():
        return (
            "refusing to revoke: provider_tran_ref is NULL, so the fulfillment "
            "worker would reject the event ('provider_tran_ref is required for "
            "purchase.revoked') and it would land in the DLQ"
        )
    return None


def run(
    argv: list[str],
    *,
    lookup_factory: Callable[[str], PurchaseLookup],
    send_event: SendEvent,
    endpoint_resolver: Callable[[str], str],
    queue_resolver: Callable[[str], str],
) -> int:
    parser = argparse.ArgumentParser(
        description="Revoke a refunded purchase by queueing purchase.revoked"
    )
    parser.add_argument("--purchase-id", dest="purchase_id", default=None)
    parser.add_argument(
        "--tran-ref",
        dest="tran_ref",
        default=None,
        help="Payments+ transaction reference (provider_tran_ref) from the bank portal",
    )
    parser.add_argument(
        "--environment",
        default=_DEFAULT_ENVIRONMENT,
        help=f"Deployment environment: {' or '.join(_VALID_ENVIRONMENTS)} (default prod)",
    )
    parser.add_argument(
        "--confirm",
        action="store_true",
        help="Enqueue purchase.revoked (default is to print the resolved row and stop)",
    )
    args = parser.parse_args(argv)

    purchase_id = (args.purchase_id or "").strip()
    tran_ref = (args.tran_ref or "").strip()
    environment = (args.environment or _DEFAULT_ENVIRONMENT).strip().lower()

    if environment not in _VALID_ENVIRONMENTS:
        return _fail(
            f"unknown environment {environment!r}: expected one of "
            f"{', '.join(_VALID_ENVIRONMENTS)}"
        )
    if not purchase_id and not tran_ref:
        return _fail("one of --purchase-id or --tran-ref is required")
    if purchase_id and tran_ref:
        return _fail(
            "give exactly one of --purchase-id or --tran-ref "
            "(a typo in one would silently revoke the other)"
        )
    if purchase_id and not _PURCHASE_ID_RE.match(purchase_id):
        return _fail(f"--purchase-id is not a UUID: {purchase_id!r}")

    endpoint = endpoint_resolver(environment).strip()
    if not endpoint:
        return _fail(f"DSQL endpoint not resolved for environment {environment}")

    selector = ("purchase_id", purchase_id) if purchase_id else ("tran_ref", tran_ref)
    row, reason = _select_row(
        lookup=lookup_factory(endpoint), selector=selector, environment=environment
    )
    if row is None:
        return _fail(reason)

    print(f"Resolved purchase for environment {environment}:")
    for line in _describe(row):
        print(line)

    refusal = _validate_row(row)
    if refusal is not None:
        return _fail(refusal, code=_EXIT_REFUSED)
    if not args.confirm:
        return _fail(
            "refusing to act without --confirm: the row above would move "
            f"paid -> revoked. Re-run with --confirm to enqueue purchase.revoked.",
            code=_EXIT_REFUSED,
        )

    queue_url = queue_resolver(environment).strip()
    if not queue_url:
        return _fail(
            f"fulfillment queue URL not resolved for environment {environment} "
            f"(StreamMyCourse-Payments-{environment} BillingFulfillmentQueueUrl)"
        )

    event = build_event(row, _load_domain_events())
    try:
        message_id = send_event(queue_url, event)
    except Exception as exc:  # noqa: BLE001 — surface any send failure to the operator
        return _fail(f"enqueue failed: {exc}")

    print()
    print("Enqueued purchase.revoked:")
    print(f"  queue:             {queue_url}")
    print(f"  message_id:        {message_id}")
    print(f"  provider_event_id: {event.provider_event_id}")
    print(f"  payload_digest:    {event.payload_digest}")
    print()
    print("Expected transition after the worker runs (about a minute):")
    print(f"  status:  {row.status} -> revoked")
    print("  access:  playback and course access stop for this user")
    return 0


def main() -> None:
    code = run(
        sys.argv[1:],
        lookup_factory=_DsqlPurchaseLookup,
        send_event=lambda url, event: _send_event_to_queue(url, event),
        endpoint_resolver=resolve_dsql_endpoint,
        queue_resolver=resolve_fulfillment_queue_url,
    )
    raise SystemExit(code)


if __name__ == "__main__":
    main()
