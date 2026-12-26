"""Slice 3: the DLQ redrive Lambda (StartMessageMoveTask wrapper).

The redrive exists because a DLQ alarm with no redrive path leaves verified
payments unapplied until a human intervenes. Slice 4 made terminal messages
non-retrying, which is what makes an hourly automatic redrive safe: a poison
message is deleted rather than looped.

AWS semantics verified against the botocore SQS model (2012-11-05) on
2026-12-26: ``StartMessageMoveTask`` errors are ``ResourceNotFoundException``,
``RequestThrottled``, ``InvalidAddress``, ``InvalidSecurity`` and
``UnsupportedOperation``; the operation is documented as allowing "only one
active message movement task ... per queue at any given time". There is no
dedicated error shape for the concurrent case, so the adapter matches both the
``UnsupportedOperation`` code and an ``already running`` message substring.
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from billing._imports import billing_redrive_handler as handler

import queue_mover  # noqa: E402  (path set up by ``billing._imports``)
from redrive_config import RedriveConfig

DLQ_ARN = "arn:aws:sqs:eu-west-1:111122223333:StreamMyCourse-BillingFulfillment-DLQ-dev"
QUEUE_ARN = "arn:aws:sqs:eu-west-1:111122223333:StreamMyCourse-BillingFulfillment-dev"
DLQ_URL = "https://sqs.eu-west-1.amazonaws.com/111122223333/StreamMyCourse-BillingFulfillment-DLQ-dev"


def _client_error(code: str, message: str, operation: str = "StartMessageMoveTask") -> Exception:
    from botocore.exceptions import ClientError

    return ClientError({"Error": {"Code": code, "Message": message}}, operation)


class _FakeMover:
    """Stands in for ``queue_mover.SqsQueueMover`` (no AWS, no network)."""

    def __init__(
        self,
        *,
        visible: int = 3,
        in_flight: int = 0,
        start_error: Exception | None = None,
        count_error: Exception | None = None,
        metric_error: Exception | None = None,
    ) -> None:
        self.visible = visible
        self.in_flight = in_flight
        self.start_error = start_error
        self.count_error = count_error
        self.metric_error = metric_error
        self.start_calls: List[Dict[str, Any]] = []
        self.count_calls: List[str] = []
        self.in_flight_calls: List[str] = []
        self.metrics: List[str] = []

    def visible_message_count(self, queue_url: str) -> int:
        self.count_calls.append(queue_url)
        if self.count_error is not None:
            raise self.count_error
        return self.visible

    def in_flight_message_count(self, queue_url: str) -> int:
        self.in_flight_calls.append(queue_url)
        if self.count_error is not None:
            raise self.count_error
        return self.in_flight

    def start_message_move_task(
        self,
        *,
        source_arn: str,
        destination_arn: str,
        max_messages_per_second: int | None = None,
    ) -> str:
        self.start_calls.append(
            {
                "source_arn": source_arn,
                "destination_arn": destination_arn,
                "max_messages_per_second": max_messages_per_second,
            }
        )
        if self.start_error is not None:
            raise self.start_error
        return "task-handle-1"

    def publish_redrive_metric(self, status: str) -> None:
        self.metrics.append(status)
        if self.metric_error is not None:
            raise self.metric_error


def _config(**overrides: Any) -> RedriveConfig:
    base: Dict[str, Any] = dict(
        deployment_environment="dev",
        dlq_queue_url=DLQ_URL,
        dlq_queue_arn=DLQ_ARN,
        fulfillment_queue_arn=QUEUE_ARN,
        max_messages_per_second=None,
    )
    base.update(overrides)
    return RedriveConfig(**base)


def _run(monkeypatch: pytest.MonkeyPatch, mover: _FakeMover, **config: Any) -> Dict[str, Any]:
    cfg = _config(**config)
    monkeypatch.setattr(handler, "_config_loader", lambda: cfg)
    monkeypatch.setattr(handler, "_mover_factory", lambda _cfg: mover)
    return handler.lambda_handler({"source": "aws.events"}, None)


def test_redrive_moves_from_dlq_to_fulfillment_queue(monkeypatch: pytest.MonkeyPatch) -> None:
    mover = _FakeMover(visible=2, in_flight=1)

    result = _run(monkeypatch, mover)

    assert result["status"] == "started"
    assert result["task_handle"] == "task-handle-1"
    assert mover.count_calls == [DLQ_URL]
    assert mover.in_flight_calls == [DLQ_URL]
    assert mover.start_calls == [
        {
            "source_arn": DLQ_ARN,
            "destination_arn": QUEUE_ARN,
            "max_messages_per_second": None,
        }
    ]
    assert mover.metrics == ["started"]


def test_redrive_passes_configured_rate_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    mover = _FakeMover(visible=1)

    _run(monkeypatch, mover, max_messages_per_second=10)

    assert mover.start_calls[0]["max_messages_per_second"] == 10


@pytest.mark.parametrize(
    ("code", "message"),
    [
        # Concurrent task, reported only by code (the botocore model has no
        # dedicated error shape for it).
        ("UnsupportedOperation", "Unsupported operation."),
        # Defensive: some responses carry the reason in the message only.
        ("InvalidParameterValue", "A message move task is already running for this queue."),
    ],
)
def test_redrive_treats_already_running_task_as_success(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    code: str,
    message: str,
) -> None:
    caplog.set_level("INFO")
    mover = _FakeMover(visible=5, start_error=_client_error(code, message))

    result = _run(monkeypatch, mover)

    assert result["status"] == "already_running"
    assert "already_running" in caplog.text
    assert mover.metrics == ["already_running"]


def test_redrive_does_not_raise_on_empty_dlq(monkeypatch: pytest.MonkeyPatch) -> None:
    mover = _FakeMover(visible=0)

    result = _run(monkeypatch, mover)

    assert result["status"] == "empty"
    assert mover.start_calls == []
    assert mover.metrics == ["empty"]


def test_redrive_propagates_unexpected_sqs_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    """A missing queue or denied IAM must be visible, not swallowed as success."""
    mover = _FakeMover(visible=1, start_error=_client_error("AccessDenied", "Access to the resource is denied"))

    with pytest.raises(Exception) as excinfo:
        _run(monkeypatch, mover)

    assert "AccessDenied" in str(excinfo.value)


def test_redrive_starts_even_when_depth_read_fails(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A metrics/attributes outage must not block the redrive itself."""
    caplog.set_level("WARNING")
    mover = _FakeMover(count_error=RuntimeError("sqs attributes unavailable"))

    result = _run(monkeypatch, mover)

    assert result["status"] == "started"
    assert "depth_read_failed" in caplog.text
    assert len(mover.start_calls) == 1


def test_redrive_metric_publish_failure_is_logged_not_raised(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("WARNING")
    mover = _FakeMover(visible=1, metric_error=RuntimeError("cloudwatch down"))

    result = _run(monkeypatch, mover)

    assert result["status"] == "started"
    assert "redrive metric_publish_failed" in caplog.text


def test_redrive_requires_queue_arns(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _config(dlq_queue_arn="")
    monkeypatch.setattr(handler, "_config_loader", lambda: cfg)
    monkeypatch.setattr(handler, "_mover_factory", lambda _cfg: _FakeMover())

    with pytest.raises(RuntimeError, match="DLQ_QUEUE_ARN"):
        handler.lambda_handler({"source": "aws.events"}, None)


def test_config_loads_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEPLOYMENT_ENVIRONMENT", "prod")
    monkeypatch.setenv("DLQ_QUEUE_URL", DLQ_URL)
    monkeypatch.setenv("DLQ_QUEUE_ARN", DLQ_ARN)
    monkeypatch.setenv("FULFILLMENT_QUEUE_ARN", QUEUE_ARN)
    monkeypatch.delenv("REDRIVE_MAX_MESSAGES_PER_SECOND", raising=False)

    from redrive_config import load_redrive_config

    cfg = load_redrive_config()

    assert cfg.deployment_environment == "prod"
    assert cfg.dlq_queue_arn == DLQ_ARN
    assert cfg.fulfillment_queue_arn == QUEUE_ARN
    assert cfg.max_messages_per_second is None


def test_config_rejects_invalid_rate_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEPLOYMENT_ENVIRONMENT", "dev")
    monkeypatch.setenv("DLQ_QUEUE_URL", DLQ_URL)
    monkeypatch.setenv("DLQ_QUEUE_ARN", DLQ_ARN)
    monkeypatch.setenv("FULFILLMENT_QUEUE_ARN", QUEUE_ARN)
    monkeypatch.setenv("REDRIVE_MAX_MESSAGES_PER_SECOND", "not-a-number")

    from redrive_config import load_redrive_config

    with pytest.raises(RuntimeError, match="REDRIVE_MAX_MESSAGES_PER_SECOND"):
        load_redrive_config()


def test_mover_matches_already_running_by_code_and_by_message() -> None:
    assert queue_mover.is_already_running(_client_error("UnsupportedOperation", "Unsupported operation."))
    assert queue_mover.is_already_running(
        _client_error("Whatever", "A message move task is ALREADY RUNNING")
    )
    assert not queue_mover.is_already_running(_client_error("AccessDenied", "denied"))


def test_default_mover_factory_accepts_the_config_the_handler_passes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Guards the real wiring: tests patch ``_mover_factory``, so a signature
    mismatch between ``build_mover`` and the handler's call would only show up
    in production. Exercise the default factory with no AWS client construction.
    """
    monkeypatch.delenv("AWS_REGION", raising=False)
    monkeypatch.delenv("AWS_DEFAULT_REGION", raising=False)

    mover = queue_mover.build_mover(_config())

    assert isinstance(mover, queue_mover.SqsQueueMover)
    assert mover._region == "eu-west-1"


def test_mover_uses_boto3_sqs_start_message_move_task_parameters() -> None:
    """Pin the boto3 call shape: ARNs go in as SourceArn/DestinationArn."""

    class _FakeSqs:
        def __init__(self) -> None:
            self.requests: List[Dict[str, Any]] = []

        def start_message_move_task(self, **kwargs: Any) -> Dict[str, Any]:
            self.requests.append(kwargs)
            return {"TaskHandle": "handle-xyz"}

    fake = _FakeSqs()
    mover = queue_mover.SqsQueueMover(region="eu-west-1", sqs_client=fake)

    handle = mover.start_message_move_task(
        source_arn=DLQ_ARN,
        destination_arn=QUEUE_ARN,
        max_messages_per_second=25,
    )

    assert handle == "handle-xyz"
    assert fake.requests == [
        {
            "SourceArn": DLQ_ARN,
            "DestinationArn": QUEUE_ARN,
            "MaxNumberOfMessagesPerSecond": 25,
        }
    ]


def test_mover_omits_rate_limit_when_unset() -> None:
    class _FakeSqs:
        def __init__(self) -> None:
            self.requests: List[Dict[str, Any]] = []

        def start_message_move_task(self, **kwargs: Any) -> Dict[str, Any]:
            self.requests.append(kwargs)
            return {"TaskHandle": "h"}

    fake = _FakeSqs()
    mover = queue_mover.SqsQueueMover(region="eu-west-1", sqs_client=fake)

    mover.start_message_move_task(source_arn=DLQ_ARN, destination_arn=QUEUE_ARN)

    assert "MaxNumberOfMessagesPerSecond" not in fake.requests[0]


def test_mover_counts_visible_messages_only() -> None:
    """In-flight messages are already being received, so they must not make an
    otherwise-drained DLQ look busy (or vice versa)."""

    class _FakeSqs:
        def get_queue_attributes(self, **kwargs: Any) -> Dict[str, Any]:
            attribute = kwargs["AttributeNames"][0]
            values = {
                "ApproximateNumberOfMessages": "4",
                "ApproximateNumberOfMessagesNotVisible": "2",
            }
            return {"Attributes": {attribute: values[attribute]}}

    mover = queue_mover.SqsQueueMover(region="eu-west-1", sqs_client=_FakeSqs())

    assert mover.visible_message_count(DLQ_URL) == 4
    assert mover.in_flight_message_count(DLQ_URL) == 2
