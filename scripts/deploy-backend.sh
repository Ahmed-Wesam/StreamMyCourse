#!/usr/bin/env bash
# Deploy video (S3) + API (Lambda, API Gateway, DSQL-backed catalog) for prod.
# Used in CI (Linux) or locally (Git Bash / WSL).
set -euo pipefail

ENV="${1:?Usage: deploy-backend.sh <prod>}"
case "$ENV" in
prod) ;;
*)
  echo "Environment must be prod, got: $ENV" >&2
  exit 1
  ;;
esac

REGION="${AWS_REGION:-eu-west-1}"
API_STACK="StreamMyCourse-Api-${ENV}"
CORS="https://researchspectrum.org,https://teach.researchspectrum.org,http://localhost:5173,http://localhost:5174"
VIDEO_CORS="https://researchspectrum.org,https://teach.researchspectrum.org,http://localhost:5173,http://127.0.0.1:5173,http://localhost:5174,http://127.0.0.1:5174"
GW_ALLOW="https://researchspectrum.org"

VIDEO_PROVIDER="${VIDEO_PROVIDER:-s3}"

KINESCOPE_PARAM_OVERRIDES=("VideoProvider=${VIDEO_PROVIDER}")
if [[ "$VIDEO_PROVIDER" == "kinescope" ]]; then
  KINESCOPE_API_TOKEN="${KINESCOPE_API_TOKEN:-}"
  KINESCOPE_PARENT_ID="${KINESCOPE_PARENT_ID:-}"
  KINESCOPE_DRM_JWT_SECRET="${KINESCOPE_DRM_JWT_SECRET:-}"
  KINESCOPE_WEBHOOK_SECRET="${KINESCOPE_WEBHOOK_SECRET:-}"
  if [[ -z "$KINESCOPE_API_TOKEN" || -z "$KINESCOPE_PARENT_ID" ]]; then
    echo "Error: VIDEO_PROVIDER=kinescope requires KINESCOPE_API_TOKEN and KINESCOPE_PARENT_ID (GitHub secrets or local env)." >&2
    exit 1
  fi
  if [[ -z "$KINESCOPE_DRM_JWT_SECRET" ]]; then
    echo "Error: VIDEO_PROVIDER=kinescope requires KINESCOPE_DRM_JWT_SECRET for playback DRM JWT minting." >&2
    exit 1
  fi
  KINESCOPE_PARAM_OVERRIDES+=(
    "KinescopeApiToken=${KINESCOPE_API_TOKEN}"
    "KinescopeParentId=${KINESCOPE_PARENT_ID}"
    "KinescopeDrmJwtSecret=${KINESCOPE_DRM_JWT_SECRET}"
    "KinescopeWebhookSecret=${KINESCOPE_WEBHOOK_SECRET}"
  )
  export KINESCOPE_API_TOKEN
fi

export BILLING_TEACHER_SUB="${BILLING_TEACHER_SUB:-}"

# Payment provider inputs for scripts/deploy-payments.sh (validated there; never echoed).
# Exported so the child deploy sees them even when the caller set them unexported.
export PAYMENT_PROVIDER="${PAYMENT_PROVIDER:-bank_al_etihad}"
export BANK_ALETIHAD_SECRET_ARN="${BANK_ALETIHAD_SECRET_ARN:-}"
export BANK_ALETIHAD_AUTH_TOKEN="${BANK_ALETIHAD_AUTH_TOKEN:-}"
export BANK_ALETIHAD_BASE_URL="${BANK_ALETIHAD_BASE_URL:-}"
export BANK_ALETIHAD_CAPTURE_PATH="${BANK_ALETIHAD_CAPTURE_PATH:-}"

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TEMPLATE_DIR="$ROOT/infrastructure/templates"
LAMBDA_DIR="$ROOT/infrastructure/lambda/catalog"
AUTH_LAMBDA_DIR="$ROOT/infrastructure/lambda/catalog_token_authorizer"

ACCOUNT="$(aws sts get-caller-identity --query Account --output text --region "$REGION")"
ARTIFACT_BUCKET="streammycourse-artifacts-${ACCOUNT}-${REGION}"

DSQL_ENDPOINT_VAL=""
DSQL_CLUSTER_ARN_VAL=""

_resolve_dsql_stack_outputs() {
  local dsql_stack="${DSQL_STACK_NAME:-StreamMyCourse-Dsql-prod}"
  if ! aws cloudformation describe-stacks --stack-name "$dsql_stack" --region "$REGION" &>/dev/null; then
    return 1
  fi
  if [[ -z "$DSQL_ENDPOINT_VAL" ]]; then
    DSQL_ENDPOINT_VAL="$(aws cloudformation describe-stacks \
      --stack-name "$dsql_stack" \
      --region "$REGION" \
      --query 'Stacks[0].Outputs[?OutputKey==`Endpoint`].OutputValue' \
      --output text)"
  fi
  if [[ -z "$DSQL_CLUSTER_ARN_VAL" ]]; then
    DSQL_CLUSTER_ARN_VAL="$(aws cloudformation describe-stacks \
      --stack-name "$dsql_stack" \
      --region "$REGION" \
      --query 'Stacks[0].Outputs[?OutputKey==`ResourceArn`].OutputValue' \
      --output text)"
  fi
  [[ -n "$DSQL_ENDPOINT_VAL" && "$DSQL_ENDPOINT_VAL" != "None" \
    && -n "$DSQL_CLUSTER_ARN_VAL" && "$DSQL_CLUSTER_ARN_VAL" != "None" ]]
}

_export_dsql_for_payments() {
  export DSQL_ENDPOINT="${DSQL_ENDPOINT_VAL}"
  export DSQL_CLUSTER_ARN="${DSQL_CLUSTER_ARN_VAL}"
}

# CloudFormation only updates Lambda when S3Key *parameter* changes. Same key + new zip bytes = empty changeset.
SUFFIX="${LAMBDA_CODE_SUFFIX:-}"
if [[ -z "$SUFFIX" ]] && [[ -n "${GITHUB_SHA:-}" ]]; then
  SUFFIX="${GITHUB_SHA:0:12}"
fi
if [[ -z "$SUFFIX" ]]; then
  if command -v git >/dev/null 2>&1 && git -C "$ROOT" rev-parse HEAD >/dev/null 2>&1; then
    SUFFIX="$(git -C "$ROOT" rev-parse HEAD | cut -c1-12)"
  else
    SUFFIX="$(date +%s)"
  fi
fi
ZIP_KEY="catalog-${ENV}-${SUFFIX}.zip"
AUTH_ZIP_KEY="catalog-token-authorizer-${ENV}-${SUFFIX}.zip"

if ! aws s3api head-bucket --bucket "$ARTIFACT_BUCKET" --region "$REGION" 2>/dev/null; then
  echo "Creating artifacts bucket: $ARTIFACT_BUCKET"
  aws s3 mb "s3://${ARTIFACT_BUCKET}" --region "$REGION"
  aws s3api put-bucket-versioning \
    --bucket "$ARTIFACT_BUCKET" \
    --versioning-configuration Status=Enabled \
    --region "$REGION"
fi

# Do not use mktemp's empty file as the zip target — zip(1) treats it as a corrupt archive and exits 3.
ZIP="/tmp/catalog-lambda-${ENV}-$$.zip"
BUILD_DIR="/tmp/catalog-build-${ENV}-$$"
AUTH_ZIP="/tmp/catalog-token-authorizer-${ENV}-$$.zip"
AUTH_BUILD_DIR="/tmp/catalog-token-authorizer-build-${ENV}-$$"
trap 'rm -f "$ZIP" "$AUTH_ZIP"; rm -rf "$BUILD_DIR" "$AUTH_BUILD_DIR"' EXIT
[[ -d "$LAMBDA_DIR" ]] || {
  echo "Lambda source directory missing: $LAMBDA_DIR" >&2
  exit 1
}
[[ -d "$AUTH_LAMBDA_DIR" ]] || {
  echo "Token authorizer source directory missing: $AUTH_LAMBDA_DIR" >&2
  exit 1
}

# Stage sources into a build dir so pip install -t _vendor does not contaminate the
# checkout. This also keeps the zip reproducible — no stray _vendor/ from a prior run.
rm -rf "$BUILD_DIR"
mkdir -p "$BUILD_DIR"
# Copy *everything* except any local _vendor/ or __pycache__/ directories.
( cd "$LAMBDA_DIR" && \
  find . -type f ! -path './_vendor/*' ! -path '*/__pycache__/*' ! -name '*.pyc' -print0 \
    | xargs -0 -I{} cp --parents '{}' "$BUILD_DIR" )

# Vendor runtime deps (psycopg2-binary for RDS access). --platform + --only-binary
# pins the wheel to Lambda's Amazon Linux x86_64 runtime even when building on
# macOS/Windows. Lambda provides boto3; we do NOT package it.
REQ_FILE="$LAMBDA_DIR/requirements.txt"
if [[ -f "$REQ_FILE" ]]; then
  echo "Installing Lambda runtime deps into $BUILD_DIR/_vendor"
  pip install \
    --quiet \
    --platform manylinux2014_x86_64 \
    --only-binary=:all: \
    --python-version 3.11 \
    --implementation cp \
    -r "$REQ_FILE" \
    -t "$BUILD_DIR/_vendor"
fi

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
    echo "Neither zip(1) nor python3/python found; install Info-ZIP zip or Python to build Lambda bundles." >&2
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

_zip_dir_recursive "$BUILD_DIR" "$ZIP"
echo "Uploading Lambda s3://${ARTIFACT_BUCKET}/${ZIP_KEY}"
aws s3 cp "$ZIP" "s3://${ARTIFACT_BUCKET}/${ZIP_KEY}" --region "$REGION"

# --- TOKEN authorizer Lambda bundle (outside VPC) -------------------------------

rm -rf "$AUTH_BUILD_DIR"
mkdir -p "$AUTH_BUILD_DIR"
( cd "$AUTH_LAMBDA_DIR" && \
  find . -type f ! -path './_vendor/*' ! -path '*/__pycache__/*' ! -name '*.pyc' -print0 \
    | xargs -0 -I{} cp --parents '{}' "$AUTH_BUILD_DIR" )

AUTH_REQ_FILE="$AUTH_LAMBDA_DIR/requirements.txt"
if [[ -f "$AUTH_REQ_FILE" ]]; then
  echo "Installing TOKEN authorizer runtime deps into $AUTH_BUILD_DIR/_vendor"
  pip install \
    --quiet \
    --platform manylinux2014_x86_64 \
    --only-binary=:all: \
    --python-version 3.11 \
    --implementation cp \
    -r "$AUTH_REQ_FILE" \
    -t "$AUTH_BUILD_DIR/_vendor"
fi

_zip_dir_recursive "$AUTH_BUILD_DIR" "$AUTH_ZIP"
echo "Uploading TOKEN authorizer s3://${ARTIFACT_BUCKET}/${AUTH_ZIP_KEY}"
aws s3 cp "$AUTH_ZIP" "s3://${ARTIFACT_BUCKET}/${AUTH_ZIP_KEY}" --region "$REGION"

INV_ZIP="/tmp/cf-invalidate-${ENV}-$$.zip"
INV_KEY="cf-invalidate-${ENV}-${SUFFIX}.zip"
CF_INV_DIR="${ROOT}/infrastructure/lambda/cloudfront_invalidation"
if [[ ! -f "${CF_INV_DIR}/index.py" ]]; then
  echo "Missing CloudFront invalidation Lambda: ${CF_INV_DIR}/index.py" >&2
  exit 1
fi
_zip_one_file "$CF_INV_DIR" "index.py" "$INV_ZIP"
echo "Uploading CloudFront invalidation bundle s3://${ARTIFACT_BUCKET}/${INV_KEY}"
aws s3 cp "$INV_ZIP" "s3://${ARTIFACT_BUCKET}/${INV_KEY}" --region "$REGION"
rm -f "$INV_ZIP"

VIDEO_STACK="StreamMyCourse-Video-${ENV}"
echo "Deploying video stack: $VIDEO_STACK"
aws cloudformation deploy \
  --template-file "$TEMPLATE_DIR/video-stack.yaml" \
  --stack-name "$VIDEO_STACK" \
  --parameter-overrides \
    "Environment=${ENV}" \
    "InvalidationLambdaCodeS3Bucket=${ARTIFACT_BUCKET}" \
    "InvalidationLambdaCodeS3Key=${INV_KEY}" \
    "CorsAllowedOrigins=${VIDEO_CORS}" \
  --capabilities CAPABILITY_IAM CAPABILITY_NAMED_IAM \
  --region "$REGION" \
  --no-fail-on-empty-changeset

VIDEO_BUCKET="$(aws cloudformation describe-stacks \
  --stack-name "$VIDEO_STACK" \
  --region "$REGION" \
  --query 'Stacks[0].Outputs[?OutputKey==`BucketName`].OutputValue' \
  --output text)"
BUCKET_URL="$(aws cloudformation describe-stacks \
  --stack-name "$VIDEO_STACK" \
  --region "$REGION" \
  --query 'Stacks[0].Outputs[?OutputKey==`BucketURL`].OutputValue' \
  --output text)"

if [[ -z "$VIDEO_BUCKET" || -z "$BUCKET_URL" ]]; then
  echo "Failed to read video stack outputs (BucketName / BucketURL)" >&2
  exit 1
fi

# Async S3 cleanup (SQS + worker). Override both URL and ARN to reuse pre-deployed queue
# without running the media-cleanup stack again.
MEDIA_QUEUE_URL="${MEDIA_CLEANUP_QUEUE_URL:-}"
MEDIA_QUEUE_ARN="${MEDIA_CLEANUP_QUEUE_ARN:-}"
if [[ -z "$MEDIA_QUEUE_URL" || -z "$MEDIA_QUEUE_ARN" ]]; then
  MC_SCRIPT="${ROOT}/scripts/deploy-media-cleanup.sh"
  chmod +x "$MC_SCRIPT"
  "$MC_SCRIPT" "$ENV" "$REGION" "$ARTIFACT_BUCKET" "$SUFFIX"
  MEDIA_STACK="StreamMyCourse-MediaCleanup-${ENV}"
  MEDIA_QUEUE_URL="$(aws cloudformation describe-stacks \
    --stack-name "$MEDIA_STACK" \
    --region "$REGION" \
    --query 'Stacks[0].Outputs[?OutputKey==`MediaCleanupQueueUrl`].OutputValue' \
    --output text)"
  MEDIA_QUEUE_ARN="$(aws cloudformation describe-stacks \
    --stack-name "$MEDIA_STACK" \
    --region "$REGION" \
    --query 'Stacks[0].Outputs[?OutputKey==`MediaCleanupQueueArn`].OutputValue' \
    --output text)"
  if [[ -z "$MEDIA_QUEUE_URL" || "$MEDIA_QUEUE_URL" == "None" || -z "$MEDIA_QUEUE_ARN" || "$MEDIA_QUEUE_ARN" == "None" ]]; then
    echo "Failed to read media cleanup stack outputs (queue URL / ARN)" >&2
    exit 1
  fi
fi

MEDIA_PARAM_OVERRIDES=()
if [[ -n "${MEDIA_QUEUE_URL:-}" && -n "${MEDIA_QUEUE_ARN:-}" ]]; then
  MEDIA_PARAM_OVERRIDES=("MediaCleanupQueueUrl=${MEDIA_QUEUE_URL}" "MediaCleanupQueueArn=${MEDIA_QUEUE_ARN}")
fi

# Async transactional mail (contact form → Zoho SMTP worker). Override both URL and ARN to
# reuse a pre-deployed queue without running the transactional-mail stack again.
TM_QUEUE_URL="${TRANSACTIONAL_MAIL_QUEUE_URL:-}"
TM_QUEUE_ARN="${TRANSACTIONAL_MAIL_QUEUE_ARN:-}"
if [[ -z "$TM_QUEUE_URL" || -z "$TM_QUEUE_ARN" ]]; then
  TM_SCRIPT="${ROOT}/scripts/deploy-transactional-mail.sh"
  chmod +x "$TM_SCRIPT"
  CATALOG_LAMBDA_ROLE_ARN=""
  if aws cloudformation describe-stacks --stack-name "$API_STACK" --region "$REGION" &>/dev/null; then
    CATALOG_LAMBDA_ROLE_ARN="$(aws iam get-role \
      --role-name "StreamMyCourse-CatalogLambdaRole-${ENV}" \
      --query 'Role.Arn' \
      --output text 2>/dev/null || true)"
    if [[ "$CATALOG_LAMBDA_ROLE_ARN" == "None" ]]; then
      CATALOG_LAMBDA_ROLE_ARN=""
    fi
  fi
  export CATALOG_LAMBDA_ROLE_ARN
  "$TM_SCRIPT" "$ENV" "$REGION" "$ARTIFACT_BUCKET" "$SUFFIX"
  TM_STACK="StreamMyCourse-TransactionalMail-${ENV}"
  TM_QUEUE_URL="$(aws cloudformation describe-stacks \
    --stack-name "$TM_STACK" \
    --region "$REGION" \
    --query 'Stacks[0].Outputs[?OutputKey==`TransactionalMailQueueUrl`].OutputValue' \
    --output text)"
  TM_QUEUE_ARN="$(aws cloudformation describe-stacks \
    --stack-name "$TM_STACK" \
    --region "$REGION" \
    --query 'Stacks[0].Outputs[?OutputKey==`TransactionalMailQueueArn`].OutputValue' \
    --output text)"
  if [[ -z "$TM_QUEUE_URL" || "$TM_QUEUE_URL" == "None" || -z "$TM_QUEUE_ARN" || "$TM_QUEUE_ARN" == "None" ]]; then
    echo "Failed to read transactional mail stack outputs (queue URL / ARN)" >&2
    exit 1
  fi
fi

TRANSACTIONAL_MAIL_PARAM_OVERRIDES=()
if [[ -n "${TM_QUEUE_URL:-}" && -n "${TM_QUEUE_ARN:-}" ]]; then
  TRANSACTIONAL_MAIL_PARAM_OVERRIDES=(
    "TransactionalMailQueueUrl=${TM_QUEUE_URL}"
    "TransactionalMailQueueArn=${TM_QUEUE_ARN}"
  )
fi

if [[ -n "${DSQL_ENDPOINT:-}" ]]; then
  DSQL_ENDPOINT_VAL="${DSQL_ENDPOINT}"
fi
if [[ -n "${DSQL_CLUSTER_ARN:-}" ]]; then
  DSQL_CLUSTER_ARN_VAL="${DSQL_CLUSTER_ARN}"
fi
if ! _resolve_dsql_stack_outputs; then
  echo "Error: StreamMyCourse-Dsql-${ENV} outputs (Endpoint, ResourceArn) required before deploy." >&2
  exit 1
fi
_export_dsql_for_payments

# Billing edge + fulfillment queue (WS2). Override all three to skip payments stack redeploy.
#
# The redeploy itself used to run **here**, i.e. before the catalog. That is the flaw-16
# window: the payments stack ships the *edge* code, and the edge can only talk to a catalog
# that already answers the ``bindings`` list and the ``settle`` op (both landed in
# 43a2653). The deploy now runs after the catalog-first "phase A" pass below.
BILLING_EDGE_ARN="${BILLING_EDGE_LAMBDA_ARN:-}"
BILLING_QUEUE_URL="${BILLING_FULFILLMENT_QUEUE_URL:-}"
BILLING_QUEUE_ARN="${BILLING_FULFILLMENT_QUEUE_ARN:-}"

BILLING_PARAM_OVERRIDES=()
if [[ -n "${BILLING_EDGE_ARN:-}" ]]; then
  BILLING_PARAM_OVERRIDES=("BillingEdgeLambdaArn=${BILLING_EDGE_ARN}")
fi
echo "Deploying API stack: $API_STACK (video bucket: $VIDEO_BUCKET, video provider: $VIDEO_PROVIDER)"
# JWT audience validation in the TOKEN authorizer must accept every app client that mints
AUTH_STACK_NAME="StreamMyCourse-Auth-${ENV}"
STUDENT_CLIENT="${STUDENT_CLIENT:-}"
COGNITO_CLIENT_IDS="${COGNITO_CLIENT_IDS:-}"
if [[ -z "${COGNITO_CLIENT_IDS}" ]]; then
  if aws cloudformation describe-stacks --stack-name "$AUTH_STACK_NAME" --region "$REGION" &>/dev/null; then
    TEACHER_CLIENT="$(aws cloudformation describe-stacks \
      --stack-name "$AUTH_STACK_NAME" \
      --region "$REGION" \
      --query "Stacks[0].Outputs[?OutputKey=='TeacherUserPoolClientId'].OutputValue" \
      --output text)"
    if [[ -z "${STUDENT_CLIENT}" || "${STUDENT_CLIENT}" == "None" ]]; then
      STUDENT_CLIENT="$(aws cloudformation describe-stacks \
        --stack-name "$AUTH_STACK_NAME" \
        --region "$REGION" \
        --query "Stacks[0].Outputs[?OutputKey=='StudentUserPoolClientId'].OutputValue" \
        --output text)"
    fi
    CID_PARTS=()
    if [[ -n "${TEACHER_CLIENT}" && "${TEACHER_CLIENT}" != "None" ]]; then
      CID_PARTS+=("${TEACHER_CLIENT}")
    fi
    if [[ -n "${STUDENT_CLIENT}" && "${STUDENT_CLIENT}" != "None" && "${STUDENT_CLIENT}" != "${TEACHER_CLIENT}" ]]; then
      CID_PARTS+=("${STUDENT_CLIENT}")
    fi
    if ((${#CID_PARTS[@]})); then
      COGNITO_CLIENT_IDS="$(IFS=,; echo "${CID_PARTS[*]}")"
    fi
  fi
fi
if [[ -z "${STUDENT_CLIENT}" || "${STUDENT_CLIENT}" == "None" ]]; then
  if aws cloudformation describe-stacks --stack-name "$AUTH_STACK_NAME" --region "$REGION" &>/dev/null; then
    STUDENT_CLIENT="$(aws cloudformation describe-stacks \
      --stack-name "$AUTH_STACK_NAME" \
      --region "$REGION" \
      --query "Stacks[0].Outputs[?OutputKey=='StudentUserPoolClientId'].OutputValue" \
      --output text)"
  fi
fi
if [[ -z "${COGNITO_CLIENT_IDS}" ]]; then
  if aws cloudformation describe-stacks --stack-name "$AUTH_STACK_NAME" --region "$REGION" &>/dev/null; then
    echo >&2 "Warning: could not derive non-empty Cognito client ids from ${AUTH_STACK_NAME}; CognitoClientId parameter not overridden (existing API stack value kept when updating)."
  else
    echo >&2 "Note: auth stack ${AUTH_STACK_NAME} not found; Cognito client ids not auto-filled. Existing API stack value kept when updating. Set COGNITO_CLIENT_IDS to override explicitly."
  fi
fi

if [[ -z "${COGNITO_USER_POOL_ARN:-}" || "${COGNITO_USER_POOL_ARN}" == "None" ]]; then
  if aws cloudformation describe-stacks --stack-name "$AUTH_STACK_NAME" --region "$REGION" &>/dev/null; then
    COGNITO_USER_POOL_ARN="$(aws cloudformation describe-stacks \
      --stack-name "$AUTH_STACK_NAME" \
      --region "$REGION" \
      --query "Stacks[0].Outputs[?OutputKey=='UserPoolArn'].OutputValue" \
      --output text)"
  fi
fi
COGNITO_OVERRIDE=()
if [[ -n "${COGNITO_USER_POOL_ARN:-}" && "${COGNITO_USER_POOL_ARN}" != "None" ]]; then
  COGNITO_OVERRIDE+=("CognitoUserPoolArn=${COGNITO_USER_POOL_ARN}")
fi
if [[ -n "${COGNITO_CLIENT_IDS}" ]]; then
  COGNITO_OVERRIDE+=("CognitoClientId=${COGNITO_CLIENT_IDS}")
fi
if [[ -n "${STUDENT_CLIENT:-}" && "${STUDENT_CLIENT}" != "None" ]]; then
  COGNITO_OVERRIDE+=("StudentCognitoClientId=${STUDENT_CLIENT}")
fi

DSQL_PARAM_OVERRIDES=()

if [[ -n "${DSQL_ENDPOINT:-}" ]]; then
  DSQL_ENDPOINT_VAL="${DSQL_ENDPOINT}"
fi
if [[ -n "${DSQL_CLUSTER_ARN:-}" ]]; then
  DSQL_CLUSTER_ARN_VAL="${DSQL_CLUSTER_ARN}"
fi

if ! _resolve_dsql_stack_outputs; then
  echo "Error: StreamMyCourse-Dsql-${ENV} outputs (Endpoint, ResourceArn) required for API deploy." >&2
  exit 1
fi
DSQL_PARAM_OVERRIDES=(
  "DsqlEndpoint=${DSQL_ENDPOINT_VAL}"
  "DsqlClusterArn=${DSQL_CLUSTER_ARN_VAL}"
)

VIDEO_EDGE_PARAM_OVERRIDES=()
VIDEO_EDGE_STACK="StreamMyCourse-VideoProviderEdge-${ENV}"

# When catalog already exists (typical update deploy), refresh the edge stack and wire routes
# in the same api-stack deploy — avoids a window where Kinescope HTTP routes fall back to catalog.
PREFLIGHT_CATALOG_ARN=""
if aws cloudformation describe-stacks --stack-name "$API_STACK" --region "$REGION" &>/dev/null; then
  PREFLIGHT_CATALOG_FN="$(aws cloudformation describe-stacks \
    --stack-name "$API_STACK" \
    --region "$REGION" \
    --query 'Stacks[0].Outputs[?OutputKey==`LambdaFunctionName`].OutputValue' \
    --output text)"
  if [[ -n "$PREFLIGHT_CATALOG_FN" && "$PREFLIGHT_CATALOG_FN" != "None" ]]; then
    PREFLIGHT_CATALOG_ARN="$(aws lambda get-function \
      --function-name "$PREFLIGHT_CATALOG_FN" \
      --region "$REGION" \
      --query 'Configuration.FunctionArn' \
      --output text)"
  fi
fi

if [[ "$VIDEO_PROVIDER" == "kinescope" && -n "$PREFLIGHT_CATALOG_ARN" && "$PREFLIGHT_CATALOG_ARN" != "None" ]]; then
  export CATALOG_LAMBDA_ARN="$PREFLIGHT_CATALOG_ARN"
  export CORS_ALLOW_ORIGIN="${CORS}"
  VIDEO_EDGE_SCRIPT="${ROOT}/scripts/deploy-video-provider-edge.sh"
  chmod +x "$VIDEO_EDGE_SCRIPT"
  echo "Pre-deploy: refreshing video provider edge (existing catalog ARN)"
  "$VIDEO_EDGE_SCRIPT" "$ENV" "$REGION" "$ARTIFACT_BUCKET" "$SUFFIX"
  PREFLIGHT_VIDEO_EDGE_ARN="$(aws cloudformation describe-stacks \
    --stack-name "$VIDEO_EDGE_STACK" \
    --region "$REGION" \
    --query 'Stacks[0].Outputs[?OutputKey==`VideoProviderEdgeLambdaArn`].OutputValue' \
    --output text)"
  if [[ -n "$PREFLIGHT_VIDEO_EDGE_ARN" && "$PREFLIGHT_VIDEO_EDGE_ARN" != "None" ]]; then
    VIDEO_EDGE_PARAM_OVERRIDES=("VideoProviderEdgeLambdaArn=${PREFLIGHT_VIDEO_EDGE_ARN}")
  else
    echo "Failed to read VideoProviderEdgeLambdaArn from $VIDEO_EDGE_STACK" >&2
    exit 1
  fi
fi

_deploy_api_stack() {
  local phase_label="${1:-}"
  if [[ -n "$phase_label" ]]; then
    echo "Deploying API stack ($phase_label): $API_STACK (video bucket: $VIDEO_BUCKET, video provider: $VIDEO_PROVIDER)"
  fi
  # api-stack.yaml exceeds API Gateway's change-set inline template limit (51,200 bytes);
  # stage the template via the artifacts bucket (same as Lambda zips).
  aws cloudformation deploy \
    --template-file "$TEMPLATE_DIR/api-stack.yaml" \
    --s3-bucket "$ARTIFACT_BUCKET" \
    --s3-prefix "cf-api-template/${ENV}/" \
    --stack-name "$API_STACK" \
    --capabilities CAPABILITY_IAM CAPABILITY_NAMED_IAM \
    --region "$REGION" \
    --no-fail-on-empty-changeset \
    --parameter-overrides \
    "Environment=${ENV}" \
    "LambdaCodeS3Bucket=${ARTIFACT_BUCKET}" \
    "LambdaCodeS3Key=${ZIP_KEY}" \
    "TokenAuthorizerCodeS3Key=${AUTH_ZIP_KEY}" \
    "VideoBucketName=${VIDEO_BUCKET}" \
    "VideoUrl=${BUCKET_URL}" \
    "CorsAllowOrigin=${CORS}" \
    "GatewayResponseAllowOrigin=${GW_ALLOW}" \
    "BillingTeacherSub=${BILLING_TEACHER_SUB:-}" \
    "${COGNITO_OVERRIDE[@]}" \
    "${MEDIA_PARAM_OVERRIDES[@]}" \
    "${TRANSACTIONAL_MAIL_PARAM_OVERRIDES[@]}" \
    "${BILLING_PARAM_OVERRIDES[@]}" \
    "${KINESCOPE_PARAM_OVERRIDES[@]}" \
    "${VIDEO_EDGE_PARAM_OVERRIDES[@]}" \
    "${DSQL_PARAM_OVERRIDES[@]}"
}

# --- Catalog first, edge second (flaw 16) -------------------------------------
# ``deploy-payments.sh`` ships the billing *edge* code; ``_deploy_api_stack`` ships the
# *catalog*. ``checkout-complete`` reads the per-checkout bindings through the catalog
# (``billing.checkout_binding``), and both the ``bindings`` list and the ``settle`` op
# landed in one commit (43a2653). An edge deployed against a catalog that predates them
# fails every completion with a hard 503, so the catalog must go first.
#
# Safe on a redeploy: ``aws cloudformation deploy`` keeps the previous value of every
# parameter it is not passed, so this pass inherits the BillingEdgeLambdaArn the stack
# already has (the same mechanism the optional DsqlClusterArn step relies on). On a FIRST
# deploy there is no ARN yet, the billing routes are not created, and the "wire billing
# edge" pass below is what creates them — that is why the second call is not optional.
_deploy_api_stack "phase A"

_export_dsql_for_payments
PAY_SCRIPT="${ROOT}/scripts/deploy-payments.sh"
chmod +x "$PAY_SCRIPT"
export BILLING_FULFILLMENT_ALERT_EMAIL="${BILLING_FULFILLMENT_ALERT_EMAIL:-}"
if [[ -z "$BILLING_EDGE_ARN" || -z "$BILLING_QUEUE_URL" || -z "$BILLING_QUEUE_ARN" ]]; then
  echo "Post-catalog: updating payments stack for DSQL fulfillment (auth already on DSQL)"
  "$PAY_SCRIPT" "$ENV" "$REGION" "$ARTIFACT_BUCKET" "$SUFFIX"
  PAYMENTS_STACK="StreamMyCourse-Payments-${ENV}"
  BILLING_EDGE_ARN="$(aws cloudformation describe-stacks \
    --stack-name "$PAYMENTS_STACK" \
    --region "$REGION" \
    --query 'Stacks[0].Outputs[?OutputKey==`BillingEdgeLambdaArn`].OutputValue' \
    --output text)"
  BILLING_QUEUE_URL="$(aws cloudformation describe-stacks \
    --stack-name "$PAYMENTS_STACK" \
    --region "$REGION" \
    --query 'Stacks[0].Outputs[?OutputKey==`BillingFulfillmentQueueUrl`].OutputValue' \
    --output text)"
  BILLING_QUEUE_ARN="$(aws cloudformation describe-stacks \
    --stack-name "$PAYMENTS_STACK" \
    --region "$REGION" \
    --query 'Stacks[0].Outputs[?OutputKey==`BillingFulfillmentQueueArn`].OutputValue' \
    --output text)"
  if [[ -z "$BILLING_EDGE_ARN" || "$BILLING_EDGE_ARN" == "None" \
    || -z "$BILLING_QUEUE_URL" || "$BILLING_QUEUE_URL" == "None" \
    || -z "$BILLING_QUEUE_ARN" || "$BILLING_QUEUE_ARN" == "None" ]]; then
    echo "Failed to read payments stack outputs (edge ARN / fulfillment queue URL / ARN)" >&2
    exit 1
  fi
  BILLING_PARAM_OVERRIDES=("BillingEdgeLambdaArn=${BILLING_EDGE_ARN}")
fi
# Second pass over the same template, always run: it attaches /billing/* to the edge ARN
# above (HasBillingEdgeLambdaArn gates those routes). Not optional — on a FIRST deploy
# "phase A" had no ARN to wire, and the environment-override path above skipped the deploy
# that would otherwise have supplied one.
_deploy_api_stack "wire billing edge"

API_ENDPOINT="$(aws cloudformation describe-stacks \
  --stack-name "$API_STACK" \
  --region "$REGION" \
  --query 'Stacks[0].Outputs[?OutputKey==`ApiEndpoint`].OutputValue' \
  --output text)"
echo "ApiEndpoint: $API_ENDPOINT"

if [[ "$VIDEO_PROVIDER" == "kinescope" ]]; then
  CONFIG_DRM_SCRIPT="${ROOT}/scripts/configure-kinescope-drm-auth.sh"
  if [[ ! -f "$CONFIG_DRM_SCRIPT" ]]; then
    echo "Error: missing ${CONFIG_DRM_SCRIPT} (required when VIDEO_PROVIDER=kinescope)." >&2
    exit 1
  fi
  chmod +x "$CONFIG_DRM_SCRIPT"
  echo "Registering Kinescope DRM auth backend for $ENV"
  "$CONFIG_DRM_SCRIPT" "$API_ENDPOINT" "$KINESCOPE_PARENT_ID"
fi

# WS6: wire catalog checkout precheck invoke + return URLs on billing edge (after catalog exists).
CATALOG_FN_NAME="$(aws cloudformation describe-stacks \
  --stack-name "$API_STACK" \
  --region "$REGION" \
  --query 'Stacks[0].Outputs[?OutputKey==`LambdaFunctionName`].OutputValue' \
  --output text)"
if [[ -n "${CATALOG_FN_NAME}" && "${CATALOG_FN_NAME}" != "None" ]]; then
  CATALOG_LAMBDA_ARN="$(aws lambda get-function \
    --function-name "$CATALOG_FN_NAME" \
    --region "$REGION" \
    --query 'Configuration.FunctionArn' \
    --output text)"
fi

EDGE_STACK="StreamMyCourse-EdgeHosting-${ENV}"
EDGE_REGION="${EDGE_REGION:-us-east-1}"
STUDENT_SITE_URL=""
if aws cloudformation describe-stacks --stack-name "$EDGE_STACK" --region "$EDGE_REGION" &>/dev/null; then
  STUDENT_SITE_URL="$(aws cloudformation describe-stacks \
    --stack-name "$EDGE_STACK" \
    --region "$EDGE_REGION" \
    --query 'Stacks[0].Outputs[?OutputKey==`StudentSiteUrl`].OutputValue' \
    --output text)"
fi
if [[ -n "${STUDENT_SITE_URL}" && "${STUDENT_SITE_URL}" != "None" ]]; then
  BILLING_SHOPPER_RESULT_URL="${STUDENT_SITE_URL%/}/billing/result"
fi

if [[ -n "${CATALOG_LAMBDA_ARN:-}" && "${CATALOG_LAMBDA_ARN}" != "None" ]]; then
  export CATALOG_LAMBDA_ARN
  if [[ -n "${BILLING_SHOPPER_RESULT_URL:-}" ]]; then
    export BILLING_SHOPPER_RESULT_URL
    _export_dsql_for_payments
    PAY_SCRIPT="${ROOT}/scripts/deploy-payments.sh"
    chmod +x "$PAY_SCRIPT"
    echo "Updating payments stack with catalog invoke + billing return URLs"
    "$PAY_SCRIPT" "$ENV" "$REGION" "$ARTIFACT_BUCKET" "$SUFFIX"
  else
    echo "Skipping payments stack update: BILLING_SHOPPER_RESULT_URL unset (edge StudentSiteUrl missing)"
  fi
fi

# Video provider edge (Kinescope): first-time env only — catalog did not exist pre-deploy.
if [[ "$VIDEO_PROVIDER" == "kinescope" && -n "${CATALOG_LAMBDA_ARN:-}" && "${CATALOG_LAMBDA_ARN}" != "None" ]]; then
  if ((${#VIDEO_EDGE_PARAM_OVERRIDES[@]} == 0)); then
    export CATALOG_LAMBDA_ARN
    export CORS_ALLOW_ORIGIN="${CORS}"
    VIDEO_EDGE_SCRIPT="${ROOT}/scripts/deploy-video-provider-edge.sh"
    chmod +x "$VIDEO_EDGE_SCRIPT"
    echo "Deploying video provider edge stack with catalog invoke (first-time wiring)"
    "$VIDEO_EDGE_SCRIPT" "$ENV" "$REGION" "$ARTIFACT_BUCKET" "$SUFFIX"
    VIDEO_EDGE_ARN="$(aws cloudformation describe-stacks \
      --stack-name "$VIDEO_EDGE_STACK" \
      --region "$REGION" \
      --query 'Stacks[0].Outputs[?OutputKey==`VideoProviderEdgeLambdaArn`].OutputValue' \
      --output text)"
    if [[ -n "${VIDEO_EDGE_ARN:-}" && "${VIDEO_EDGE_ARN}" != "None" ]]; then
      VIDEO_EDGE_PARAM_OVERRIDES=("VideoProviderEdgeLambdaArn=${VIDEO_EDGE_ARN}")
      _deploy_api_stack "wire video edge routes"
    else
      echo "Failed to read VideoProviderEdgeLambdaArn from $VIDEO_EDGE_STACK" >&2
      exit 1
    fi
  else
    echo "Video provider edge routes wired in catalog deploy (pre-deploy refresh)"
  fi
fi
