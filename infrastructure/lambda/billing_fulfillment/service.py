"""Billing fulfillment application service (WS3)."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Protocol

from fulfillment_config import FulfillmentConfig
from domain_events import BillingDomainEvent

logger = logging.getLogger(__name__)

#: Failure classes for a record that could not be processed (see ``classify_failure``).
FAILURE_TERMINAL = "terminal"
FAILURE_ALERT = "alert"
FAILURE_RETRY = "retry"

#: Marker the worker puts on the exception it raises for a cross-environment event.
ENVIRONMENT_MISMATCH_PREFIX = "billing fulfillment environment mismatch"

#: Raised by ``fulfillment_repo`` when the purchase row an event targets is gone.
PURCHASE_NOT_FOUND_PREFIX = "purchase not found"


@dataclass(frozen=True)
class FulfillmentResult:
    recorded: bool = False
    subscription_updated: bool = False
    purchase_updated: bool = False
    skipped_environment: bool = False


class FulfillmentRepository(Protocol):
    def process_event(self, event: BillingDomainEvent) -> FulfillmentResult:
        """Persist webhook idempotently and apply subscription mutation when new."""


def process_domain_event(
    event: BillingDomainEvent,
    config: FulfillmentConfig,
    repo: FulfillmentRepository,
) -> FulfillmentResult:
    if event.environment != config.deployment_environment:
        logger.error(
            "billing_fulfillment environment mismatch message_env=%s deployment_env=%s "
            "provider_event_id=%s",
            event.environment,
            config.deployment_environment,
            event.provider_event_id,
        )
        return FulfillmentResult(skipped_environment=True)
    return repo.process_event(event)


def classify_failure(exc: BaseException) -> str:
    """Decide whether a failed record is worth retrying.

    - ``terminal``: the event can never be applied here (cross-environment
      message). Retrying only burns visibility timeouts, and with a DLQ redrive
      in place it would loop forever.
    - ``alert``: the event parsed but its target row is gone. Retrying cannot
      help, yet it may mean a charged purchase lost its row, so an operator has
      to see it — hence "terminal for retry, loud for humans".
    - ``retry``: everything else (transient DB/network faults) keeps today's
      behaviour of reporting a batch item failure.
    """
    message = str(exc)
    if message.startswith(ENVIRONMENT_MISMATCH_PREFIX):
        return FAILURE_TERMINAL
    if isinstance(exc, ValueError) and message.startswith(PURCHASE_NOT_FOUND_PREFIX):
        return FAILURE_ALERT
    return FAILURE_RETRY
