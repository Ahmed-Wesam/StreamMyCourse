#!/usr/bin/env bash
# Deploy StreamMyCourse-Payments-{env}: billing edge + fulfillment SQS/Lambda (WS2).
#
# Payment provider (PAYMENT_PROVIDER): bank_al_etihad (default, live Payments+ checkout)
# or mock (fake adapter for dev/CI).
#
# Bank al Etihad inputs, read from the environment and passed straight through as
# CloudFormation parameters. Values are never echoed:
#   BANK_ALETIHAD_SECRET_ARN    Secrets Manager ARN (streammycourse/bank-al-etihad/{env})
#   BANK_ALETIHAD_AUTH_TOKEN    optional inline Payments+ API key; wins over the secret
#   BANK_ALETIHAD_BASE_URL      Payments+ host (no safe default; required unless mock)
#   BANK_ALETIHAD_CAPTURE_PATH  capture-context route (no safe default; required unless mock)
# When the provider is not mock, at least one of BANK_ALETIHAD_SECRET_ARN /
# BANK_ALETIHAD_AUTH_TOKEN must be set, and both BANK_ALETIHAD_BASE_URL and
# BANK_ALETIHAD_CAPTURE_PATH must be non-empty.
set -euo pipefail

ENV="${1:?Usage: deploy-payments.sh <prod|dev> <region> <artifact_bucket> <suffix>}"
REGION="${2:?region}"
ARTIFACT_BUCKET="${3:?artifact bucket}"
SUFFIX="${4:?suffix}"

case "$ENV" in
prod | dev) ;;
*)
  echo "Environment must be prod or dev, got: $ENV" >&2
  exit 1
  ;;
esac

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=scripts/lib/billing_queue_names.sh
source "$ROOT/scripts/lib/billing_queue_names.sh"
TEMPLATE_DIR="$ROOT/infrastructure/templates"
EDGE_DIR="$ROOT/infrastructure/lambda/billing_edge"
FULFILL_DIR="$ROOT/infrastructure/lambda/billing_fulfillment"
REDRIVE_DIR="$ROOT/infrastructure/lambda/billing_redrive"

PAYMENTS_STACK="StreamMyCourse-Payments-${ENV}"
DSQL_ENDPOINT_PARAM="${DSQL_ENDPOINT:-}"
DSQL_CLUSTER_ARN_PARAM="${DSQL_CLUSTER_ARN:-}"
if [[ -z "$DSQL_ENDPOINT_PARAM" || -z "$DSQL_CLUSTER_ARN_PARAM" ]]; then
  echo "DSQL_ENDPOINT and DSQL_CLUSTER_ARN are required for payments deploy (from StreamMyCourse-Dsql-${ENV})." >&2
  exit 1
fi

CATALOG_LAMBDA_ARN="${CATALOG_LAMBDA_ARN:-}"
BILLING_SHOPPER_RESULT_URL="${BILLING_SHOPPER_RESULT_URL:-}"
# CORS default is per-environment: dev must never advertise the prod apex, or the
# browser rejects the billing calls the hosted dev SPA makes.
case "$ENV" in
prod) CORS_DEFAULT="https://researchspectrum.org,https://teach.researchspectrum.org,http://localhost:5173,http://localhost:5174" ;;
dev) CORS_DEFAULT="http://localhost:5173,http://127.0.0.1:5173,http://localhost:5174,http://127.0.0.1:5174" ;;
esac
CORS="${CORS:-$CORS_DEFAULT}"

_resolve_billing_shopper_result_url() {
  if [[ -n "${BILLING_SHOPPER_RESULT_URL}" ]]; then
    return 0
  fi
  local edge_stack="StreamMyCourse-EdgeHosting-${ENV}"
  local edge_region="${EDGE_REGION:-us-east-1}"
  local student_url=""
  if aws cloudformation describe-stacks --stack-name "$edge_stack" --region "$edge_region" &>/dev/null; then
    student_url="$(aws cloudformation describe-stacks \
      --stack-name "$edge_stack" \
      --region "$edge_region" \
      --query 'Stacks[0].Outputs[?OutputKey==`StudentSiteUrl`].OutputValue' \
      --output text)"
  fi
  if [[ -n "${student_url}" && "${student_url}" != "None" ]]; then
    BILLING_SHOPPER_RESULT_URL="${student_url%/}/billing/result"
  fi
}

_resolve_billing_shopper_result_url

EDGE_ZIP="/tmp/billing-edge-${ENV}-$$.zip"
FULFILL_ZIP="/tmp/billing-fulfillment-${ENV}-$$.zip"
REDRIVE_ZIP="/tmp/billing-redrive-${ENV}-$$.zip"
EDGE_BUILD="/tmp/billing-edge-build-${ENV}-$$"
FULFILL_BUILD="/tmp/billing-fulfillment-build-${ENV}-$$"
REDRIVE_BUILD="/tmp/billing-redrive-build-${ENV}-$$"
EDGE_KEY="billing-edge-${ENV}-${SUFFIX}.zip"
FULFILL_KEY="billing-fulfillment-${ENV}-${SUFFIX}.zip"
REDRIVE_KEY="billing-redrive-${ENV}-${SUFFIX}.zip"
trap 'rm -f "$EDGE_ZIP" "$FULFILL_ZIP" "$REDRIVE_ZIP"; rm -rf "$EDGE_BUILD" "$FULFILL_BUILD" "$REDRIVE_BUILD"' EXIT

[[ -d "$EDGE_DIR" ]] || {
  echo "Missing billing edge Lambda: $EDGE_DIR" >&2
  exit 1
}
[[ -f "${FULFILL_DIR}/worker.py" ]] || {
  echo "Missing billing fulfillment Lambda: ${FULFILL_DIR}/worker.py" >&2
  exit 1
}
[[ -f "${REDRIVE_DIR}/redrive_handler.py" ]] || {
  echo "Missing billing DLQ redrive Lambda: ${REDRIVE_DIR}/redrive_handler.py" >&2
  exit 1
}

_zip_dir_recursive() {
  local src="$1"
  local out="$2"
  if command -v zip >/dev/null 2>&1; then
    ( cd "$src" && zip -rq "$out" . )
    return
  fi
  local py=""
  if command -v python3 >/dev/null 2>&1; then
    py="python3"
  elif command -v python >/dev/null 2>&1; then
    py="python"
  else
    echo "Neither zip(1) nor python3/python found; install Info-ZIP zip or Python." >&2
    exit 1
  fi
  "$py" - "$src" "$out" <<'PY'
import os, sys, zipfile
src, out = sys.argv[1], sys.argv[2]
with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
    for root, _, files in os.walk(src):
        for name in files:
            path = os.path.join(root, name)
            if os.path.isfile(path):
                zf.write(path, os.path.relpath(path, src))
PY
}

_zip_one_file() {
  local dir="$1"
  local file="$2"
  local out="$3"
  if command -v zip >/dev/null 2>&1; then
    ( cd "$dir" && zip -jq "$out" "$file" )
    return
  fi
  local py=""
  if command -v python3 >/dev/null 2>&1; then
    py="python3"
  elif command -v python >/dev/null 2>&1; then
    py="python"
  else
    echo "Neither zip(1) nor python3/python found; install Info-ZIP zip or Python." >&2
    exit 1
  fi
  "$py" - "$dir" "$file" "$out" <<'PY'
import os, sys, zipfile
d, fn, out = sys.argv[1], sys.argv[2], sys.argv[3]
path = os.path.join(d, fn)
with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
    zf.write(path, fn)
PY
}

rm -rf "$EDGE_BUILD"
mkdir -p "$EDGE_BUILD"
( cd "$EDGE_DIR" && \
  find . -type f ! -path './_vendor/*' ! -path '*/__pycache__/*' ! -name '*.pyc' -print0 \
    | xargs -0 -I{} cp --parents '{}' "$EDGE_BUILD" )

REQ_FILE="$EDGE_DIR/requirements.txt"
if [[ -f "$REQ_FILE" ]] && grep -qvE '^\s*($|#)' "$REQ_FILE" 2>/dev/null; then
  echo "Installing billing edge runtime deps into $EDGE_BUILD/_vendor"
  pip install \
    --quiet \
    --platform manylinux2014_x86_64 \
    --only-binary=:all: \
    --python-version 3.11 \
    --implementation cp \
    -r "$REQ_FILE" \
    -t "$EDGE_BUILD/_vendor"
fi

_zip_dir_recursive "$EDGE_BUILD" "$EDGE_ZIP"

rm -rf "$FULFILL_BUILD"
mkdir -p "$FULFILL_BUILD"
( cd "$FULFILL_DIR" && \
  find . -type f ! -path './_vendor/*' ! -path '*/__pycache__/*' ! -name '*.pyc' -print0 \
    | xargs -0 -I{} cp --parents '{}' "$FULFILL_BUILD" )
cp "$ROOT/infrastructure/lambda/catalog/dsql_connect.py" "$FULFILL_BUILD/"
cp "$ROOT/infrastructure/lambda/catalog/services/common/db_tx.py" "$FULFILL_BUILD/db_tx.py"

FULFILL_REQ="$FULFILL_DIR/requirements.txt"
if [[ -f "$FULFILL_REQ" ]] && grep -qvE '^\s*($|#)' "$FULFILL_REQ" 2>/dev/null; then
  echo "Installing billing fulfillment runtime deps into $FULFILL_BUILD/_vendor"
  pip install \
    --quiet \
    --platform manylinux2014_x86_64 \
    --only-binary=:all: \
    --python-version 3.11 \
    --implementation cp \
    -r "$FULFILL_REQ" \
    -t "$FULFILL_BUILD/_vendor"
fi

_zip_dir_recursive "$FULFILL_BUILD" "$FULFILL_ZIP"

# The redrive Lambda is pure stdlib + boto3 (no vendored deps), so the build is
# just the package files.
rm -rf "$REDRIVE_BUILD"
mkdir -p "$REDRIVE_BUILD"
( cd "$REDRIVE_DIR" && \
  find . -type f ! -path './_vendor/*' ! -path '*/__pycache__/*' ! -name '*.pyc' -print0 \
    | xargs -0 -I{} cp --parents '{}' "$REDRIVE_BUILD" )

_zip_dir_recursive "$REDRIVE_BUILD" "$REDRIVE_ZIP"

echo "Uploading billing edge s3://${ARTIFACT_BUCKET}/${EDGE_KEY}"
aws s3 cp "$EDGE_ZIP" "s3://${ARTIFACT_BUCKET}/${EDGE_KEY}" --region "$REGION"
echo "Uploading billing fulfillment s3://${ARTIFACT_BUCKET}/${FULFILL_KEY}"
aws s3 cp "$FULFILL_ZIP" "s3://${ARTIFACT_BUCKET}/${FULFILL_KEY}" --region "$REGION"
echo "Uploading billing DLQ redrive s3://${ARTIFACT_BUCKET}/${REDRIVE_KEY}"
aws s3 cp "$REDRIVE_ZIP" "s3://${ARTIFACT_BUCKET}/${REDRIVE_KEY}" --region "$REGION"

PAYMENT_PROVIDER="${PAYMENT_PROVIDER:-bank_al_etihad}"
BANK_ALETIHAD_SECRET_ARN="${BANK_ALETIHAD_SECRET_ARN:-}"
BANK_ALETIHAD_AUTH_TOKEN="${BANK_ALETIHAD_AUTH_TOKEN:-}"
BANK_ALETIHAD_BASE_URL="${BANK_ALETIHAD_BASE_URL:-}"
BANK_ALETIHAD_CAPTURE_PATH="${BANK_ALETIHAD_CAPTURE_PATH:-}"
BILLING_FULFILLMENT_ALERT_EMAIL="${BILLING_FULFILLMENT_ALERT_EMAIL:-}"

case "$PAYMENT_PROVIDER" in
bank_al_etihad | mock) ;;
*)
  echo "PAYMENT_PROVIDER must be bank_al_etihad or mock, got: $PAYMENT_PROVIDER" >&2
  exit 1
  ;;
esac

# Fail deploy when the live provider has no usable credentials or routes (mock skips).
if [[ "$PAYMENT_PROVIDER" != "mock" ]]; then
  if [[ -z "${BILLING_SHOPPER_RESULT_URL}" ]]; then
    echo "BILLING_SHOPPER_RESULT_URL is empty; deploy edge hosting first or set StudentSiteUrl output" >&2
    exit 1
  fi
  if [[ -z "${BANK_ALETIHAD_BASE_URL}" ]]; then
    echo "BANK_ALETIHAD_BASE_URL is empty; set it to the Payments+ host (test https://merchant-order-token.baelab.net, prod https://merchant-order-token.bankaletihad.com)" >&2
    exit 1
  fi
  if [[ -z "${BANK_ALETIHAD_CAPTURE_PATH}" ]]; then
    echo "BANK_ALETIHAD_CAPTURE_PATH is empty; set the capture-context route for this environment (test /v1/payments/capture-context, prod /v1/payments/app2/capture-context)" >&2
    exit 1
  fi
  if [[ -z "${BANK_ALETIHAD_SECRET_ARN}" && -z "${BANK_ALETIHAD_AUTH_TOKEN}" ]]; then
    echo "Bank al Etihad credentials missing: set BANK_ALETIHAD_SECRET_ARN (streammycourse/bank-al-etihad/${ENV}) or BANK_ALETIHAD_AUTH_TOKEN" >&2
    exit 1
  fi
fi

_ensure_payments_stack_deployable() {
  if aws cloudformation describe-stacks --stack-name "$PAYMENTS_STACK" --region "$REGION" &>/dev/null; then
    local status
    status="$(aws cloudformation describe-stacks \
      --stack-name "$PAYMENTS_STACK" \
      --region "$REGION" \
      --query 'Stacks[0].StackStatus' \
      --output text)"
    case "$status" in
      ROLLBACK_COMPLETE|ROLLBACK_FAILED)
        echo "Deleting payments stack in ${status} before redeploy"
        aws cloudformation delete-stack --stack-name "$PAYMENTS_STACK" --region "$REGION"
        aws cloudformation wait stack-delete-complete --stack-name "$PAYMENTS_STACK" --region "$REGION"
        ;;
    esac
  fi
  if ! aws cloudformation describe-stacks --stack-name "$PAYMENTS_STACK" --region "$REGION" &>/dev/null; then
    # Orphan queues left by a deleted stack, named exactly as the template does:
    #   StreamMyCourse-BillingFulfillment-DLQ-${ENV}, StreamMyCourse-BillingFulfillment-${ENV}
    for q in "$(billing_fulfillment_dlq_queue_name "$ENV")" "$(billing_fulfillment_queue_name "$ENV")"; do
      local url=""
      url="$(aws sqs get-queue-url --queue-name "$q" --region "$REGION" --output text 2>/dev/null || true)"
      if [[ -n "${url}" && "${url}" != "None" ]]; then
        echo "Deleting orphan SQS queue ${q} (no active payments stack)"
        aws sqs delete-queue --queue-url "$url" --region "$REGION"
      fi
    done
  fi
}

_ensure_payments_stack_deployable

PAYMENTS_TEMPLATE="${TEMPLATE_DIR}/payments-stack.yaml"
if command -v cygpath >/dev/null 2>&1; then
  VALIDATE_BODY_URI="file://$(cygpath -m "$PAYMENTS_TEMPLATE")"
else
  VALIDATE_BODY_URI="file://${PAYMENTS_TEMPLATE}"
fi
aws cloudformation validate-template \
  --template-body "$VALIDATE_BODY_URI" \
  --region "$REGION"

echo "Deploying payments stack: $PAYMENTS_STACK (DsqlEndpoint set, DsqlClusterArn set)"
aws cloudformation deploy \
  --template-file "$PAYMENTS_TEMPLATE" \
  --stack-name "$PAYMENTS_STACK" \
  --capabilities CAPABILITY_IAM CAPABILITY_NAMED_IAM \
  --region "$REGION" \
  --no-fail-on-empty-changeset \
  --parameter-overrides \
  "Environment=${ENV}" \
  "LambdaCodeS3Bucket=${ARTIFACT_BUCKET}" \
  "BillingEdgeCodeS3Key=${EDGE_KEY}" \
  "BillingFulfillmentCodeS3Key=${FULFILL_KEY}" \
  "BillingRedriveCodeS3Key=${REDRIVE_KEY}" \
  "DsqlEndpoint=${DSQL_ENDPOINT_PARAM}" \
  "DsqlClusterArn=${DSQL_CLUSTER_ARN_PARAM}" \
  "PaymentProvider=${PAYMENT_PROVIDER}" \
  "BankAlEtihadSecretArn=${BANK_ALETIHAD_SECRET_ARN}" \
  "BankAlEtihadAuthToken=${BANK_ALETIHAD_AUTH_TOKEN}" \
  "BankAlEtihadBaseUrl=${BANK_ALETIHAD_BASE_URL}" \
  "BankAlEtihadCapturePath=${BANK_ALETIHAD_CAPTURE_PATH}" \
  "BillingFulfillmentAlertEmail=${BILLING_FULFILLMENT_ALERT_EMAIL}" \
  "CatalogLambdaArn=${CATALOG_LAMBDA_ARN}" \
  "BillingShopperResultUrl=${BILLING_SHOPPER_RESULT_URL}" \
  "CorsAllowOrigin=${CORS}"
