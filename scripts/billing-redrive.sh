#!/usr/bin/env bash
# One-off manual redrive of the billing fulfillment DLQ (slice 3 companion).
#
# The hourly BillingRedrive Lambda handles the routine case. This script is for
# the moments an operator wants to act now — after fixing a transient cause, or
# to drain a backlog without waiting for the next hour.
#
# Usage:
#   ./scripts/billing-redrive.sh [--env prod|dev] [--region REGION] [--confirm] [--dry-run]
#
# Dry-run is the default: without --confirm nothing is moved and only the queue
# depths are reported.
#
# Safe because the fulfillment worker deletes terminal/alert messages instead of
# retrying them, so a poison message cannot loop back into the DLQ forever.
# SQS allows one move task per source queue; "already running" is reported as
# success because the move is already in progress.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/lib/billing_queue_names.sh
source "$SCRIPT_DIR/lib/billing_queue_names.sh"

ENV="prod"
REGION="${AWS_REGION:-eu-west-1}"
DRY_RUN=true
CONFIRM=false

usage() {
  echo "Usage: $0 [--env prod|dev] [--region REGION] [--confirm] [--dry-run]" >&2
  echo "  --env       Deployment environment (prod or dev). Default: prod." >&2
  echo "  --region    AWS region of the payments stack. Default: \$AWS_REGION or eu-west-1." >&2
  echo "  --dry-run   Report queue depths only (default; no move task is started)." >&2
  echo "  --confirm   Start the DLQ redrive task." >&2
}

while [[ $# -gt 0 ]]; do
  case "$1" in
  --env)
    shift
    ENV="${1:?--env requires prod or dev}"
    ;;
  --region)
    shift
    REGION="${1:?--region requires a value}"
    ;;
  --confirm)
    CONFIRM=true
    DRY_RUN=false
    ;;
  --dry-run)
    DRY_RUN=true
    CONFIRM=false
    ;;
  -h | --help)
    usage
    exit 0
    ;;
  *)
    echo "Unknown argument: $1" >&2
    usage
    exit 1
    ;;
  esac
  shift
done

case "$ENV" in
prod | dev) ;;
*)
  echo "Environment must be prod or dev, got: $ENV" >&2
  exit 1
  ;;
esac

if ! command -v aws >/dev/null 2>&1; then
  echo "aws CLI is required" >&2
  exit 1
fi

DLQ_NAME="$(billing_fulfillment_dlq_queue_name "$ENV")"
QUEUE_NAME="$(billing_fulfillment_queue_name "$ENV")"

_queue_url() {
  local name="$1"
  local url
  url="$(aws sqs get-queue-url --queue-name "$name" --region "$REGION" --output text 2>/dev/null || true)"
  if [[ -z "$url" || "$url" == "None" ]]; then
    echo "Queue not found: $name (region $REGION). Is StreamMyCourse-Payments-${ENV} deployed?" >&2
    exit 1
  fi
  printf '%s' "$url"
}

_queue_attribute() {
  local url="$1"
  local attribute="$2"
  local value
  value="$(aws sqs get-queue-attributes \
    --queue-url "$url" \
    --attribute-names "$attribute" \
    --region "$REGION" \
    --query "Attributes.${attribute}" \
    --output text 2>/dev/null || true)"
  printf '%s' "${value:-?}"
}

# Visible messages are what a move task can pick up. In-flight messages are
# reported too, because during a running move task they are the remainder.
report_depths() {
  local phase="$1"
  echo "${phase} (env ${ENV}, region ${REGION}):"
  echo "  ${DLQ_NAME}: $(_queue_attribute "$DLQ_URL" ApproximateNumberOfMessages) visible, $(_queue_attribute "$DLQ_URL" ApproximateNumberOfMessagesNotVisible) in flight"
  echo "  ${QUEUE_NAME}: $(_queue_attribute "$QUEUE_URL" ApproximateNumberOfMessages) visible, $(_queue_attribute "$QUEUE_URL" ApproximateNumberOfMessagesNotVisible) in flight"
}

DLQ_URL="$(_queue_url "$DLQ_NAME")"
QUEUE_URL="$(_queue_url "$QUEUE_NAME")"

report_depths "Queue depth before"

DLQ_VISIBLE="$(_queue_attribute "$DLQ_URL" ApproximateNumberOfMessages)"

if [[ "$DLQ_VISIBLE" == "0" ]]; then
  echo "DLQ is empty; nothing to redrive."
  exit 0
fi

if [[ "$DRY_RUN" == true ]]; then
  echo "[dry-run] Would move ${DLQ_VISIBLE} message(s) from ${DLQ_NAME} to ${QUEUE_NAME}."
  echo "[dry-run] Re-run with --confirm to start the move task."
  exit 0
fi

DLQ_ARN="$(_queue_attribute "$DLQ_URL" QueueArn)"
QUEUE_ARN="$(_queue_attribute "$QUEUE_URL" QueueArn)"

echo "Starting DLQ redrive task: ${DLQ_NAME} -> ${QUEUE_NAME}"
if ! move_output="$(aws sqs start-message-move-task \
  --source-arn "$DLQ_ARN" \
  --destination-arn "$QUEUE_ARN" \
  --region "$REGION" \
  --output text 2>&1)"; then
  # SQS allows one move task per source queue and has no dedicated error shape
  # for the concurrent case, so match both the documented code and the message.
  if [[ "$move_output" == *"already running"* || "$move_output" == *"AlreadyRunning"* || "$move_output" == *"UnsupportedOperation"* ]]; then
    echo "A move task is already running for ${DLQ_NAME}; treating as success."
    move_output=""
  else
    echo "Failed to start DLQ redrive task:" >&2
    echo "$move_output" >&2
    exit 1
  fi
fi

if [[ -n "$move_output" && "$move_output" != "None" ]]; then
  echo "Move task started: $move_output"
else
  echo "Move task in progress."
fi

# The move is asynchronous: SQS caps a redrive task at 36 hours, so the "after"
# reading is a snapshot, not a completion proof.
report_depths "Queue depth after (move task is asynchronous)"

echo "DLQ redrive requested. Watch ${QUEUE_NAME} drain and the worker logs at /aws/lambda/${QUEUE_NAME}."
