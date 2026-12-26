"""Environment-driven configuration for the billing DLQ redrive Lambda."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Optional

#: SQS rejects a rate above 500 messages/second (StartMessageMoveTask).
MAX_MESSAGES_PER_SECOND_LIMIT = 500


@dataclass(frozen=True)
class RedriveConfig:
    deployment_environment: str
    dlq_queue_url: str
    dlq_queue_arn: str
    fulfillment_queue_arn: str
    max_messages_per_second: Optional[int] = None


def _parse_rate(raw: str) -> Optional[int]:
    value = (raw or "").strip()
    if not value:
        return None
    try:
        rate = int(value)
    except ValueError as exc:
        raise RuntimeError(
            f"REDRIVE_MAX_MESSAGES_PER_SECOND must be an integer, got {value!r}"
        ) from exc
    if not 1 <= rate <= MAX_MESSAGES_PER_SECOND_LIMIT:
        raise RuntimeError(
            "REDRIVE_MAX_MESSAGES_PER_SECOND must be between 1 and "
            f"{MAX_MESSAGES_PER_SECOND_LIMIT}, got {rate}"
        )
    return rate


def load_redrive_config() -> RedriveConfig:
    return RedriveConfig(
        deployment_environment=os.environ.get("DEPLOYMENT_ENVIRONMENT", "").strip(),
        dlq_queue_url=os.environ.get("DLQ_QUEUE_URL", "").strip(),
        dlq_queue_arn=os.environ.get("DLQ_QUEUE_ARN", "").strip(),
        fulfillment_queue_arn=os.environ.get("FULFILLMENT_QUEUE_ARN", "").strip(),
        max_messages_per_second=_parse_rate(
            os.environ.get("REDRIVE_MAX_MESSAGES_PER_SECOND", "")
        ),
    )
