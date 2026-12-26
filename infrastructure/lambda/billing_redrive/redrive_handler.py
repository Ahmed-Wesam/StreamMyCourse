"""Scheduled redrive of the billing fulfillment DLQ (slice 3).

The DLQ used to be alarm-only, so a message that failed three times needed a
human at a keyboard before a verified payment could be applied. This Lambda runs
hourly and asks SQS to move everything from
``StreamMyCourse-BillingFulfillment-DLQ-{env}`` back to
``StreamMyCourse-BillingFulfillment-{env}``.

Two invariants make that safe:

* Slice 4 (``classify_failure``) deletes terminal/alert messages instead of
  retrying them, so a poison message cannot loop through the redrive forever.
* SQS allows one move task per source queue. A second attempt raises
  ``UnsupportedOperation`` / "already running"; that is treated as success
  because the move is already happening.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Callable, Dict, Optional

import queue_mover
from queue_mover import SqsQueueMover
from redrive_config import RedriveConfig, load_redrive_config

logger = logging.getLogger(__name__)
logger.setLevel(os.environ.get("LOG_LEVEL", "INFO").upper())

STATUS_STARTED = "started"
STATUS_ALREADY_RUNNING = "already_running"
STATUS_EMPTY = "empty"

_config_loader: Callable[[], RedriveConfig] = load_redrive_config
_mover_factory: Callable[..., SqsQueueMover] = queue_mover.build_mover


def _require(value: str, env_name: str) -> str:
    if not (value or "").strip():
        raise RuntimeError(f"{env_name} is required for billing DLQ redrive")
    return value.strip()


def _publish(mover: Any, status: str) -> None:
    """Publish the outcome; a metrics outage must not fail the redrive."""
    try:
        mover.publish_redrive_metric(status)
    except Exception:
        logger.warning("redrive metric_publish_failed status=%s", status, exc_info=True)


def _queue_depth(mover: Any, queue_url: str) -> Optional[int]:
    try:
        return mover.visible_message_count(queue_url)
    except Exception:
        logger.warning("redrive depth_read_failed queue_url=%s", queue_url, exc_info=True)
        return None


def _in_flight(mover: Any, queue_url: str) -> Optional[int]:
    try:
        return mover.in_flight_message_count(queue_url)
    except Exception:
        logger.warning("redrive inflight_read_failed queue_url=%s", queue_url, exc_info=True)
        return None


def lambda_handler(event: Dict[str, Any], context: Any) -> Dict[str, Any]:
    config = _config_loader()
    dlq_arn = _require(config.dlq_queue_arn, "DLQ_QUEUE_ARN")
    destination_arn = _require(config.fulfillment_queue_arn, "FULFILLMENT_QUEUE_ARN")
    dlq_url = _require(config.dlq_queue_url, "DLQ_QUEUE_URL")

    mover = _mover_factory(config)
    depth = _queue_depth(mover, dlq_url)
    in_flight = _in_flight(mover, dlq_url)
    logger.info(
        "redrive start environment=%s dlq_visible=%s dlq_in_flight=%s event_source=%s request_id=%s",
        config.deployment_environment,
        depth if depth is not None else "unknown",
        in_flight if in_flight is not None else "unknown",
        (event or {}).get("source") or "unknown",
        getattr(context, "aws_request_id", "") or "unknown",
    )

    if depth == 0:
        logger.info("redrive skipped reason=empty_dlq environment=%s", config.deployment_environment)
        _publish(mover, STATUS_EMPTY)
        return {"status": STATUS_EMPTY, "dlq_depth": 0}

    try:
        task_handle = mover.start_message_move_task(
            source_arn=dlq_arn,
            destination_arn=destination_arn,
            max_messages_per_second=config.max_messages_per_second,
        )
    except Exception as exc:
        if queue_mover.is_already_running(exc):
            logger.info(
                "redrive already_running environment=%s error=%s",
                config.deployment_environment,
                exc,
            )
            _publish(mover, STATUS_ALREADY_RUNNING)
            return {"status": STATUS_ALREADY_RUNNING, "dlq_depth": depth}
        logger.error(
            "redrive failed environment=%s error=%s",
            config.deployment_environment,
            exc,
            exc_info=True,
        )
        raise

    logger.info(
        "redrive started environment=%s dlq_depth=%s task_handle=%s",
        config.deployment_environment,
        depth if depth is not None else "unknown",
        task_handle,
    )
    _publish(mover, STATUS_STARTED)
    return {"status": STATUS_STARTED, "dlq_depth": depth, "task_handle": task_handle}
