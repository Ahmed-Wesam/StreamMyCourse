"""SQS adapter for the billing DLQ redrive Lambda.

Kept separate from ``redrive_handler`` so the handler stays testable without
boto3 and so the "already running" rule lives next to the API it describes.

Verified 2026-12-26 against the botocore SQS model (api version 2012-11-05):
``StartMessageMoveTask`` declares ``ResourceNotFoundException``,
``RequestThrottled``, ``InvalidAddress``, ``InvalidSecurity`` and
``UnsupportedOperation``, and its documentation states that "only one active
message movement task is supported per queue at any given time". There is no
dedicated shape for the concurrent case, so :func:`is_already_running` matches
the ``UnsupportedOperation`` code *and* an ``already running`` message
substring.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Optional

import boto3
from botocore.exceptions import ClientError

from redrive_config import RedriveConfig

logger = logging.getLogger(__name__)

METRIC_NAMESPACE = "StreamMyCourse/BillingFulfillment"
REDRIVE_METRIC = "DlqRedriveTask"

#: Matched case-insensitively against the SQS error message.
_ALREADY_RUNNING_SUBSTRING = "already running"

#: Returned by SQS when a second move task targets the same source queue.
_UNSUPPORTED_OPERATION_CODE = "UnsupportedOperation"


def is_already_running(exc: BaseException) -> bool:
    """True when ``exc`` means "a move task for this DLQ is already in flight".

    Matching the message first keeps the common path precise; the bare
    ``UnsupportedOperation`` code is also accepted because that is the only code
    SQS documents for a rejected move task. The caller logs the raw error, so a
    genuinely unsupported source is still visible in the Lambda logs.
    """
    if not isinstance(exc, ClientError):
        return False
    error = exc.response.get("Error") or {}
    message = str(error.get("Message") or "")
    if _ALREADY_RUNNING_SUBSTRING in message.lower():
        return True
    return str(error.get("Code") or "") == _UNSUPPORTED_OPERATION_CODE


class SqsQueueMover:
    """Thin boto3 wrapper: one move task from the DLQ back to the main queue."""

    def __init__(self, *, region: str, sqs_client: Any = None, cloudwatch_client: Any = None) -> None:
        self._region = region
        self._sqs = sqs_client
        self._cloudwatch = cloudwatch_client

    def _sqs_client(self) -> Any:
        if self._sqs is None:
            self._sqs = boto3.client("sqs", region_name=self._region)
        return self._sqs

    def _cloudwatch_client(self) -> Any:
        if self._cloudwatch is None:
            self._cloudwatch = boto3.client("cloudwatch", region_name=self._region)
        return self._cloudwatch

    def visible_message_count(self, queue_url: str) -> int:
        """Messages a move task can actually pick up right now.

        In-flight messages are excluded on purpose: they are being received by
        the worker, so they either succeed (deleted) or become visible again
        after the visibility timeout and are caught by the next run.
        """
        return self._attribute_count(queue_url, "ApproximateNumberOfMessages")

    def in_flight_message_count(self, queue_url: str) -> int:
        return self._attribute_count(queue_url, "ApproximateNumberOfMessagesNotVisible")

    def _attribute_count(self, queue_url: str, attribute: str) -> int:
        response = self._sqs_client().get_queue_attributes(
            QueueUrl=queue_url,
            AttributeNames=[attribute],
        )
        attributes = response.get("Attributes") or {}
        try:
            return int(attributes.get(attribute) or 0)
        except (TypeError, ValueError):
            return 0

    def start_message_move_task(
        self,
        *,
        source_arn: str,
        destination_arn: str,
        max_messages_per_second: Optional[int] = None,
    ) -> str:
        request: dict[str, Any] = {
            "SourceArn": source_arn,
            "DestinationArn": destination_arn,
        }
        if max_messages_per_second is not None:
            request["MaxNumberOfMessagesPerSecond"] = max_messages_per_second
        response = self._sqs_client().start_message_move_task(**request)
        return str(response.get("TaskHandle") or "")

    def publish_redrive_metric(self, status: str) -> None:
        self._cloudwatch_client().put_metric_data(
            Namespace=METRIC_NAMESPACE,
            MetricData=[
                {
                    "MetricName": REDRIVE_METRIC,
                    "Dimensions": [{"Name": "Status", "Value": status}],
                    "Unit": "Count",
                    "Value": 1,
                }
            ],
        )


def build_mover(config: RedriveConfig) -> SqsQueueMover:
    """Wire the adapter from Lambda env.

    Takes the parsed config (not ``**kwargs``) so the handler's single
    ``_mover_factory(config)`` call is the only wiring point, and so a test can
    substitute the factory without touching boto3.
    """
    resolved = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION")
    logger.debug(
        "redrive mover built environment=%s region=%s",
        config.deployment_environment,
        resolved or "eu-west-1",
    )
    return SqsQueueMover(region=resolved or "eu-west-1")
