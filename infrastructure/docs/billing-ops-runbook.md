# Billing ops runbook (Bank al Etihad Payments+, JOD one-time purchases)

**Stack:** `StreamMyCourse-Payments-prod` ([`payments-stack.yaml`](../templates/payments-stack.yaml))
**Decision records:** [ADR-0013](../../plans/architecture/adr-0013-one-time-purchases-bundle-entitlements.md) (entitlements), [ADR-0018](../../plans/architecture/adr-0018-bank-al-etihad-unified-checkout.md) (provider, trust model).

**Scope:** One-time **course** or **bundle** checkout; access follows DSQL **`purchases`** (`paid` / `failed`). Subscription tables were removed (migration **015**). Prices are **JOD fils** (whole dinars only; migration **024**).

The provider is **Bank al Etihad Payments+**, a merchant layer over **CyberSource Unified Checkout**. There is **no inbound webhook** and **no `refresh-payment-status`** at launch — completion is proven by a signed result JWT the shopper's browser returns.

---

## Architecture (no NAT)

| Component | VPC | Role |
|-----------|-----|------|
| Catalog Lambda | **No VPC** | Checkout precheck, price manage, internal `billing.checkout_binding` (persist / load / consume), fulfillment — **no** outbound acquirer HTTP |
| Billing edge Lambda | **No VPC** | `POST /billing/checkout-session`, `POST /billing/checkout-complete`, `POST /billing/checkout-status`; capture-context call; result-JWT verification; SQS enqueue |
| Billing fulfillment Lambda | No VPC | Applies `purchase.paid\|failed` to DSQL `app.purchases` |

---

## Environment (billing edge)

| Variable | Purpose |
|----------|---------|
| `PAYMENT_PROVIDER` | `bank_al_etihad` (live Payments+) or `mock` (fake adapter for dev/CI). Any other value leaves billing unconfigured. |
| `BANK_ALETIHAD_SECRET_ARN` | Secrets Manager ARN for `streammycourse/bank-al-etihad/{env}` — preferred on prod |
| `BANK_ALETIHAD_AUTH_TOKEN` | Optional inline Payments+ API key (raw, **not** a Bearer token). Wins over the secret when set. |
| `BANK_ALETIHAD_BASE_URL` | Acquirer host. No default — a wrong value fails at checkout. |
| `BANK_ALETIHAD_CAPTURE_PATH` | Capture-context route. No default — it differs between test and prod. |
| `BILLING_SHOPPER_RESULT_URL` | Student SPA **`https://<student-host>/billing/result`** |
| `CATALOG_LAMBDA_ARN` | Target for checkout precheck and the binding ops |
| `FULFILLMENT_QUEUE_URL` | Billing fulfillment SQS queue |

Credentials resolve **inline env first, then Secrets Manager, merged per field** — so routing can be pinned in the stack while only the token lives in the secret. A partial set is treated as unconfigured (never a half-configured checkout).

Deploy sets `BILLING_SHOPPER_RESULT_URL` from the edge stack **StudentSiteUrl** ([`deploy-backend.sh`](../../scripts/deploy-backend.sh), [`deploy-payments.sh`](../../scripts/deploy-payments.sh)). [`deploy-payments.sh`](../../scripts/deploy-payments.sh) fails fast when the provider is not `mock` and any of `BANK_ALETIHAD_BASE_URL`, `BANK_ALETIHAD_CAPTURE_PATH`, or a token/secret ARN is missing.

---

## Secrets Manager

**Name:** `streammycourse/bank-al-etihad/prod` (override with `BANK_ALETIHAD_SECRET_ID`).

**JSON shape (never paste tokens into tickets):**

```json
{
  "auth_token": "<Payments+ API key from the bank>",
  "base_url": "https://merchant-order-token.bankaletihad.com",
  "capture_path": "/v1/payments/app2/capture-context"
}
```

Only `auth_token` is required by the script; `base_url` and `capture_path` are optional keys and are only written when the corresponding env var is set, so an existing secret keeps values it already has.

**Provision or rotate:**

```bash
export BANK_ALETIHAD_AUTH_TOKEN='<api key>'
export BANK_ALETIHAD_BASE_URL='https://merchant-order-token.bankaletihad.com'
export BANK_ALETIHAD_CAPTURE_PATH='/v1/payments/app2/capture-context'
./scripts/ensure-bank-al-etihad-secret.sh
# last stdout line: BANK_ALETIHAD_SECRET_ARN=<arn>
```

The token is never echoed. [`deploy-backend.yml`](../../.github/workflows/deploy-backend.yml) runs the same script before the prod deploy.

**GitHub Environment `prod` secrets:**

- `BANK_ALETIHAD_AUTH_TOKEN` (required)
- `BANK_ALETIHAD_BASE_URL` (required for the live provider)
- `BANK_ALETIHAD_CAPTURE_PATH` (required for the live provider)
- `BANK_ALETIHAD_SECRET_ARN` (optional; resolved from the secret name when absent)

Retire every `HYPERPAY_*` secret and confirm no `streammycourse/hyperpay/*` secret survives.

---

## Test vs production routing

The **path differs as well as the host**, so both are separate parameters. Mixing them (prod host with the test path) returns a rejected capture context, not a redirect.

| Mode | Base URL | Capture path |
|------|----------|--------------|
| **Test** | `https://merchant-order-token.baelab.net` | `/v1/payments/capture-context` |
| **Production** | `https://merchant-order-token.bankaletihad.com` | `/v1/payments/app2/capture-context` |

**Canonical list prices:** **50 JOD** per course (`50_000` fils), **150 JOD** bundle (`150_000` fils) unless instructors change published prices. Amounts must be whole dinars — `format_jod_major_units` rejects a partial dinar, which surfaces as `503 billing_unconfigured` at checkout.

---

## Migration 0006 (applied)

[`0006_purchases_bank_al_etihad.sql`](../database/dsql/0006_purchases_bank_al_etihad.sql) adds the two checkout-binding columns and moves the provider default:

- `app.purchases.checkout_jwk JSONB` — the per-checkout public key the result JWT is verified against
- `app.purchases.checkout_consumed_at TIMESTAMPTZ` — the `NULL -> NOW()` guard that makes a binding redeemable once
- `purchases.provider` default `hyperpay` -> `bank_al_etihad`

**Applied** on `StreamMyCourse-Dsql-prod` and `StreamMyCourse-Dsql-dev` (`app.schema_migrations` contains `0006`; both checkout-binding columns exist). Re-apply is idempotent if a cluster is rebuilt.

Apply through the DSQL applier (it splits the file, runs one DDL statement per transaction, and records `schema_migrations`):

```bash
export DSQL_ENDPOINT="$(aws cloudformation describe-stacks \
  --stack-name StreamMyCourse-Dsql-prod --region eu-west-1 \
  --query "Stacks[0].Outputs[?OutputKey=='Endpoint'].OutputValue" --output text)"

export PYTHONPATH="$PWD/infrastructure/lambda/catalog:${PYTHONPATH:-}"
python scripts/apply-dsql-schema.py \
  --host "$DSQL_ENDPOINT" \
  --iam-role-arn "arn:aws:iam::<account>:role/StreamMyCourse-CatalogLambdaRole-prod" \
  --iam-role-arn "arn:aws:iam::<account>:role/StreamMyCourse-Auth-prod-UserProfileSyncLambdaRole" \
  --iam-role-arn "arn:aws:iam::<account>:role/StreamMyCourse-BillingFulfillmentRole-prod"
```

The applier is idempotent (`ALTER … IF NOT EXISTS`, `ON CONFLICT DO NOTHING`), and the Deploy workflow's `apply-dsql-schema` job runs it on every prod deploy. Confirm afterwards:

```sql
SELECT version FROM app.schema_migrations WHERE version = '0006';
```

`app.purchases` was empty when the migration was written (pre-launch, no customer data), so no backfill is needed.

---

## Verifying a checkout end-to-end

1. **Session.** Signed-in `POST /billing/checkout-session` with `{ "productType": "course"|"bundle", "courseId"? }`. Expect **200** with `checkoutId` (the capture-context token), `sdkUrl`, `integrity`, `shopperResultUrl`, `purchaseId`, `amountMinor`, `currency: "JOD"`.
2. **Binding persisted.** CloudWatch `/aws/lambda/StreamMyCourse-BillingEdge-prod` shows `checkout_session_created requestId=… purchase_id=… checkout_id_prefix=…`. A `checkout_session_missing_jwk` or `checkout_binding_persist_failed` line means the reservation was rolled back and the student saw `503`.
3. **SDK.** The SPA injects `sdkUrl` with the server-supplied SRI hash, runs `Accept(checkoutId).unifiedPayments().show()`, then `up.complete(transientToken)` and posts the result.
4. **Completion.** `POST /billing/checkout-complete` `{ purchaseId, resultJwt }`. Expect **200** `{"status":"paid"}` (or `"failed"` for an authentic decline) and a `checkout_complete_verified` log line with `provider_event_id=bank_al_etihad:{tranRef}:{status}`.
5. **Queue.** `purchase.paid|failed` lands on `StreamMyCourse-BillingFulfillment-prod`; the worker wakes within about a minute.
6. **Fulfillment.** `app.purchases` moves `pending` -> `paid`; playback returns **200**. `GET /billing/purchases` and `/billing/result` (which polls `POST /billing/checkout-status`) both reflect it.

Useful DSQL checks:

```sql
SELECT id, status, provider, amount_minor, currency,
       checkout_consumed_at IS NOT NULL AS consumed
FROM app.purchases
WHERE id = '<purchase-id>';
```

`checkout_bindings` holds one row per capture context (migration **`0007`**), so a second `checkout-session` no longer overwrites the first form's key. `checkout-complete` tries the unconsumed bindings newest-first and consumes the one that verified. `purchases.checkout_jwk` is kept as a **mirror** until `0008`, because both pending-delete statements read it to avoid deleting a row that reached the acquirer.

```sql
SELECT b.id, b.created_at, b.consumed_at, p.status, p.cart_id
FROM app.checkout_bindings b
JOIN app.purchases p ON p.id = b.purchase_id
WHERE b.purchase_id = '<purchase-id>'
ORDER BY b.created_at DESC;
```

Unconsumed bindings are capped at **three** per purchase; a fourth concurrent form's token stops verifying (it returns `400`, and the purchase row is still settleable).

---

## Reconciling a charge that never granted access

A `pending` purchase that reached the acquirer is **never deleted** by any code path. If a student says they paid but has no access, this is the query:

```sql
SELECT id, status, product_type, amount_minor, currency, cart_id, created_at, updated_at
FROM app.purchases
WHERE status = 'pending'
  AND checkout_jwk IS NOT NULL
  AND updated_at < NOW() - INTERVAL '30 minutes'
ORDER BY updated_at DESC;
```

`cart_id` holds the acquirer-minted capture-context **`jti`** (also logged as `checkout_jti=` on `checkout_session_created`). Search the Payments+ back office by that id plus the amount and timestamp, then settle the row by hand or run [`scripts/revoke-purchase.py`](../../scripts/revoke-purchase.py) if it was refunded. A `cart_id` of `NULL` means the capture context carried no `jti`; reconcile by amount + timestamp instead.

**Open question for Bank al Etihad support:** which capture-context field, if any, is forwarded to the authorization and visible in the Payments+ back office. Probing showed the wrapper accepts arbitrary fields (`clientReferenceInformation`, `merchantDefinedInformation`, `invoiceDetails`) and drops them before minting the capture context, so no merchant reference is provable from our side.

---

## Double charge (`DoubleChargeDetected`)

**What it means.** Two paid rows for one user and one product, which is why a
paid-uniqueness index rejected the second one
(`uq_purchases_one_paid_course_per_user_course_env` /
`uq_purchases_one_paid_bundle_per_user_env`). In practice this is a shopper who
completed checkout twice — two tabs, or a retry that went through in the bank
form after the first one had already been charged.

**Access is already granted.** The first `paid` row is what the catalog reads, so
the student is not blocked. Nothing is broken for them; the only open item is the
**second charge**.

**What the worker did.** It classified the violation as `money`, logged
`billing_fulfillment double_charge_detected` (with `purchase_id`,
`provider_event_id`, and `refund_required=true`) at ERROR, published one
`StreamMyCourse/BillingFulfillment` / `DoubleChargeDetected` count, and deleted the
message **once** — it is never retried and never reaches the DLQ, because retrying
cannot succeed and the DLQ alarm is for infrastructure noise.

**What the operator does:**

1. Read the ERROR line and note `purchase_id` and `provider_event_id`
   (`bank_al_etihad:{tranRef}:paid` — the `tranRef` is what the bank portal shows).
2. Confirm both rows in DSQL — exactly one should be `paid`, and the rejected one
   never landed, so also confirm the second capture in the bank portal:

   ```sql
   SELECT id, status, provider_tran_ref, amount_minor, currency, created_at
   FROM app.purchases
   WHERE user_sub = '<user_sub>'
     AND product_type = '<course|bundle>'
     AND environment = 'prod'
   ORDER BY created_at DESC;
   ```

3. **Refund the second charge in the Payments+ back office** (find it by
   `tranRef` + amount + timestamp). Access stays with the first paid row, so
   **do not** revoke it.
4. Record the refund reference and the operator name wherever refunds are tracked.

Do **not** redrive the message: the purchase is already settled, and a redrive
would only re-violate the same index.

**Alarm:** `StreamMyCourse-BillingFulfillment-DoubleCharge-{env}` — Sum of
`DoubleChargeDetected` > 0 over 5 minutes, on the shared
`StreamMyCourse-BillingFulfillment-Alerts-{env}` topic. It is separate from
`StreamMyCourse-BillingFulfillment-Unsettleable-{env}` (a missing purchase row) and
from the DLQ alarm (transient failures), so each alert has exactly one meaning.

---

## Troubleshooting

| Symptom | Cause | Fix |
|---------|-------|-----|
| **503 `billing_unconfigured`** on `checkout-session` | Missing token, base URL, capture path, `CATALOG_LAMBDA_ARN`, or `BILLING_SHOPPER_RESULT_URL`; or the acquirer rejected the capture context | Check the Lambda env, then `aws secretsmanager get-secret-value --secret-id streammycourse/bank-al-etihad/prod --query SecretString`. A rejected capture context is logged as `capture context was rejected by the acquirer`. |
| **503 `billing_unconfigured`** on `checkout-complete` | The purchase has no usable binding (none persisted, or its JWK is unusable), or the row has no amount/currency | Verify migrations **0006** and **0007** are applied and that `checkout-session` logged `checkout_session_created` (with `checkout_jti=`) for this purchase. |
| **400 `invalid_result_token`** | Signature, `exp`, `iss`, amount, currency, or token shape failed. All rejections look identical by design so the token leaks nothing. | Confirm the token came from the **same** checkout (a token from purchase A never verifies against B), that the purchase amount/currency match the price, and that the browser clock is not far ahead. `checkout_complete_invalid_token` in the logs marks the attempt. |
| **409 `already_completed`** | The binding was already consumed — a replay, a double submit, or a lost race | Expected on retry. The purchase is already settled server-side; `/billing/result` shows the real state. Do not try to force a second completion. |
| **500 `enqueue_failed`** | Verification and settle succeeded, the **SQS send failed**, and the binding was deliberately left unconsumed | **Retryable from the browser** — the shopper's retry re-verifies and completes the purchase. If the browser is gone, replay the event from the `checkout_complete_enqueue_failed` log line (`event_type`, `provider_event_id`). A retry after a *successful* enqueue is harmless: the duplicate carries the same `provider_event_id` and the worker collapses it. |
| **Checkout returns 200 but no session** | The wrapper answers **HTTP 200 even on errors**, with `{"code":1,...}` in the body | Branch on `code`, never on HTTP status. The adapter already raises `BillingUnconfiguredError` when `code is not None and code != 0`. |
| **409 `already_owned`** / **409 `checkout_in_progress`** | Student already owns the product, or a pending checkout row exists | Expected precheck outcomes; the second clears once the first row settles or expires. |
| **Purchase stuck `pending`** | Shopper closed the tab before `checkout-complete` | No push reconciliation at launch. Confirm the payment in the bank's back office, then settle manually or ask the student to retry — the old binding stays unconsumed. |
| **Refund issued in the bank portal** | Nothing emits `purchase.revoked` for Bank al Etihad (no refund webhook) | Run [`scripts/revoke-purchase.py`](../../scripts/revoke-purchase.py) — see [Revoking a refunded purchase](#revoking-a-refunded-purchase). Access follows `purchases.status`, so it stops when the row leaves `paid`. |

---

## Revoking a refunded purchase

There is **no refund webhook**. After issuing a refund in the Payments+ back office, an operator
must revoke access explicitly, or the student keeps the course. The fulfillment worker already
understands `purchase.revoked`; this script is the only thing that emits it.

```bash
# 1. Dry run — resolves the row, prints it, enqueues nothing.
python scripts/revoke-purchase.py --tran-ref '<tranRef from the bank portal>'

# 2. Same command with --confirm to enqueue purchase.revoked.
python scripts/revoke-purchase.py --tran-ref '<tranRef from the bank portal>' --confirm

# Selector alternative: the purchase UUID from `GET /billing/purchases`.
python scripts/revoke-purchase.py --purchase-id '<purchase-uuid>' --environment prod --confirm
```

**Selector:** exactly one of `--tran-ref` or `--purchase-id`. `--environment` defaults to `prod`
(`prod` or `dev`). The DSQL endpoint and the fulfillment queue URL resolve from the
`StreamMyCourse-Dsql-{env}` / `StreamMyCourse-Payments-{env}` stack outputs; `DSQL_ENDPOINT` and
`FULFILLMENT_QUEUE_URL` override them.

**The script refuses, with a non-zero exit and nothing enqueued, when:**

| Refusal | Why |
|---------|-----|
| **`--confirm` is absent** | Dry-run default. The resolved row is printed so the operator can check it first. |
| **`provider_tran_ref` is NULL** | The worker raises `provider_tran_ref is required for purchase.revoked` for a bound user; the event would go straight to the DLQ. Fix the row (or use the purchase id with a bound user whose tran ref exists) before revoking. |
| **`status` is not `paid`** | `pending` / `failed` / `revoked` rows have no access to take away. |
| **Neither selector, or both** | A typo in one selector would silently revoke the other. |
| **`--tran-ref` matches more than one row** | Ambiguous. Re-run with `--purchase-id`. |
| **No row matches** | Nothing to revoke — re-check the environment and the reference. |

**Event shape** (identical to the edge's, so idempotency collapses a replay):

| Field | Value |
|-------|-------|
| `event_type` | `purchase.revoked` |
| `provider_event_id` | `bank_al_etihad:{tran_ref}:revoked` |
| `payload_digest` | `sha256` of `bank_al_etihad:{env}:{purchase_id}:{tran_ref}:revoked` — stable, non-secret |
| `environment` | from the row |
| `provider_tran_ref` | from the row (never empty — the script refuses first) |

**After running:** the worker applies `paid -> revoked` within about a minute; playback then
returns non-200 for that course. Confirm with:

```sql
SELECT id, status, provider_tran_ref, updated_at
FROM app.purchases
WHERE provider_tran_ref = '<tranRef>';
```

If the message lands in the DLQ, the row was not `paid` or had no tran ref by the time the worker
ran — check the purchase state, fix it, and redrive (see [Fulfillment DLQ triage](#fulfillment-dlq-triage)).

The script is operator-only: it uses the DSQL `admin` role and must never be wired into a Lambda.
Record the refund reference and the operator name wherever refunds are tracked.

---

## Mock provider (`PAYMENT_PROVIDER=mock`)

**Invariant:** no outbound acquirer HTTP. `create_checkout` returns a fixed session (`checkoutId` `MOCK-CHECKOUT`, a `.invalid` SDK URL, a shape-only JWK), and `complete_checkout` always reports `paid` for the amount it was asked to verify — it never checks a signature.

This is what integration tests rely on: [`helpers/billing_access.py`](../../tests/integration/helpers/billing_access.py) posts the fake token `mock-result-token` to `checkout-complete`, and every helper **skips** (never fails) when the edge is on the live provider.

| Check | Where |
|-------|-------|
| Deploy var | GitHub Environment **`PAYMENT_PROVIDER`** |
| Runtime | Lambda **`StreamMyCourse-BillingEdge-prod`** env `PAYMENT_PROVIDER` |

```bash
aws lambda get-function-configuration \
  --function-name "StreamMyCourse-BillingEdge-prod" \
  --query 'Environment.Variables.PAYMENT_PROVIDER' --output text
```

---

## Fulfillment DLQ triage

| Resource | Name pattern |
|----------|----------------|
| DLQ | `StreamMyCourse-BillingFulfillment-DLQ-{env}` |
| Primary queue | `StreamMyCourse-BillingFulfillment-{env}` |
| Fulfillment Lambda | `StreamMyCourse-BillingFulfillment-{env}` |
| Redrive Lambda | `StreamMyCourse-BillingRedrive-{env}` (hourly) |
| DLQ alarm | `StreamMyCourse-BillingFulfillment-DLQ-{env}-Visible` |
| Unsettleable alarm | `StreamMyCourse-BillingFulfillment-Unsettleable-{env}` |
| Double-charge alarm | `StreamMyCourse-BillingFulfillment-DoubleCharge-{env}` |
| SNS (DLQ + edge errors) | `StreamMyCourse-BillingFulfillment-Alerts-{env}` |

**Alarms:**

- `ApproximateNumberOfMessagesVisible` on the DLQ **> 0** (5-minute period) -> SNS topic shared with the billing edge error alarm.
- `StreamMyCourse/BillingFulfillment` / `UnsettleableEvent` with dimension `Class=alert` **> 0** -> same topic. This one means an event parsed but its purchase row is gone; retrying cannot help, so it is the "money" alarm.
- `StreamMyCourse/BillingFulfillment` / `DoubleChargeDetected` **> 0** -> same topic. Two paid rows for one user+product; access is already granted and the operator refunds the second charge ([Double charge](#double-charge-doublechargedetected)). These messages are deleted, never DLQ'd.

### Automatic redrive (hourly)

`StreamMyCourse-BillingRedrive-{env}` runs on an EventBridge `rate(1 hour)` rule and asks SQS to move everything from the DLQ back to the primary queue. `ListMessageMoveTasks` history and `TaskHandle` are in the redrive Lambda logs (`/aws/lambda/StreamMyCourse-BillingRedrive-{env}`).

Why it cannot loop: the worker deletes `terminal`/`alert`/`money` messages instead of reporting a batch failure (slice 4, plus the `money` class), so a poison message is consumed once rather than redelivered. A `retry`-class message is the only thing that goes round again, and only after the next hourly run.

**Stop the redrives instantly:** disable the rule (do not delete the stack).

```bash
aws events disable-rule --name "StreamMyCourse-BillingRedrive-prod-Schedule" --region eu-west-1
```

### Manual redrive (one-off)

Use this after fixing a transient cause, instead of waiting for the next hour. Dry-run is the default.

```bash
# Report depths only (no move task)
./scripts/billing-redrive.sh --env prod

# Start the move task
./scripts/billing-redrive.sh --env prod --confirm
```

Both queues are reported **before and after**. The move is asynchronous (SQS caps a redrive task at 36 hours), so the "after" line is a snapshot — confirm progress by watching the primary queue drain and the worker logs. `--confirm` is required; a `--dry-run` never starts a task.

If a move task is already in flight for that queue, SQS rejects the second one and the script/Lambda reports it as success.

### Triage steps

1. **Confirm env** — stack `StreamMyCourse-Payments-{env}`, account, region.
2. **Sample one DLQ message** — do not paste full bodies with PII into tickets.
3. **Correlate** — CloudWatch `/aws/lambda/StreamMyCourse-BillingFulfillment-{env}` at message time; DSQL errors, idempotency, bad payload.
4. **Classify** — transient (redrive after fix) vs poison (fix parser/code first). Events are idempotent on `bank_al_etihad:{tranRef|purchaseId}:{status}`, so a safe redrive collapses duplicates.
5. **Student impact** — access follows `purchases`, not queue depth; a DLQ backlog means verified payments have not been applied yet.
6. **Check the money alarm** — if `UnsettleableEvent` / `Class=alert` fired, a charged purchase may have lost its row; reconcile against the bank portal before redriving. If `DoubleChargeDetected` fired, the purchase is settled and the second charge needs a refund — do not redrive (see [Double charge](#double-charge-doublechargedetected)).

Optional stack param **`BillingFulfillmentAlertEmail`** subscribes SNS at deploy.

---

## Billing edge Errors alarm

| Resource | Name pattern |
|----------|----------------|
| Alarm | `StreamMyCourse-BillingEdge-{env}-Errors` |
| Metric | Lambda **`Errors`** · **`StreamMyCourse-BillingEdge-{env}`** |
| Threshold | Sum >= 1 over **86400 s** |
| Action | `StreamMyCourse-BillingFulfillment-Alerts-{env}` |

**Triage:** logs `/aws/lambda/StreamMyCourse-BillingEdge-{env}` — filter by route:

- `POST /billing/checkout-session` — catalog precheck, capture context, `billing.checkout_binding persist`
- `POST /billing/checkout-complete` — binding load, JWT verification, consume, SQS enqueue
- `POST /billing/checkout-status` — catalog-only status read

Note that verification failures are **not** Lambda errors: an untrusted token returns `400` with a `checkout_complete_invalid_token` warning, so it does not trip this alarm.

---

## What is not covered yet

- **Webhooks.** No inbound notification route exists; CyberSource webhooks require **message-level encryption** keys provisioned by the bank, which the merchant does not have. A browser that never returns leaves the purchase `pending`.
- **`refresh-payment-status`.** Needs CyberSource **REST API keys** (separate from the capture-context key), so `checkout-status` never calls the acquirer.
- **Refunds and voids.** Not auto-reconciled. The fulfillment worker understands `purchase.revoked`, but **nothing emits it automatically** for Bank al Etihad — a refund in the bank portal does **not** revoke access on its own. Run [`scripts/revoke-purchase.py`](../../scripts/revoke-purchase.py) after every refund (see [Revoking a refunded purchase](#revoking-a-refunded-purchase)); the script refuses without `--confirm` and on a NULL `provider_tran_ref`.
- **Replay of a lost enqueue.** `500 enqueue_failed` no longer strands the purchase: the binding is left unconsumed, so the shopper's retry completes it. An operator replay from the `checkout_complete_enqueue_failed` log line is only needed when the browser never comes back.

---

## Legal page URLs (merchant profile)

Paste into the bank's merchant **terms** / **privacy** fields after the student SPA is live:

| Env | Terms | Privacy |
|-----|-------|---------|
| **prod** | `https://researchspectrum.org/terms` | `https://researchspectrum.org/privacy` |

Teachers copy from **Payment setup** (`/settings/payments`) if preferred.

---

## Go-live checklist

1. **Migration:** confirm `schema_migrations` has `0006` on `StreamMyCourse-Dsql-prod` (already applied; re-apply is idempotent).
2. **GitHub `prod` secrets:** `BANK_ALETIHAD_AUTH_TOKEN`, `BANK_ALETIHAD_BASE_URL`, `BANK_ALETIHAD_CAPTURE_PATH` (optional `BANK_ALETIHAD_SECRET_ARN`). Delete all `HYPERPAY_*`.
3. **Secret:** [`ensure-bank-al-etihad-secret.sh`](../../scripts/ensure-bank-al-etihad-secret.sh) creates/updates `streammycourse/bank-al-etihad/prod`.
4. **Provider:** `PAYMENT_PROVIDER=bank_al_etihad`; redeploy payments + API stacks.
5. **Smoke:** student checkout -> SDK form -> `checkout-complete` returns `paid` -> purchase `paid` -> playback **200**.
6. **Alarms:** SNS on `StreamMyCourse-BillingFulfillment-Alerts-prod`.

---

## Related alarms (cost only)

Monthly **billing cost** alarm: [`billing-alarm.yaml`](../templates/billing-alarm.yaml) — not purchase fulfillment.
