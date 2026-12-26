"""billing_fulfillment SQS worker (WS3)."""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, List
from unittest.mock import MagicMock

import pytest

from billing._imports import billing_fulfillment_worker as worker

import service  # noqa: E402  (path set up by ``billing._imports``)
from domain_events import BillingDomainEvent
from fulfillment_config import FulfillmentConfig

METRIC_NAMESPACE = "StreamMyCourse/BillingFulfillment"
UNSETTLEABLE_METRIC = "UnsettleableEvent"
DOUBLE_CHARGE_METRIC = "DoubleChargeDetected"

#: Paid-uniqueness constraints from ``0001_schema.sql`` (shared prefix
#: ``uq_purchases_one_paid_``). A violation means two paid rows for one
#: user+product: a real double charge, not a transient failure.
COURSE_DOUBLE_CHARGE_CONSTRAINT = "uq_purchases_one_paid_course_per_user_course_env"
BUNDLE_DOUBLE_CHARGE_CONSTRAINT = "uq_purchases_one_paid_bundle_per_user_env"


class _FakeCloudWatch:
    """Records ``put_metric_data`` calls; can be told to fail like a real outage."""

    def __init__(self, error: Exception | None = None) -> None:
        self.calls: List[Dict[str, Any]] = []
        self._error = error

    def put_metric_data(self, **kwargs: Any) -> None:
        self.calls.append(kwargs)
        if self._error is not None:
            raise self._error


@pytest.fixture(autouse=True)
def cloudwatch(monkeypatch: pytest.MonkeyPatch) -> _FakeCloudWatch:
    """Never let a worker test reach real CloudWatch (no AWS credentials in CI)."""
    fake = _FakeCloudWatch()
    monkeypatch.setattr(worker, "_cloudwatch_client", lambda: fake)
    return fake


def _event_dict(**overrides: object) -> BillingDomainEvent:
    base = dict(
        event_type="purchase.paid",
        provider="bank_al_etihad",
        provider_event_id="bank_al_etihad:W1:A",
        environment="dev",
        user_sub="sub-1",
        plan_id="",
        payload_digest="a" * 64,
        purchase_id="c0000000-0000-4000-8000-000000000001",
        product_type="course",
        amount_minor=50_000,
        currency="JOD",
        provider_tran_ref="TST1",
    )
    base.update(overrides)
    return BillingDomainEvent(**base)  # type: ignore[arg-type]


def _dev_config() -> FulfillmentConfig:
    return FulfillmentConfig(
        deployment_environment="dev",
        dsql_endpoint="example.dsql.eu-west-1.on.aws",
    )


def _run_one_record(
    monkeypatch: pytest.MonkeyPatch,
    *,
    repo: Any,
    message_id: str,
    body: str,
) -> Dict[str, Any]:
    cfg = _dev_config()
    monkeypatch.setattr(worker, "_config_loader", lambda: cfg)
    monkeypatch.setattr(worker, "_repo_factory", lambda _cfg: repo)
    return worker.lambda_handler({"Records": [{"messageId": message_id, "body": body}]}, None)


def _metric_datum(fake: _FakeCloudWatch, index: int = 0) -> Dict[str, Any]:
    call = fake.calls[index]
    assert call["Namespace"] == METRIC_NAMESPACE
    (datum,) = call["MetricData"]
    assert datum["MetricName"] == UNSETTLEABLE_METRIC
    assert datum["Unit"] == "Count"
    assert datum["Value"] == 1
    return datum


def _unsettleable_log_lines(caplog: pytest.LogCaptureFixture) -> List[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.ERROR and "unsettleable_event" in record.getMessage()
    ]


def _double_charge_log_lines(caplog: pytest.LogCaptureFixture) -> List[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.ERROR and "double_charge" in record.getMessage()
    ]


def _double_charge_datum(fake: _FakeCloudWatch, index: int = 0) -> Dict[str, Any]:
    call = fake.calls[index]
    assert call["Namespace"] == METRIC_NAMESPACE
    (datum,) = call["MetricData"]
    assert datum["MetricName"] == DOUBLE_CHARGE_METRIC
    assert datum["Unit"] == "Count"
    assert datum["Value"] == 1
    return datum


class IntegrityError(Exception):
    """Name-compatible stand-in for ``psycopg2.IntegrityError``.

    ``service`` must not import the driver (optional dependency + layering), so
    it classifies on the message, exactly as it already does for
    ``PURCHASE_NOT_FOUND_PREFIX``.
    """


def _duplicate_paid_row_message(constraint: str) -> str:
    """The shape psycopg2 raises for a violated unique index."""
    return (
        'duplicate key value violates unique constraint "'
        f'{constraint}"\nDETAIL:  Key already exists.'
    )


def test_worker_environment_mismatch_is_terminal_not_a_batch_failure(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    cloudwatch: _FakeCloudWatch,
) -> None:
    """Deliberate contract change (slice 4), replacing
    ``test_worker_reports_batch_failure_on_environment_mismatch``.

    An environment mismatch can never succeed on retry. Reporting it as a batch
    failure meant endless redelivery (and, with the DLQ redrive from slice 3, an
    infinite loop). ``[]`` is correct because the scheduled-poll path calls
    ``delete_processed_messages``, which deletes every message **not** listed in
    ``batchItemFailures`` — so a terminal message is deleted exactly once.
    """
    caplog.set_level(logging.ERROR)
    repo = MagicMock()
    body = json.dumps(
        _event_dict(environment="prod").to_sqs_dict(),
        separators=(",", ":"),
    )

    result = _run_one_record(monkeypatch, repo=repo, message_id="msg-env-1", body=body)

    assert result == {"batchItemFailures": []}
    repo.process_event.assert_not_called()

    datum = _metric_datum(cloudwatch)
    assert datum["Dimensions"] == [{"Name": "Class", "Value": "terminal"}]

    lines = _unsettleable_log_lines(caplog)
    assert len(lines) == 1, lines
    assert "class=terminal" in lines[0]
    assert "msg-env-1" in lines[0]


def test_worker_purchase_not_found_is_alerted_not_retried(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    cloudwatch: _FakeCloudWatch,
) -> None:
    """The event parsed but its target row is gone: retrying cannot help.

    It is not a batch failure (so it stops looping), but a charged purchase may
    have lost its row, so it must be logged at ERROR and alerted via the metric.
    """
    caplog.set_level(logging.ERROR)
    repo = MagicMock()
    repo.process_event.side_effect = ValueError(
        "purchase not found: c0000000-0000-4000-8000-000000000001"
    )
    body = json.dumps(_event_dict().to_sqs_dict(), separators=(",", ":"))

    result = _run_one_record(monkeypatch, repo=repo, message_id="msg-alert-1", body=body)

    assert result == {"batchItemFailures": []}
    assert service.classify_failure(repo.process_event.side_effect) == service.FAILURE_ALERT

    datum = _metric_datum(cloudwatch)
    assert datum["Dimensions"] == [{"Name": "Class", "Value": "alert"}]

    lines = _unsettleable_log_lines(caplog)
    assert len(lines) == 1, lines
    assert "class=alert" in lines[0]
    assert "msg-alert-1" in lines[0]


def test_worker_course_double_charge_is_money_and_alerts_not_retried(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    cloudwatch: _FakeCloudWatch,
) -> None:
    """A paid-uniqueness violation is a MONEY event, not queue churn.

    The first paid row already granted access, so retrying cannot help — but a
    student has been charged twice and the operator must refund the second
    charge. It therefore behaves like ``alert`` for retry purposes (deleted once,
    no batch failure) while publishing a *distinct* metric so the money alarm
    fires instead of the generic DLQ alarm.
    """
    caplog.set_level(logging.ERROR)
    repo = MagicMock()
    exc = IntegrityError(_duplicate_paid_row_message(COURSE_DOUBLE_CHARGE_CONSTRAINT))
    repo.process_event.side_effect = exc
    body = json.dumps(_event_dict().to_sqs_dict(), separators=(",", ":"))

    result = _run_one_record(monkeypatch, repo=repo, message_id="msg-money-1", body=body)

    assert result == {"batchItemFailures": []}
    assert service.classify_failure(exc) == service.FAILURE_MONEY

    datum = _double_charge_datum(cloudwatch)
    assert len(cloudwatch.calls) == 1
    # No Class dimension: the metric itself is the money signal.
    assert datum["Dimensions"] == []

    lines = _double_charge_log_lines(caplog)
    assert len(lines) == 1, lines
    assert "msg-money-1" in lines[0]
    assert "c0000000-0000-4000-8000-000000000001" in lines[0]
    assert "refund" in lines[0].lower()
    # Not routed through the generic unsettleable path.
    assert _unsettleable_log_lines(caplog) == []


def test_worker_bundle_double_charge_is_money_and_alerts_not_retried(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    cloudwatch: _FakeCloudWatch,
) -> None:
    """The bundle constraint matches on the same ``uq_purchases_one_paid_`` prefix."""
    caplog.set_level(logging.ERROR)
    repo = MagicMock()
    exc = IntegrityError(_duplicate_paid_row_message(BUNDLE_DOUBLE_CHARGE_CONSTRAINT))
    repo.process_event.side_effect = exc
    body = json.dumps(
        _event_dict(
            provider_event_id="bank_al_etihad:W1:B",
            product_type="bundle",
            purchase_id="c0000000-0000-4000-8000-000000000002",
        ).to_sqs_dict(),
        separators=(",", ":"),
    )

    result = _run_one_record(monkeypatch, repo=repo, message_id="msg-money-2", body=body)

    assert result == {"batchItemFailures": []}
    assert service.classify_failure(exc) == service.FAILURE_MONEY

    datum = _double_charge_datum(cloudwatch)
    assert datum["Dimensions"] == []

    lines = _double_charge_log_lines(caplog)
    assert len(lines) == 1, lines
    assert "msg-money-2" in lines[0]
    assert "c0000000-0000-4000-8000-000000000002" in lines[0]


def test_worker_unrelated_integrity_error_stays_retry(
    monkeypatch: pytest.MonkeyPatch,
    cloudwatch: _FakeCloudWatch,
) -> None:
    """Only the paid-uniqueness prefix qualifies — a foreign-key violation is transient.

    Misclassifying a genuine transient error as ``money`` would delete the
    message and lose a payment that could still have been applied.
    """
    repo = MagicMock()
    exc = IntegrityError(
        'insert or update on table "purchases" violates foreign key constraint '
        '"purchases_course_id_fkey"\nDETAIL:  Key (course_id)=(c-1) is not present '
        'in table "courses".'
    )
    repo.process_event.side_effect = exc
    body = json.dumps(_event_dict().to_sqs_dict(), separators=(",", ":"))

    result = _run_one_record(monkeypatch, repo=repo, message_id="msg-fk-1", body=body)

    assert result == {"batchItemFailures": [{"itemIdentifier": "msg-fk-1"}]}
    assert service.classify_failure(exc) == service.FAILURE_RETRY
    assert cloudwatch.calls == []


def test_classify_failure_distinguishes_terminal_alert_and_retry() -> None:
    assert (
        service.classify_failure(
            ValueError(
                "billing fulfillment environment mismatch: message='prod' deployment='dev'"
            )
        )
        == service.FAILURE_TERMINAL
    )
    assert (
        service.classify_failure(ValueError("purchase not found: c0000000"))
        == service.FAILURE_ALERT
    )
    assert service.classify_failure(RuntimeError("db down")) == service.FAILURE_RETRY
    assert service.classify_failure(ValueError("purchase amount_minor mismatch")) == (
        service.FAILURE_RETRY
    )
    # Only a ValueError means "parsed fine, row gone"; a driver error with that
    # text is still transient.
    assert service.classify_failure(RuntimeError("purchase not found: c0000000")) == (
        service.FAILURE_RETRY
    )
    # Money outranks the generic retry fallthrough, and both paid-uniqueness
    # constraints share the ``uq_purchases_one_paid_`` prefix.
    for constraint in (
        COURSE_DOUBLE_CHARGE_CONSTRAINT,
        BUNDLE_DOUBLE_CHARGE_CONSTRAINT,
    ):
        assert (
            service.classify_failure(IntegrityError(_duplicate_paid_row_message(constraint)))
            == service.FAILURE_MONEY
        )
    # The environment gate still wins: it is decided before any driver error.
    assert (
        service.classify_failure(
            IntegrityError(
                "billing fulfillment environment mismatch: message='prod' deployment='dev' "
                + COURSE_DOUBLE_CHARGE_CONSTRAINT
            )
        )
        == service.FAILURE_TERMINAL
    )


def test_worker_metric_publish_failure_does_not_change_outcome(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A metrics outage must never turn a terminal message back into a retry."""
    caplog.set_level(logging.WARNING)
    broken = _FakeCloudWatch(error=RuntimeError("cloudwatch down"))
    monkeypatch.setattr(worker, "_cloudwatch_client", lambda: broken)
    repo = MagicMock()
    body = json.dumps(
        _event_dict(environment="prod").to_sqs_dict(),
        separators=(",", ":"),
    )

    result = _run_one_record(monkeypatch, repo=repo, message_id="msg-metric-1", body=body)

    assert result == {"batchItemFailures": []}
    assert broken.calls  # the publish was attempted
    assert "metric_publish_failed" in caplog.text


def test_poll_path_deletes_terminal_message_instead_of_redelivering(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The invariant behind returning ``[]``: ``delete_processed_messages`` deletes
    every message *not* listed in ``batchItemFailures``, so a terminal message is
    deleted exactly once rather than being handed back to SQS for another try.
    """
    import sqs_scheduled_poll

    class _FakeSqs:
        def __init__(self, body: str) -> None:
            self._batches = [
                [
                    {
                        "MessageId": "msg-poll-1",
                        "Body": body,
                        "ReceiptHandle": "rh-poll-1",
                    }
                ],
                [],
            ]
            self.deleted: List[str] = []

        def receive_message(self, **_kwargs: Any) -> Dict[str, Any]:
            return {"Messages": self._batches.pop(0)} if self._batches else {}

        def delete_message(self, **kwargs: Any) -> None:
            self.deleted.append(kwargs["ReceiptHandle"])

    repo = MagicMock()
    body = json.dumps(
        _event_dict(environment="prod").to_sqs_dict(),
        separators=(",", ":"),
    )
    fake_sqs = _FakeSqs(body)
    monkeypatch.setenv("WORK_QUEUE_URL", "https://sqs.example/queue")
    monkeypatch.setattr(sqs_scheduled_poll, "_sqs", fake_sqs)
    monkeypatch.setattr(worker, "_config_loader", _dev_config)
    monkeypatch.setattr(worker, "_repo_factory", lambda _cfg: repo)

    result = worker.lambda_handler({"source": "aws.events"}, None)

    assert result == {"batchItemFailures": []}
    assert fake_sqs.deleted == ["rh-poll-1"]
    repo.process_event.assert_not_called()


def test_worker_accepts_dsql_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = FulfillmentConfig(
        deployment_environment="prod",
        dsql_endpoint="example.dsql.eu-west-1.on.aws",
    )
    monkeypatch.setattr(worker, "_config_loader", lambda: cfg)
    result = worker.lambda_handler({"Records": []}, None)
    assert result == {"batchItemFailures": []}


def test_worker_rejects_missing_dsql_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = FulfillmentConfig(deployment_environment="prod", dsql_endpoint="")
    monkeypatch.setattr(worker, "_config_loader", lambda: cfg)
    with pytest.raises(RuntimeError, match="DSQL_ENDPOINT"):
        worker.lambda_handler({"Records": []}, None)


def test_worker_rejects_db_host_only(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = FulfillmentConfig(deployment_environment="prod", dsql_endpoint="")
    monkeypatch.setenv("DB_HOST", "rds.example")
    monkeypatch.setattr(worker, "_config_loader", lambda: cfg)
    with pytest.raises(RuntimeError, match="DSQL_ENDPOINT"):
        worker.lambda_handler({"Records": []}, None)


def test_worker_rejects_both_dsql_and_rds_env(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = FulfillmentConfig(
        deployment_environment="prod",
        dsql_endpoint="example.dsql.eu-west-1.on.aws",
    )
    monkeypatch.setenv("DB_HOST", "rds.example")
    monkeypatch.setattr(worker, "_config_loader", lambda: cfg)
    with pytest.raises(RuntimeError, match="DSQL_ENDPOINT only"):
        worker.lambda_handler({"Records": []}, None)


def test_worker_returns_batch_failure_on_processing_error(
    monkeypatch: pytest.MonkeyPatch,
    cloudwatch: _FakeCloudWatch,
) -> None:
    """Transient failures keep today's behaviour: report the failure and retry."""
    repo = MagicMock()
    repo.process_event.side_effect = RuntimeError("db down")
    body = json.dumps(_event_dict().to_sqs_dict(), separators=(",", ":"))

    result = _run_one_record(monkeypatch, repo=repo, message_id="msg-err-1", body=body)

    assert result == {"batchItemFailures": [{"itemIdentifier": "msg-err-1"}]}
    assert cloudwatch.calls == []
