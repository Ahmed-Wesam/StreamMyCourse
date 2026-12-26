# ADR 0018 — Bank al Etihad Payments+ (CyberSource Unified Checkout) replaces HyperPay

## Status

**Accepted** (2026-12-22)

**Supersedes:** ADR 0015 (HyperPay COPYandPAY, JOD) — file deleted with this decision.
**Amends:** [ADR-0013](./adr-0013-one-time-purchases-bundle-entitlements.md) — PSP and completion authority only; entitlement rules, cart metadata, and checkout precheck remain normative.

## Context

StreamMyCourse sells **JOD** one-time **course** and platform **bundle** purchases ([ADR-0013](./adr-0013-one-time-purchases-bundle-entitlements.md)). The first PSP integration was **HyperPay COPYandPAY** (ADR 0015, now removed).

Research Spectrum's merchant relationship moved to **Bank al Etihad**, which onboards merchants onto its **Payments+** platform. Payments+ is a thin merchant layer over **CyberSource Unified Checkout**: the bank issues the API key, hosts the capture-context endpoint, and CyberSource produces the checkout session, the browser SDK, and the signed result token.

Two consequences drove this ADR:

1. **The wire protocol is different.** HyperPay exposed `POST /v1/checkouts` plus an **encrypted inbound webhook** (AES-GCM, `X-Initialization-Vector` / `X-Authentication-Tag`). Payments+ exposes a **capture-context** call and returns the shopper's outcome as a **result JWT** on the browser return path. There is no inbound callback to register, decrypt, or replay.
2. **The completion signal moved to the client.** With no webhook, the browser hands the result token to the SPA, which posts it to the API. That makes the token the only evidence of payment — so the API, not the browser, has to be able to prove the token is authentic and belongs to *this* purchase.

The wrapper also has an operational quirk: the capture-context endpoint returns **HTTP 200 even on errors**, with the failure in the body as `{"code": 1, ...}`. Branching on HTTP status silently treats a rejected checkout as a success.

## Decision

### The per-checkout JWK is the trust anchor

`POST /billing/checkout-session` asks Payments+ for a **capture context**. The capture context is a JWT whose payload carries `flx.jwk` — an RSA public key **generated for that single checkout**. The edge extracts it and persists it on the pending purchase row through a new catalog internal operation, **`billing.checkout_binding`** (`persist` / `load` / `consume`):

| Op | Effect |
|----|--------|
| `persist` | Store `checkout_jwk` on the caller's pending purchase (rejects a purchase owned by another student). |
| `load` | Return `checkout_jwk`, `amount_minor`, `currency`, `status`, `consumed`; `not_found` for a foreign or unknown purchase. |
| `consume` | `UPDATE … WHERE checkout_consumed_at IS NULL` — `True` only for the first caller. |

The billing edge has no database access, so all three are catalog Lambda invocations keyed on `user_sub`; the repo filters on the owner, so an unknown purchase and someone else's purchase are indistinguishable (`not_found` for both — no existence leak, no IDOR).

### Result-JWT verification is the fulfillment authority

`POST /billing/checkout-complete` takes `{purchaseId, resultJwt}` and runs **load → verify → consume → enqueue**:

1. **Load** the binding for this purchase (owned by the caller, not yet consumed).
2. **Verify** the token in [`bank_al_etihad_adapter.py`](../../infrastructure/lambda/billing_edge/providers/bank_al_etihad_adapter.py) with `verify_result_jwt`: RS256 signature against **that purchase's** JWK, then `exp`, then `iss` = `CyberSource`, then `orderInformation.amountDetails.totalAmount` against the purchase's `amount_minor`, then `currency` against `JOD`. Only a token that passes all of these is classified; `status == AUTHORIZED` is `paid`, anything else is `failed`.
3. **Consume** the binding atomically. A second completion for the same purchase gets `409 already_completed`; a lost race also gets `409`.
4. **Enqueue** `purchase.paid|failed` to the billing fulfillment SQS queue, where the existing worker applies it to `app.purchases`.

Verification happens **before** consume so a forged token cannot burn a legitimate checkout; consume happens **before** enqueue so a replayed callback cannot produce a second fulfillment event. The queued event carries only a SHA-256 digest of the token (`payload_digest`), never the token itself. The idempotency key is `bank_al_etihad:{tranRef|purchaseId}:{status}`, so replays collapse in the fulfillment worker.

### Why the browser's word is not trusted

The SPA never decides that a purchase is paid. It only transports an opaque string:

```text
Accept(checkoutToken).unifiedPayments().show()  -> transientToken
Accept(checkoutToken).unifiedPayments().complete(transientToken) -> resultJwt
POST /billing/checkout-complete { purchaseId, resultJwt }
```

`PaymentSdkWidget` injects the SDK script from the server-supplied `sdkUrl` (with `clientLibraryIntegrity` as SRI when the bank sends one) — the URL and hash never come from the bundle. Everything the browser reports is re-derived server-side from the signature. A tampered `resultJwt`, a hand-written "success" payload, or a status flag the client flips changes nothing.

### Why cross-purchase replay is cryptographically impossible

Each capture context mints a **fresh key pair**; the private half never leaves CyberSource. Therefore a token issued for checkout A is signed by A's private key and can only verify against A's public key. Verifying it against B's persisted JWK fails the RS256 check before any claim is read. The `kid` header is deliberately ignored: the per-purchase key *is* the identity, so there is nothing to confuse and no key-set lookup to poison. This removes the whole class of "reuse someone else's valid receipt" attacks without needing a merchant-wide secret, a nonce store, or a token-issuance ledger.

Single use is enforced separately by `checkout_consumed_at`, which stops the *legitimate* token for one purchase from being redeemed twice.

### Test vs production routing

Routing is configuration, not code:

| Mode | Base URL | Capture path |
|------|----------|--------------|
| **Test** | `https://merchant-order-token.baelab.net` | `/v1/payments/capture-context` |
| **Production** | `https://merchant-order-token.bankaletihad.com` | `/v1/payments/app2/capture-context` |

The path differs as well as the host, so both are parameters (`BANK_ALETIHAD_BASE_URL`, `BANK_ALETIHAD_CAPTURE_PATH`) with no safe default — a wrong value fails at checkout with `503 billing_unconfigured` rather than reaching the wrong environment. The API key travels as a raw `Authorization` header (not a Bearer token) and lives in Secrets Manager as `streammycourse/bank-al-etihad/{env}` with JSON `{auth_token, base_url?, capture_path?}`; inline env wins per field so a dev stack or a local run needs no AWS access.

### HTTP status is not a signal

The adapter branches on the envelope's `code`, never on the HTTP status: `code is not None and code != 0` raises `BillingUnconfiguredError`. Every failure inside `create_checkout` (missing token, missing `clientLibrary`, unreadable capture context, no `flx.jwk`) rolls the checkout reservation back rather than handing the student a session that can never be verified.

### What is deliberately not built

- **No inbound webhook.** `parse_webhook` raises `NotImplementedError`; the `/webhooks/payments/hyperpay` route is deleted from `api-stack.yaml`. CyberSource webhooks require **message-level encryption** keys provisioned by the bank, which are not issued yet.
- **No `refresh-payment-status`.** Polling CyberSource for a transaction's state needs **REST API keys** (separate from the capture-context key), which the merchant does not have. `POST /billing/checkout-status` therefore stays **catalog-only**: it returns the DSQL purchase row status and never calls the acquirer.

## Consequences

### Pros

- Fulfillment authority is a cryptographic proof tied to one checkout, not a shared secret or a callback URL.
- The trust boundary is testable as a pure function: [`test_bank_al_etihad_jwt_verification.py`](../../tests/unit/billing/test_bank_al_etihad_jwt_verification.py) covers signature, expiry, issuer, amount, currency, algorithm confusion, and cross-purchase key mismatch with no network.
- No webhook endpoint means no public decrypt surface, no portal registration step, and no replay window at the edge.
- Payment provider I/O stays on the non-VPC billing edge; the catalog Lambda still only reads and writes DSQL.

### Cons

- **Two new columns on `app.purchases`** — `checkout_jwk JSONB` and `checkout_consumed_at TIMESTAMPTZ` — plus a provider default change ([`0006_purchases_bank_al_etihad.sql`](../../infrastructure/database/dsql/0006_purchases_bank_al_etihad.sql)). **Applied** on `StreamMyCourse-Dsql-prod` and `StreamMyCourse-Dsql-dev`.
- **Completion depends on the browser returning.** A shopper who closes the tab after paying leaves the purchase `pending` with the binding unconsumed. There is no push-based reconciliation to correct it yet; an operator has to read the acquirer's back office and settle by hand.
- **Refunds and voids are not auto-reconciled.** `purchase.revoked` still exists in the fulfillment worker for `previous_tran_ref`-style revocation, but nothing emits it for Bank al Etihad — a refund in the bank portal does not revoke access.
- One extra catalog round trip per checkout and per completion (`persist`, then `load` + `consume`).
- `enqueue_failed` after a successful consume is unrecoverable from the browser: the binding is spent, a retry reports `409`, and the event must be replayed by an operator from CloudWatch.

## Alternatives considered

| Alternative | Why not |
|-------------|---------|
| **Trust the client's reported result** (status flag or unsigned JSON from the SDK) | Forgeable. Anyone could mark a purchase paid with a crafted request; the SPA is not a trust boundary. |
| **Verify against one merchant-wide public key** | Would require a token→purchase binding check anyway, and a single key makes every token a candidate receipt for every purchase. The per-checkout JWK removes the ambiguity instead of policing it. |
| **`refresh-payment-status` polling as the authority** | Needs CyberSource **REST API keys** the bank has not issued; also turns a deterministic verification into a rate-limited network dependency on the student's return path. |
| **Webhooks with message-level encryption** | Requires bank-side provisioning (MLE certificate/keys) that is not available at launch. Kept as the follow-up, not the launch path. |
| **Keep HyperPay alongside Bank al Etihad** | Two PSPs, two completion models, two secrets, and a dual `purchases.provider` story for no benefit — the merchant relationship itself moved. |
| **Feature flag to switch providers at runtime** | Rejected per repo policy: provider selection is `PAYMENT_PROVIDER=bank_al_etihad\|mock`, and a missing credential set yields `503 billing_unconfigured` rather than a silent fallback. |

## Follow-ups

- **Webhooks with MLE** — register a CyberSource notification URL once the bank provisions message-level encryption keys; `parse_webhook` becomes the reconciliation path for browsers that never returned. **Decide with written criteria** (see the "Re-evaluating webhooks" table in [`plans/billing-charged-no-access-hardening.md`](../billing-charged-no-access-hardening.md)): MLE availability is the hard gate; REST keys without MLE make `refresh-payment-status` the cheaper option.
- **`refresh-payment-status`** — implement once REST API keys exist, to settle `pending` rows and to reconcile refunds/voids automatically.
- **Migration `0006`** and **`0007`** (`app.checkout_bindings`) are applied on `StreamMyCourse-Dsql-prod` and `StreamMyCourse-Dsql-dev`. Re-apply via [`apply-dsql-schema.py`](../../scripts/apply-dsql-schema.py) only if a cluster is rebuilt.
- **`0008` — drop `purchases.checkout_jwk`** once `0007` has been live a deploy cycle. The column is a mirror today because both pending-delete statements still read `checkout_jwk IS NULL` to avoid deleting a row that reached the acquirer. Dropping it early re-opens the charged-but-no-access delete path.
- **Ask Bank al Etihad** which capture-context field, if any, is forwarded to the authorization and visible in the Payments+ back office. Probing showed the wrapper accepts arbitrary fields and drops them, so no merchant reference is provable from the capture context; until answered, reconciliation uses the acquirer-minted `jti` we persist in `purchases.cart_id`. **This is the only remaining open flaw** in the charged-but-no-access set — it cannot be fixed in code and it also gates whether a future webhook payload can be correlated to a purchase.
- **Retire the remaining `HYPERPAY_*` GitHub secrets** and confirm no `streammycourse/hyperpay/*` secret survives in Secrets Manager.

## Related

- **Supersedes:** ADR 0015 (HyperPay COPYandPAY, JOD) — removed.
- **Amends:** [ADR-0013](./adr-0013-one-time-purchases-bundle-entitlements.md) (PSP + completion authority).
- **Depends on:** [ADR-0016](./adr-0016-rds-postgresql-to-aurora-dsql.md) — `app.purchases` lives in Aurora DSQL; the edge reaches it only through the catalog Lambda.
- Code: [`bank_al_etihad_adapter.py`](../../infrastructure/lambda/billing_edge/providers/bank_al_etihad_adapter.py), [`handler.py`](../../infrastructure/lambda/billing_edge/handler.py), [`internal_checkout.py`](../../infrastructure/lambda/catalog/services/purchases/internal_checkout.py), [`PaymentSdkWidget.tsx`](../../frontend/src/components/billing/PaymentSdkWidget.tsx).
- Ops: [`billing-ops-runbook.md`](../../infrastructure/docs/billing-ops-runbook.md).
- [`design.md`](../../design.md) §13 #6.
- CyberSource documentation: [Unified Checkout overview](https://developer.cybersource.com/docs/cybs/en-us/unified-checkout/user/all/rest/uc-overview-intro.html) · [capture context](https://developer.cybersource.com/docs/cybs/en-us/unified-checkout/user/all/rest/uc-capture-context.html) · [Flex API (microform / JWK)](https://developer.cybersource.com/docs/cybs/en-us/flex-api/user/all/rest/flex-api-intro.html).
