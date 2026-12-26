"""SQS-triggered billing fulfillment worker (WS3)."""

from __future__ import annotations

import _vendor_bootstrap  # noqa: F401  # must precede fulfillment_repo -> psycopg2

import json
import logging
import os
from typing import Any, Dict, List

import boto3

from domain_events import BillingDomainEvent
from fulfillment_config import FulfillmentConfig, load_fulfillment_config
from fulfillment_repo import get_cached_repository
from service import (
    ENVIRONMENT_MISMATCH_PREFIX,
    FAILURE_RETRY,
    FulfillmentRepository,
    classify_failure,
    process_domain_event,
)
from sqs_scheduled_poll import run_scheduled_polls, should_poll_queue

logger = logging.getLogger(__name__)
logger.setLevel(os.environ.get("LOG_LEVEL", "INFO").upper())

METRIC_NAMESPACE = "StreamMyCourse/BillingFulfillment"
UNSETTLEABLE_METRIC = "UnsettleableEvent"

_config_loader = load_fulfillment_config
_repo_factory = get_cached_repository

_cloudwatch: Any = None


def _cloudwatch_client() -> Any:
    """Create the CloudWatch client on first use.

    Importing this module must not need AWS_REGION or credentials, and a metrics
    outage must never decide a message's fate — see ``_emit_unsettleable_metric``.
    """
    global _cloudwatch
    if _cloudwatch is None:
        region = (
            os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or "eu-west-1"
        )
        _cloudwatch = boto3.client("cloudwatch", region_name=region)
    return _cloudwatch


def _emit_unsettleable_metric(failure_class: str) -> None:
    """Publish one ``UnsettleableEvent`` count so the alarm can key on the class."""
    try:
        _cloudwatch_client().put_metric_data(
            Namespace=METRIC_NAMESPACE,
            MetricData=[
                {
                    "MetricName": UNSETTLEABLE_METRIC,
                    "Dimensions": [{"Name": "Class", "Value": failure_class}],
                    "Unit": "Count",
                    "Value": 1,
                }
            ],
        )
    except Exception:
        logger.warning(
            "billing_fulfillment metric_publish_failed namespace=%s metric=%s class=%s",
            METRIC_NAMESPACE,
            UNSETTLEABLE_METRIC,
            failure_class,
            exc_info=True,
        )


def _parse_record_body(body: str) -> BillingDomainEvent:
    data = json.loads(body)
    if not isinstance(data, dict):
        raise ValueError("SQS body must be a JSON object")
    return BillingDomainEvent.from_sqs_dict(data)


def process_sqs_record(
    record: Dict[str, Any],
    *,
    config: FulfillmentConfig,
    repo: FulfillmentRepository,
) -> None:
    message_id = str(record.get("messageId") or "")
    body = record.get("body") or ""
    if not isinstance(body, str):
        raise ValueError("SQS record body must be a string")
    event = _parse_record_body(body)
    result = process_domain_event(event, config, repo)
    if result.skipped_environment:
        raise ValueError(
            f"{ENVIRONMENT_MISMATCH_PREFIX}: message={event.environment!r} "
            f"deployment={config.deployment_environment!r}"
        )
    logger.info(
        "billing_fulfillment processed message_id=%s provider_event_id=%s event_type=%s "
        "recorded=%s subscription_updated=%s skipped_environment=%s",
        message_id,
        event.provider_event_id,
        event.event_type,
        result.recorded,
        result.subscription_updated,
        result.skipped_environment,
    )


def _load_runtime() -> tuple[FulfillmentConfig, FulfillmentRepository]:
    config = _config_loader()
    if not config.deployment_environment:
        raise RuntimeError("DEPLOYMENT_ENVIRONMENT is required")
    dsql = (config.dsql_endpoint or "").strip()
    if not dsql:
        raise RuntimeError("DSQL_ENDPOINT is required for billing fulfillment")
    if dsql and (
        (os.environ.get("DB_HOST") or "").strip()
        or (os.environ.get("DB_SECRET_ARN") or "").strip()
    ):
        raise RuntimeError(
            "Configure DSQL_ENDPOINT only for billing fulfillment, not RDS DB_* env vars"
        )
    return config, _repo_factory(config)


def _process_records(
    records: List[Dict[str, Any]],
    *,
    config: FulfillmentConfig,
    repo: FulfillmentRepository,
) -> List[Dict[str, str]]:
    failures: List[Dict[str, str]] = []
    for record in records:
        message_id = str(record.get("messageId") or "")
        try:
            process_sqs_record(record, config=config, repo=repo)
        except Exception as exc:
            failure_class = classify_failure(exc)
            if failure_class == FAILURE_RETRY:
                logger.exception(
                    "billing_fulfillment failed message_id=%s",
                    message_id,
                )
                if message_id:
                    failures.append({"itemIdentifier": message_id})
                continue
            # Terminal/alert: omitting the message from batchItemFailures makes the
            # scheduled-poll path delete it once, so it stops redelivering (and,
            # once the DLQ redrive lands, stops looping). Alerts are logged at
            # ERROR because a charged purchase may have lost its row.
            logger.error(
                "billing_fulfillment unsettleable_event class=%s message_id=%s error=%s",
                failure_class,
                message_id,
                exc,
                exc_info=True,
            )
            _emit_unsettleable_metric(failure_class)
    return failures


def lambda_handler(event: Dict[str, Any], context: Any) -> Dict[str, Any]:
    if should_poll_queue(event):
        queue_url = (os.environ.get("WORK_QUEUE_URL") or "").strip()
        loaded: Dict[str, Any] = {}

        def handle_batch(records: List[Dict[str, Any]]) -> List[Dict[str, str]]:
            if "config" not in loaded:
                loaded["config"], loaded["repo"] = _load_runtime()
            return _process_records(records, config=loaded["config"], repo=loaded["repo"])

        return {"batchItemFailures": run_scheduled_polls(queue_url, handle_batch)}

    records: List[Dict[str, Any]] = list(event.get("Records") or [])
    config, repo = _load_runtime()
    if not records:
        return {"batchItemFailures": []}
    return {"batchItemFailures": _process_records(records, config=config, repo=repo)}
