#!/usr/bin/env bash
# Ensure the Bank al Etihad (Payments+) secret exists for the billing edge Lambda.
#
# Secret JSON written:
#   {"auth_token": "...", "base_url": "...", "capture_path": "..."}
#
# Required env:  BANK_ALETIHAD_AUTH_TOKEN   Payments+ API key (raw, no "Bearer").
# Optional env:  BANK_ALETIHAD_BASE_URL      Acquirer host, e.g. https://bankaletihad.example.com
#                BANK_ALETIHAD_CAPTURE_PATH  Capture-context route, e.g. /payments/v1/capture-contexts
#                BANK_ALETIHAD_SECRET_ID     Secret name/id (default streammycourse/bank-al-etihad/prod)
#                AWS_REGION                  Default eu-west-1
#
# Optional keys are only written when provided, so an existing secret keeps the
# values it already has (and unrelated keys are never dropped). The last line of
# stdout is BANK_ALETIHAD_SECRET_ARN=<arn> for CI to capture.
#
# The token is never echoed; it reaches the CLI through the secret string only.
set -euo pipefail

SECRET_ID="${BANK_ALETIHAD_SECRET_ID:-streammycourse/bank-al-etihad/prod}"
REGION="${AWS_REGION:-eu-west-1}"

if ! command -v aws >/dev/null 2>&1; then
  echo "aws CLI is required" >&2
  exit 1
fi
if ! command -v jq >/dev/null 2>&1; then
  echo "jq is required" >&2
  exit 1
fi

# Apply the optional routing keys without dropping anything already in the secret.
merge_optional_keys() {
  local base="$1"
  local base_url="${BANK_ALETIHAD_BASE_URL:-}"
  local capture_path="${BANK_ALETIHAD_CAPTURE_PATH:-}"
  echo "$base" | jq \
    --arg base_url "$base_url" \
    --arg capture_path "$capture_path" \
    '
      if ($base_url | length) > 0 then .base_url = $base_url else . end
      | if ($capture_path | length) > 0 then .capture_path = $capture_path else . end
    '
}

if aws secretsmanager describe-secret --secret-id "$SECRET_ID" --region "$REGION" >/dev/null 2>&1; then
  current="$(aws secretsmanager get-secret-value \
    --secret-id "$SECRET_ID" \
    --region "$REGION" \
    --query SecretString \
    --output text)"
  existing_token="$(echo "$current" | jq -r '.auth_token // empty' 2>/dev/null || true)"

  if [[ -n "${BANK_ALETIHAD_AUTH_TOKEN:-}" ]]; then
    merged="$(echo "$current" | jq \
      --arg token "$BANK_ALETIHAD_AUTH_TOKEN" \
      '.auth_token = $token')"
    merged="$(merge_optional_keys "$merged")"
    aws secretsmanager put-secret-value \
      --secret-id "$SECRET_ID" \
      --region "$REGION" \
      --secret-string "$merged" >/dev/null
    echo "Updated Bank al Etihad credentials in existing secret: $SECRET_ID"
  elif [[ -z "$existing_token" ]]; then
    echo "Bank al Etihad secret $SECRET_ID exists but auth_token is empty. Set BANK_ALETIHAD_AUTH_TOKEN (GitHub prod secret or env) and re-run." >&2
    exit 1
  else
    echo "Bank al Etihad secret already exists: $SECRET_ID"
  fi
else
  if [[ -z "${BANK_ALETIHAD_AUTH_TOKEN:-}" ]]; then
    echo "Missing Bank al Etihad credentials. Set GitHub secret BANK_ALETIHAD_AUTH_TOKEN or export it before deploy." >&2
    exit 1
  fi
  created="$(jq -n --arg token "$BANK_ALETIHAD_AUTH_TOKEN" '{auth_token: $token}')"
  created="$(merge_optional_keys "$created")"
  aws secretsmanager create-secret \
    --name "$SECRET_ID" \
    --region "$REGION" \
    --description "Bank al Etihad Payments+ credentials for billing edge (prod)" \
    --secret-string "$created" >/dev/null
  echo "Created Bank al Etihad secret: $SECRET_ID"
fi

ARN="$(aws secretsmanager describe-secret \
  --secret-id "$SECRET_ID" \
  --region "$REGION" \
  --query ARN \
  --output text)"
if [[ -z "$ARN" || "$ARN" == "None" ]]; then
  echo "Failed to resolve ARN for $SECRET_ID" >&2
  exit 1
fi
echo "BANK_ALETIHAD_SECRET_ARN=$ARN"
