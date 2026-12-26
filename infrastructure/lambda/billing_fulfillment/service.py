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
FAILURE_MONEY = "money"
FAILURE_RETRY = "retry"

#: Marker the worker puts on the exception it raises for a cross-environment event.
ENVIRONMENT_MISMATCH_PREFIX = "billing fulfillment environment mismatch"

#: Raised by ``fulfillment_repo`` when the purchase row an event targets is gone.
PURCHASE_NOT_FOUND_PREFIX = "purchase not found"

#: Shared prefix of the paid-uniqueness indexes (``0001_schema.sql``):
#: ``uq_purchases_one_paid_course_per_user_course_env`` and
#: ``uq_purchases_one_paid_bundle_per_user_env``. A violation means a second
#: paid row for one user+product, i.e. the student was charged twice.
DOUBLE_CHARGE_CONSTRAINT_PREFIX = "uq_purchases_one_paid_"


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
    - ``money``: a paid-uniqueness index was violated, so two paid rows exist for
      one user+product. Access is already granted by the first row and retrying
      can never succeed, but the second charge must be **refunded** — it is a
      money event, not queue noise, so the worker alerts on its own metric.
    - ``retry``: everything else (transient DB/network faults) keeps today's
      behaviour of reporting a batch item failure.

    The decision is made from the message alone: ``psycopg2`` is optional in this
    package (and importing a driver here would cross the service boundary), so a
    driver error is recognised by its constraint name — the same technique
    already used for ``PURCHASE_NOT_FOUND_PREFIX``.
    """
    message = str(exc)
    if message.startswith(ENVIRONMENT_MISMATCH_PREFIX):
        return FAILURE_TERMINAL
    if isinstance(exc, ValueError) and message.startswith(PURCHASE_NOT_FOUND_PREFIX):
        return FAILURE_ALERT
    if DOUBLE_CHARGE_CONSTRAINT_PREFIX in message:
        return FAILURE_MONEY
    return FAILURE_RETRY
