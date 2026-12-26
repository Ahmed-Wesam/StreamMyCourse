#!/usr/bin/env bash
# Shared SQS queue-name construction for the billing fulfillment pipeline.
# Sourced by scripts/deploy-payments.sh and scripts/billing-redrive.sh so the
# operator script can never target a queue the stack did not create.
#
# The stack itself names these queues with !Sub in
# infrastructure/templates/payments-stack.yaml; keep the three in step.

billing_fulfillment_dlq_queue_name() {
  printf 'StreamMyCourse-BillingFulfillment-DLQ-%s' "$1"
}

billing_fulfillment_queue_name() {
  printf 'StreamMyCourse-BillingFulfillment-%s' "$1"
}
