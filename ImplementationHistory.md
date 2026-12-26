# StreamMyCourse — Implementation History

> Living document tracking all implementation progress, decisions, and milestones.
>
> **Note (2026):** A green push to **`main`** deploys **dev**, runs the HTTPS suite against the dev API, then deploys **prod**. Older entries below may reference **prod-only** integration, **`streammycourse-api`**, **`deploy-environment.ps1`**, or **`deploy-backend-dev-only.yml`** — see current docs in [`AGENTS.md`](AGENTS.md), [`design.md`](design.md) §10, and [`infrastructure/README.md`](infrastructure/README.md).

---

## 2026-12-26 — Fix the billing flaws a webhook does not fix

Follow-up to the entry below. Three flaws were left open there; two had been mislabelled "deferred to webhooks" when a webhook does not fix them. Plan: [`plans/billing-webhook-independent-fixes.md`](plans/billing-webhook-independent-fixes.md).

- **Enqueue before consume.** `checkout-complete` now runs verify → **settle → enqueue → consume** ([`handler.py`](infrastructure/lambda/billing_edge/handler.py) `_settle_enqueue_and_consume`). A failed SQS send previously left the binding consumed, so the shopper's retry got `409` and only an operator could replay the event from CloudWatch. Now the binding is still unconsumed and the browser retry finishes the purchase. `settle` deliberately stays **before** the enqueue: it is the `409 already_completed` guard, and enqueueing first would let two tabs both enqueue a fulfillment event. A losing consume claim enqueues a duplicate that the worker collapses via `UNIQUE (provider, provider_event_id)`.
- **Catalog deploys before the edge.** [`scripts/deploy-backend.sh`](scripts/deploy-backend.sh) ran the pre-API `deploy-payments.sh` (which ships the **edge** code) before `_deploy_api_stack "phase A"` (the **catalog**). Since `43a2653` the edge reads a `bindings` list the old catalog does not return, so every completion failed with a hard `503` during that window. Ordering is now catalog → payments → a second API pass that wires `BillingEdgeLambdaArn`; the existing "override all three to skip the payments redeploy" escape hatch is preserved. [`get_checkout_bindings_for_user`](infrastructure/lambda/catalog/services/purchases/repo.py) also returns the legacy `checkoutJwk` mirror so an old edge survives one catalog-first cycle.
- **A double charge alerts as money.** A paid-uniqueness violation (`uq_purchases_one_paid_course_per_user_course_env` / `uq_purchases_one_paid_bundle_per_user_env`) used to classify `retry`, burn three receives, and join the generic DLQ alarm. `classify_failure` now returns **`money`** for it: the message is deleted once and publishes `StreamMyCourse/BillingFulfillment` / **`DoubleChargeDetected`**, with `BillingDoubleChargeAlarm` on the alert topic. Detection is by constraint-name substring because `service.py` must not import psycopg2; an unrelated integrity error (foreign key) still `retry`s, pinned by a test.
- **Remaining open flaw:** only **#4** — no merchant reference on the charge. The acquirer drops those capture-context fields, so it cannot be fixed in code; it is an open bank-support question recorded in ADR-0018 and the runbook.

## 2026-12-26 — Close the charged-but-no-access gaps webhooks will not fix

Architecture review found six paths where a student can be charged with no access (or keep access after a refund). Four are orthogonal to the completion mechanism, so they were fixed first; the webhook-vs-browser decision is deferred with written criteria. Plan: [`plans/billing-charged-no-access-hardening.md`](plans/billing-charged-no-access-hardening.md).

- **Charge correlation (probe-driven).** The Bank al Etihad wrapper accepts arbitrary capture-context fields and **drops them**: `clientReferenceInformation`, `merchantDefinedInformation`, and `invoiceDetails` were each sent to the dev test host and none reached `ctx[0].data`, while our flat `totalAmount` was rewritten into `ctx[0].data.orderInformation.amountDetails`. So the planned merchant reference would have been a silent no-op. Instead the adapter now surfaces the acquirer-minted **`jti`**, the edge logs it on `checkout_session_created`, and the catalog persists it in the previously unused `purchases.cart_id` column ([`bank_al_etihad_adapter.py`](infrastructure/lambda/billing_edge/providers/bank_al_etihad_adapter.py), [`handler.py`](infrastructure/lambda/billing_edge/handler.py), [`repo.py`](infrastructure/lambda/catalog/services/purchases/repo.py)).
- **No path deletes a charged row.** Both pending-delete statements — the 10-minute TTL supersede and the edge's rollback delete — now carry `checkout_jwk IS NULL AND checkout_consumed_at IS NULL`. Previously a student who paid and returned after the TTL lost the purchase row, and the rollback path could wipe a live form's row from another tab. Constant renamed to `_DELETE_ABANDONED_CHECKOUT_SQL`; stale rows with a JWK are now the operator's reconciliation signal, never swept.
- **One binding per capture context.** Migration [`0007_checkout_bindings.sql`](infrastructure/database/dsql/0007_checkout_bindings.sql) adds `app.checkout_bindings`; a second `checkout-session` appends a row instead of overwriting the single `purchases.checkout_jwk`. `checkout-complete` resolves the binding **server-side** (the SPA still sends only `purchaseId` + `resultJwt`), tries unconsumed bindings newest-first, consumes only the one that verified, then flips `purchases.checkout_consumed_at` as the single `409 already_completed` source of truth. Unconsumed bindings are capped at **3** per purchase so verify work per request stays bounded. `purchases.checkout_jwk` is kept as a mirror until `0008`.
- **DLQ redrive.** [`billing_redrive`](infrastructure/lambda/billing_redrive/) runs hourly and moves the fulfillment DLQ back to the main queue; `scripts/billing-redrive.sh` is the one-off operator path. SQS allows one move task per source queue, so "already running" is treated as success. IAM needs `StartMessageMoveTask` + `ReceiveMessage` + `DeleteMessage` + `GetQueueAttributes` on the DLQ and `SendMessage` on the destination.
- **Terminal failures stop retrying.** `classify_failure()` in [`service.py`](infrastructure/lambda/billing_fulfillment/service.py) returns `terminal` / `alert` / `retry`. Environment mismatch and `purchase not found` are no longer reported as batch failures (they are deleted once instead of redelivering into the redrive loop), and they publish `StreamMyCourse/BillingFulfillment` / `UnsettleableEvent`. This also fixed a **silent** gap: `BillingFulfillmentRole` had no `cloudwatch:PutMetricData`, so the metric could never have been published.
- **Refund revocation.** `scripts/revoke-purchase.py` resolves a purchase by id or `tran_ref` and emits `purchase.revoked` (already handled by the worker). It refuses without `--confirm`, on a non-`paid` row, on a NULL `provider_tran_ref` (which would DLQ its own event), and when both selectors are supplied.
- **Pipeline:** CI and Deploy green on `1c590dc` before this work; see the entry above.

**Residual:** a shopper who pays and never returns still leaves a `pending` row with a JWK. That row is now survivable and reconcilable, not automatically settled — only a webhook or `refresh-payment-status` closes it, and both need bank-issued credentials. The open question for Bank al Etihad support: which capture-context field, if any, is forwarded to the authorization and visible in the Payments+ back office.

## 2026-12-25 — Unblock Deploy after the Bank al Etihad cutover

- **CI:** [`tests/unit/test_dev_stage_contract.py`](tests/unit/test_dev_stage_contract.py) no longer bans every `BillingFulfillment` substring in [`scripts/deploy-dev.sh`](scripts/deploy-dev.sh). The contract now requires `StreamMyCourse-BillingFulfillmentRole-dev` and still forbids prod fulfillment/catalog/video names. Commit `353f441` had added the required DSQL grant; CI [51441895137](https://github.com/Ahmed-Wesam/StreamMyCourse/actions/runs/51441895137) failed on the stale ban.
- **Dev shopper URL:** [`scripts/deploy-dev.sh`](scripts/deploy-dev.sh) no longer defaults `BILLING_SHOPPER_RESULT_URL` to `http://localhost:5173/billing/result`. When unset, [`scripts/deploy-payments.sh`](scripts/deploy-payments.sh) resolves `StudentSiteUrl` from `StreamMyCourse-EdgeHosting-dev` (`https://dev.researchspectrum.org/billing/result`).
- **Integration mail quota:** [`mint_confirmed_student_tokens`](tests/integration/helpers/cognito_auth.py) admin-creates confirmed throwaway students (`AdminCreateUser` + `MessageAction=SUPPRESS`, verified email, permanent password). [`test_certificates.py`](tests/integration/test_certificates.py), [`test_users_me_preferences.py`](tests/integration/test_users_me_preferences.py), [`test_research_team.py`](tests/integration/test_research_team.py), and [`test_integrity_cascades.py`](tests/integration/test_integrity_cascades.py) use that helper. [`test_native_signup_profile.py`](tests/integration/test_native_signup_profile.py) still calls public `sign_up` for the RS-6 contract. The **dev** pool has no CustomEmailSender, so extra public sign-ups exhausted Cognito’s default daily email quota and skipped prod Deploy.
- **DSQL `0006`:** `app.schema_migrations` contains `0006` on `StreamMyCourse-Dsql-prod` (`cfuhjrrzy65ngud25rdqqso5t4`) and `StreamMyCourse-Dsql-dev` (`xnuhmtafzjya4cdlho5ex66owu`); both clusters have `checkout_jwk` and `checkout_consumed_at`.
- **Decision:** Do not wire Zoho CustomEmailSender on the **dev** pool in this change. Stay within the Cognito default quota by keeping public `sign_up` on the RS-6 test only. Do not delete `streammycourse/hyperpay/prod` without operator confirmation.
- **Pipeline:** CI [51828213224](https://github.com/Ahmed-Wesam/StreamMyCourse/actions/runs/51828213224) and Deploy [51828590487](https://github.com/Ahmed-Wesam/StreamMyCourse/actions/runs/51828590487) succeeded on `d14896d`. Dev integration HTTP tests passed; prod backend and both SPAs deployed.
- **Live prod (read-only):** catalog `CodeSha256` `qLaicxnBsFVgXU7Mf2Y/mDV3hfK6xxW2w4rKSaSzV74=` (was `Em+itk7wDOTjgtIVf9CIZg+NW+xFmfrJST1+mb1zODk=`); billing edge `m59upAFsxDAuITkELpbOSC2TLfIWLud2W1YKvHczjjI=` (was `lFI68HlxuyN/PXVQU3y69y+96Rat/ebW6pB2gfoJj5I=`). Deployed edge zip accepts issuer `Flex API` and nested `details`. Catalog zip has `INCOMPLETE_CHECKOUT_TTL_MINUTES = 10` and pending-row reuse. Student chunk `CheckoutPage-D7SmPHY3.js` awaits `Accept` then `unifiedPayments`. Billing POSTs stay `COGNITO_USER_POOLS`; CORS preflight from `https://researchspectrum.org` is **204**; unauthenticated `POST /billing/checkout-complete` is **401**. Prod edge uses `https://merchant-order-token.bankaletihad.com` and `/v1/payments/app2/capture-context`; shopper URL `https://researchspectrum.org/billing/result`. Dev edge shopper URL is `https://dev.researchspectrum.org/billing/result`. Fulfillment schedule `ENABLED`; queues empty. Prod DSQL still has `0006` and the fulfillment `smc_app` grant. Dev pool still has no CustomEmailSender. No live prod card charge was made.

## 2026-12-22 — Bank al Etihad Payments+ (Unified Checkout) replaces HyperPay

- **Decision:** [ADR-0018](plans/architecture/adr-0018-bank-al-etihad-unified-checkout.md) (Accepted). HyperPay COPYandPAY, its adapter, secrets loader, result codes, webhook route, widget, and scripts are removed. The merchant relationship moved to **Bank al Etihad Payments+**, which wraps **CyberSource Unified Checkout**. Supersedes ADR 0015 (file deleted); amends ADR-0013 for PSP and completion authority only.
- **Adapter:** [`bank_al_etihad_adapter.py`](infrastructure/lambda/billing_edge/providers/bank_al_etihad_adapter.py) — capture-context request, `flx.jwk` extraction, and `verify_result_jwt` (RS256 via `cryptography`, no PyJWT; signature → `exp` → `iss` → amount → currency → status). `kid` is ignored on purpose: the per-checkout key is the trust anchor. `parse_webhook` raises `NotImplementedError`.
- **Billing edge routes:** [`handler.py`](infrastructure/lambda/billing_edge/handler.py) — `POST /billing/checkout-session` (persists the JWK via catalog, returns **`sdkUrl`** in place of `widgetScriptUrl`), `POST /billing/checkout-complete` (load → verify → consume → enqueue; `400 invalid_result_token`, `409 already_completed`, `500 enqueue_failed`), `POST /billing/checkout-status` unchanged (catalog DSQL only). `/webhooks/payments/hyperpay` is gone.
- **Catalog binding op:** [`internal_checkout.py`](infrastructure/lambda/catalog/services/purchases/internal_checkout.py) + [`checkout_service.py`](infrastructure/lambda/catalog/services/purchases/checkout_service.py) + [`repo.py`](infrastructure/lambda/catalog/services/purchases/repo.py) — internal `billing.checkout_binding` with `persist` / `load` / `consume`, all keyed on `user_sub` so a foreign purchase is indistinguishable from a missing one.
- **Migration:** [`0006_purchases_bank_al_etihad.sql`](infrastructure/database/dsql/0006_purchases_bank_al_etihad.sql) — adds `checkout_jwk JSONB` and `checkout_consumed_at TIMESTAMPTZ`, moves `purchases.provider` default to `bank_al_etihad`. Applied later on both DSQL clusters (see **2026-12-25**).
- **Config and templates:** [`payments-stack.yaml`](infrastructure/templates/payments-stack.yaml) (`PaymentProvider` default `bank_al_etihad`, `BankAlEtihadSecretArn` / `AuthToken` / `BaseUrl` / `CapturePath`), [`edge_config.py`](infrastructure/lambda/billing_edge/edge_config.py) (inline env wins per field, then Secrets Manager), [`deploy-payments.sh`](scripts/deploy-payments.sh) (fails fast when the live provider has no token, base URL, or capture path), [`deploy-backend.sh`](scripts/deploy-backend.sh) passes the provider inputs through.
- **Secrets:** [`ensure-bank-al-etihad-secret.sh`](scripts/ensure-bank-al-etihad-secret.sh) creates/updates `streammycourse/bank-al-etihad/{env}` with JSON `{auth_token, base_url?, capture_path?}`; optional keys merge so unrelated values are never dropped. GitHub **`prod`** secrets: `BANK_ALETIHAD_AUTH_TOKEN`, `BANK_ALETIHAD_BASE_URL`, `BANK_ALETIHAD_CAPTURE_PATH` (optional `BANK_ALETIHAD_SECRET_ARN`). All `HYPERPAY_*` secrets retire.
- **Routing:** test `https://merchant-order-token.baelab.net` + `/v1/payments/capture-context`; prod `https://merchant-order-token.bankaletihad.com` + `/v1/payments/app2/capture-context`. The wrapper answers **HTTP 200 even on errors** with `{"code":1,...}`, so the adapter branches on `code`, never on HTTP status.
- **Frontend:** [`PaymentSdkWidget.tsx`](frontend/src/components/billing/PaymentSdkWidget.tsx) replaces the HyperPay widget — injects `clientLibrary` with `clientLibraryIntegrity`, drives `Accept -> unifiedPayments -> show -> up.complete`, and posts the result JWT through [`billing.ts`](frontend/src/lib/api/billing.ts) `checkoutComplete`.
- **Tests:** [`test_bank_al_etihad_adapter.py`](tests/unit/billing/test_bank_al_etihad_adapter.py), [`test_bank_al_etihad_jwt_verification.py`](tests/unit/billing/test_bank_al_etihad_jwt_verification.py), [`test_bank_al_etihad_secrets.py`](tests/unit/billing/test_bank_al_etihad_secrets.py), [`test_dsql_0006_purchases_bank_al_etihad.py`](tests/unit/test_dsql_0006_purchases_bank_al_etihad.py).
- **Docs:** [ADR-0018](plans/architecture/adr-0018-bank-al-etihad-unified-checkout.md), [`design.md`](design.md) §13 #6, [`roadmap.md`](roadmap.md), [`billing-ops-runbook.md`](infrastructure/docs/billing-ops-runbook.md) (rewritten for the new flow), [`tests/integration/README.md`](tests/integration/README.md).
- **Deferred:** CyberSource **webhooks with message-level encryption** and **`refresh-payment-status`** — both need bank-issued keys (MLE certificate, REST API keys) that the merchant does not have yet. Until then a shopper who closes the tab after paying leaves the purchase `pending`, and refunds/voids are not auto-reconciled.

## 2026-11-14 — Queue workers return immediately

- Billing fulfillment, transactional mail, and media cleanup still wake once a minute. Each wake receives and returns. It no longer sleeps 15 seconds between checks, so an empty wake is a fraction of a second instead of about 45. A queued message waits up to about a minute.
- The unused secret `streammycourse/paytabs/prod` is deleted. Billing uses HyperPay.

## 2026-11-14 — Dev gate: cleanup queue and missing checkout

- Deploy [**43605825039**](https://github.com/Ahmed-Wesam/StreamMyCourse/actions/runs/43605825039) deployed dev, then the suite failed. Deletes of lessons that have files returned **503** `service_unavailable` because `MEDIA_CLEANUP_QUEUE_URL` was empty. Checkout returned API Gateway **403** (`missing equal-sign` in `Authorization`) because the billing routes are not on the dev API, and the helper only skipped **404**.
- [`scripts/deploy-dev.sh`](scripts/deploy-dev.sh) passes the existing `StreamMyCourse-MediaCleanup-dev` URL and ARN into the API stack and deploys `StreamMyCourse-MediaCleanup-dev` with that queue (no second queue). The worker uses the same once-a-minute schedule as prod. Checkout **403** with that API Gateway body skips the same way a missing route does. The follow-up suite then failed only `test_s3_cleanup.py`, because nothing was deleting the objects yet.

## 2026-11-14 — Dev integration gate before prod

- **Order:** [`deploy-backend.yml`](.github/workflows/deploy-backend.yml) calls [`deploy-dev.yml`](.github/workflows/deploy-dev.yml), runs **`integration-http-tests`** against `StreamMyCourse-Api-dev` / `StreamMyCourse-Dsql-dev` / `StreamMyCourse-Auth-dev`, then starts prod edge, DSQL, backend, and SPAs only if that suite passes.
- **Dev parallelism:** the S3 video bucket deploys beside DSQL, schema, and auth. The API waits for both auth and the bucket.
- **Tests:** `INTEGRATION_VIDEO_PROVIDER=s3`. Cognito passwords stay on GitHub Environment **prod** and are minted into the dev pool. SQL probes use the dev cluster endpoint, not `cfuhjrrzy65ngud25rdqqso5t4`. Migration **0005** seeds the dev bundle price so `GET /billing/bundle` matches the catalog lookup by environment.

## 2026-11-14 — SQS poll interval, API metrics, and test-mail bounces

- **SQS:** Always-on event source mappings on billing fulfillment, media cleanup, and transactional mail are disabled. EventBridge `rate(1 minute)` wakes each worker; the worker calls `ReceiveMessage` four times, 15 seconds apart (~518,000 requests/month for three queues, under the 1,000,000 free tier). The GitHub deploy role can manage `StreamMyCourse-*` EventBridge rules.
- **CloudWatch:** `MetricsEnabled` removed from the catalog API method settings. `CatalogApi4xxAlarm` stays on stage-level `4XXError`.
- **Zoho:** Transactional notify mail whose recipient domain ends in `.local` is acknowledged and not sent. That stops integration grade and research-team tests (`ci-student@noreply.local`, `cert-*`, `rt-*`) from bouncing to `noreply@`.

## 2026-11-14 — Dev stage stacks created

- **Dispatch:** [Deploy dev **43596012266**](https://github.com/Ahmed-Wesam/StreamMyCourse/actions/runs/43596012266) on **`da1007f`** succeeded. `describe-stacks` (`eu-west-1`): `StreamMyCourse-Dsql-dev` `CREATE_COMPLETE` (cluster `xnuhmtafzjya4cdlho5ex66owu`), `StreamMyCourse-Auth-dev` `UPDATE_COMPLETE`, `StreamMyCourse-Api-dev` `CREATE_COMPLETE`, `StreamMyCourse-DevVideo-dev` `CREATE_COMPLETE`.
- **API:** `https://6fdkylrhwf.execute-api.eu-west-1.amazonaws.com/dev`. Signed-out `GET /dev/courses` and `GET /prod/courses` both returned `[]`. Prod cluster `StreamMyCourse-Dsql-prod` was not replaced.
- **Earlier attempts:** [**43564776149**](https://github.com/Ahmed-Wesam/StreamMyCourse/actions/runs/43564776149) stopped at the Google guard (no secrets yet). [**43594755794**](https://github.com/Ahmed-Wesam/StreamMyCourse/actions/runs/43594755794) created DSQL and schema, then Auth failed because S3 upload progress was parsed as the package key. **`da1007f`** keeps that progress off stdout.
- **ADR:** [ADR-0017](plans/architecture/adr-0017-dev-stage.md).

## 2026-11-14 — Dev stage workflow (templates only; dispatch blocked on Google secrets)

- **Repo:** [`scripts/dev_stage.py`](scripts/dev_stage.py) guards (prod DSQL deny id, Google digest compare, parameter builders), [`scripts/deploy-dev.sh`](scripts/deploy-dev.sh), [`.github/workflows/deploy-dev.yml`](.github/workflows/deploy-dev.yml) (`workflow_dispatch` only), [`dev-video-bucket-stack.yaml`](infrastructure/templates/dev-video-bucket-stack.yaml); [`dsql-stack.yaml`](infrastructure/templates/dsql-stack.yaml) `Environment` parameter (`prod` default). [`deploy-backend.yml`](.github/workflows/deploy-backend.yml) unchanged — prod integration on `StreamMyCourse-Api-prod`.
- **Commit:** `eac2fcf` — CI [**43563217682**](https://github.com/Ahmed-Wesam/StreamMyCourse/actions/runs/43563217682) success; Deploy [**43563379446**](https://github.com/Ahmed-Wesam/StreamMyCourse/actions/runs/43563379446) success (prod DSQL tag update only).
- **First dev dispatch:** [**43564776149**](https://github.com/Ahmed-Wesam/StreamMyCourse/actions/runs/43564776149) — **`guard-dev-google`** failed: Environment **`dev`** missing **`GOOGLE_OAUTH_CLIENT_ID`** and **`GOOGLE_OAUTH_CLIENT_SECRET`**. No dev stacks in `eu-west-1` (`StreamMyCourse-Dsql-dev`, `Auth-dev`, `Api-dev`, `DevVideo-dev` all absent).
- **ADR:** [ADR-0017](plans/architecture/adr-0017-dev-stage.md). Dev stage **not** marked shipped.

## 2026-11-14 — Post-DSQL catalog cleanup (shipped)

- **Integration hygiene:** [`delete_purchases_for_course_id`](tests/integration/helpers/dsql_preview_access.py) + [`clear_blocking_purchases`](tests/integration/helpers/cleanup.py) on session/course finalizers so `DELETE /courses/{id}` is not left at **409** when a test purchase row exists; preview-only integration modules and `Api-dsql` branches removed; public bundle GET kept in [`test_billing_catalog_preview.py`](tests/integration/test_billing_catalog_preview.py).
- **Operator instructions:** [`infrastructure/README.md`](infrastructure/README.md) prod map lists **`StreamMyCourse-Dsql-prod`** (no prod RDS/RdsQuery stacks); empty `.cursor/skills/query-rds/` removed.
- **Pipeline:** CI [**43554866199**](https://github.com/Ahmed-Wesam/StreamMyCourse/actions/runs/43554866199), Deploy [**43555050367**](https://github.com/Ahmed-Wesam/StreamMyCourse/actions/runs/43555050367) on **`f3027b3`** (includes **`06c0e32`** cleanup + Gitleaks install pin). First CI run failed on flaky `api.github.com` Gitleaks **403** only.
- **Catalog confirmation:** After green Deploy, public `GET …/prod/courses` returned **0** rows; admin SQL had **no** `integration-test-%` courses. One-time operator delete was **idempotent** (nothing to remove). No product catalog titles were present on the public list.

## 2026-11-14 — DSQL-9: Decommission RDS, VPC, and preview API (shipped)

- **Stacks removed (operator + Deploy):** `StreamMyCourse-Rds-prod` (**no final RDS snapshot** — pre-launch), RDS VPC/endpoints, `StreamMyCourse-RdsQuery-prod`, and preview **`StreamMyCourse-Api-dsql`**. **`StreamMyCourse-Dsql-prod`** retained (`DeletionProtectionEnabled`).
- **Repo / pipeline:** RDS templates, `DB_*` bootstrap, `deploy-rds-*` / `apply-schema-prod` / `verify-prod-rds`, and **`verify-rds-reusable.yml`** removed; catalog **`DSQL_ENDPOINT`** only; **`test_persistence_smoke.py`** replaces `test_rds_path.py`; GitHub **`COGNITO_VERIFY_*`** (legacy `COGNITO_RDS_VERIFY_*` retired). Catalog Lambda **timeout 20 s**.
- **Gates:** Post–DSQL-8 Deploy [**43527043869**](https://github.com/Ahmed-Wesam/StreamMyCourse/actions/runs/43527043869) (`ab04c21`) — **214 passed** integration, 37 skipped, `dsql_orphan_audit` **0 findings**. Infrastructure/docs commits on **`main`** include **`525966f`** (RDS path decommission), **`e6af8b7`** (payments stack DSQL resolve), **`409b592`** (CI verify script execute bit).
- **Docs (P5):** `design.md`, `roadmap.md`, `AGENTS.md`, `module-map.md`, ADR-0016 **Accepted** — prod has no RDS/VPC.

## 2026-11-13 — DSQL-8: Prod cutover to Aurora DSQL (shipped)

- **Prod persistence:** `StreamMyCourse-Catalog-prod`, `StreamMyCourse-Auth-prod-UserProfileSync`, and `StreamMyCourse-BillingFulfillment-prod` use `DSQL_ENDPOINT` `cfuhjrrzy65ngud25rdqqso5t4.dsql.eu-west-1.on.aws` and have **no VPC** (`DB_HOST` unset). [`scripts/deploy-backend.sh`](scripts/deploy-backend.sh) passes `DsqlEndpoint` and an empty `RdsStackName` when the DSQL stack exists. The RDS instance, VPC, preview stack `StreamMyCourse-Api-dsql`, and frozen RDS migrations stay until **DSQL-9**.
- **Sync connection:** Pre Token Generation reuses the open DSQL connection (`conn.close()` before the trigger returned was the failure on the first cutover Deploy). Measured REPORT sample **2763 ms** (bar 5000 ms).
- **Integrity gate:** [`tests/integration/test_integrity_cascades.py`](tests/integration/test_integrity_cascades.py) on prod — student delete leaves the course, course delete is clean, a purchase row returns **409** `conflict`. Deploy [**43527043869**](https://github.com/Ahmed-Wesam/StreamMyCourse/actions/runs/43527043869) (`ab04c21`): **214 passed**, 37 skipped, `dsql_orphan_audit` **0 findings**. `test_student_single_session.py` passed on prod DSQL.
- **Completed in DSQL-9 (2026-11-14):** see entry above — preview/RDS/VPC deleted, CI and bootstrap DSQL-only.

## 2026-11-13 — DSQL-7: Assignments, certificates, research team (shipped)

- **Assignments (7a):** `assignments/rds_repo.py` — `run_transaction` for criteria replace (`FOR UPDATE`), grade txn, draft `ON CONFLICT DO NOTHING`; batched deletes at course/module registry order **400**; user delete step **`assignment_certificate_research_rows`** at order **400** (`delete_assignment_children_for_user` + user certificates + bundle certs + research applications); `delete-user.py` enqueues submission S3 keys before DSQL delete.
- **Certificates (7b):** idempotent `INSERT … ON CONFLICT (user_sub, course_id) DO NOTHING`; expression indexes `certificates_credential_id_upper` (`0001`) + `bundle_certificates_credential_id_upper` ([`0004_bundle_credential_upper.sql`](infrastructure/database/dsql/0004_bundle_credential_upper.sql)); course delete removes certificates at order **400**.
- **Research team (7c):** `research_areas` as **JSONB** (`areas_as_jsonb` transitional branch until DSQL-9); apply/review integration on preview; deletion with user step **400**.
- **Known limit:** criteria replace on assignments with very large graded cohorts can hit Aurora DSQL’s **3,000-row** transaction cap (cascaded score deletes); documented in [`design.md`](design.md) RS-13 — no runtime guard in this workstream.
- **Gates:** Preview **22/22** (7a **15**, 7b **+5**, 7c **+2**); prod suite **211 passed**, 37 skipped; `schema_migrations` **0004** + both `upper(credential_id)` indexes verified; `dsql_orphan_audit` **0 findings**; CI [**43504796338**](https://github.com/Ahmed-Wesam/StreamMyCourse/actions/runs/43504796338); Deploy [**43505203895**](https://github.com/Ahmed-Wesam/StreamMyCourse/actions/runs/43505203895) on **`f2a0af2`**.
- **DSQL-8 handoff:** transitional branches **`tags_as_jsonb`** and **`areas_as_jsonb`** removed at DSQL-9; registry orders **100** / **200** / **300** / **400** / **900** / **1000**; fulfillment still **`DB_HOST`** (RDS); preview has no payments edge; Cognito sync still writes RDS until cutover.

## 2026-11-13 — DSQL-6: Question banks (OCC, 1,499 cap, batched deletes)

- **OCC / shared SQL:** `question_banks/rds_repo.py` — publish, insert, start (`ON CONFLICT (module_quiz_id, user_sub) DO NOTHING`), retake/redraw, and submit (`FOR UPDATE` attempt) inside **`run_transaction`**; same statements on **RDS 16** and **DSQL** preview (no `if dsql` branch).
- **Cap (D1):** **`MAX_QUESTIONS_PER_BANK = 1499`** (`question_bank_question_limit` **400**); keeps retake redraw under DSQL **3,000** row transaction limit (`2N+1 ≤ 2999`).
- **Deletion registry order 300:** [`services/question_banks/deletion.py`](infrastructure/lambda/catalog/services/question_banks/deletion.py) — course scope removes student rows then `module_quizzes` → `questions` → `question_banks`; module scope removes student rows only (bank stays). User delete step **`quiz_student_rows`** at **300**. No bank **DELETE** HTTP route (RESTRICT unchanged).
- **Spike (D8):** removed unused **`FOR UPDATE`** probe from [`scripts/dsql_compat_spike.py`](scripts/dsql_compat_spike.py); D7 probe [`test_dsql_question_bank_sql.py`](tests/integration/test_dsql_question_bank_sql.py) (`DISTINCT ON`, `ANY(uuid[])`).
- **Frontend:** [`apiUserMessages.ts`](frontend/src/lib/apiUserMessages.ts) surfaces API text for `question_bank_question_limit`.
- **Gates:** Preview E2E **72 passed**, 2 skipped (plan gate incl. concurrency); prod suite **203 passed**, 32 skipped; `dsql_orphan_audit` **0 findings**; CI [**43467451922**](https://github.com/Ahmed-Wesam/StreamMyCourse/actions/runs/43467451922), Deploy [**43467792734**](https://github.com/Ahmed-Wesam/StreamMyCourse/actions/runs/43467792734) green. Commits **`b1d307b`**, **`7f4a5d7`** (+ docs).
- **DSQL-7..8 handoff:** certificates still separate; prod catalog on RDS until cutover. Course delete **300** = quiz tables; user delete **300** = quiz student rows; module delete does not drop banks. Do not re-add `FOR UPDATE` to deploy spike.

## 2026-11-13 — DSQL-7a assignments (shipped)

- **Assignments on DSQL:** `run_transaction` for criteria replace (`FOR UPDATE`), grade txn (submission lock + `graded`), draft `ON CONFLICT`, single-statement writes; batched deletes at course/module/user order **400**; `delete-user.py` enqueues submission S3 keys.
- **Gate:** preview `test_dsql_assignment_sql.py` + `test_assignments.py` + catalog/user deletion extensions; prod Deploy integration green after test fixes (`2834a6b`, `1a3ff1c`, `bd9be72`); `dsql_orphan_audit` 0 findings.
- **Prod catalog:** still RDS PostgreSQL 16; same SQL on both engines until DSQL-8.
- **Known limit (operator Q&A):** criteria replace on heavily graded assignments can cascade >3,000 score rows — documented in follow-up docs pass.

## 2026-11-13 — DSQL-5: Commerce (purchases, preview billing routes, fulfillment OCC)

- **Reservation (D4):** `reserve_pending_checkout` runs in one `run_transaction` with **`SELECT … FROM users FOR UPDATE`** before stale pending delete / paid re-check / single pending insert — shared SQL on **RDS 16** and **DSQL** (no new DDL). Interval probe **D6 compatible** (no `make_interval` fallback).
- **Fulfillment (D7):** `billing_fulfillment/fulfillment_repo.py` — user-row lock when `user_sub` set, `process_event_in_transaction` inside `run_transaction`; `build_connection_factory` rejects both `DSQL_ENDPOINT` and `DB_HOST`; deploy copies catalog **`db_tx.py`** into fulfillment zip. **Prod payments stack still RDS-only** until DSQL-8.
- **User delete (D1):** `purchases` batched delete at registry order **200** (`delete_purchases_for_user`; webhook rows retained).
- **Preview API (D8):** Catalog billing **GET/PATCH** methods unconditional in [`api-stack.yaml`](infrastructure/templates/api-stack.yaml) (`CatalogApiDeploymentV47`); checkout-session / HyperPay webhook stay edge-gated. **`apigw_routing_path`** restores `/billing` prefix for nested REST child resources.
- **Gates:** Preview E2E **15 passed** (`test_dsql_purchase_interval`, billing catalog/checkout/fulfillment, catalog deletion purchase **409**, user delete clears purchases); `dsql_orphan_audit` **0 findings**; prod Deploy integration green (**43459287933**). Commits **`e02626a`**, **`55e70f6`**, **`d7c47ce`**, **`e133d19`**.

## 2026-11-13 — DSQL-4: Learning records (progress, activity, notes)

- **D1 — `enrollments` on DSQL only:** Removed unwired `services/enrollment/` adapter; **`POST /courses/{id}/enroll`** still returns **403** `purchase_required` (no row writes). DSQL migration [`0003_drop_enrollments.sql`](infrastructure/database/dsql/0003_drop_enrollments.sql) drops `app.enrollments`; **prod RDS** keeps the table until **DSQL-9**. Access remains purchase-based ([`CourseAccessService`](infrastructure/lambda/catalog/services/purchases/service.py)).
- **Learning adapters:** `lesson_progress`, `learning_activity_days`, `lesson_notes` on shared RDS/DSQL SQL paths; progress **`completed_at`** via atomic SQL **`CASE`** inside [`run_transaction`](infrastructure/lambda/catalog/services/common/db_tx.py) (OCC retry).
- **D5 — Notes cap:** Per-user note limit enforced with **`SELECT … FROM users FOR UPDATE`** before insert ([`lesson_notes/rds_repo.py`](infrastructure/lambda/catalog/services/lesson_notes/rds_repo.py)).
- **D8 — Schema applier:** [`scripts/apply-dsql-schema.py`](scripts/apply-dsql-schema.py) applies numbered migrations incrementally (no `DROP SCHEMA` after `0001`); **`0003`** records version in `schema_migrations`.
- **Deletion registry order 100:** [`services/progress/deletion.py`](infrastructure/lambda/catalog/services/progress/deletion.py), [`services/lesson_notes/deletion.py`](infrastructure/lambda/catalog/services/lesson_notes/deletion.py), activity-days steps on **user** and **course** deletion registries (batched `LIMIT 1000` deletes).
- **Preview E2E gate:** `INTEGRATION_API_STACK=StreamMyCourse-Api-dsql ./scripts/run-local-integration-tests.sh tests/integration/test_progress.py tests/integration/test_enrollment.py tests/integration/test_lesson_notes.py tests/integration/test_learning_activity.py tests/integration/test_learning_record_deletion.py tests/integration/test_user_deletion.py -q`
- **Gates:** `dsql_orphan_audit` **0 findings**; commits **`89483c2`**, **`d4ad20b`**; Deploy run **43438386528** green.

## 2026-11-13 — VPC Lambda S3 egress (lesson-file complete 504)

- **Root cause:** `LambdaSecurityGroup` in [`rds-stack.yaml`](infrastructure/templates/rds-stack.yaml) allowed HTTPS egress only to `10.0.0.0/16`. S3 **gateway** endpoint traffic uses regional prefix-list-CIDRs (`pl-6da54004` in `eu-west-1`), so `LessonFileStorage.head_object` hung until API Gateway returned **504**.
- **Fix:** `LambdaEgressS3Gateway` (`AWS::EC2::SecurityGroupEgress`) with `DestinationPrefixListId` from `Mappings.RegionPrefixLists` (avoids in-place SG replacement on export `LambdaSecurityGroupId`).
- **Tests:** `tests/unit/test_rds_stack_lambda_sg_s3_egress.py`; restored `complete` in `test_lesson_files.py` / `test_catalog_deletion.py` (removed `complete_lesson_file_with_retry`).
- **Prod SG (post-deploy):** egress `tcp/443 → pl-6da54004` plus existing `10.0.0.0/16` rules. **No DynamoDB client** in VPC catalog Lambda today — DDB prefix egress not added.
- **Gates:** CI **43428702369**, Deploy **43429059866** green; prod integration **5 passed** (2 skipped), preview **7 passed** on targeted slice.

## 2026-11-13 — DSQL-3: Course catalog core (registry delete, OCC, preview gate)

- **Course deletion:** `services/course_deletion/` — scoped registry (`lesson` \| `module` \| `course`), sync runner, `register_catalog_steps` (batched `lesson_files` / `lessons` / `course_modules` @ **900**, parent `DELETE` @ **1000**). `courses.status='deleting'` tombstone; public reads hide `deleting`; `include_deleting=True` only on `DELETE /courses/{id}` authz. **409** `conflict` when any `purchases` row exists (guard before tombstone).
- **Adapter:** `CourseCatalogRdsRepository` — `run_transaction` / `delete_in_batches` for writes and catalog deletes; two-phase `set_lesson_orders`; `get_course(..., include_deleting=False)` default.
- **Schema:** [`0002_lesson_video_key_index.sql`](infrastructure/database/dsql/0002_lesson_video_key_index.sql) (async partial index on `lessons.video_key`).
- **Tests:** unit (`test_course_deletion_registry`, `test_rds_repo_dsql`, `test_dsql_delete`); integration `test_lesson_files.py`, `test_catalog_deletion.py` (purchase **409** on preview; **complete**+S3 HEAD on prod fixed via Lambda SG S3 prefix egress — see entry above).
- **Gates:** CI/Deploy green **`c4e82de`**; prod integration **193 passed**, 21 skipped; preview catalog slice **23 passed** (full plan gate **73 passed**, 3 billing-dependent failures on preview—payments edge absent); `dsql_orphan_audit` **0 findings**; purchase-block preview test **1 passed**.
- **DSQL-4..7 handoff:** register steps at **100** / **300** / **400** on same registry; use `delete_in_batches`; never delete `purchases` from course delete. **DSQL-9:** keep `0002` with schema (no catalog SQL branch to delete).

## 2026-11-13 — DSQL-2: Identity adapter, rate-limit OCC, user-deletion skeleton

- **Users adapter:** `UserProfileRdsRepository` JSONB tag codec when the catalog runs on DSQL (`tags_as_jsonb` from bootstrap); profile writes and `delete_user_row` use `run_transaction` (SQLSTATE `40001` retry). Prod RDS path unchanged (`TEXT[]`, no `::jsonb`).
- **Rate limit:** `RateLimitRdsRepository.consume` wrapped in `run_transaction`; cluster probe **`SELECT make_interval(secs => 60)`** succeeded (2026-11-13, admin IAM).
- **Sync packaging:** Cognito profile sync `build_connection_factory` raises if both `DSQL_ENDPOINT` and `DB_HOST` are set; deploy packages `cognito_user_profile_sync/requirements.txt` (includes DSQL connector).
- **User deletion:** `services/user_deletion/` registry + **`scripts/delete-user.py`** (`--execute`, DSQL admin only, Cognito disable/delete on operator host). Step **`users`** order **1000**; **`purchases`** at **200** (DSQL-5); **`quiz_student_rows`** at **300** (DSQL-6). **`rate_limit_counters` not deleted** (shared buckets).
- **Tests / gates:** Preview HTTPS **8 passed** (`test_native_signup_profile`, `test_auth_gateway`, `test_users_me_preferences`, `test_rate_limit_contact`, `test_user_deletion` with `INTEGRATION_API_STACK=StreamMyCourse-Api-dsql`); prod suite **188 passed**, 19 skipped; `dsql_orphan_audit` **0 findings**. Commits through **`dbbf8a0`**.
- **DSQL-8 handoff:** wrap Cognito sync profile writes in `run_transaction` when sync gets `DSQL_ENDPOINT` (include `db_tx.py` in zip). **DSQL-9:** remove `tags_as_jsonb` / RDS branch once prod is DSQL-only.

## 2026-11-13 — DSQL-1: Aurora DSQL foundation (cluster, schema, preview API)

- **Infrastructure:** [`dsql-stack.yaml`](infrastructure/templates/dsql-stack.yaml) → **`StreamMyCourse-Dsql-prod`** (`cfuhjrrzy65ngud25rdqqso5t4`, endpoint `cfuhjrrzy65ngud25rdqqso5t4.dsql.eu-west-1.on.aws`); GitHub deploy role extended (`dsql:*`, cluster policy + VPC endpoint read per CI learnings). Preview **`StreamMyCourse-Api-dsql`** (HTTPS `r420heimp2.execute-api.eu-west-1.amazonaws.com/prod`) — **no VPC**, **`DSQL_ENDPOINT`**; prod **`StreamMyCourse-Api-prod`** unchanged (RDS).
- **Schema / tooling:** [`infrastructure/database/dsql/0001_schema.sql`](infrastructure/database/dsql/0001_schema.sql), [`scripts/apply-dsql-schema.py`](scripts/apply-dsql-schema.py), [`scripts/dsql_compat_spike.py`](scripts/dsql_compat_spike.py) (Deploy **43393019885** critical pass), [`scripts/dsql_orphan_audit.py`](scripts/dsql_orphan_audit.py) + [`dsql_fk_pairs.py`](scripts/dsql_fk_pairs.py).
- **Lambda:** [`dsql_connect.py`](infrastructure/lambda/catalog/dsql_connect.py), [`services/common/db_tx.py`](infrastructure/lambda/catalog/services/common/db_tx.py) (OCC + batched delete); `bootstrap.py` / `config.py` dependency-gated DSQL path; connector pin `aurora-dsql-python-connector==0.2.7` in catalog requirements.
- **CI/CD:** [`.github/workflows/deploy-backend.yml`](.github/workflows/deploy-backend.yml) DSQL lane (`deploy-dsql-prod`, spike, apply schema, `deploy-api-dsql`); [`deploy-backend.sh`](scripts/deploy-backend.sh) `DSQL_PREVIEW=1`; runners honor **`INTEGRATION_API_STACK`**.
- **Tests / gates:** DSQL unit suite (`tests/unit/test_dsql_*`, `test_db_tx.py`, stack contracts); preview gate **14 passed** (`test_bootstrap_edges.py` + `test_dsql_foundation.py` with `INTEGRATION_API_STACK=StreamMyCourse-Api-dsql`); prod suite **187 passed**, 17 skipped; orphan audit **0 findings**.
- **Docs:** ADR-0016 **D3** grant wording; [`module-map.md`](plans/architecture/module-map.md) DSQL surfaces; `design.md` §10 DSQL foundation bullets.
- **DSQL-2+ handoff:** add DDL under `infrastructure/database/dsql/` (numbered migrations); preview tests via `INTEGRATION_API_STACK=StreamMyCourse-Api-dsql`; admin SQL via [`tests/integration/helpers/dsql_audit.py`](tests/integration/helpers/dsql_audit.py); runtime OCC via `db_tx.run_transaction`.

## 2026-11-12 — DSQL-0: Aurora DSQL decision, cost cleanups, legacy deletes

- **ADR-0016** ([`adr-0016-rds-postgresql-to-aurora-dsql.md`](plans/architecture/adr-0016-rds-postgresql-to-aurora-dsql.md), **Proposed**): chosen next store is **Aurora DSQL**; **RDS PostgreSQL stays production until DSQL-8**. ADR-0008 marked **Superseded by ADR-0016**; ADR-0010/0012/0013 carry amendment notes.
- **Migrations frozen:** `infrastructure/database/migrations/` allowlist enforced by [`scripts/check_migrations_frozen.py`](scripts/check_migrations_frozen.py) in [`.github/workflows/ci.yml`](.github/workflows/ci.yml) (24 files; new DDL waits for DSQL-1 `infrastructure/database/dsql/`).
- **RDS stack** ([`rds-stack.yaml`](infrastructure/templates/rds-stack.yaml)): removed CloudWatch **Logs** interface endpoint `vpce-0d64f2a56085a2992`; **BackupRetentionPeriod 1** (operator override); Secrets Manager, SQS, S3, DynamoDB endpoints unchanged. Deploy: [`.github/workflows/deploy-backend.yml`](.github/workflows/deploy-backend.yml) `deploy-rds-prod` on `StreamMyCourse-Rds-prod` (CI+Deploy green for `b8ceabb`).
- **Verification:** prod HTTPS integration **187 passed**, 12 skipped; log gate **START RequestId** on catalog, `UserProfileSync`, and billing fulfillment after suite start (2026-11-13T03:33:15Z).
- **Operator deletes (post gate):** DynamoDB tables `CourseHoster-Submissions`, `StreamMyCourse-Catalog-{dev,integ,prod}`; manual RDS snapshots `streammycourse-rds-prod-snapshot-dbinstance-kxjvqox0uji6`, `streammycourse-rds-dev-snapshot-dbinstance-ngw19gk7vi2y`. August snapshot ids are **not** valid `restore-prod.sh` targets anymore.
- **DSQL-1 handoff:** add DSQL schema dir + preview API stack; sync GitHub deploy role for `dsql:*` before first DSQL-1 push (not touched in DSQL-0).

## 2026-10-15 — HyperPay merchantTransactionId is the purchase UUID

- Live acquirer rejects the previous `v2|env|user|...` cart string: `|` is not allowed, and the value is longer than **41** characters. Checkout now sends the purchase UUID (`[A-Za-z0-9_-]`, 36 characters) as `merchantTransactionId` and `customParameters[SHOPPER_cart]`.
- Webhooks still accept a legacy `v2|...` id. A purchase UUID is fulfilled by locking `purchases` on id + environment; `user_sub` comes from that row.
- Tests: [`test_metadata_contract.py`](tests/unit/billing/test_metadata_contract.py), [`test_checkout_session_hyperpay_post.py`](tests/unit/billing/test_checkout_session_hyperpay_post.py), [`test_hyperpay_webhook.py`](tests/unit/billing/test_hyperpay_webhook.py), [`test_fulfillment_purchase.py`](tests/unit/billing/test_fulfillment_purchase.py).

## 2026-10-14 — Certificate PDF layout (baseline probe + semantic tags)

- **Text baseline** — [`certificatePdf.ts`](frontend/src/pages/certificates/certificatePdf.ts) injects a short-lived document style so html2canvas’s 1×1 font-metrics `img` stays `display: inline`. With Tailwind preflight’s `img { display: block }`, the probe dropped to the next line and rasterized text (name, sidebar numbers, footer) painted about one line too low.
- **DOM** — Course and bundle printable documents use `div` instead of `header` / `footer` / `aside` so global site CSS (e.g. `footer { background: #fff; … }`) does not add white bands behind the signature, seal, and QR on download.
- **Bundle CSS** — Sidebar path labels stay centered like the shared HTML; only course rows are left-aligned. Student name clipping removed to match the prototype.

## 2026-10-14 — Certificate PDF matches the shared HTML footer

- **Capture** — [`certificatePdf.ts`](frontend/src/pages/certificates/certificatePdf.ts) rasterizes the 1123×794 article in a fixed host at the viewport origin. A host at `left: -10000px` made html2canvas paint white footer blocks and drop the seal. Page size is landscape px `[1123, 794]`, not stretched A4.
- **Footer** — Course and bundle PDFs use the HTML signature (**Dr. Bahaa Aburayya, MD** / **Founder & Course Instructor**), an HTML `<img>` for the seal mark (SVG `<image href>` webp did not paint), and a QR (`qrcode`) for `https://researchspectrum.org/verify/{credentialId}` instead of a wrapped URL. Stored instructor snapshot and public verify copy are unchanged.
- **Wash** — The cream/blue page wash is [`certificate-wash.png`](frontend/src/pages/certificates/certificate-wash.png) / [`bundle-certificate-wash.png`](frontend/src/pages/certificates/bundle-certificate-wash.png). html2canvas turned the CSS `radial-gradient` into opaque white clouds on the left and right of the PDF.

## 2026-10-14 — RS-12 certificate redesign + bundle mastery credential

- **UI** — Student [`CertificatesPage.tsx`](frontend/src/pages/CertificatesPage.tsx) and public verify use redesigned certificate layouts ([`CertificateDocument`](frontend/src/pages/certificates/CertificateDocument.tsx), [`BundleCertificateDocument`](frontend/src/pages/certificates/BundleCertificateDocument.tsx)); PDF export via **html2canvas** + **jspdf** in [`certificatePdf.ts`](frontend/src/pages/certificates/certificatePdf.ts) (lazy chunk). Self-hosted display fonts (`@fontsource/playfair-display`, `great-vibes`, `cormorant-garamond`) in certificate CSS; **knip** ignores those deps (CSS `@import`).
- **Bundle credential** — Migration [`025_bundle_certificates.sql`](infrastructure/database/migrations/025_bundle_certificates.sql): one **Research Mastery Bundle** row per user when all four pathway **course** certificates are valid on distinct courses; `GET /me/certificates` returns `kind: bundle`; public verify resolves `bundle_certificates`. Credential ID format unchanged (`RS-{6 hex}-{year}-{10 hex}` with code `B00001` for bundle). Revoking a pathway course certificate revokes the student’s bundle row ([`services/certificates/service.py`](infrastructure/lambda/catalog/services/certificates/service.py)).
- **Tests** — Python: [`tests/unit/services/certificates/`](tests/unit/services/certificates/), [`tests/unit/catalog/test_migration_025_bundle_certificates.py`](tests/unit/catalog/test_migration_025_bundle_certificates.py); frontend Vitest for certificates page, PDF helpers, and API mapping.

## 2026-10-12 — WS4: billing UI restored (payment rebuild)

- **Student checkout** — Restored [`CheckoutPage.tsx`](frontend/src/pages/CheckoutPage.tsx) + HyperPay COPYandPAY [`HyperPayWidget.tsx`](frontend/src/components/billing/HyperPayWidget.tsx) (no `wpwlOptions.paymentTarget`); billing address on-site; **`POST /billing/checkout-session`** only; pending context in [`checkoutPendingPurchase.ts`](frontend/src/lib/checkoutPendingPurchase.ts).
- **Result page** — [`BillingResultPage.tsx`](frontend/src/pages/BillingResultPage.tsx) polls **`POST /billing/checkout-status`** with **`purchaseId`** only (megaplan copy); legacy **`/billing/success`** / **`/billing/cancel`** → result via [`BillingLegacyRedirect.tsx`](frontend/src/pages/BillingLegacyRedirect.tsx); routes in [`student-app/App.tsx`](frontend/src/student-app/App.tsx).
- **API client** — [`getCheckoutStatus`](frontend/src/lib/api/billing.ts), [`setBundlePrice`](frontend/src/lib/api/pricing.ts); copy in [`purchaseCopy.ts`](frontend/src/lib/purchaseCopy.ts).
- **Teacher / account** — [`TeacherPaymentSetup.tsx`](frontend/src/pages/TeacherPaymentSetup.tsx) bundle JOD price; [`AccountPurchasesPage.tsx`](frontend/src/pages/account/AccountPurchasesPage.tsx) lists **paid** rows only; 503 billing-off → empty state.
- **Tests** — Vitest: checkout, billing return, widget, API, teacher pricing, purchases (917 frontend tests green).
- **Prod card E2E** — Operator after **Deploy** student SPA: test Visa on `https://researchspectrum.org/billing/result` per [`infrastructure/docs/billing-ops-runbook.md`](infrastructure/docs/billing-ops-runbook.md).

## 2026-10-12 — WS3: HyperPay webhook + payments stack (payment rebuild)

- **Billing edge** — **`POST /webhooks/payments/hyperpay`**: AES-GCM decrypt, `parse_hyperpay_webhook` → **`purchase.paid|failed|revoked`** domain events, durable **SQS** enqueue before **200** ([`handler.py`](infrastructure/lambda/billing_edge/handler.py), [`billing_sqs/enqueue.py`](infrastructure/lambda/billing_edge/billing_sqs/enqueue.py)). Activation probe (no IV/tag) → **200** without enqueue. **`POST /billing/checkout-status`** unchanged (catalog RDS only; no OPPWA poll).
- **Fulfillment** — VPC **`billing_fulfillment`** worker consumes SQS; idempotent **`payment_webhook_events`** + **`UPDATE purchases`** to **`paid`/`failed`** ([`fulfillment_repo.py`](infrastructure/lambda/billing_fulfillment/fulfillment_repo.py)).
- **IaC / deploy** — Restored [`payments-stack.yaml`](infrastructure/templates/payments-stack.yaml), [`deploy-payments.sh`](scripts/deploy-payments.sh), [`ensure-hyperpay-secret.sh`](scripts/ensure-hyperpay-secret.sh); [`deploy-backend.sh`](scripts/deploy-backend.sh) deploys payments **before** API and passes **`BillingEdgeLambdaArn`** (removed post-deploy payments stack/secret deletion). Deploy workflow: Ensure HyperPay secret + env ([`deploy-backend.yml`](.github/workflows/deploy-backend.yml)).
- **Tests / CI** — [`tests/unit/billing/`](tests/unit/billing/) (64 tests); stack contract [`test_payments_stack_ws3.py`](tests/unit/billing/test_payments_stack_ws3.py); [`ci.yml`](.github/workflows/ci.yml) compiles billing lambdas + `cfn-lint` payments stack.
- **Prod (post-merge deploy)** — Operator: GitHub **`prod`** secrets **`HYPERPAY_*`**; HyperPay portal webhook URL + encryption key; **`scripts/verify-hyperpay-webhook-prod.py`** / portal **Click to Test** → CloudWatch (not **404**). Card E2E remains **WS4**.

## 2026-10-12 — WS2: checkout-session + checkout-status (payment rebuild)

- **Catalog** — **`PurchaseCheckoutService.get_purchase_status`** reads the user’s purchase row in RDS via **`get_purchase_status_for_user`** ([`services/purchases/checkout_service.py`](infrastructure/lambda/catalog/services/purchases/checkout_service.py), [`repo.py`](infrastructure/lambda/catalog/services/purchases/repo.py)); internal invoke **`billing.checkout_status`** requires **`purchaseId`** ([`internal_checkout.py`](infrastructure/lambda/catalog/services/purchases/internal_checkout.py), [`index.py`](infrastructure/lambda/catalog/index.py)).
- **Billing edge restored (repo)** — **`POST /billing/checkout-session`** and **`POST /billing/checkout-status`** on [`infrastructure/lambda/billing_edge/handler.py`](infrastructure/lambda/billing_edge/handler.py); status path invokes catalog with **`purchaseId` only** (no **`amountMinor`** / **`currency`** on the slim WS2 path). **No OPPWA `GET /payment` poll** on checkout-status ([`test_checkout_status_catalog_only.py`](tests/unit/billing/test_checkout_status_catalog_only.py)).
- **HyperPay checkout create** — **`HyperPayAdapter`** does **not** send **`shopperResultUrl`** on **`POST /v1/checkouts`**; checkout-session response still returns **`shopperResultUrl`** for the COPYandPAY widget ([`hyperpay_adapter.py`](infrastructure/lambda/billing_edge/providers/hyperpay_adapter.py), [`test_checkout_session_hyperpay_post.py`](tests/unit/billing/test_checkout_session_hyperpay_post.py)).
- **Webhook stub (WS3)** — **`POST /webhooks/payments/hyperpay`** on billing edge returns **404** `not_found` until fulfillment/SQS wiring ships in WS3.
- **Prod API** — Billing routes remain **off** on deployed prod: [`api-stack.yaml`](infrastructure/templates/api-stack.yaml) **`HasBillingEdgeLambdaArn`** gates **`/billing/*`** and webhook resources; [`scripts/deploy-backend.sh`](scripts/deploy-backend.sh) passes **`BillingEdgeLambdaArn=`** until WS3 redeploys **`StreamMyCourse-Payments-{env}`** and wires the edge ARN ([`AGENTS.md`](AGENTS.md)).
- **Tests** — Catalog status: [`tests/unit/catalog/test_purchases_checkout.py`](tests/unit/catalog/test_purchases_checkout.py) (`TestPurchaseStatusRead`, internal handler).

## 2026-10-11 — WS1: purchase paywall restored in catalog (payment rebuild)

- **`CourseAccessService.has_course_access`** again requires a **`paid`** course or bundle row (or owner/admin) for published content; removed the temporary `return True` gap left when checkout was torn down ([`services/purchases/service.py`](infrastructure/lambda/catalog/services/purchases/service.py)).
- Unit tests: [`tests/unit/catalog/test_purchase_access_service.py`](tests/unit/catalog/test_purchase_access_service.py). Integration: [`test_non_owner_gets_purchase_required_on_playback`](tests/integration/test_playback_auth.py) expects **`purchase_required`** on playback without a purchase.
- Megaplan **Zero customers (pre-launch)** documents prod data/migration freedom; checkout/webhook routes remain WS2/WS3. Rebuild operator notes stay in local `plans/payment-rebuild*.md` (not committed).

## 2026-10-11 — Payments removed from the product and from prod

- HyperPay checkout, the billing edge, the fulfillment worker, and the payments stack are gone. Deploy passes an empty billing edge ARN so the API drops those routes, then deletes `StreamMyCourse-Payments-{env}` and the HyperPay secret.
- **Superseded in catalog code by WS1 paywall restore above** once that Lambda revision is deployed; students cannot self-serve unlock until WS2/WS3 restore checkout + webhook.

## 2026-10-11 — Catalog accepts the checkout status check

- After the bank check, the result page asks the catalog whether the pending purchase is still valid. That request was rejected as an unknown internal event, so the page showed “Billing is not configured.”
- The catalog now routes `billing.checkout_status` to the same billing handler as checkout creation.

## 2026-10-11 — HyperPay checkout: send the return URL only from the card form

- Pay failed because checkout creation and the card form both sent `shopperResultUrl`. HyperPay answered `shopperResultUrl was already set and cannot be overwritten`, then reported no payment.
- Billing edge no longer sends `shopperResultUrl` on `POST /v1/checkouts`. The student page still receives it and the card form sends it once on Pay.

## 2026-10-11 — HyperPay widget: stop forcing paymentTarget _top

- Student checkout no longer sets `wpwlOptions.paymentTarget` to `_top` ([`HyperPayWidget.tsx`](frontend/src/components/billing/HyperPayWidget.tsx)). Browser recordings showed Pay jumping straight to `/billing/result` with no bank-check page and no payment at HyperPay.
- HyperPay’s default still sends the shopper to `shopperResultUrl` after the card step. The bank-check page can use the widget’s own target.

## 2026-10-11 — HyperPay webhook active; strict validation restored

- HyperPay confirmed webhook **Active** after **Click to Test** (**200**); prod log showed decrypt + `webhook_no_domain_events` (activation payload, no enqueue).
- Removed pre-launch fail-open and **`hyperpay_webhook_debug`** full-body logging; decrypt failure → **401**, parse/env errors → **400**, missing secret → **503**. Kept **`encryptedBody`** JSON wrapper support.
- Ops probe: [`scripts/verify-hyperpay-webhook-prod.py`](scripts/verify-hyperpay-webhook-prod.py).

## 2026-10-08 — HyperPay webhook: JSON wrapper + pre-launch fail-open (superseded 2026-10-11)

- Billing edge decrypts **`encryptedBody`** JSON wrapper or raw hex ([`extract_hyperpay_webhook_ciphertext_hex`](infrastructure/lambda/billing_edge/providers/hyperpay_adapter.py)) per [HyperPay webhooks](https://hyperpay.docs.oppwa.com/tutorials/webhooks).
- Fail-open **200** on decrypt errors was temporary for portal activation only.

---

## 2026-10-06 — HyperPay webhook activation + drop checkout-status poll

- Billing edge **`POST /webhooks/payments/hyperpay`**: missing **`X-Initialization-Vector`** / **`X-Authentication-Tag`** → **200** (HyperPay activation probe; no enqueue). Encrypted notifications unchanged → SQS fulfillment.
- Removed **`POST /billing/checkout-status`** from billing edge; **`/billing/result`** waits on **`GET /billing/purchases`** until webhook fulfillment marks **`paid`**.
- Ops: set **`webhook_secret`** in **`streammycourse/hyperpay/prod`** to match HyperPay portal before Zaid re-activates the webhook.

---

## 2026-10-06 — HyperPay 200.300.404 → failed (not endless pending)

- **`GET /payment`** code **`200.300.404`** (no payment session at OPPWA) is **`failed`** on **`POST /billing/checkout-status`**, not **`pending`**, so shoppers are not stuck on “Processing payment” when the card step never completed.
- Result page stops after max poll attempts with **`billingPaymentIncompleteMessage`** instead of indefinite “Confirming payment”.

---

## 2026-10-07 — HyperPay webhook secret: GitHub prod + deploy wiring

- GitHub Environment **`prod`** secret **`HYPERPAY_WEBHOOK_SECRET`** (HyperPay portal encryption key); **`ensure-hyperpay-secret.sh`** and **`deploy-backend.yml`** sync it to SM **`webhook_secret`** and billing edge **`HYPERPAY_WEBHOOK_SECRET`** on deploy. **`deploy-payments.sh`** fails fast when hyperpay is selected and the webhook key is missing after hydration.

---

## 2026-10-06 — HyperPay eu-test: restore 3DS2_enrolled on checkout POST

- Billing edge **`HyperPayAdapter`** on **`eu-test.oppwa.com`** again sends **`customParameters[3DS2_enrolled]=true`** with **`testMode=EXTERNAL`**, per HyperPay test setup (Research Spectrum / Zaid). Production host unchanged.

---

## 2026-10-06 — HyperPay test checkout: no forced 3DS2_enrolled

- *(Superseded same day)* Earlier change removed **`3DS2_enrolled`** on eu-test; restored after merchant test params required it for COPYandPAY sessions to register at OPPWA.

---

## 2026-10-05 — HyperPay status poll at half the published limit

- Result page calls **`POST /billing/checkout-status`** once a minute (HyperPay allows **2** `GET /payment` reads per checkout per minute) and tells the shopper not to leave. **Browse courses** is not shown on that page.
- Billing edge reuses a still-pending HyperPay status, including **`000.200.000`**, for **60 seconds**.

---

## 2026-10-05 — HyperPay COPYandPAY (JOD) billing integration (Slice 8)

### What landed

- [x] **ADR 0015** — [`plans/architecture/adr-0015-hyperpay-copyandpay-jod.md`](plans/architecture/adr-0015-hyperpay-copyandpay-jod.md); ADR 0013 note for PSP/currency supersession.
- [x] **Docs** — [`design.md`](design.md) commerce (HyperPay, JOD, `/billing/result`), [`roadmap.md`](roadmap.md), [`infrastructure/docs/billing-ops-runbook.md`](infrastructure/docs/billing-ops-runbook.md), [`plans/architecture/module-map.md`](plans/architecture/module-map.md).
- [x] **Integration tests** — [`tests/integration/helpers/billing_access.py`](tests/integration/helpers/billing_access.py), [`tests/integration/test_billing_checkout_e2e.py`](tests/integration/test_billing_checkout_e2e.py), [`tests/integration/README.md`](tests/integration/README.md) (HyperPay webhook path, JOD fils, `checkoutId` in checkout response).
- [x] **Cleanup** — removed unused [`frontend/src/lib/formatUsdMinor.ts`](frontend/src/lib/formatUsdMinor.ts) and [`frontend/src/lib/usdPriceInput.ts`](frontend/src/lib/usdPriceInput.ts).

### Decisions

- Whole **JOD** list prices (**50** / **150** defaults in fils); billing edge stays **no-VPC**; fulfillment authority remains webhook → SQS (browser **`/billing/result`** polls **`checkout-status` only).
- Secrets Manager **`streammycourse/hyperpay/prod`**; test API host **`eu-test.oppwa.com`**.

---

## 2026-10-05 — Student auth UX: sign-in without terms gate; RT apply profile prompt

### What landed

- [x] **Sign-in** — Removed terms/privacy checkboxes from login; Google from login no longer writes `rs_google_oauth_terms_ack`. Register still requires legal checkboxes and uses `beginStudentGoogleSignInFromRegister`.
- [x] **No global profile gate** — Removed `StudentTermsGate` wrapper from the student app; dashboard, checkout, and lessons are not blocked on missing profile timestamps or country/profession.
- [x] **Research Team apply** — [`ApplyResearchTeamPage`](frontend/src/pages/ApplyResearchTeamPage.tsx) redirects to [`/account/profile?complete=research-team`](frontend/src/pages/account/AccountProfilePage.tsx) when saved profile lacks country or profession; profile shows a completion banner with link back to apply.
- [x] **Verify email** — Success navigates to `/dashboard` after register draft PATCH.
- [x] **Docs** — [`design.md`](design.md) RS-6 student sign-in bullet updated.

---

## 2026-10-04 — RS-16 prototype shell, public pages, and prod course seed

Partial port. Course detail, auth pages, signed-in pages, migration 023, and the RS-7 editor removal are not in this change.

### What landed

- [x] **Student shell** — prototype header, footer, and shared CSS (`frontend/src/styles/prototype-base.css`), Plus Jakarta Sans italic, Settings next to Account in the signed-in menu. No notification bell. Teacher chrome is unchanged.
- [x] **Public pages** — Home, About, Research Team, Contact, and the courses catalog follow the prototype markup. Contact keeps the Instagram card, shows WhatsApp as Coming Soon, and has no file attachment. Catalog cards use live `priceAmountMinor`, level, hours, and skills.
- [x] **Comparison** — `scripts/compare-prototype.mjs` (`npm run compare:prototype` from `frontend/`). Screenshots are gitignored.
- [x] **Prod seed** — four published courses at $50, IGCSE Computer Science set back to DRAFT, paid bundle plus a few completed lessons and certificate `RS-16A001-2026-F00DCAFE01` on `ci-student@noreply.local`. Scripts: `scripts/rs16-seed/`. `ALLOW_MUTATING_SQL` was turned back off after the run.

### Not in this change

- Course detail, FAQ, verify, legal, auth, dashboard, account, settings, checkout, lesson, quiz, and assignment page ports.
- Migration 023 (transcript, streak, preferences).

---

## 2026-10-04 — Sign-in card width + npm audit prod-only

### What landed

- [x] **Auth UI** — [`SignIn.tsx`](frontend/src/components/auth/SignIn.tsx) caps the auth card at **420px**, adds page chrome for gate routes (`/dashboard`, etc.), and keeps `/login` embedded via `embedded`. Copy + Create Account link polish in [`loginCopy.ts`](frontend/src/lib/marketing/loginCopy.ts).
- [x] **npm audit CI** — `npm audit fix` cleared production high findings (`undici`, `brace-expansion`). Remaining **braces** high (GHSA-vfj7-8cjw-p6xm) has **no patched release**; CI now uses `npm audit --audit-level=high --omit=dev` so Tailwind 3’s build-time chain does not block merges.

### Docs

- [`design.md`](design.md) §13 / security scanning, [`roadmap.md`](roadmap.md) bridge row 5, [`AGENTS.md`](AGENTS.md), commit/security-scan skills aligned with `--omit=dev`.

---

## 2026-09-29 — RS-15 docs, legal alignment, QA closeout

### Decisions (locked in child plan)

- Prod migrate/deploy for closeout: **remote CI only** (`deploy-backend.yml` on `main`) — not local deploy scripts.
- Restore `plans/architecture/` + `.gitignore` exception for that subtree only; leave `plans/ui-overhaul/` local-only.
- Eng legal alignment only (no counsel letter). Keep “four courses” catalog language; fix false eligibility / Settings / interview claims.
- Next free ADR numbers after restore: **0013** (RS-5 purchases) and **0014** (RS-6 auth + Zoho).

### What landed

- [x] **Architecture restore** — `plans/architecture/` restored and tracked; `.gitignore` exception for that subtree.
- [x] **ADRs** — re-authored [ADR-0011](plans/architecture/adr-0011-video-provider-port-kinescope-cutover.md), [ADR-0012](plans/architecture/adr-0012-api-abuse-protection.md); added [ADR-0013](plans/architecture/adr-0013-one-time-purchases-bundle-entitlements.md) (RS-5), [ADR-0014](plans/architecture/adr-0014-student-google-cognito-srp-zoho-mail.md) (RS-6); refreshed [`module-map.md`](plans/architecture/module-map.md).
- [x] **Marketing / legal TDD** — eligibility and privacy copy aligned (Research Team / FAQ / home / about; privacy contract tests). Catalog “four courses” product language kept.
- [x] **Contract docs** — [`design.md`](design.md), [`roadmap.md`](roadmap.md), mega-plan + [`rs-15-docs-legal-qa.md`](plans/ui-overhaul/rs-15-docs-legal-qa.md).
- [x] **Remote CI Deploy** — commit [`54a53f5`](https://github.com/Ahmed-Wesam/StreamMyCourse/commit/54a53f5fde1fdef5b8bdc461a8cd1bd6c75582c0); [CI](https://github.com/Ahmed-Wesam/StreamMyCourse/actions/runs/36615165198) + [Deploy](https://github.com/Ahmed-Wesam/StreamMyCourse/actions/runs/36615444598) green (schema apply **015–022**, backend, Actions HTTPS integ, verify RDS, SPAs).

### Verification

- [x] Remote CI Deploy applied migrations **015–022** + API **V44** path
- [x] Actions HTTPS integration green (prod bar). Local `./scripts/run-local-integration-tests.sh -q`: **149** passed / **9** failed — failures attributed to local env (CORS origin expectation, Python 3.14/botocore), not Deploy regress
- [x] Local CI-parity: lint **0** errors; knip OK; Vitest **858** passed; `check:bundle` OK; `check_lambda_boundaries.py` OK
- [ ] Light browser a11y sample (checkout / certificates / research-team apply / assignment review) — deferred; no browser in execute session
- [x] Final `/update_docs` + mark RS-15 Done

### Docs

- Child plan: [`plans/ui-overhaul/rs-15-docs-legal-qa.md`](plans/ui-overhaul/rs-15-docs-legal-qa.md); mega-plan RS-15 **Implemented**

---

## 2026-09-29 — RS-14 Research Team application

### Decisions

- Required courses: admin checkbox per course, default off. Only **published** checked courses count. Empty set → nobody can apply.
- Eligibility: **valid** certificate only (revoked does not count). Enforced on **submit** only.
- One open application (`submitted` or `under_review`). Statuses: `submitted`, `under_review`, `accepted`, `rejected`. No interview.
- Reapply only after admin **allow-reapply** on the latest rejected row. **Accepted** is terminal for the student. Admin may correct rejected → `under_review` or `accepted`.
- Review, status, allow-reapply, and the checkbox are **admin only** (`custom:role=admin`). Teacher role **403**. Instructor UI shows controls only for admin.
- Notify applicant via transactional mail `kind: notify` with `bodyText` to the account email. Assignment grade mail adapter fixed from `body` to `bodyText` in the same work.
- Marketing copy for Research Team eligibility updated under RS-15; catalog “four courses” product language kept.

### What landed

- Migration **022** ([`022_research_team.sql`](infrastructure/database/migrations/022_research_team.sql)).
- [`services/research_team/`](infrastructure/lambda/catalog/services/research_team/) plus public `GET /research-team/requirements`, student me/submit, admin review/allow-reapply, course requirement checkbox. API stage **CatalogApiDeploymentV44**.
- Student `/research-team` and `/research-team/apply`, dashboard block, instructor admin review at `/research-team/applications`.

### Verification

- [x] Pytest: `research_team` unit suite + API stack (**99** passed in parent re-run)
- [x] `python scripts/check_lambda_boundaries.py`
- [x] Vitest: full frontend (**841** passed); lint **0** errors; knip exit **0**; `check:bundle` OK (`firstLoadPublic` **78.06 KB**)
- [x] Prod RDS **022** and API **V44** deploy (closed under RS-15 remote Deploy [`36615444598`](https://github.com/Ahmed-Wesam/StreamMyCourse/actions/runs/36615444598))
- [ ] Browser click-path

### Docs

- [`design.md`](design.md) Research Team API + routes; [`roadmap.md`](roadmap.md); child plan [`plans/ui-overhaul/rs-14-research-team-application.md`](plans/ui-overhaul/rs-14-research-team-application.md); mega-plan RS-14 status

---

## 2026-09-28 — RS-12 certificates

### Decisions

- Issue when every visible module quiz is passed and every **published** `countsTowardCertificate` assignment is passed. Lessons do not count. Nothing to pass means no certificate. Draft flags do not block.
- Entitlement is a paid course purchase (any course status) or a paid bundle of a published course. A bundle also keeps an unpublished course when that student already has a quiz attempt or assignment submission. Teacher or admin ownership does not issue. Playback `has_course_access` is not the certificate check.
- Snapshot profile given + family name, course title, and the instructor line **Dr. Bahaa Aburayya**. Later name edits do not change the row.
- Credential ID `RS-{course 6 hex}-{year}-{10 hex}`. Course code is generated once on the course.
- Public verify returns name, course, issue date, and status. Revoked IDs stay public as revoked. Unknown IDs return no name.
- PDF is client-side `jspdf` **4.2.1** (dynamic import). No server PDF, NAT, or VPC endpoint.

### What landed

- Migration **021** (`courses.certificate_code`, `certificates`) in the deploy schema bundles.
- `services/certificates/` plus `GET /me/certificates`, public `GET /certificates/{credentialId}`, teacher list and revoke. API stage **CatalogApiDeploymentV43**.
- Issue hooks after quiz pass, passing assignment grade (student sub), and profile save when both names are set. Dashboard certificate count. Student `/certificates` and public `/verify`. Teacher revoke on course management.

### Verification

- [x] Pytest: eligibility, migration 021, issue service, API stack V43, quiz/grade/profile issuer hooks
- [x] `python scripts/check_lambda_boundaries.py`
- [x] Vitest: certificate views, student pages, auth bootstrap, teacher revoke, dashboard stat
- [ ] Prod RDS **021** and API deploy
- [ ] Browser click-path

### Docs

- [`design.md`](design.md) certificates API; [`roadmap.md`](roadmap.md); child plan [`plans/ui-overhaul/rs-12-certificates.md`](plans/ui-overhaul/rs-12-certificates.md)

---

## 2026-09-28 — RS-13 assignments

### Decisions

- Many assignments per course, each on one module. Locked until earlier modules' visible quizzes are passed.
- Any number may be flagged `countsTowardCertificate`, including none. Certificates themselves stay RS-12.
- Rubric points, default pass **70%**, unlimited resubmit after a fail, grades immutable, no due dates.
- Student files: pdf, csv, xlsx, docx, sav, **100 MiB**. Instructions and rubric narrative: plain text, sanitized rich text, or one picture up to **50 MiB**.
- Grade email uses transactional mail `kind: notify` to `users.email`. Contact mail stays limited to `support@`.

### What landed

- **Migration 020** and `services/assignments/` (controller, service, repo, storage).
- API Gateway **CatalogApiDeploymentV42**, `s3:GetObject` on `*/assignments/*`, course-delete key collection.
- Student assignment page, player Assignments tab, teacher create/review, course-management link.

### Verification

- [x] Pytest: assignments, migration 020, API stack V42, course delete, bootstrap, transactional mail
- [x] `python scripts/check_lambda_boundaries.py`
- [x] Vitest: assignment page, teacher create/review, player tab, API client, course-management link
- [ ] Prod RDS **020** and API deploy
- [ ] Browser click-path (API not deployed)

### Docs

- [`design.md`](design.md) assignments API; [`roadmap.md`](roadmap.md); child plan [`plans/ui-overhaul/rs-13-assignments.md`](plans/ui-overhaul/rs-13-assignments.md)

---

## 2026-09-28 — RS-11 lesson files and student notes

### Decisions

- **Two tabs, one pipeline:** `kind` **resource** (open, PDF inline) vs **download** (attachment); not URL links.
- **Types and limits:** pdf, csv, xlsx, docx, sav; **100 MiB**; **20** files per lesson; presigned PUT signs content length.
- **Notes:** Author-only CRUD; **50** notes per user per lesson; plain text with tag-like markup rejected.

### What landed

- **Migration 019:** `lesson_files`, `lesson_notes`.
- **Backend:** `LessonFileStorage`, file routes on course management controller; `services/lesson_notes/`; bootstrap wiring; API Gateway **CatalogApiDeploymentV41**.
- **Frontend:** Player Resources/Downloads/Notes tabs; instructor lesson file attach on course management.

### Verification

- [x] Pytest (migration, lesson files, lesson notes, api-stack RS-11); boundary check
- [x] Vitest (lesson player + course management lessons panel)
- [ ] Prod RDS **019** + api stack deploy

### Docs

- [`design.md`](design.md) RS-11 API + S3 bullets; [`roadmap.md`](roadmap.md); child plan [`plans/ui-overhaul/rs-11-lesson-files-notes.md`](plans/ui-overhaul/rs-11-lesson-files-notes.md)

---

## 2026-09-28 — RS-10 contact form + transactional email

### Decisions

- **Zoho SMTP, not Amazon SES** — contact and future transactional mail reuse **`streammycourse/zoho-smtp/prod`** (same posture as RS-6 CustomEmailSender).
- **Recipient:** **`support@researchspectrum.org`** only; worker [`ALLOWLIST_TO_ADDRESSES`](infrastructure/lambda/transactional_mail/mail.py) rejects other `to` values.
- **Abuse:** RDS rate limits on **`POST /contact`** — **`contact.ip`** (5 / 10 min per IP), **`contact.global`** (30 / hour); honeypot field **`rs_hp`** (filled → **202** without enqueue).
- **No attachments** — JSON body allowlist excludes upload fields; validation rejects unknown keys.

### What landed

- **API:** [`services/contact/`](infrastructure/lambda/catalog/services/contact/) — public **`POST /contact`** in [`api-stack.yaml`](infrastructure/templates/api-stack.yaml); catalog enqueues via [`send_transactional_mail_job`](infrastructure/lambda/catalog/services/common/sqs_client.py).
- **Worker:** [`infrastructure/lambda/transactional_mail/`](infrastructure/lambda/transactional_mail/) — SQS-triggered Zoho SMTP sender.
- **Infra:** [`transactional-mail-stack.yaml`](infrastructure/templates/transactional-mail-stack.yaml) → **`StreamMyCourse-TransactionalMail-prod`**; deploy [`scripts/deploy-transactional-mail.sh`](scripts/deploy-transactional-mail.sh); wired from [`scripts/deploy-backend.sh`](scripts/deploy-backend.sh).
- **Frontend:** [`ContactPage.tsx`](frontend/src/pages/ContactPage.tsx), [`public-contact.ts`](frontend/src/lib/api/public-contact.ts) — unauthenticated submit, no `Authorization` header.

### Verification

- [x] `python -m pytest tests/unit/services/contact tests/unit/test_transactional_mail_worker.py tests/unit/services/contact/test_rate_limit_policies.py -q`; `python scripts/check_lambda_boundaries.py`
- [x] `frontend/` Vitest — [`ContactPage.dom.test.tsx`](frontend/src/pages/ContactPage.dom.test.tsx)
- [ ] Optional prod smoke: submit `/contact` and confirm **`support@`** delivery after transactional-mail stack deploy

### Docs

- [`design.md`](design.md) public contact + VPC mail path; child plan [`plans/ui-overhaul/rs-10-contact-email.md`](plans/ui-overhaul/rs-10-contact-email.md); mega-plan RS-10 status

---

## 2026-09-28 — Research Spectrum student dashboard (RS-9)

### Decisions

- **`/courses`** stays the public catalog; signed-in hub at **`/dashboard`**; **`/my-course`** → **`/dashboard`**.
- **No aggregate API:** compose **`GET /billing/purchases`**, public catalog, **`GET /users/me`**, and per owned course **`GET …/progress`**, **`GET …/lessons`**, **`GET …/modules`**.
- **Continue / Resume:** shared [`studentDashboard.ts`](frontend/src/lib/studentDashboard.ts) — first incomplete **unlocked** lesson, else earliest unlocked unpassed module quiz; course-detail Start/Resume aligned (not locked-only `getResumeLesson`).
- **Deferred UI:** certificates, Research Team, streak, and recent activity omitted until RS-12 / RS-14.

### What landed

- **Lib:** [`studentDashboard.ts`](frontend/src/lib/studentDashboard.ts) + unit tests
- **Auth:** [`StudentDashboardAuth.tsx`](frontend/src/components/auth/StudentDashboardAuth.tsx); [`auth-bootstrap.ts`](frontend/src/lib/auth-bootstrap.ts) — `/dashboard` bootstraps auth
- **Page:** [`StudentDashboardPage.tsx`](frontend/src/pages/StudentDashboardPage.tsx) + [`student-dashboard/`](frontend/src/pages/student-dashboard/) sections
- **Routes:** lazy **`/dashboard`** in [`App.tsx`](frontend/src/student-app/App.tsx); [`CourseDetailAccessPanel.tsx`](frontend/src/pages/course-detail/CourseDetailAccessPanel.tsx) locked-aware resume

### Verification

- [x] `frontend/` Vitest (dashboard, App routing, course-detail resume cases); `npm run lint`; `npm run check:bundle` — student **`firstLoadWithAuth`** 179.75 KB
- [ ] Optional browser smoke on `/dashboard` before launch

### Docs

- Child plan [`plans/ui-overhaul/rs-9-student-dashboard.md`](plans/ui-overhaul/rs-9-student-dashboard.md); mega-plan RS-9 status; [`design.md`](design.md) §8 student routes

---

## 2026-09-28 — Research Spectrum quiz gating (RS-8)

### Decisions

- **Pass mark:** per module quiz **`passPercent`** (default **70**); **`passed`** when any submitted attempt’s score percent ≥ threshold.
- **Gating:** ordered modules — later content **locked** until every **earlier** module with a visible published quiz is passed; modules without a visible quiz do not gate; **no** per-student instructor override.
- **Enforcement:** **403** `module_locked` on playback, quiz routes, and progress updates; **`locked`** + **`moduleQuiz.passed`** on `GET /courses/{id}/modules`.

### What landed

- **Schema:** migration **018** — `module_quizzes.pass_percent` ([`018_module_quiz_pass_percent.sql`](infrastructure/database/migrations/018_module_quiz_pass_percent.sql))
- **API:** `PATCH /courses/{id}/modules/{mid}/quiz`; `GET …/quiz/attempts`; submit/start/latest_results **`scorePercent` / `passPercent` / `passed`**
- **Frontend:** instructor pass % editor; student pass banner + attempt history on [`ModuleQuizPage.tsx`](frontend/src/pages/ModuleQuizPage.tsx); curriculum lock UX

### Verification

- [x] `python -m pytest tests/unit/services/question_banks tests/unit/services/course_management/test_module_list_quiz_gating.py tests/unit/services/course_management/test_module_lock_playback.py tests/unit/services/progress/test_module_lock_progress.py tests/unit/test_module_lock_adapter.py -q`; `python scripts/check_lambda_boundaries.py`
- [x] `frontend/` Vitest (incl. [`ModuleQuizPage.dom.test.tsx`](frontend/src/pages/ModuleQuizPage.dom.test.tsx)); `npm run build:all` + `npm run check:bundle`
- [ ] Prod RDS migration **018** + API deploy before pass marks and gating apply in prod (pre-launch)

### Docs

- [`design.md`](design.md) §7 quiz routes; [`plans/question-banks-requirements.md`](plans/question-banks-requirements.md) §1.3, §11.3; child plan [`plans/ui-overhaul/rs-8-quiz-gating.md`](plans/ui-overhaul/rs-8-quiz-gating.md); mega-plan RS-8 status

---

## 2026-09-28 — Research Spectrum rich course pages (RS-7)

### Decisions

- **One shared marketing schema** per course (`page_content` JSONB); plain text with tag-shaped markup rejected on write.
- **Estimated hours** are instructor-entered; lesson durations are not summed for catalog pills.
- **No per-course FAQ**; pathway strip is computed from published catalog + Research Team route.

### What landed

- **Schema:** migration **017** — `courses.page_content`
- **Catalog:** validation, list vs detail DTO mapping, optional `page` on `PUT /courses/{id}`
- **Student:** detail sections, pathway, enroll CTA; catalog/home/about card meta
- **Instructor:** `CoursePageContentEditor` on course management

### Verification

- [x] `python -m pytest tests/unit/services/course_management -q` — **370** passed; `python scripts/check_lambda_boundaries.py`
- [x] `frontend/` Vitest **708**; `npm run build:all` + `npm run check:bundle` OK (student `firstLoadWithAuth` 179.71 KB)
- [ ] Prod RDS migration **017** + deploy before Bahaa’s page content persists in prod

### Docs

- [`design.md`](design.md) §7 course list/detail; child plan [`plans/ui-overhaul/rs-7-rich-course-pages.md`](plans/ui-overhaul/rs-7-rich-course-pages.md); mega-plan RS-7 status

---

## 2026-09-27 — Research Spectrum email/password auth (RS-6 verify-and-docs)

### Decisions

- **Students:** Google OAuth **and** native email/password on the **student** app client only; **teachers** stay Google-only.
- **Same email:** PreSignUp **links** Google to existing native users; native sign-up **rejects** duplicate verified email.
- **Profile:** **`PATCH /users/me`** after verify with allowlisted **country** / **profession**; **terms** + **privacy** timestamps gate protected student routes.

### What landed (this slice)

- **Integration:** [`tests/integration/test_native_signup_profile.py`](tests/integration/test_native_signup_profile.py) — disposable Cognito sign-up, PATCH/GET profile, teardown; helpers in [`tests/integration/helpers/cognito_auth.py`](tests/integration/helpers/cognito_auth.py).
- **Docs:** [`design.md`](design.md) auth bullets; [`roadmap.md`](roadmap.md); [`infrastructure/docs/admin-auth-runbook.md`](infrastructure/docs/admin-auth-runbook.md); child plan [`plans/ui-overhaul/rs-6-email-password.md`](plans/ui-overhaul/rs-6-email-password.md); mega-plan RS-6 status in [`plans/ui-overhaul/research-spectrum-mega-plan.md`](plans/ui-overhaul/research-spectrum-mega-plan.md).

### Verification

- [x] `python -m pytest tests/integration/test_native_signup_profile.py --collect-only`
- [ ] Full HTTPS run — `./scripts/run-local-integration-tests.sh tests/integration/test_native_signup_profile.py` after migration **016** + RS-6 auth/API deploy on prod

---

## 2026-09-27 — RS-6 transactional mail via Zoho (CustomEmailSender)

### Decisions

- **No Amazon SES** for Cognito verification/forgot-password mail; use existing **Zoho** domain mail (Route 53 SPF/DKIM already for Zoho).
- **Cognito CustomEmailSender V1_0** + dedicated KMS key; Lambda decrypts codes and sends via **Zoho SMTP** using Secrets Manager **`streammycourse/zoho-smtp/prod`**.

### What landed

- **Lambda:** [`infrastructure/lambda/cognito_custom_email_sender/`](infrastructure/lambda/cognito_custom_email_sender/) (handler, KMS decrypt, SMTP).
- **Auth stack:** [`infrastructure/templates/auth-stack.yaml`](infrastructure/templates/auth-stack.yaml) — removed SES identity/DKIM; **`ShouldDeployCustomEmailSender`** gates PreSignUp + S3 zip + **`ZohoSmtpSecretArn`**.
- **Deploy:** [`scripts/ensure-zoho-smtp-secret.sh`](scripts/ensure-zoho-smtp-secret.sh); [`deploy-backend.yml`](.github/workflows/deploy-backend.yml) packages custom sender zip and passes Zoho ARN; [`restore-prod.sh`](scripts/restore-prod.sh) aligned.
- **Tests:** [`tests/unit/test_cognito_custom_email_sender.py`](tests/unit/test_cognito_custom_email_sender.py); auth-stack + workflow contract tests updated.

### Verification

- [x] `python -m pytest tests/unit/test_cognito_custom_email_sender.py tests/unit/test_auth_stack_student_srp.py -q`
- [ ] GitHub **`prod`** secret **`ZOHO_SMTP_PASSWORD`** + auth stack deploy before live verification email works

---

## 2026-09-27 — Research Spectrum one-time purchases (RS-5)

### Decisions

- **USD** list prices in **cents** on RDS; PayTabs HPP **`cart_currency=USD`**. Do not disable mock on a JOD-only PayTabs profile.
- **Bundle** = all **published** courses now and later (read-time check on paid bundle row). Full bundle price even when the student already owns some courses.
- **Signed-in checkout** only; IPN is source of truth (browser return does not grant access). **`callback`** on the sale request is the webhook URL (`BILLING_IPN_CALLBACK_URL`).

### What landed

- **Schema:** [`015_one_time_purchases.sql`](infrastructure/database/migrations/015_one_time_purchases.sql) — `purchases`, `bundle_offers`, course price column; drops subscription tables.
- **Catalog:** [`services/purchases/`](infrastructure/lambda/catalog/services/purchases/) — access, checkout precheck (30‑min pending TTL), price/bundle APIs; subscription module removed.
- **Billing edge / fulfillment:** one-time sale session, v2 cart metadata, `purchase.paid|failed|revoked` events; cancel-subscription route removed.
- **Frontend:** [`/checkout`](frontend/src/pages/CheckoutPage.tsx), [`/account/purchases`](frontend/src/pages/account/AccountPurchasesPage.tsx), catalog/detail pricing, instructor course + bundle price UI ([`lib/api/pricing.ts`](frontend/src/lib/api/pricing.ts)).

### Verification

- [x] `python -m pytest tests/unit/catalog tests/unit/billing` (210 passed; bash deploy guard excluded on Windows), `python scripts/check_lambda_boundaries.py`
- [x] `frontend/` `npm run test` — **676** tests
- [ ] `./scripts/run-local-integration-tests.sh` against prod — run **after** migration **015** is applied on prod RDS (subscription access removed)

### Docs

- [`design.md`](design.md) §13 #6; [`plans/ui-overhaul/research-spectrum-mega-plan.md`](plans/ui-overhaul/research-spectrum-mega-plan.md) RS-5 status; [`plans/billing/access-policy-v1.md`](plans/billing/access-policy-v1.md) superseded note.

---

## 2026-09-26 — Research Spectrum instructor app restyle (RS-4)

### Decisions

- **Visual restyle only** — same routes, copy, API calls, and `confirm()` / `window.confirm` before destructive deletes. No new instructor features.
- Instructor tool pages use RS-1 **Card**, **Field**, **Button**, **Badge**, and shared page shell (`max-w-5xl`, `text-rs-ink`). Shared [`SignIn`](frontend/src/components/auth/SignIn.tsx) unchanged (including Create Account → `/register` on the teacher SPA).

### What landed

- Restyled instructor surfaces: [`InstructorDashboard`](frontend/src/pages/InstructorDashboard.tsx), [`CourseManagement`](frontend/src/pages/CourseManagement.tsx) and teacher [`components/course/`](frontend/src/components/course/) (except unused [`PricingSection`](frontend/src/components/course/PricingSection.tsx)), question bank list/studio pages and [`components/question-banks/`](frontend/src/components/question-banks/), [`TeacherPaymentSetup`](frontend/src/pages/TeacherPaymentSetup.tsx), [`TeacherRoleGate`](frontend/src/components/auth/TeacherRoleGate.tsx), [`RouteChunkFallback`](frontend/src/components/layout/RouteChunkFallback.tsx).
- Palette contract DOM tests on settled views (forbidden legacy color utility prefixes on instructor pages).

### Verification

- [x] `npm run lint` (0 errors, 6 pre-existing warnings) / `npm run knip` / `npm run test` (84 files, **677** tests) / `npm run build:all` / `npm run check:bundle` — student `firstLoadPublic` **75.84 KB**, `firstLoadWithAuth` **177.26 KB**; teacher `firstLoadWithAuth` **180.01 KB** (under 181 KB cap; dashboard not lazy-loaded).
- [ ] Browser viewport QA — not run.

### Docs

- [`plans/ui-overhaul/research-spectrum-mega-plan.md`](plans/ui-overhaul/research-spectrum-mega-plan.md) RS-4 status; [`design.md`](design.md) §8 and teacher route table.

---

## 2026-09-26 — Research Spectrum student app restyle (RS-3)

### Decisions

- **`/courses`** is the published catalog (`CoursesCatalogPage` + public `GET /courses`); legacy **`/details`**, **`/course`**, **`/catalog`**, and **`/my-course`** redirect there (no separate Figma marketing or enrolled-hub pages).
- No mock pricing, instructor name from deleted `figma-mocks.data`, or **`PricingSection`** in student flows until RS-5 / RS-7.
- Course detail keeps RS-7 placeholder sections; lesson player shows all five tabs with dummy panels where APIs are not wired yet (per RS-3 Q&A).

### What landed

- Student routes and restyled pages in [`frontend/src/student-app/App.tsx`](frontend/src/student-app/App.tsx); removed dead **`CoursePage`**, **`MyCoursePage`**, **`PricingSection`**, and **`figma-mocks.data`**.
- Aggregation cleanup: test mocks/imports updated in [`frontend/src/student-app/App.dom.test.tsx`](frontend/src/student-app/App.dom.test.tsx) and [`frontend/src/pages/CourseDetailPage.dom.test.tsx`](frontend/src/pages/CourseDetailPage.dom.test.tsx).

### Verification

- [x] `npm run lint` (0 errors, 7 pre-existing warnings) / `npm run knip` / `npm run test` (84 files, **665** tests) / `npm run build:all` / `npm run check:bundle` — student `firstLoadPublic` **75.88 KB**, `firstLoadWithAuth` **177.29 KB**; teacher `firstLoadWithAuth` **180.01 KB**.
- [ ] Browser viewport QA — not run.

### Docs

- [`plans/ui-overhaul/research-spectrum-mega-plan.md`](plans/ui-overhaul/research-spectrum-mega-plan.md) RS-3 status; [`design.md`](design.md) student route table aligned with catalog redirects.

---

## 2026-09-26 — Research Spectrum marketing pages (RS-2)

### Decisions

- Prototype marketing copy ships as launch copy. Instructor bio, credentials, and publications are copied from Bahaa's About page; photo is [`frontend/src/assets/instructors/dr-bahaa-aburayya.webp`](frontend/src/assets/instructors/dr-bahaa-aburayya.webp).
- Homepage course cards are whatever public `GET /courses` returns. The courses-section heading stays the literal line "Four Courses. One Complete Research Skill Set."
- No dollar prices, checkout, contact `POST`, or Research Team apply control. One FAQ purchase answer dropped `$50` / `$150` and kept the rest of the sentence.
- Marketing catalog fetch is [`listPublishedCourses`](frontend/src/lib/api/public-catalog.ts) (`credentials: 'omit'`, no Amplify). `https:` thumbnails only. Published rows with a missing or blank id are dropped so cards do not link to `/courses/`.
- Contact submit stays a shell (no `POST`). The “not available yet” notice uses the page’s info colors, not an error banner.

### What landed

- Lazy public routes in [`frontend/src/student-app/App.tsx`](frontend/src/student-app/App.tsx): `/about`, `/faq`, `/contact`, `/research-team`. Home is lazy too.
- [`isStudentIdleProbePath`](frontend/src/lib/auth-bootstrap.ts) drives the student header idle probe and the AuthShell skip list.
- Homepage sections under [`frontend/src/pages/home/`](frontend/src/pages/home/); About, FAQ, Research Team, Contact pages; legal pages restyled in [`LegalDocumentPage.tsx`](frontend/src/pages/legal/LegalDocumentPage.tsx) (wording unchanged).
- Removed unused [`frontend/src/lib/figma-mocks.assets.ts`](frontend/src/lib/figma-mocks.assets.ts) after the homepage stopped using the mock instructor image.

### Verification

- [x] `npm run lint` / `npm run knip` / `npm run test` (85 files, 648 tests) / `npm run build:all` / `npm run check:bundle` — student `firstLoadPublic` **75.96 KB**. The student app route test waits up to 5s for the lazy home chunk.
- [ ] Browser viewport QA — not run (no browser tools in this session).

---

## 2026-09-25 — Research Spectrum design foundation (RS-1)

### Decisions

- Prototype is the **visual master**; site not live → seven prototype student nav links ship even when routes do not exist yet (catch-all → `/`).
- Font **self-hosted** (`@fontsource-variable/plus-jakarta-sans`); no Google Fonts.
- Instructor header uses the **same blue palette** (emerald removed; "Instructor" badge).
- User-visible brand is **Research Spectrum**; repo/stack/infra names remain **StreamMyCourse**.
- Not shipped from prototype: notification bell, Settings link, localStorage auth / Demo State.

### What landed

- Tokens / CSS: Tailwind `rs-*`, semantic vars remapped, root **16px**, body wash removed, reduced-motion-aware smooth scroll — [`frontend/tailwind.config.js`](frontend/tailwind.config.js), [`frontend/src/style.css`](frontend/src/style.css).
- Assets: [`frontend/src/assets/brand/research-spectrum-mark.webp`](frontend/src/assets/brand/research-spectrum-mark.webp); favicons under [`frontend/public/`](frontend/public/).
- Brand / titles: [`frontend/src/lib/brand.ts`](frontend/src/lib/brand.ts), [`frontend/src/lib/page-title.ts`](frontend/src/lib/page-title.ts); HTML entry titles/meta; no remaining `SPSS Spectrum` in `frontend/`.
- Primitives: [`frontend/src/components/ui/`](frontend/src/components/ui/) (Button, Card, Eyebrow, Kicker, SectionHeader, Badge, Field, Reveal).
- Chrome: [`SiteHeader`](frontend/src/components/layout/SiteHeader.tsx) + [`ProfileMenu`](frontend/src/components/layout/ProfileMenu.tsx); student/teacher headers; four-column [`Footer`](frontend/src/components/layout/Footer.tsx) (Instagram live; LinkedIn/YouTube `#` placeholders).
- Bundle mitigations: CSS header classes (`rs-btn*`, `rs-site-*`), lazy `ProfileMenu`, dynamic Amplify `Hub`, [`is-auth-configured.ts`](frontend/src/lib/is-auth-configured.ts) so public header does not statically import `auth.ts`.

### Verification / non-claims

- Header fixes after review: profile menu no longer closes on Enter; display-name cache ignores sign-out races and does not stick a failed lookup; mobile menu returns focus to the menu button when it closes.
- `frontend/tsconfig.json` includes Node types so `tsc` accepts `node:` imports in tests. Header class strings live in CSS so the student auth bundle stays under the cap.
- [x] `npm run test` — 80 files / **610** tests passed (Vitest **5.0.2**).
- [x] `npm run check:bundle` — student `firstLoadPublic` **78.53 KB**, `firstLoadWithAuth` **179.95 KB**; teacher **180.01 KB**.
- [x] `npm run lint` / `npm run knip` — green (pre-existing warnings only).
- [x] `npm audit` — **0** vulnerabilities after transitive updates and the Vitest 5 bump. Test setup stubs `matchMedia` because Vitest 5's jsdom does not.
- [ ] Browser viewport QA — **not run**.

### Docs

- [`design.md`](design.md) §8 notes user-visible Research Spectrum brand + visual foundation (infra name unchanged). Page restyles stay out of this slice.

---

## 2026-08-09 — Legal pages, prod pause/restore, SPA API base URL guard

### Legal (student SPA)

- [x] **Five English policy pages** — refund, delivery, educational disclaimer plus expanded privacy/terms ([`frontend/src/lib/legal/content/*.en.ts`](frontend/src/lib/legal/content/)); routes in [`student-app/App.tsx`](frontend/src/student-app/App.tsx); public (no auth bootstrap) per [`auth-bootstrap.ts`](frontend/src/lib/auth-bootstrap.ts).
- [x] **Footer links** — [`legal/links.ts`](frontend/src/lib/legal/links.ts); teacher shell uses student-origin absolute URLs via [`legalUrls.ts`](frontend/src/lib/legalUrls.ts).
- [x] **Removed Arabic bilingual UI** — English-only [`LegalDocumentPage`](frontend/src/pages/legal/LegalDocumentPage.tsx); deleted placeholder `.ar` content modules.

### Prod pause / restore (operator)

- [x] **Scripts** — [`scripts/teardown-prod.sh`](scripts/teardown-prod.sh), [`scripts/restore-prod.sh`](scripts/restore-prod.sh), [`scripts/export-pause-manifest.sh`](scripts/export-pause-manifest.sh), [`scripts/sync-rds-secret-after-restore.sh`](scripts/sync-rds-secret-after-restore.sh), [`scripts/lib/prod_pause_constants.sh`](scripts/lib/prod_pause_constants.sh); Windows wrapper [`teardown-prod.ps1`](scripts/teardown-prod.ps1).
- [x] **Runbook** — [`infrastructure/docs/prod-shutdown-restore-runbook.md`](infrastructure/docs/prod-shutdown-restore-runbook.md).
- [x] **Restore hardening** — `RESTORE_DB_SNAPSHOT_IDENTIFIER` wired in [`deploy-rds-stack.sh`](scripts/deploy-rds-stack.sh); Cognito callback URLs derived from `STUDENT_WEB_DOMAIN` / `TEACHER_WEB_DOMAIN`; video CORS aligned; secrets via CFN parameter files / `cli-input-json`; schema bundle includes migrations **013**–**014**; contract tests in [`tests/unit/test_prod_pause_scripts.py`](tests/unit/test_prod_pause_scripts.py).

### Build / CI guard

- [x] **`VITE_API_BASE_URL`** — [`scripts/check-cognito-spa-env.mjs`](scripts/check-cognito-spa-env.mjs) rejects paths ending in `/v1`; CI Vitest placeholder uses `.../prod` ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)).

---

## 2026-08-03 — Remove dev stack / prod-only deploy

### Goal

Drop the mirrored **dev** AWS environment from the repo and CI/CD; **prod** is the sole deployed stack set. Local development uses Vite proxying to prod API and Cognito.

### Changes

- [x] **Deploy workflow** — [`.github/workflows/deploy-backend.yml`](.github/workflows/deploy-backend.yml): **prod-only** job graph (no `deploy-*-dev` jobs); chains **`deploy-edge-prod`** → **`deploy-rds-prod`** / **`apply-schema-prod`** → **`deploy-backend-prod`** → **`integration-http-tests`** → **`verify-prod-rds`** → prod SPAs via [`deploy-web-reusable.yml`](.github/workflows/deploy-web-reusable.yml) / [`deploy-teacher-web-reusable.yml`](.github/workflows/deploy-teacher-web-reusable.yml).
- [x] **Removed dev deploy paths** — deleted [`.github/workflows/deploy-backend-dev-only.yml`](.github/workflows/deploy-backend-dev-only.yml), [`scripts/backend-dev/`](scripts/backend-dev/), [`infrastructure/deploy-environment.ps1`](infrastructure/deploy-environment.ps1).
- [x] **Deploy scripts** — [`scripts/deploy-backend.sh`](scripts/deploy-backend.sh) and related `deploy-*.sh` / [`infrastructure/deploy.ps1`](infrastructure/deploy.ps1) accept **`prod`** only; CloudFormation templates default **`Environment=prod`**.
- [x] **Lambda config** — [`infrastructure/lambda/catalog/config.py`](infrastructure/lambda/catalog/config.py) (and edge/billing config modules) default **`deployment_environment=prod`**.
- [x] **Integration tests** — [`scripts/run-local-integration-tests.sh`](scripts/run-local-integration-tests.sh), [`scripts/run-integration-tests.ps1`](scripts/run-integration-tests.ps1), [`tests/integration/helpers/cleanup.py`](tests/integration/helpers/cleanup.py): target **`StreamMyCourse-*-prod`**; mutating tests require **`INTEGRATION_ALLOW_PROD_CLEANUP=1`** ([`tests/integration/README.md`](tests/integration/README.md)).
- [x] **Local frontend** — [`frontend/.env.example`](frontend/.env.example): Vite **`VITE_API_PROXY_TARGET`** / Cognito env point at prod outputs; no separate dev API.
- [x] **Docs** — [`AGENTS.md`](AGENTS.md), [`design.md`](design.md) §10, [`README.md`](README.md), [`infrastructure/README.md`](infrastructure/README.md) **Phase 0** teardown for legacy `*-dev` stacks and GitHub Environment **`dev`** removal.

### Operator follow-up

- Tear down remaining **`StreamMyCourse-*-dev`** stacks per [`infrastructure/README.md`](infrastructure/README.md) Phase 0 (RDS snapshot first).
- Remove GitHub Environment **`dev`** after **`prod`** secrets/variables verified.

---

## 2026-05-29 — Student session freeze fix (root cause)

### Goal

Stop intermittent student SPA tab freezes (“page not responsive”) caused by Cognito refresh reentrancy and stacked supersede guards—not by adding more debounces/latches.

### Changes

- [x] **Refresh metadata root cause** — [`student-session-refresh.ts`](frontend/src/lib/student-session-refresh.ts): Cognito `ClientMetadata` provider reads `student_session_id` from **`authTokenStore.loadTokens()`** (cached ID token payload), never `fetchAuthSession()` inside the provider callback.
- [x] **Force refresh** — [`api/client.ts`](frontend/src/lib/api/client.ts): `refreshAuthSession()` calls only `fetchAuthSession({ forceRefresh: true })`; removed `buildStudentRefreshClientMetadata()` pre-fetch.
- [x] **Consolidated supersede state** — [`student-session-superseded.ts`](frontend/src/lib/student-session-superseded.ts): idempotent `enterSupersededState`, `syncSupersededFromStorage` (reload without re-notify), debounced `notifySessionSuperseded`, `installSessionSupersededRejectionHandler`. **Deleted** [`session-supersede-handling.ts`](frontend/src/lib/session-supersede-handling.ts), [`handleSessionSuperseded.ts`](frontend/src/lib/handleSessionSuperseded.ts), [`install-session-superseded-rejection-handler.ts`](frontend/src/lib/install-session-superseded-rejection-handler.ts).
- [x] **Removed notify-path cache wipes** — no `clearAmplifyAuthCaches` on supersede notify; wipe only on dismiss ([`session-superseded-banner.ts`](frontend/src/lib/session-superseded-banner.ts)) and sign-out ([`clear-client-auth-state.ts`](frontend/src/lib/clear-client-auth-state.ts) via `lazySignOut`).
- [x] **Removed provider swap dance** — deleted `suspendStudentSessionRefreshMetadata` / `restoreStudentSessionRefreshMetadata` and `reapplySessionSupersedeGuards`.
- [x] **Tests** — TDD slices: [`student-session-refresh.test.ts`](frontend/src/lib/student-session-refresh.test.ts), [`student-session-superseded.test.ts`](frontend/src/lib/student-session-superseded.test.ts); updated DOM/API tests for migrated imports; regression test that `notifySessionSuperseded` does not call `clearAmplifyAuthCaches`.

### Verification

- From `frontend/`: `npm run test` (564 tests)

---

## 2026-05-29 — Remove WAF (cost)

### Goal

Drop AWS WAF Web ACLs and all repo wiring; keep **RDS rate limits** and **API Gateway throttles** for abuse protection.

### Changes

- [x] **Deleted** — `api-waf-stack.yaml`, `edge-waf-stack.yaml`, `deploy-api-waf.sh`, `deploy-edge-waf.sh`, WAF unit tests.
- [x] **CI** — Removed `deploy-*-waf-*` jobs from [`deploy-backend.yml`](.github/workflows/deploy-backend.yml).
- [x] **IAM** — Removed `wafv2:*` statements from [`iam-policy-github-deploy-backend.json`](infrastructure/iam-policy-github-deploy-backend.json) and [`github-deploy-role-stack.yaml`](infrastructure/templates/github-deploy-role-stack.yaml).
- [x] **Ops** — [`scripts/delete-waf-stacks.sh`](scripts/delete-waf-stacks.sh) deletes `StreamMyCourse-ApiWaf-{dev,prod}` and `StreamMyCourse-EdgeWaf-{dev,prod}` if present.

### AWS cleanup

Run from repo root (admin credentials):

```bash
./scripts/delete-waf-stacks.sh
```

---

## 2026-05-28 — API abuse protection (rate limits; WAF removed 2026-05-29)

### Goal

Close **Slice 6** of layered API abuse protection: observability, ADR, and doc sync for RDS route limits and API Gateway throttles (slices 1–5 already in repo). **WAF stacks were added then removed 2026-05-29** (cost).

### Changes

- [x] **RDS rate limits** — [`services/rate_limit/`](infrastructure/lambda/catalog/services/rate_limit/): policies, service, RDS repo, middleware in [`index.py`](infrastructure/lambda/catalog/index.py); migration [`014_rate_limit_counters.sql`](infrastructure/database/migrations/014_rate_limit_counters.sql); optional [`RATE_LIMIT_MAX_OVERRIDES`](infrastructure/lambda/catalog/config.py) for policy tuning.
- [x] **API Gateway throttles** — [`api-stack.yaml`](infrastructure/templates/api-stack.yaml) `CatalogApiStage.MethodSettings` (deployment V36).
- [x] **Observability** — `CatalogApi4xxAlarm` CloudWatch alarm on API Gateway `4XXError` for catalog stage (`CatalogApi4xxAlarmThreshold` parameter); Lambda middleware logs **`rate_limit_denied`** ([`services/rate_limit/http.py`](infrastructure/lambda/catalog/services/rate_limit/http.py)).
- [x] **ADR** — [`adr-0012-api-abuse-protection.md`](plans/architecture/adr-0012-api-abuse-protection.md): layered model, limits table, fail-closed 503 / 429 behavior.
- [x] **Docs** — [`design.md`](design.md) §9; [`module-map.md`](plans/architecture/module-map.md) `services/rate_limit/` row.

### Verification

- `python -m pytest tests/unit/ -q`
- `python scripts/check_lambda_boundaries.py`
- `./scripts/cfn-lint-templates.sh` (or `.\scripts\cfn-lint-templates.ps1`)

---

## 2026-05-28 — Kinescope playback watermark

### Goal

Surface per-viewer watermark text on Kinescope lesson playback from Cognito JWT claims (at least one of `given_name` / `family_name`, plus `email`) so the student player can pass it to the Kinescope embed; provider template must have watermark enabled in the dashboard.

### Changes

- [x] **Watermark builder** — [`playback_watermark.py`](infrastructure/lambda/catalog/services/common/playback_watermark.py): `playback_watermark_from_claims` composes available `given_name` / `family_name` parts plus `email` (newline-separated; truncated at 120 chars while preserving a non-empty name line). Returns `None` when `email` is missing, when **both** name claims are blank, or when capping would drop the name line.
- [x] **Playback API** — [`service.py`](infrastructure/lambda/catalog/services/course_management/service.py): Kinescope `GET /playback/{courseId}/{lessonId}` requires complete profile claims; returns **403** `watermark_profile_incomplete` when `watermarkText` cannot be built. S3 playback omits the field. Contract in [`contracts.py`](infrastructure/lambda/catalog/services/course_management/contracts.py).
- [x] **Frontend** — [`VideoPlayer.tsx`](frontend/src/pages/lesson-player/VideoPlayer.tsx): passes `watermark={{ text, mode: 'random' }}` when the API includes `watermarkText`; playback profile gate is **API-only** (403 `watermark_profile_incomplete` → [`apiUserMessages.ts`](frontend/src/lib/apiUserMessages.ts)).
- [x] **CI users** — [`ensure-ci-rds-verify-cognito-user.sh`](scripts/ensure-ci-rds-verify-cognito-user.sh): sets `given_name`, `family_name`, and `email` on integration/verify pool users so Kinescope playback integration tests receive `watermarkText`.
- [x] **Tests** — [`test_playback_watermark.py`](tests/unit/services/common/test_playback_watermark.py); Kinescope playback service cases in [`test_service.py`](tests/unit/services/course_management/test_service.py); [`VideoPlayer.dom.test.tsx`](frontend/src/pages/lesson-player/VideoPlayer.dom.test.tsx); [`api.test.ts`](frontend/src/lib/api.test.ts); integration contract helper [`playback_contract.py`](tests/integration/helpers/playback_contract.py).

### Manual (Kinescope)

Enable watermark on the project **player template** in the Kinescope dashboard so the embed honors the `watermark` prop.

### Verification

- `python scripts/check_lambda_boundaries.py`
- `python -m pytest tests/unit/services/common/test_playback_watermark.py tests/unit/services/course_management/test_service.py -q -k watermark`
- From `frontend/`: `npm run test` (includes `VideoPlayer.dom.test.tsx`, `api.test.ts`)

---

## 2026-05-28 — Student session supersede client UX and hardening

### Goal

Fix stale student SPA state after OAuth sign-in and when another device supersedes the session:
avoid tab freeze from Cognito refresh loops, show one global supersede banner (no auto-redirect),
revoke lesson playback on supersede/dismiss, and keep header/API probes consistent after reload.

### Changes

- [x] **Detection** — [`cognito-session-superseded.ts`](frontend/src/lib/cognito-session-superseded.ts): marker-only match aligned with [`session_sync.py`](infrastructure/lambda/cognito_user_profile_sync/session_sync.py); wired in [`api/client.ts`](frontend/src/lib/api/client.ts), [`api/session.ts`](frontend/src/lib/api/session.ts), and [`install-session-superseded-rejection-handler.ts`](frontend/src/lib/install-session-superseded-rejection-handler.ts) (student entry in [`student-main.tsx`](frontend/src/student-main.tsx)).
- [x] **Latch + guards** — [`session-supersede-handling.ts`](frontend/src/lib/session-supersede-handling.ts) blocks Amplify fetches during supersede; [`reapplySessionSupersedeGuards()`](frontend/src/lib/handleSessionSuperseded.ts) arms latch, suspends refresh metadata, and clears Amplify caches on notify and on reload when the banner is persisted; [`restoreStudentSessionRefreshMetadata()`](frontend/src/lib/student-session-refresh.ts) on dismiss and verified re-login.
- [x] **Sign-out / storage** — [`clear-amplify-auth-caches.ts`](frontend/src/lib/clear-amplify-auth-caches.ts); [`clear-client-auth-state.ts`](frontend/src/lib/clear-client-auth-state.ts) preserves banner/latch during supersede wipe; [`lazySignOut`](frontend/src/lib/auth-session-lazy.ts) skips Amplify `signOut` while latched; Hub `signedIn` uses `probeSignedIn({ bypassSupersedeLatch: true })`.
- [x] **Global banner** — [`SessionSupersededBanner.tsx`](frontend/src/student-app/SessionSupersededBanner.tsx) under header via [`Layout`](frontend/src/components/layout/Layout.tsx) `chromeAlert`; dismiss (X) clears latch and caches; no timed redirect to `/login`; account pages suppress duplicate inline errors via [`session-superseded-inline.ts`](frontend/src/lib/session-superseded-inline.ts).
- [x] **Lesson player** — [`use-revoke-lesson-playback-on-session-superseded.ts`](frontend/src/lib/use-revoke-lesson-playback-on-session-superseded.ts) nulls playback and pauses `<video>` on notify/dismiss/persisted banner; [`vite.student.config.ts`](frontend/vite.student.config.ts) pre-bundles Kinescope for dev.
- [x] **Header** — [`StudentHeader.tsx`](frontend/src/student-app/StudentHeader.tsx): skip idle probe when latch or persisted banner; Hub `signedIn` + OAuth callback probe.
- [x] **Tests** — Vitest: `StudentSessionGuard.dom.test.tsx`, `StudentHeader.dom.test.tsx`, `LessonPlayerPage.dom.test.tsx`, `clear-client-auth-state.test.ts`, `auth-session-lazy.test.ts`, `student-session-refresh.test.ts`, `session-superseded-banner.test.ts`.

### Verification

- From `frontend/`: `npm run lint`, `npm run test`, `npm run knip`, `npm run build:all`

---

## 2026-05-28 — Kinescope DRM auth wiring and player sizing

### Goal

Enable enrollment-gated Kinescope DRM on **dev**: accept Kinescope’s auth-backend payload shape,
register the catalog `drm-auth` URL during kinescope deploys, fix tiny embed layout, and add tests.

### Changes

- [x] **Catalog** — [`service.py`](infrastructure/lambda/catalog/services/course_management/service.py): `authorize_kinescope_drm` reads Kinescope `id` (in addition to `videoId` / `video_id`); access still via `viewer_has_lesson_access` (subscription + owner/admin bypass).
- [x] **Deploy** — [`configure-kinescope-drm-auth.sh`](scripts/configure-kinescope-drm-auth.sh) PUTs project/workspace DRM auth URL; [`deploy-backend.sh`](scripts/deploy-backend.sh) runs it when `VIDEO_PROVIDER=kinescope`.
- [x] **Frontend** — [`VideoPlayer.tsx`](frontend/src/pages/lesson-player/VideoPlayer.tsx): `aspect-video` wrapper + full-size Kinescope embed; DOM test in [`VideoPlayer.dom.test.tsx`](frontend/src/pages/lesson-player/VideoPlayer.dom.test.tsx).
- [x] **Tests** — unit coverage in [`test_kinescope_drm_auth.py`](tests/unit/services/course_management/test_kinescope_drm_auth.py); HTTPS integration in [`test_kinescope_drm_auth.py`](tests/integration/test_kinescope_drm_auth.py) (requires `INTEGRATION_VIDEO_PROVIDER=kinescope` on deployed dev).

### Deploy / integration note

Dev Kinescope project **Devo** DRM auth backend registered with `strict: true` at
`POST /webhooks/kinescope/drm-auth` on the dev API. Integration DRM tests need the catalog Lambda
with the `id` field fix deployed (Deploy workflow on `main` or `./scripts/deploy-backend.sh dev`).

### Verification

- `python scripts/check_lambda_boundaries.py`
- `python -m pytest tests/unit/services/course_management/test_kinescope_drm_auth.py -q`
- `python -m pytest tests/unit -q`
- `npm run test -- src/pages/lesson-player/VideoPlayer.dom.test.tsx` (from `frontend/`)

---

## 2026-05-28 — Video provider edge (docs + verification)

### Goal

Document the **Video Provider Edge** Lambda (no-VPC Kinescope HTTP egress), api-stack route split, catalog
internal invoke events, and deploy phases; run CI-parity lambda/unit checks for the edge slice.

### Changes (documentation + architecture records)

- [x] **ADR amended** — [`adr-0011-video-provider-port-kinescope-cutover.md`](plans/architecture/adr-0011-video-provider-port-kinescope-cutover.md): new section on Video Provider Edge Lambda (distinct from rejected per-provider Lambda); route split, internal invoke contract, deploy phases A/C/D.
- [x] **Design contract updated** — [`design.md`](design.md) §10 Backend: video provider edge stack, no-NAT egress model, Kinescope env split (upload/webhook tokens on edge; DRM JWT on catalog), route targets, deploy phases.
- [x] **Module map refreshed** — [`module-map.md`](plans/architecture/module-map.md): `video_provider_edge` package table, `internal_video.py`, catalog `internal` event map.

### Implemented code anchors reflected by this closeout

- Edge Lambda: [`infrastructure/lambda/video_provider_edge/`](infrastructure/lambda/video_provider_edge/)
- Edge stack: [`infrastructure/templates/video-provider-edge-stack.yaml`](infrastructure/templates/video-provider-edge-stack.yaml)
- Catalog internal handlers: [`internal_video.py`](infrastructure/lambda/catalog/services/course_management/internal_video.py), [`index.py`](infrastructure/lambda/catalog/index.py)
- Api route conditions: [`api-stack.yaml`](infrastructure/templates/api-stack.yaml) (`UseKinescopeVideoEdge`)
- Deploy: [`scripts/deploy-video-provider-edge.sh`](scripts/deploy-video-provider-edge.sh), phases in [`scripts/deploy-backend.sh`](scripts/deploy-backend.sh)

### Deploy / integration note

HTTPS integration pytest against **dev** (e.g. [`scripts/run-local-integration-tests.sh`](scripts/run-local-integration-tests.sh))
requires a deployed environment with **`VIDEO_PROVIDER=kinescope`**, the **video provider edge stack**
(`StreamMyCourse-VideoProviderEdge-dev`), and **phase D** api-stack wiring (`VideoProviderEdgeLambdaArn`) —
typically via [`scripts/deploy-backend.sh`](scripts/deploy-backend.sh) dev or the Deploy workflow on `main`.

### Verification

- `python scripts/check_lambda_boundaries.py`
- `python -m pytest tests/unit/video_provider_edge/ tests/unit/test_video_provider_edge_stack.py tests/unit/test_api_stack_video_edge_routes.py tests/unit/test_deploy_backend_video_edge_order.py tests/unit/services/course_management/test_internal_video.py tests/unit/test_media_cleanup.py -q`

---

## 2026-05-27 — Kinescope provider cutover docs closeout

### Goal

Close documentation after the Kinescope integration slices by recording the provider-port decision,
updated module boundaries, and current API/environment contracts.

### Changes (documentation + architecture records)

- [x] **ADR added** — [`adr-0011-video-provider-port-kinescope-cutover.md`](plans/architecture/adr-0011-video-provider-port-kinescope-cutover.md): accepted decision for `VideoProviderPort`, default `VIDEO_PROVIDER=kinescope`, and webhook/DRM contract.
- [x] **Module map refreshed** — [`module-map.md`](plans/architecture/module-map.md): added `video_providers/*`, `video_webhooks.py`, `image_storage.py`, `s3_common.py`, and current `lambda_bootstrap()` return shape.
- [x] **Design contract updated** — [`design.md`](design.md): video pipeline now documents provider upload/playback flow, `GET /playback` provider payload shape, `POST /webhooks/kinescope`, `POST /webhooks/kinescope/drm-auth`, and Kinescope env variables.
- [x] **Roadmap baseline corrected** — [`roadmap.md`](roadmap.md): Kinescope moved from speculative low-level design to shipped baseline; Phase 2 language now focuses on hardening/operations.

### Implemented code anchors reflected by this closeout

- Video provider port + adapters: [`services/course_management/video_providers/`](infrastructure/lambda/catalog/services/course_management/video_providers/)
- Webhook handlers: [`video_webhooks.py`](infrastructure/lambda/catalog/services/course_management/video_webhooks.py), [`index.py`](infrastructure/lambda/catalog/index.py)
- Service-level playback + DRM auth: [`service.py`](infrastructure/lambda/catalog/services/course_management/service.py)
- API stack env/routes: [`api-stack.yaml`](infrastructure/templates/api-stack.yaml)

### Verification

- `python -m pytest tests/unit/services/course_management/test_kinescope_webhook.py -q`
- `python scripts/check_lambda_boundaries.py`

---

## 2026-05-23 — Student single-session (Slice 6 docs; implementation in repo)

### Goal

Enforce **one active student session** per user without terminating concurrent **teacher** SPA sessions on the shared Cognito user pool.

### Changes (implemented in repo)

- [x] **RDS migration 013** — [`infrastructure/database/migrations/013_student_active_session.sql`](infrastructure/database/migrations/013_student_active_session.sql): `users.student_active_session_id` (empty default = soft rollout until first student login).
- [x] **Cognito triggers** — [`auth-stack.yaml`](infrastructure/templates/auth-stack.yaml): `PreTokenGeneration` on [`cognito_user_profile_sync`](infrastructure/lambda/cognito_user_profile_sync/) (`handler.py` → [`session_sync.py`](infrastructure/lambda/cognito_user_profile_sync/session_sync.py)); refresh deny via `clientMetadata.student_session_id` vs RDS; `custom:student_active_session_id` mirror attribute.
- [x] **Catalog API guard** — [`services/auth/session.py`](infrastructure/lambda/catalog/services/auth/session.py) + wiring in [`index.py`](infrastructure/lambda/catalog/index.py) / [`bootstrap.py`](infrastructure/lambda/catalog/bootstrap.py); **`401`** **`session_superseded`** when JWT session claim lags RDS.
- [x] **Student SPA** — [`StudentSessionGuard.tsx`](frontend/src/student-app/StudentSessionGuard.tsx) + [`student-session-refresh.ts`](frontend/src/lib/student-session-refresh.ts) (refresh metadata registration); [`handleSessionSuperseded.ts`](frontend/src/lib/handleSessionSuperseded.ts) + user copy in [`apiUserMessages.ts`](frontend/src/lib/apiUserMessages.ts).
- [x] **Tests** — unit: [`tests/unit/catalog/test_student_session.py`](tests/unit/catalog/test_student_session.py), [`test_student_session_guard.py`](tests/unit/catalog/test_student_session_guard.py), [`tests/unit/lambda/cognito_user_profile_sync/test_student_refresh_deny.py`](tests/unit/lambda/cognito_user_profile_sync/test_student_refresh_deny.py); frontend Vitest for guard/refresh/API; integration: [`tests/integration/test_student_single_session.py`](tests/integration/test_student_single_session.py) (requires deployed auth Pre Token + catalog guard).

### Design reference

- Spike / mechanism: [`plans/student-single-session-refresh-spike.md`](plans/student-single-session-refresh-spike.md)
- MVP contract: [`design.md` §9](./design.md) — Student single-session

### Deploy note

Not claimed live in prod from this entry alone — **auth stack deploy** (Pre Token trigger, custom attribute) + **catalog Lambda** + **migration 013** apply-schema are required for end-to-end behavior in an environment.

---

## 2026-05-23 — Jordan legal pages (Privacy / Terms, EN/AR)

### Goal

Public legal disclosure for **Research Spectrum** (SPSS Spectrum brand) on the student SPA, with bilingual content and cross-site links from the teacher shell and PayTabs merchant setup.

### Changes

- [x] **Public routes** — [`/privacy`](frontend/src/pages/legal/PrivacyPage.tsx), [`/terms`](frontend/src/pages/legal/TermsPage.tsx) on the student SPA ([`frontend/src/student-app/App.tsx`](frontend/src/student-app/App.tsx)); lazy-loaded via [`LegalDocumentPage.tsx`](frontend/src/pages/legal/LegalDocumentPage.tsx) with **EN / AR** toggle and Jordan-formatted dates.
- [x] **Centralized legal copy** — [`frontend/src/lib/legalConfig.ts`](frontend/src/lib/legalConfig.ts) (entity **Research Spectrum**, brand **SPSS Spectrum**, **`support@researchspectrum.org`**, governing law Jordan); EN/AR content modules under [`frontend/src/lib/legal/content/`](frontend/src/lib/legal/content/) plus counsel-review markdown in [`docs/legal/`](docs/legal/).
- [x] **Student-site URL helper** — [`frontend/src/lib/legalUrls.ts`](frontend/src/lib/legalUrls.ts) (`studentSiteOrigin`, `termsUrl`, `privacyUrl`); optional override via **`VITE_STUDENT_SITE_URL`** for dev/teacher builds.
- [x] **Teacher footer** — [`Layout`](frontend/src/components/layout/Layout.tsx) + [`Footer`](frontend/src/components/layout/Footer.tsx) accept **`legalBaseUrl`**; teacher shell passes **`studentSiteOrigin()`** so Privacy/Terms are **absolute links** to the student origin ([`frontend/src/teacher-app/App.tsx`](frontend/src/teacher-app/App.tsx)).
- [x] **PayTabs merchant setup** — [`TeacherPaymentSetup.tsx`](frontend/src/pages/TeacherPaymentSetup.tsx) surfaces copy-paste **terms** and **privacy** URLs for PayTabs profile fields (checklist item **`termsUrlSet`** remains manual).
- [x] **Auth bootstrap** — [`needsAuthBootstrap`](frontend/src/lib/auth-bootstrap.ts) skips Amplify on `/privacy` and `/terms` (public, no auth chunk on first paint).
- [x] **Support contact** — [`TeacherRoleGate.tsx`](frontend/src/components/auth/TeacherRoleGate.tsx) links **`support@researchspectrum.org`** for access issues.

### Verification

- Vitest: [`LegalPages.dom.test.tsx`](frontend/src/pages/legal/LegalPages.dom.test.tsx), [`Layout.dom.test.tsx`](frontend/src/components/layout/Layout.dom.test.tsx), [`TeacherPaymentSetup.dom.test.tsx`](frontend/src/pages/TeacherPaymentSetup.dom.test.tsx), [`auth-bootstrap.test.ts`](frontend/src/lib/auth-bootstrap.test.ts).
- **`npm run knip`** — no unused exports on legal types after hygiene pass.

---

## 2026-05-23 — Custom domain cutover to researchspectrum.org

### Goal

Move hosted student and teacher SPAs from **`streammycourse.click`** to **`researchspectrum.org`** (prod student on **apex**; teacher on **`teach.*`**; dev on **`dev.*`** / **`teach.dev.*`**).

### Changes

- [x] **GitHub Environment variables** — **`dev`** and **`prod`**: **`ROUTE53_HOSTED_ZONE_ID=Z052750424BDF0ARJGROS`**, **`STUDENT_WEB_DOMAIN`**, **`TEACHER_WEB_DOMAIN`**, **`WEB_CERT_*`**, **`STUDENT_COGNITO_*`**, **`TEACHER_COGNITO_*`** updated to researchspectrum hostnames (trailing slash on Cognito URLs).
- [x] **Repo CORS / CI** — [`scripts/deploy-backend.sh`](scripts/deploy-backend.sh), [`infrastructure/deploy-environment.ps1`](infrastructure/deploy-environment.ps1), [`.github/workflows/deploy-teacher-web-reusable.yml`](.github/workflows/deploy-teacher-web-reusable.yml), [`frontend/src/teacher-app/TeacherHeader.tsx`](frontend/src/teacher-app/TeacherHeader.tsx) (+ Vitest fallback test).
- [x] **Edge stacks** — **`StreamMyCourse-EdgeHosting-dev`** / **`-prod`** redeployed in **`us-east-1`**; ACM **ISSUED**; Route 53 aliases in new zone.
- [x] **Auth + API** — Cognito callback/logout URLs and API **`CorsAllowOrigin`** / Lambda **`ALLOWED_ORIGINS`** aligned with new origins.
- [x] **Video bucket S3 CORS** — [`scripts/deploy-backend.sh`](scripts/deploy-backend.sh) and [`infrastructure/deploy.ps1`](infrastructure/deploy.ps1) pass env-specific **`CorsAllowedOrigins`** on **`StreamMyCourse-Video-{env}`** so browser **`PUT`** uploads from teacher SPAs work on the new hostnames.
- [x] **SPAs** — Student and teacher builds synced to edge buckets; CloudFront invalidations.

### Live hostnames

| Env | Student | Teacher |
|-----|---------|---------|
| **prod** | https://researchspectrum.org | https://teach.researchspectrum.org |
| **dev** | https://dev.researchspectrum.org | https://teach.dev.researchspectrum.org |

### Verification

- HTTPS **200** on all four hostnames.
- Dev integration CORS tests green after **`.env.local`** **`INTEGRATION_EXPECTED_CORS_ORIGIN=https://dev.researchspectrum.org`** (or unset to derive from stack).
- **`streammycourse.click`** left unchanged (no redirect).

---

## 2026-05-23 — SPSS Spectrum branding and instructor photo

### Changes

- [x] **User-facing copy** — Replaced legacy **Stream My Course** strings in SPA shells ([`frontend/student.html`](frontend/student.html), [`frontend/teacher.html`](frontend/teacher.html), [`frontend/index.html`](frontend/index.html)), headers, auth, subscribe copy, and teacher payment setup with **SPSS Spectrum**; added **`og:title`** / **`og:description`** for link previews.
- [x] **Instructor hero** — Updated [`frontend/src/assets/instructors/dr-bahaa-aburayya.webp`](frontend/src/assets/instructors/dr-bahaa-aburayya.webp) (cropped portrait for the home page circle).

---

## 2026-05-22 — Frontend bundle: deferred auth + scenario CI guard

### Goal

Align bundle budgets with **total first-load gzip** (user rubric: Good **50–150 KB**). Public student home should not download `amplify-vendor` on first paint; auth routes and OAuth callback load Amplify via a lazy shell.

### Changes

- [x] **Remove `@aws-amplify/ui-react`** — [`auth-ui.ts`](frontend/src/lib/auth-ui.ts) re-exports from `@aws-amplify/ui-react-core` only; dependency removed from [`package.json`](frontend/package.json).
- [x] **Deferred auth (student)** — [`auth-bootstrap.ts`](frontend/src/lib/auth-bootstrap.ts) `needsAuthBootstrap()`; [`AuthGate.tsx`](frontend/src/components/auth/AuthGate.tsx) + lazy [`AuthShell.tsx`](frontend/src/components/auth/AuthShell.tsx) (`configureAmplify`, `AuthenticatorProvider`, `PostLoginRedirect`, `StudentProfileBootstrap`). [`student-main.tsx`](frontend/src/student-main.tsx) no longer configures Amplify globally.
- [x] **Header session lazy** — [`auth-session-lazy.ts`](frontend/src/lib/auth-session-lazy.ts); [`StudentHeader.tsx`](frontend/src/student-app/StudentHeader.tsx) uses `requestIdleCallback` probe on public routes, skips probe on OAuth `code`+`state`.
- [x] **`lucide-vendor` chunk** — [`vite.shared-chunks.ts`](frontend/vite.shared-chunks.ts); student HTML entry gzip **8.40 KB** (was ~10.2 KB).
- [x] **Teacher lazy auth UI** — lazy `SignIn` + `TeacherRoleGate` in [`teacher-app/App.tsx`](frontend/src/teacher-app/App.tsx) / [`ProtectedRoute.tsx`](frontend/src/components/auth/ProtectedRoute.tsx).
- [x] **Scenario bundle guard** — [`check-frontend-bundle-size-lib.mjs`](scripts/check-frontend-bundle-size-lib.mjs) + HTML entry resolution from `index.html`; [`check-frontend-bundle-size.test.mjs`](scripts/check-frontend-bundle-size.test.mjs) (`node --test`).

### Metrics (`npm run check:bundle`, gzip)

| Metric | Student | Teacher |
|--------|---------|---------|
| Entry (from `index.html`) | **8.40 KB** | **8.94 KB** |
| **firstLoadPublic** (entry + react) | **77.75 KB** | — |
| **firstLoadWithAuth** (entry + react + amplify) | **179.21 KB** | **179.34 KB** |
| `react-vendor` | 69.35 KB | 68.96 KB |
| `amplify-vendor` | 101.46 KB | 101.44 KB |
| Total JS (all chunks) | 217.21 KB (27) | 196.87 KB (11) |

**Rubric:** Public student path is **Good** (&lt;150 KB). Auth-path totals remain **Warning** (~179 KB) until `amplify-vendor` shrinks; CI enforces **180 KB** ceiling on `firstLoadWithAuth` (Good target **150 KB** documented in [`AGENTS.md`](AGENTS.md)).

### Verification

- `npm run test` — **479** tests; `node --test scripts/check-frontend-bundle-size.test.mjs` — 5 pass.
- Manual smoke (dev): public `/` should not fetch `amplify-vendor` until idle probe, login, or OAuth return.

### Review follow-ups (same day)

- [x] **`enable-oauth-listener`** — side-effect import in [`AuthShell.tsx`](frontend/src/components/auth/AuthShell.tsx); `configureAmplify()` runs synchronously when the auth chunk loads (not only in `useEffect`).
- [x] **Profile warm on public routes** — [`warmUserProfileOnce`](frontend/src/lib/auth-session-lazy.ts) after idle `probeSignedIn` in [`StudentHeader.tsx`](frontend/src/student-app/StudentHeader.tsx).
- [x] **CI** — [`.github/workflows/ci.yml`](.github/workflows/ci.yml) runs `node --test scripts/check-frontend-bundle-size.test.mjs`.
- [x] **Tests** — [`AuthShell.test.ts`](frontend/src/components/auth/AuthShell.test.ts), [`auth-session-lazy.test.ts`](frontend/src/lib/auth-session-lazy.test.ts).
- [x] **`ensureAmplifyConfigured`** in [`auth-session-lazy.ts`](frontend/src/lib/auth-session-lazy.ts) before `probeSignedIn` / `warmUserProfileOnce` on public routes; [`markUserProfileWarmed`](frontend/src/lib/auth-session-lazy.ts) dedupes `/users/me` with [`StudentProfileBootstrap`](frontend/src/components/auth/StudentProfileBootstrap.tsx).

---

## 2026-05-22 — Frontend bundle phase 2

### Phase 1 baseline (recap)

From the same day’s **route code splitting** slice ([section below](#2026-05-22--frontend-bundle-dead-hero-asset--route-code-splitting)): removed ~1.8 MB dead `hero-lab-coat.png`, `React.lazy` for non-shell routes, `RouteChunkFallback`. After lazy routes, **entry gzip** was still **~170 KB (student)** and **~161 KB (teacher)** because Amplify UI + React stayed in the eager main chunk; instructor hero still used a large PNG via monolithic `figma-mocks.ts`.

### Phase 2 changes

- [x] **Figma mocks split** — [`figma-mocks.data.ts`](frontend/src/lib/figma-mocks.data.ts) (strings/plans only) + [`figma-mocks.assets.ts`](frontend/src/lib/figma-mocks.assets.ts) (WebP import); data-only imports avoid pulling the image into unrelated chunks.
- [x] **Instructor hero WebP** — [`dr-bahaa-aburayya.webp`](frontend/src/assets/instructors/dr-bahaa-aburayya.webp) (~12.6 KB) replaces prior PNG in the student catalog bundle path.
- [x] **Lazy routes** — Carried from phase 1; student/teacher shells stay eager, feature pages async (see prior section).
- [x] **API module split** — [`frontend/src/lib/api/`](frontend/src/lib/api/) (`client`, `catalog`, `billing`, `questionBanks`, `session`, `types`); [`api.ts`](frontend/src/lib/api.ts) re-exports `./api/index`.
- [x] **`auth-ui` boundary** — [`auth-ui.ts`](frontend/src/lib/auth-ui.ts) re-exports `useAuthenticator` so route/shell code does not import `@aws-amplify/ui-react` from many files; Amplify UI stays in `amplify-vendor`.
- [x] **Vendor `manualChunks`** — [`vite.shared-chunks.ts`](frontend/vite.shared-chunks.ts): `react-vendor`, `amplify-vendor` (both [`vite.student.config.ts`](frontend/vite.student.config.ts) and [`vite.teacher.config.ts`](frontend/vite.teacher.config.ts)).

### Production metrics (`npm run build:all`, gzip via `node:zlib`)

| Metric | Student | Teacher |
|--------|---------|---------|
| Entry chunk | `student-*.js` | `teacher-*.js` |
| Entry gzip | **10.66 KB** | **10.42 KB** |
| `amplify-vendor` gzip | **101.44 KB** | **101.44 KB** |
| `react-vendor` gzip | **69.35 KB** | **68.96 KB** |
| Total JS gzip (all `.js` in `assets/`) | **215.69 KB** (23 chunks) | **195.85 KB** (9 chunks) |
| Instructor WebP in dist | **12,598 bytes** (`dr-bahaa-aburayya-*.webp`, student `assets/`) | — |

Compared to phase 1 entry gzip (~170 / ~161 KB), **first-load app entry is ~94% smaller**; vendor chunks now carry React and Amplify explicitly.

### CI bundle size guard

- Script: [`scripts/check-frontend-bundle-size.mjs`](../scripts/check-frontend-bundle-size.mjs) (run from `frontend/` after `npm run build:all`, or `npm run check:bundle`).
- CI: [`.github/workflows/ci.yml`](.github/workflows/ci.yml) frontend job — step **Frontend bundle size guard** after `build:all`, before Vitest.
- Thresholds (gzip): student/teacher **entry 15 KB**; **amplify-vendor 110 KB**; **react-vendor 75 KB** (per SPA). Exit **1** with label + actual vs max on breach; `--dry-run` prints sizes only.

### Verification

- `npm run lint`, `npm run knip`, `npm run test` (**457** tests), `npm run build:all`, `npm run check:bundle` — pass.

---

## 2026-05-22 — Frontend bundle: dead hero asset + route code splitting

### Completed

- [x] **Removed unused static asset** — Deleted [`frontend/public/hero-lab-coat.png`](frontend/public/hero-lab-coat.png) (~1.8 MB per SPA copy from `public/`); no code references. `public/` now only `favicon.svg` and `icons.svg`.
- [x] **Route loading UI** — [`RouteChunkFallback.tsx`](frontend/src/components/layout/RouteChunkFallback.tsx) + `LazyRoute` (`Suspense`); Vitest [`RouteChunkFallback.dom.test.tsx`](frontend/src/components/layout/RouteChunkFallback.dom.test.tsx).
- [x] **Student lazy routes** — [`student-app/App.tsx`](frontend/src/student-app/App.tsx): `React.lazy` for course detail, lesson auth, module quiz, login, account pages, billing return pages; shell/home/catalog/account layout stay eager.
- [x] **Teacher lazy routes** — [`teacher-app/App.tsx`](frontend/src/teacher-app/App.tsx): lazy course management, question banks (list + studio), payment setup; dashboard + auth shell eager.
- [x] **Route tests** — Updated [`App.dom.test.tsx`](frontend/src/student-app/App.dom.test.tsx) (11 tests) and [`teacher-app/App.dom.test.tsx`](frontend/src/teacher-app/App.dom.test.tsx) (6 tests) with `waitFor` for async chunks.

### Production bundle comparison (`npm run build:all`)

| SPA | Before (single entry, gzip) | After (main entry, gzip) | Notes |
|-----|----------------------------|--------------------------|--------|
| Student | ~211 KB | **170 KB** (`student-*.js`) | +8 named route chunks (e.g. `StudentLessonAuth` ~10 KB gzip) |
| Teacher | ~195 KB | **161 KB** (`teacher-*.js`) | +4 route chunks + shared `api-*.js` split |

Total JS per SPA is similar (code moved to async chunks); **first-load entry** is smaller. Main chunk still >500 KB minified (Amplify/auth in eager shell). Instructor placeholder PNG (`dr-bahaa-aburayya`) still bundled via [`figma-mocks.ts`](frontend/src/lib/figma-mocks.ts) — not in this change.

### Verification

- `npm run lint`, `npm run knip`, `npm run test` (452 tests), `npm run build:all` — pass.

---

## 2026-05-22 — Frontend bundle phase 2

### Phase 1 baseline (recap)

Slice 1 work ([section above](#2026-05-22--frontend-bundle-dead-hero-asset--route-code-splitting)): removed unused `hero-lab-coat.png`; lazy-loaded student/teacher route screens with `RouteChunkFallback`. **Before** single eager entries (~211 KB / ~195 KB gzip); **after phase 1** main `student-*` / `teacher-*` entries ~**170 KB** / ~**161 KB** gzip with code moved into named async route chunks. Amplify + React still lived in the eager shell.

### Phase 2 changes

- [x] **Figma mocks split** — [`figma-mocks.data.ts`](frontend/src/lib/figma-mocks.data.ts) (pricing/instructor copy) + [`figma-mocks.assets.ts`](frontend/src/lib/figma-mocks.assets.ts) (WebP import only where the hero image is needed).
- [x] **Instructor WebP** — [`dr-bahaa-aburayya.webp`](frontend/src/assets/instructors/dr-bahaa-aburayya.webp) replaces bundled PNG; emitted as a hashed asset chunk (student build only).
- [x] **Lazy routes** — Retained from phase 1; student/teacher `App.tsx` keep `React.lazy` for non-shell routes.
- [x] **API module split** — [`frontend/src/lib/api/`](frontend/src/lib/api/) (`client`, `session`, `catalog`, `billing`, `questionBanks`, `types`); barrel [`api.ts`](frontend/src/lib/api.ts) re-exports for callers.
- [x] **Auth UI split** — [`auth-ui.ts`](frontend/src/lib/auth-ui.ts) for Amplify UI–adjacent helpers; keeps auth config in [`auth.ts`](frontend/src/lib/auth.ts).
- [x] **Vendor `manualChunks`** — [`vite.shared-chunks.ts`](frontend/vite.shared-chunks.ts): `react-vendor`, `amplify-vendor`; wired in both Vite configs.
- [x] **CI bundle guard** — [`scripts/check-frontend-bundle-size.mjs`](../scripts/check-frontend-bundle-size.mjs); CI step after `npm run build:all` in [`.github/workflows/ci.yml`](.github/workflows/ci.yml); local `npm run check:bundle`.

### Metrics (`npm run build:all` + bundle guard)

| Metric | Student | Teacher |
|--------|---------|---------|
| Entry chunk (`student-*` / `teacher-*`, gzip) | **10.66 KB** (`student-CW_RLyCI.js`) | **10.42 KB** (`teacher-CdwyzAWI.js`) |
| `amplify-vendor` (gzip) | **101.44 KB** | **101.44 KB** |
| `react-vendor` (gzip) | **69.35 KB** | **68.96 KB** |
| Total JS gzip (all `assets/*.js`) | **215.69 KB** (23 chunks) | **195.85 KB** (9 chunks) |
| Instructor WebP (raw bytes, student dist) | **12,598** (`dr-bahaa-aburayya-*.webp`) | — (not in teacher build) |

Vite build log gzip (same build): entry **10.95 KB** / **10.72 KB**; `amplify-vendor` **104.61 KB**; `react-vendor` **71.80 KB** / **71.41 KB**.

### Bundle guard thresholds (gzip)

| Check | Max |
|-------|-----|
| Student entry | 15 KB |
| Teacher entry | 15 KB |
| `amplify-vendor` (each SPA) | 110 KB |
| `react-vendor` (each SPA) | 75 KB |

Script: `node scripts/check-frontend-bundle-size.mjs` (from repo root) or `npm run check:bundle` from `frontend/`. Pass `--dry-run` to print sizes without failing.

### Verification

- `npm run lint`, `npm run knip`, `npm run test` (**457** tests), `npm run build:all`, `npm run check:bundle` — pass.

---

## 2026-05-19 — WS8 billing ops pre-go-live (immediate provider cancel)

### Completed

- [x] **Immediate provider cancel** — `POST /billing/cancel-subscription` invokes `cancel_agreement` after catalog `billing.cancel_at_period_end` ([`billing_edge/handler.py`](infrastructure/lambda/billing_edge/handler.py)); catalog returns `providerSubscriptionId` ([`manage_service.py`](infrastructure/lambda/catalog/services/subscription/manage_service.py), [`repo.py`](infrastructure/lambda/catalog/services/subscription/repo.py)).
- [x] **PayTabs adapter** — `PayTabsAdapter.cancel_agreement` POST `payment/agreement/cancel` ([`paytabs_adapter.py`](infrastructure/lambda/billing_edge/providers/paytabs_adapter.py)); mock no-op.
- [x] **Provider failure** — **502** `provider_cancel_failed` when PayTabs cancel fails after RDS cancel.
- [x] **Removed reactivate** — `POST /billing/reactivate-subscription`, `resume_agreement`, `canReactivate`, frontend reactivate UI; api-stack deployment **V31**.
- [x] **Checkout** — Removed **`reactivation_required`**; canceled-in-period → **409 `already_subscribed`**.
- [x] **Fulfillment** — Removed W7-P3c renewal clobber skip ([`fulfillment_repo.py`](infrastructure/lambda/billing_fulfillment/fulfillment_repo.py)).
- [x] **Ops** — `BillingEdgeErrorAlarm` → shared SNS ([`payments-stack.yaml`](infrastructure/templates/payments-stack.yaml)); [`infrastructure/docs/billing-ops-runbook.md`](infrastructure/docs/billing-ops-runbook.md).
- [x] **Tests** — Unit + integration [`test_billing_manage_e2e.py`](tests/integration/test_billing_manage_e2e.py) rewritten (no reactivate).
- **Child plan** — [`plans/billing-workstream-8-billing-ops-pre-go-live.md`](plans/billing-workstream-8-billing-ops-pre-go-live.md).

### Operator

- Pre-rollout unchanged: **`PAYTABS_USE_MOCK=true`** dev + prod until **[WS9](plans/billing-workstream-9-paytabs-live-go-live.md)**.

---

## 2026-05-18 — Billing workstream split (WS8 / WS9 / WS10)

Planning: former mega-plan **WS8 go-live** split into **[WS8](plans/billing-workstream-8-billing-ops-pre-go-live.md)** (ops, mock on) and **[WS9](plans/billing-workstream-9-paytabs-live-go-live.md)** (live PayTabs). Former **WS9 ADR/docs** → **[WS10](plans/billing-workstream-10-adr-contract-documentation.md)**.

---

## 2026-05-18 — WS7 subscription manage + reactivate

### Completed

- [x] **Read API** — `GET /billing/subscription` on **catalog** ([`services/subscription/controller.py`](infrastructure/lambda/catalog/services/subscription/controller.py), [`manage_service.py`](infrastructure/lambda/catalog/services/subscription/manage_service.py)); manage-contract shape (`canCancel`, `canReactivate`, `cancelAtPeriodEnd`, billing summary); **404** `not_subscribed` for none/incomplete/expired.
- [x] **Cancel / reactivate** — `POST /billing/cancel-subscription` and `POST /billing/reactivate-subscription` on **billing edge** ([`handler.py`](infrastructure/lambda/billing_edge/handler.py)) → catalog internal invoke ([`internal_manage.py`](infrastructure/lambda/catalog/services/subscription/internal_manage.py)); port `cancel_agreement` / `resume_agreement` (mock; live PayTabs cancel deferred to **WS8**).
- [x] **Fulfillment guard (W7-P3c)** — Skip renewal/activate IPN writes that would undo `canceled` + `cancel_at_period_end` ([`fulfillment_repo.py`](infrastructure/lambda/billing_fulfillment/fulfillment_repo.py)); unit [`test_fulfillment_skip_renewal_when_cancel_at_period_end.py`](tests/unit/billing_fulfillment/test_fulfillment_skip_renewal_when_cancel_at_period_end.py).
- [x] **IaC** — [`api-stack.yaml`](infrastructure/templates/api-stack.yaml) routes for subscription read + cancel/reactivate; payments stack catalog invoke for manage.
- [x] **Student SPA** — [`/account`](frontend/src/student-app/App.tsx) shell ([`AccountLayout.tsx`](frontend/src/pages/account/AccountLayout.tsx)): **Profile** ([`AccountProfilePage.tsx`](frontend/src/pages/account/AccountProfilePage.tsx)), **Manage subscription** ([`AccountSubscriptionPage.tsx`](frontend/src/pages/account/AccountSubscriptionPage.tsx)); header link; [`api.ts`](frontend/src/lib/api.ts) + reactivation hint ([`ReactivationRequiredSubscribeHint.tsx`](frontend/src/lib/ReactivationRequiredSubscribeHint.tsx)).
- [x] **Tests** — Unit: billing edge cancel/reactivate/authz, catalog GET + internal cancel/reactivate, deferred PayTabs cancel note ([`test_deferred_paytabs_cancel_note.py`](tests/unit/billing/test_deferred_paytabs_cancel_note.py)); WS6 regression ([`test_checkout_reactivation_required.py`](tests/unit/billing/test_checkout_reactivation_required.py), [`test_subscribe_contract_gate_order.py`](tests/unit/billing/test_subscribe_contract_gate_order.py)). Integration: [`test_billing_manage_e2e.py`](tests/integration/test_billing_manage_e2e.py).
- **Child plan** — [`plans/billing-workstream-7-subscription-manage-reactivate.md`](plans/billing-workstream-7-subscription-manage-reactivate.md).

### Operator (manual)

- Deploy catalog + payments + student SPA after merge; confirm migration **011**/**012** on RDS.
- Pre-rollout: **`PAYTABS_USE_MOCK=true`**; PayTabs **`cancel_agreement` on student cancel** (**WS8**); mock→live flip (**WS9**).

### Deferred (not WS7)

- Billing ops pre-go-live: immediate `cancel_agreement` + adapter (**[WS8](plans/billing-workstream-8-billing-ops-pre-go-live.md)**).
- Live PayTabs keys, IPN, smoke (**[WS9](plans/billing-workstream-9-paytabs-live-go-live.md)** — blocked on merchant account).
- Full billing API table in docs (**[WS10](plans/billing-workstream-10-adr-contract-documentation.md)**).

---

## 2026-05-18 — WS6 student subscribe + paywall UI

### Completed

- [x] **Checkout API** — `POST /billing/checkout-session` on **billing edge** ([`handler.py`](infrastructure/lambda/billing_edge/handler.py)); gates **`billing_unconfigured` → `reactivation_required` → `already_subscribed` → 200** per [`subscribe-contract-v1.md`](plans/billing/subscribe-contract-v1.md); mock/live HPP via provider port.
- [x] **Catalog precheck (internal invoke)** — [`internal_checkout.py`](infrastructure/lambda/catalog/services/subscription/internal_checkout.py) + [`checkout_service.py`](infrastructure/lambda/catalog/services/subscription/checkout_service.py): `requires_reactivation_for_checkout` before `has_checkout_blocking_subscription`; **upsert `incomplete`** before edge calls PayTabs (double-click idempotency).
- [x] **IaC** — [`payments-stack.yaml`](infrastructure/templates/payments-stack.yaml) catalog invoke IAM; [`deploy-backend.yml`](.github/workflows/deploy-backend.yml) / [`deploy-payments.sh`](scripts/deploy-payments.sh) wiring.
- [x] **Price** — migration **012** (`amount_minor = 50000` for `monthly_all_access`); UI **50 JOD / month** ([`subscribeCopy.ts`](frontend/src/lib/subscribeCopy.ts)).
- [x] **Student SPA** — Paywall on [`CourseDetailPage.tsx`](frontend/src/pages/CourseDetailPage.tsx) / [`LessonPlayerPage.tsx`](frontend/src/pages/LessonPlayerPage.tsx); **`/billing/success`** and **`/billing/cancel`** ([`BillingSuccessPage.tsx`](frontend/src/pages/BillingSuccessPage.tsx), [`BillingCancelPage.tsx`](frontend/src/pages/BillingCancelPage.tsx)); [`api.ts`](frontend/src/lib/api.ts) + [`apiUserMessages.ts`](frontend/src/lib/apiUserMessages.ts) for subscribe errors.
- [x] **Tests** — Unit: [`tests/unit/billing/`](tests/unit/billing/) (gate order, `reactivation_required`, subscribe contract); catalog checkout block + internal invoke under [`tests/unit/catalog/`](tests/unit/catalog/). Integration: [`test_billing_checkout_e2e.py`](tests/integration/test_billing_checkout_e2e.py).
- **Child plan** — [`plans/billing-workstream-6-student-subscribe-paywall-ui.md`](plans/billing-workstream-6-student-subscribe-paywall-ui.md).

### Operator (manual)

- Apply migration **012** on dev/prod RDS; deploy payments + catalog + student SPA after merge.
- Pre-rollout: **`PAYTABS_USE_MOCK=true`** on dev and prod; IPN remains source of truth for access after checkout.

### Deferred (not WS6)

- Subscription manage/reactivate → **WS7** (shipped same day; see entry above).
- Billing ops pre-go-live (**WS8**); live PayTabs (**WS9**).
- Full billing API table in docs (**WS10**).

---

## 2026-05-18 — WS5 catalog subscription access (`has_course_access`)

### Completed

- [x] **Subscription module** — [`services/subscription/`](infrastructure/lambda/catalog/services/subscription/) (`ports.py`, `repo.py`, `service.py`): `has_granting_subscription` + `has_course_access` per [`access-policy-v1.md`](plans/billing/access-policy-v1.md); `CourseAccessPort` wired in [`bootstrap.py`](infrastructure/lambda/catalog/bootstrap.py).
- [x] **Consumers** — [`course_management/service.py`](infrastructure/lambda/catalog/services/course_management/service.py) and [`progress/service.py`](infrastructure/lambda/catalog/services/progress/service.py) use subscription (not enrollment) for lesson/playback/progress gates; progress admin bypass; course detail **`hasAccess`** + deprecated **`enrolled`** alias.
- [x] **Enroll blocked** — `POST /courses/{id}/enroll` → **403** `subscription_required` (no `put_enrollment` grant).
- [x] **Boundaries** — [`check_lambda_boundaries.py`](scripts/check_lambda_boundaries.py) allows `subscription/repo.py` for psycopg2.
- [x] **Tests** — Unit: [`tests/unit/catalog/test_subscription_*.py`](tests/unit/catalog/), [`tests/unit/services/course_management/`](tests/unit/services/course_management/), [`tests/unit/services/progress/`](tests/unit/services/progress/). Integration: [`tests/integration/helpers/billing_access.py`](tests/integration/helpers/billing_access.py) mock IPN + seed plan IDs from migration **011**; regression updates in enrollment/progress/playback/question-bank integration tests.
- **Child plan** — [`plans/billing-workstream-5-catalog-has-course-access.md`](plans/billing-workstream-5-catalog-has-course-access.md).

### Operator (manual)

- Confirm migration **011** on dev/prod RDS; deploy catalog after merge.
- Integration: existing Cognito trio + `INTEGRATION_BILLING_ENV` (default `dev`); mock IPN uses seed plan `a0000000-…0011` (dev) or `…0012` (prod).

### Deferred (not WS5)

- Subscription read/manage → **WS7** (shipped 2026-05-18); billing API docs (**WS10**). *(Student checkout / paywall → **WS6**, shipped same day.)*

---

## 2026-05-18 — WS4 teacher merchant setup (payout signal, subscribe contract)

### Completed

- [x] **Merchant status API** — `GET /billing/merchant/status` on **catalog** Lambda (`services/billing_merchant/`); Cognito + teacher-only via `BILLING_TEACHER_SUB`; reads `teacher_merchant_accounts` (`payout_ready`, `provider_profile_id`, checklist fields).
- [x] **Teacher SPA** — [`TeacherPaymentSetup.tsx`](frontend/src/pages/TeacherPaymentSetup.tsx) at **`/settings/payments`** (teacher-app route + header nav); `getMerchantStatus()` in [`frontend/src/lib/billing.ts`](frontend/src/lib/billing.ts); Vitest checklist states.
- [x] **Pre-rollout mock parity** — **`PAYTABS_USE_MOCK=true`** on **dev and prod** when flag set: [`edge_config.py`](infrastructure/lambda/billing_edge/edge_config.py) uses mock on prod with explicit flag; [`deploy-backend.yml`](.github/workflows/deploy-backend.yml) passes var to both deploy jobs.
- [x] **Subscribe contract (Q4)** — No **`payout_not_ready`** / `PAYOUT_READY` on checkout; normative gates in [`subscribe-contract-v1.md`](plans/billing/subscribe-contract-v1.md) (WS4: `billing_unconfigured` → `already_subscribed`; **WS6** added `reactivation_required` before `already_subscribed`); [`test_subscribe_contract_ws4.py`](tests/unit/billing/test_subscribe_contract_ws4.py).
- [x] **Merchant RDS sync** — [`billing-sync-merchant-account.sh`](scripts/billing-sync-merchant-account.sh) + [`billing_sync_merchant_account.py`](scripts/billing_sync_merchant_account.py): UPSERT `teacher_sub` / `provider_profile_id`; **`payout_ready` unchanged on conflict**; invoked from [`deploy-payments.sh`](scripts/deploy-payments.sh).
- [x] **IaC + tests** — [`api-stack.yaml`](infrastructure/templates/api-stack.yaml) merchant route → catalog; catalog env `BILLING_TEACHER_SUB`; unit tests under [`tests/unit/catalog/`](tests/unit/catalog/) and [`tests/unit/billing/`](tests/unit/billing/).
- [x] **Operator script (optional)** — [`billing-mark-payout-ready.sh`](scripts/billing-mark-payout-ready.sh) sets RDS `payout_ready=true` for **teacher checklist UI only** (not a student gate).
- **Child plan** — [`plans/billing-workstream-4-teacher-merchant-setup-payout-ready.md`](plans/billing-workstream-4-teacher-merchant-setup-payout-ready.md).

### Operator (manual)

- Set GitHub Environment variables on **dev** and **prod**: **`BILLING_TEACHER_SUB`** (teacher Cognito `sub`), **`PAYTABS_USE_MOCK=true`** (pre-rollout; both envs).
- PayTabs registration / live test charge deferred to **Workstream 9**; mock + placeholders until §0.9 go-live; **WS8** ops/scheduler without account.
- Optional: after test IPN, run `billing-mark-payout-ready.sh` for teacher checklist; confirm status API does **not** gate student subscribe.

### Deferred (not WS4 blockers)

- Live test charge visible in PayTabs Dashboard (**WS9** / when keys exist).
- Optional fulfillment `payout.ready` → RDS (**W4-P6**).

---

## 2026-05-18 — WS3 IPN webhooks + async fulfillment

### Completed

- [x] **Webhook edge** — Verify PayTabs Signature → map IPN to neutral domain events → **SQS enqueue**; HTTP **200 only after durable `SendMessage`** (replaces WS2 `501` on `POST /webhooks/payments/paytabs`). Invalid signature → **401**; environment mismatch in `cart_id` → **400**; unsupported `tran_type` with subscription `cart_id` → **400**.
- [x] **Domain contract** — `v1|{environment}|{user_sub}|{plan_id}` metadata; `provider_event_id` dedupe; SQS body schema v1 (no raw PayTabs JSON in queue).
- [x] **Fulfillment** — VPC Lambda: idempotent `payment_webhook_events` insert + `user_subscriptions` updates per [`access-policy-v1.md`](plans/billing/access-policy-v1.md); `ReportBatchItemFailures`; `psycopg2` packaged in deploy zip.
- [x] **IaC** — Fulfillment `DB_*` + `DEPLOYMENT_ENVIRONMENT` on [`payments-stack.yaml`](infrastructure/templates/payments-stack.yaml); **DLQ CloudWatch alarm** + optional `BILLING_FULFILLMENT_ALERT_EMAIL` via [`deploy-backend.sh`](scripts/deploy-backend.sh) / deploy workflow; `deploy-payments.sh` fails when `PAYTABS_SERVER_KEY` empty after hydration; placeholder SM upsert for `streammycourse/paytabs/{dev,prod}` in [`.github/workflows/deploy-backend.yml`](.github/workflows/deploy-backend.yml).
- [x] **Tests** — [`tests/unit/billing/`](tests/unit/billing/) (109+ billing-related unit tests with deploy contract); skipped integration placeholder [`test_billing_ipn_fulfillment.py`](tests/integration/test_billing_ipn_fulfillment.py) for WS8. Fulfillment modules named `fulfillment_config` / `fulfillment_repo` to avoid pytest import clashes with catalog.
- **Child plan** — [`plans/billing-workstream-3-ipn-webhooks-async-fulfillment.md`](plans/billing-workstream-3-ipn-webhooks-async-fulfillment.md).

### Operator (manual)

- Register dev + prod IPN URLs in PayTabs Dashboard (see child plan).
- Redeploy payments stack after merge so fulfillment receives RDS env vars.
- Set GitHub Environment var `BILLING_FULFILLMENT_ALERT_EMAIL` (optional) and confirm SNS email subscription for DLQ alarms.

---

## 2026-05-18 — WS2 payments infrastructure (PayTabs port, mock mode)

### Completed

- [x] **Stack** — [`payments-stack.yaml`](infrastructure/templates/payments-stack.yaml) / **`StreamMyCourse-Payments-{dev|prod}`** (billing edge Lambda + SQS fulfillment queue/worker); distinct from [`billing-alarm.yaml`](infrastructure/templates/billing-alarm.yaml) (monthly **cost** alarm only) and `deploy.ps1 -Template billing`.
- [x] **Mock posture** — `MockPayTabsAdapter` + `PAYTABS_USE_MOCK` until PayTabs merchant registration unblocks live HPP; prod never mock; missing credentials → `503 billing_unconfigured`.
- [x] **API routes** — [`api-stack.yaml`](infrastructure/templates/api-stack.yaml): `POST /billing/checkout-session` (Cognito), `POST /webhooks/payments/paytabs` (public IPN).
- [x] **Secrets** — PayTabs keys path **`streammycourse/paytabs/{env}`** (dev/prod); edge role `secretsmanager:GetSecretValue` on `streammycourse/paytabs/*`.
- [x] **Boundaries** — [`scripts/check_lambda_boundaries.py`](scripts/check_lambda_boundaries.py) scans `billing_edge/**` and `billing_fulfillment/**` (no `boto3` on edge WS2; `boto3` only in fulfillment `worker.py` when added; HTTP client only in `paytabs_adapter.py`).
- [x] **Unit tests** — [`tests/unit/billing/`](tests/unit/billing/), deploy workflow + cfn-lint contract tests.
- **Child plan** — [`plans/billing-workstream-2-payments-infrastructure-paytabs-port.md`](plans/billing-workstream-2-payments-infrastructure-paytabs-port.md); mega-plan [`plans/billing-subscription-mega-plan.md`](plans/billing-subscription-mega-plan.md).

---

## 2026-05-18 — WS1 — Billing access policy + RDS schema (pre-release)

### Completed

- [x] **Migration** — [`011_billing_subscription.sql`](infrastructure/database/migrations/011_billing_subscription.sql): `subscription_plans`, `teacher_merchant_accounts`, `user_subscriptions`, `payment_webhook_events`.
- [x] **Policy doc** — [`access-policy-v1.md`](plans/billing/access-policy-v1.md): subscription-only, monthly JOD, Jordan, no `BILLING_ENABLED`.
- [x] **Deploy bundle** — migration `011` in [`.github/workflows/deploy-backend.yml`](.github/workflows/deploy-backend.yml), [`scripts/deploy-rds-stack.sh`](scripts/deploy-rds-stack.sh), and [`infrastructure/deploy.ps1`](infrastructure/deploy.ps1) dev+prod schema lists.
- [x] **Schema integrity** — `user_subscriptions` composite FK `(plan_id, environment)` → `subscription_plans (id, environment)`; seed `plan_key` `monthly_all_access`.
- [x] **Unit tests** — [`test_rds_schema_apply.py`](tests/unit/test_rds_schema_apply.py).
- **Pre-release** — zero users; WS5 enforces access before launch.
- **Out of scope this PR** — catalog gates (WS5), PayTabs (WS2+).

---

## 2026-05-17 — Draggable mobile curriculum bottom sheet

### Completed

- [x] **Snap math** — [`bottomSheetSnap.ts`](frontend/src/lib/bottomSheetSnap.ts): partial cap (88% viewport, max 720px), drag-relative dismiss/expand thresholds; unit tests in [`bottomSheetSnap.test.ts`](frontend/src/lib/bottomSheetSnap.test.ts).
- [x] **Component** — [`DraggableBottomSheet.tsx`](frontend/src/components/layout/DraggableBottomSheet.tsx): drag handle, partial/full snaps, keyboard (Arrow up/down, Escape), deferred height measure with safe listener cleanup; DOM tests in [`DraggableBottomSheet.dom.test.tsx`](frontend/src/components/layout/DraggableBottomSheet.dom.test.tsx).
- [x] **Lesson player** — [`LessonPlayerMobileView.tsx`](frontend/src/pages/lesson-player/LessonPlayerMobileView.tsx) replaces static overlay; [`LessonPlayerPage.dom.test.tsx`](frontend/src/pages/LessonPlayerPage.dom.test.tsx) asserts drag handle `role="slider"`.

---

## 2026-05-17 — Question bank duplicate MCQ option key guard

### Completed

- [x] **Validation** — [`mcq_validation.py`](infrastructure/lambda/catalog/services/question_banks/mcq_validation.py): `validate_mcq_options_json` rejects duplicate non-empty option keys (`400` `optionsJson must not contain duplicate option keys`); applies on create/update/publish paths via existing callers.
- [x] **Tests** — [`test_mcq_validation.py`](tests/unit/services/question_banks/test_mcq_validation.py), [`test_question_bank_service.py`](tests/unit/services/question_banks/test_question_bank_service.py).
- [x] **Studio UX** — [`apiUserMessages.ts`](frontend/src/lib/apiUserMessages.ts): maps duplicate-key errors to friendly copy (no raw `optionsJson` in UI); rule ordered before generic options-json message.

---

## 2026-05-17 — Student courses UI restyle and route consolidation

### Completed

- [x] **Routes** — [`App.tsx`](frontend/src/student-app/App.tsx): **`/courses`** → enrolled hub ([`MyCoursePage.tsx`](frontend/src/pages/MyCoursePage.tsx)); **`/details`** marketing page; legacy **`/catalog`**, **`/my-course`**, and **`/course`** redirect. Removed standalone [`CourseCatalogPage`](frontend/src/pages/CourseCatalogPage.tsx) and catalog card components.
- [x] **Header** — [`StudentHeader.tsx`](frontend/src/student-app/StudentHeader.tsx): Home / Details / Pricing / Courses nav aligned with new paths.
- [x] **Course detail** — [`CourseDetailPage.tsx`](frontend/src/pages/CourseDetailPage.tsx): Home-style hero, stats strip, flowing curriculum layout; error-safe hero title and hidden stats on load failure; [`PricingSection`](frontend/src/components/course/PricingSection.tsx) `band` variant.
- [x] **Lesson player** — [`quizScoreDisplay.ts`](frontend/src/lib/quizScoreDisplay.ts): colored score pill thresholds and singular/plural question count in module quiz sidebar row.
- [x] **Lesson player (mobile)** — [`LessonPlayerMobileView.tsx`](frontend/src/pages/lesson-player/LessonPlayerMobileView.tsx) below `md`; shared chrome in [`lessonPlayerUi.tsx`](frontend/src/pages/lesson-player/lessonPlayerUi.tsx); [`useMediaQuery.ts`](frontend/src/lib/useMediaQuery.ts) + `readMdUpMatch`; sticky lesson header under site nav; no nested scroll in lesson details; desktop sidebar hamburger only when collapsed; dismissed sidebar preserved across breakpoint changes.
- [x] **Lesson player (module quiz nav)** — [`resolveNextModuleQuizHref`](frontend/src/pages/lesson-player/lessonPlayerUi.tsx) / [`resolvePrevModuleQuizHref`](frontend/src/pages/lesson-player/lessonPlayerUi.tsx): **Next** after the last lesson in a module targets the current module quiz, then quiz-only modules before the next module with lessons; **Previous** from the first lesson in a module targets the prior module quiz (including quiz-only modules). Wired on desktop header, playback nav, and mobile footer; unit + DOM tests.
- [x] **Docs** — [`design.md`](design.md) student route table and frontend tree updated.

### Verify

- [ ] `cd frontend && npm ci && npm run lint && npm run test && npm run build:all`

---

## 2026-05-16 — Module quiz latest score on course modules list

### Completed

- [x] **`moduleQuiz.latestScorePercent`** — [`GET /courses/{id}/modules`](design.md): optional whole percent (half away from zero) when the viewer has a latest submitted attempt; batch-loaded in [`bootstrap.py`](infrastructure/lambda/catalog/bootstrap.py) via [`list_latest_submission_scores_for_course`](infrastructure/lambda/catalog/services/question_banks/rds_repo.py).
- [x] **Lesson player sidebar** — [`LessonPlayerPage.tsx`](frontend/src/pages/LessonPlayerPage.tsx) shows the percent under the Quiz pill when present.
- [x] **Tests** — integration [`test_module_list_includes_latest_score_percent_after_submit`](tests/integration/test_question_bank_visibility.py); unit coverage for rounding, adapter merge, and RDS query.
- [x] **Review follow-up** — `deleteQuestionBankQuestion` error context in question bank studio; [`design.md`](design.md) QB-D contract updated.

---

## 2026-05-16 — Frontend API error sanitization and question bank UX

### Completed

- [x] **`catalogApiUserMessage`** — [`apiUserMessages.ts`](frontend/src/lib/apiUserMessages.ts): maps technical catalog API errors to plain-language copy; context-specific fallbacks; passive voice (no “we”); blocks field names and opaque status strings. Re-exported from [`questionBankErrors.ts`](frontend/src/lib/questionBankErrors.ts) for question-bank call sites.
- [x] **App-wide wiring** — course management, instructor dashboard, student catalog, lesson player, module quiz, learn redirect, and teacher role gate use the sanitizer instead of raw `err.message`.
- [x] **Question bank studio** — hide raw bank/module IDs in list and studio; friendly Draft/Published labels; linked-module panel; publish uses attached module (no module dropdown); required correct answer on add question.
- [x] **Quiz navigation** — [`moduleQuizNavigation.ts`](frontend/src/lib/moduleQuizNavigation.ts): “Back” from module quiz returns to lesson player when possible.
- [x] **Review follow-up** — no verbatim pass-through of unmapped API text; operation-specific contexts (quiz, question banks, attach module quiz); `LearnRedirectPage` and module quiz retake/submit guard state updates after unmount; quiz `returnTo` validated against loaded lessons; publish warning when multiple module links exist.
- [x] **Review follow-up (lifecycle + copy)** — `LearnRedirectPage` aborts after each await; `moduleQuizBackLabel` for back link text; studio/list `mountedRef` / `cancelled` guards; linked-module multi-link warning; DOM tests use matching error contexts.
- [x] **Studio reload generation** — `QuestionBankStudioPage` `loadGenerationRef` invalidates in-flight `reload()` when `bankId` changes or the page unmounts.

### Verify

```bash
cd frontend && npm run lint && npm run knip && npm run build:all && npm run test
```

---

## 2026-05-16 — Module quiz retake random redraw

### Completed

- [x] **Retake redraw** — [`service.py`](infrastructure/lambda/catalog/services/question_banks/service.py) `_retake_with_redraw` + [`rds_repo.py`](infrastructure/lambda/catalog/services/question_banks/rds_repo.py) `redraw_binding_and_insert_attempt`: `POST .../quiz/start` with `retake: true` after submit draws a fresh **N** from the current published bank, replaces binding, and shuffles presentation (§8.4).
- [x] **`latest_results` fix** — recap uses the submitted attempt’s question order / grading rows, not stale binding ids after a redraw ([`test_latest_results_uses_submission_question_order_not_binding`](tests/unit/services/question_banks/test_question_bank_attempts.py)).
- [x] **Submit set assert** — `submit_module_quiz` rejects when attempt shuffle ids ≠ current binding (`409` *does not match current question set*); covered in [`test_question_bank_submit.py`](tests/unit/services/question_banks/test_question_bank_submit.py).
- [x] **Docs + student copy** — [`plans/question-banks-requirements.md`](plans/question-banks-requirements.md) §8.2/§8.4/§9.5/§12/§13; [`design.md`](design.md) `quiz/start` binding bullet; [`ModuleQuizPage.tsx`](frontend/src/pages/ModuleQuizPage.tsx) retake helper text.

### Files touched (production slice, prior to this doc/copy pass)

- [`infrastructure/lambda/catalog/services/question_banks/service.py`](infrastructure/lambda/catalog/services/question_banks/service.py)
- [`infrastructure/lambda/catalog/services/question_banks/rds_repo.py`](infrastructure/lambda/catalog/services/question_banks/rds_repo.py)
- [`tests/unit/services/question_banks/test_question_bank_attempts.py`](tests/unit/services/question_banks/test_question_bank_attempts.py)
- [`tests/unit/services/question_banks/test_question_bank_submit.py`](tests/unit/services/question_banks/test_question_bank_submit.py)
- [`tests/integration/test_question_bank_submit.py`](tests/integration/test_question_bank_submit.py)

### Verify

```bash
python -m pytest tests/unit/services/question_banks/test_question_bank_attempts.py tests/unit/services/question_banks/test_question_bank_submit.py -q
cd frontend && npm run test -- ModuleQuizPage.dom.test.tsx -q
```

---

## 2026-05-16 — One module per question bank

### Completed

- [x] **Partial unique index** — [`006_question_banks_module_quizzes.sql`](infrastructure/database/migrations/006_question_banks_module_quizzes.sql): `uq_module_quizzes_course_question_bank`; applied on dev/prod via query-rds.
- [x] **Service + repo** — pre-check in [`service.py`](infrastructure/lambda/catalog/services/question_banks/service.py) and unique-constraint mapping in [`rds_repo.py`](infrastructure/lambda/catalog/services/question_banks/rds_repo.py) for **409** `conflict` when a bank is already linked to a different module.
- [x] **Teacher UI** — [`CourseManagementModuleQuizPanel`](frontend/src/components/course/CourseManagementModuleQuizPanel.tsx) filters the attach picker so banks already linked elsewhere in the course are not offered.
- [x] **Integration test** — [`tests/integration/test_question_bank_one_bank_per_module.py`](tests/integration/test_question_bank_one_bank_per_module.py).

---

## 2026-05-16 — CI security scanner baseline

### Completed

- [x] **Security CI gate** — [`.github/workflows/ci.yml`](.github/workflows/ci.yml) adds a **Security scans** job with `npm audit --audit-level=high`, **Checkov** CloudFormation scanning, **pip-audit** across Python requirement files, and **Gitleaks** Git secret scanning via [`.gitleaks.toml`](.gitleaks.toml).
- [x] **Checkov baseline** — [`.checkov.yaml`](.checkov.yaml) documents current MVP hardening skips so new unbaselined CloudFormation findings fail CI while known backlog items remain visible.
- [x] **RDS TLS enforcement** — [`rds-stack.yaml`](infrastructure/templates/rds-stack.yaml) sets `rds.force_ssl: '1'`; catalog Lambda already connects with `sslmode=require`, so the database now rejects accidental plaintext clients.
- [x] **Agent workflow updates** — [`.cursor/skills/security-scans/SKILL.md`](.cursor/skills/security-scans/SKILL.md), [`commit`](.cursor/skills/commit/SKILL.md), [`review-and-commit`](.cursor/skills/review-and-commit/SKILL.md), and [`watch-ci-after-push`](.cursor/skills/watch-ci-after-push/SKILL.md) now include the security scanner workflow.
- [x] **Dependency audit cleanup** — [`frontend/package-lock.json`](frontend/package-lock.json) refreshed by `npm audit fix` to remove the high-severity `fast-xml-builder` advisory pulled through Amplify storage.

### Verify

```bash
cd frontend && npm audit --audit-level=high
python -m checkov.main --config-file .checkov.yaml --skip-download
gitleaks git . --config .gitleaks.toml --redact --no-banner --verbose --log-opts=HEAD
```

`pip-audit` was not run locally because this Windows environment only exposes Python 3.14 and the repo/CI scanner uses Python 3.11 wheels for `psycopg2-binary`.

---

## 2026-05-16 — Question bank names contract and final verification

### Completed

- [x] **API contract docs** — [`design.md`](design.md) §7 now records named question-bank create/list/rename behavior: `POST /courses/{courseId}/question-banks` requires `{ "name": "..." }` and returns `{ "questionBankId", "name" }`; `GET /courses/{courseId}/question-banks` includes `name`; `PATCH /courses/{courseId}/question-banks/{questionBankId}` renames DRAFT or PUBLISHED banks and returns the same write shape.
- [x] **MVP baseline docs** — [`design.md`](design.md) §13 and [`roadmap.md`](roadmap.md) MVP baseline now mention stored publisher-editable names folded into [`006_question_banks_module_quizzes.sql`](infrastructure/database/migrations/006_question_banks_module_quizzes.sql), API **CatalogApiDeploymentV27**, and that student quiz routes remain bank-name-free.
- [x] **Behavioral decisions captured** — names are trimmed, non-empty, max 80 chars, not unique, and editable after publish; older rows keep UI/API fallback behavior where applicable.

### Verify

```bash
python -m pytest tests/unit/services/question_banks/ -q
python scripts/check_lambda_boundaries.py
cd frontend && npm run test -- src/lib/api.questionBanks.test.ts src/pages/QuestionBanksListPage.dom.test.tsx src/pages/QuestionBankStudioPage.dom.test.tsx src/pages/CourseManagement.dom.test.tsx
cd frontend && npm run lint
```

Integration tests requiring Cognito/dev-stack secrets were not run in this docs/final-verification slice.

---

## 2026-05-15 — Frontend Epic 5: smoke checklist notes and docs closure

### Completed

- [x] **Route hardening coverage** — [`frontend/src/pages/CourseManagement.dom.test.tsx`](frontend/src/pages/CourseManagement.dom.test.tsx) and [`frontend/src/teacher-app/App.dom.test.tsx`](frontend/src/teacher-app/App.dom.test.tsx) cover the teacher course-management route flows added in prior slices.
- [x] **Production nav unchanged** — no production navigation or API/product contract changes were needed for this hardening slice.
- [x] **Docs closure** — `design.md` and `roadmap.md` already describe the current MVP/product contract; no product-scope doc changes were required.

### Verify

Automated smoke/status from prior Epic 5 slices:

```bash
cd frontend && npm run test -- src/pages/CourseManagement.dom.test.tsx src/teacher-app/App.dom.test.tsx
cd frontend && npm ci && npm run lint && npm run knip && npm run build:all && npm run test
```

Focused route tests passed: **2 files / 40 tests**. Full frontend quality gate passed: **39 files / 336 tests**. Warnings were existing React peer/audit notices, Vite chunk-size/plugin timing warnings, and known Amplify/`scrollTo` test stderr noise. No live manual browser smoke was performed for this docs-only closure.

---

## 2026-05-15 — Frontend Epic 4: student module quiz UX and lesson-player entry

### Completed

- [x] **Catalog error copy** — [`frontend/src/lib/questionBankErrors.ts`](frontend/src/lib/questionBankErrors.ts): `catalogApiUserMessage`; `questionBankUserMessage` delegates so teacher + student share 404/409/fallback rules.
- [x] **Module quiz page** — [`frontend/src/pages/ModuleQuizPage.tsx`](frontend/src/pages/ModuleQuizPage.tsx): `catalogApiUserMessage` on start / retake / submit errors; copy for `in_progress` vs `latest_results`; retake explainer; submit-disabled helper + `aria-describedby`.
- [x] **Tests** — [`frontend/src/pages/ModuleQuizPage.dom.test.tsx`](frontend/src/pages/ModuleQuizPage.dom.test.tsx): ApiError branches, phase copy, submit helper when incomplete.
- [x] **Lesson player** — [`frontend/src/pages/LessonPlayerPage.tsx`](frontend/src/pages/LessonPlayerPage.tsx): module quiz as sidebar row when `moduleQuiz.available` and enrolled; **Next** targets module quiz after the last lesson in that module before the next lesson.
- [x] **Lesson player tests** — [`frontend/src/pages/LessonPlayerPage.dom.test.tsx`](frontend/src/pages/LessonPlayerPage.dom.test.tsx): quiz row + Next routing scenarios.

### Verify

```bash
cd frontend && npm run test -- ModuleQuizPage.dom.test.tsx LessonPlayerPage.dom.test.tsx && npm run lint && npm run test
```

---

## 2026-05-15 — Frontend Epic 3: teacher module quiz wiring (Course management)

### Completed

- [x] **Course management** — [`frontend/src/pages/CourseManagement.tsx`](frontend/src/pages/CourseManagement.tsx): `loadCourseData` loads `listCourseModuleQuizzes` + `listCourseQuestionBanks` in the same `Promise.all` as course/lessons/modules (fail-whole on error); `createModuleQuiz` for attach with `questionBankUserMessage` on failure and `loadCourseData` refresh on success; `attachingModuleId` busy state.
- [x] **Module quiz panel** — [`frontend/src/components/course/CourseManagementModuleQuizPanel.tsx`](frontend/src/components/course/CourseManagementModuleQuizPanel.tsx): `data-testid="course-management-module-quizzes"`, empty modules copy, per-module join to quiz rows, labeled **Question bank** `<select>` + **Attach quiz** when not linked, empty-banks link to question banks route, read-only bank + served **N** + immutability note when linked.
- [x] **Tests** — [`frontend/src/pages/CourseManagement.dom.test.tsx`](frontend/src/pages/CourseManagement.dom.test.tsx): module quiz wiring describe (section, empty course, attach happy path, 400/409 inline errors).

### Verify

```bash
cd frontend && npm run test -- CourseManagement.dom.test.tsx && npm run lint && npm run knip && npm run build:all && npm run test
```

---

## 2026-05-15 — QB-L Plan 2: publisher GET module-quizzes + POST quiz requires bank

### Completed

- [x] **GET module quizzes** — `GET /courses/{courseId}/module-quizzes`: [`controller.py`](infrastructure/lambda/catalog/services/question_banks/controller.py); [`QuestionBankService.list_module_quizzes_for_course`](infrastructure/lambda/catalog/services/question_banks/service.py); [`rds_repo.py`](infrastructure/lambda/catalog/services/question_banks/rds_repo.py) `list_module_quizzes_for_course` (JOIN `course_modules`, order by `module_order` then `module_id`). **200** array of `{ quizId, moduleId, questionBankId, servedCountN, createdAt, updatedAt }`; only rows in `module_quizzes` — no row → omitted from list (aggregate **[]** when none).
- [x] **POST module quiz contract** — `POST …/modules/{moduleId}/quiz` body **must** include `questionBankId` (UUID for bank in this course); missing/blank/invalid/unknown → **400** `bad_request`; bank in another course → **400** with message referencing course mismatch.
- [x] **API Gateway** — [`api-stack.yaml`](infrastructure/templates/api-stack.yaml): `CourseModuleQuizzesResource`, GET + OPTIONS, Cognito; **CatalogApiDeploymentV26** + stage `DeploymentId`.
- [x] **Tests** — integration expectations in [`test_question_bank_publisher_reads.py`](tests/integration/test_question_bank_publisher_reads.py), [`test_question_bank_permissions.py`](tests/integration/test_question_bank_permissions.py); unit routing + service in `tests/unit/services/question_banks/`.
- [x] **Docs** — [`design.md`](design.md) §7; [`plans/architecture/module-map.md`](plans/architecture/module-map.md).

### Verify

```bash
python scripts/check_lambda_boundaries.py
python -m pytest tests/unit/services/question_banks/ -q
```

HTTPS: `pytest tests/integration/test_question_bank_publisher_reads.py tests/integration/test_question_bank_permissions.py -q` with env from [`tests/integration/README.md`](tests/integration/README.md) after deploy applies **V26**.

---

## 2026-05-15 — QB-L: publisher GET question banks + questions

### Completed

- [x] **GET list banks** — `GET /courses/{courseId}/question-banks`: [`controller.py`](infrastructure/lambda/catalog/services/question_banks/controller.py); [`QuestionBankService.list_question_banks_for_course`](infrastructure/lambda/catalog/services/question_banks/service.py); [`rds_repo.py`](infrastructure/lambda/catalog/services/question_banks/rds_repo.py) `list_question_banks_for_course`; **200** JSON array `{ questionBankId, status, createdAt, updatedAt }`; empty course **[]**.
- [x] **GET list questions** — `GET /courses/{courseId}/question-banks/{questionBankId}/questions`: same layers + `list_questions_for_publisher` / `list_questions_for_course_bank`; **200** array with `questionId`, `status`, `promptText`, `optionsJson`, `correctOptionKey`; wrong bank → **404** `not_found`.
- [x] **Auth** — [`CourseManagementService.ensure_publisher_question_bank_read`](infrastructure/lambda/catalog/services/course_management/service.py) + [`CourseMutateAuthorizerPort.ensure_course_publisher_read_scope`](infrastructure/lambda/catalog/services/question_banks/ports.py) / [`bootstrap.py`](infrastructure/lambda/catalog/bootstrap.py): same predicate as `_can_manage_course_unenrolled`, **404** on denial (parity with GET modules/lessons on drafts).
- [x] **API Gateway** — [`api-stack.yaml`](infrastructure/templates/api-stack.yaml): `CourseQuestionBanksGetMethod`, `CourseQuestionBankQuestionsGetMethod` (Cognito + AWS_PROXY); **CatalogApiDeploymentV25** + stage `DeploymentId` + `DependsOn`.
- [x] **Tests** — integration: [`tests/integration/test_question_bank_publisher_reads.py`](tests/integration/test_question_bank_publisher_reads.py); helpers [`tests/integration/helpers/api.py`](tests/integration/helpers/api.py) `list_question_banks`, `list_question_bank_questions`. Unit: list GET paths in [`test_question_bank_service.py`](tests/unit/services/question_banks/test_question_bank_service.py); `ensure_publisher_question_bank_read` in [`test_service.py`](tests/unit/services/course_management/test_service.py) `TestEnsurePublisherQuestionBankRead`.
- [x] **Docs** — [`design.md`](design.md) §7 (GET lines + deployment note **V25**).

### Verify

```bash
python scripts/check_lambda_boundaries.py
python -m pytest tests/unit/services/question_banks/ -q
```

HTTPS: `python -m pytest tests/integration/test_question_bank_publisher_reads.py -q` with env from [`tests/integration/README.md`](tests/integration/README.md) after deploy applies **V25** (same bar as other catalog integration tests).

---

## 2026-05-15 — QB-K: instructor question HTTP (post-publish add, PATCH/DELETE)

### Completed

- [x] **§9.1 MCQ add-published** — [`service.py`](infrastructure/lambda/catalog/services/question_banks/service.py) `add_published_question` + [`rds_repo.py`](infrastructure/lambda/catalog/services/question_banks/rds_repo.py) `insert_published_question` with `promptText` / `optionsJson` / `correctOptionKey` validation (unit tests extended).
- [x] **POST overload** — [`controller.py`](infrastructure/lambda/catalog/services/question_banks/controller.py): `get_bank_for_course`; same `POST .../questions` branches **DRAFT** vs **PUBLISHED**; **CatalogApiDeploymentV23** in [`api-stack.yaml`](infrastructure/templates/api-stack.yaml).
- [x] **PATCH/DELETE** — `PATCH`/`DELETE` `/courses/{id}/question-banks/{bid}/questions/{qid}`; draft **200**; published **409** `conflict`; **CatalogApiDeploymentV24**; CORS **PATCH** in [`http.py`](infrastructure/lambda/catalog/services/common/http.py).
- [x] **Tests** — integration: [`test_question_bank_post_published_mcq.py`](tests/integration/test_question_bank_post_published_mcq.py), [`test_question_bank_patch_delete.py`](tests/integration/test_question_bank_patch_delete.py); permissions: [`test_question_bank_permissions.py`](tests/integration/test_question_bank_permissions.py); unit controller/service updates.
- [x] **Docs** — [`design.md`](design.md) §7; child plan [`plans/question-banks-qb-k-plan.md`](plans/question-banks-qb-k-plan.md); mega-plan [`plans/question-banks-mega-plan.md`](plans/question-banks-mega-plan.md) **QB-K** row.

### Verify

```bash
python -m pytest tests/unit/services/question_banks/ tests/unit/services/common/test_http.py tests/unit/test_index.py -q
python scripts/check_lambda_boundaries.py
```

HTTPS integration after deploy applies **V24** (see [`tests/integration/README.md`](tests/integration/README.md)).

---

## 2026-05-15 — QB-H / QB-I: submit, grading, latest results, retake

### Completed

- [x] **Migration** — [`infrastructure/database/migrations/010_module_quiz_attempt_submissions.sql`](infrastructure/database/migrations/010_module_quiz_attempt_submissions.sql): `module_quiz_attempt_submissions` (1:1 with submitted attempts; graded answers + counts); listed in apply-schema (**dev + prod**) in [`.github/workflows/deploy-backend.yml`](.github/workflows/deploy-backend.yml).
- [x] **Pure grading** — [`grading.py`](infrastructure/lambda/catalog/services/question_banks/grading.py): equal-weight correct counts vs designated keys (no HTTP).
- [x] **Repo** — [`rds_repo.py`](infrastructure/lambda/catalog/services/question_banks/rds_repo.py): attempt+binding lookups for submit, transactional insert submission + mark submitted, latest submission for binding (for `latest_results` start phase).
- [x] **Service** — [`service.py`](infrastructure/lambda/catalog/services/question_banks/service.py): `submit_module_quiz`; `start_module_quiz` discriminated **`phase`** (`in_progress` | `latest_results`), optional body **`retake`**, **`latestSubmission`** embedding.
- [x] **HTTP contracts** — [`contracts.py`](infrastructure/lambda/catalog/services/question_banks/contracts.py): `StudentQuizSubmitRequestDto` / `StudentQuizSubmitResponseDto`; start unions `StudentQuizStartInProgressDto` / `StudentQuizStartLatestResultsDto`; `StudentQuizStartBodyDto` (`retake`).
- [x] **HTTP** — [`controller.py`](infrastructure/lambda/catalog/services/question_banks/controller.py): `POST .../quiz/submit` registered before `quiz/start` before bare `quiz`.
- [x] **API Gateway** — [`infrastructure/templates/api-stack.yaml`](infrastructure/templates/api-stack.yaml): `CourseModuleQuizSubmitResource` + POST/OPTIONS; **CatalogApiDeploymentV22**.
- [x] **Tests** — unit: [`test_grading.py`](tests/unit/services/question_banks/test_grading.py), [`test_question_bank_submit.py`](tests/unit/services/question_banks/test_question_bank_submit.py), [`test_question_bank_submissions_repo.py`](tests/unit/services/question_banks/test_question_bank_submissions_repo.py), controller submit + updated attempts/start tests; DDL: [`test_question_bank_migration_ddl.py`](tests/unit/test_question_bank_migration_ddl.py) (**010**). Integration **authorship:** [`tests/integration/test_question_bank_submit.py`](tests/integration/test_question_bank_submit.py); helper `submit_module_quiz` in [`tests/integration/helpers/api.py`](tests/integration/helpers/api.py) (HTTPS assertions run in CI after deploy applies template + migrations).
- [x] **Frontend** — [`frontend/src/lib/api.ts`](frontend/src/lib/api.ts) `submitModuleQuiz` + extended `startModuleQuiz` types; [`ModuleQuizPage.tsx`](frontend/src/pages/ModuleQuizPage.tsx) submit + results + retake; [`ModuleQuizPage.dom.test.tsx`](frontend/src/pages/ModuleQuizPage.dom.test.tsx).

### Verify

```bash
pytest tests/unit/services/question_banks/test_grading.py tests/unit/services/question_banks/test_question_bank_submit.py tests/unit/services/question_banks/test_question_bank_submissions_repo.py tests/unit/services/question_banks/test_question_bank_controller_submit.py -q
python scripts/check_lambda_boundaries.py
```

```bash
pytest tests/integration --collect-only -q
```

([`tests/integration/README.md`](tests/integration/README.md) for optional local HTTPS against a deployed stack that includes migration **010** and **CatalogApiDeploymentV22**; do not log JWTs.)

```bash
cd frontend ; npm run test -- src/pages/ModuleQuizPage.dom.test.tsx -q
```

### Scope note

- Breaks implicit client assumption that **any** `POST .../quiz/start` after submit always creates a new attempt: default revisit returns **`phase: latest_results`**; callers must send **`retake: true`** for a new shuffle (documented in [`design.md`](design.md) §7 and [`plans/question-banks-qb-h-plan.md`](plans/question-banks-qb-h-plan.md)). **QB-J** (audit-only) stays future — [`plans/question-banks-mega-plan.md`](plans/question-banks-mega-plan.md).

---

## 2026-05-15 — QB-G: in-progress attempts and presentation shuffle

### Completed

- [x] **Migration** — [`infrastructure/database/migrations/009_module_quiz_attempts.sql`](infrastructure/database/migrations/009_module_quiz_attempts.sql): `module_quiz_attempts` (`in_progress` / `submitted`, `shuffled_question_order`, `shuffled_choice_orders`; one open attempt per binding); bundled in [`.github/workflows/deploy-backend.yml`](.github/workflows/deploy-backend.yml) apply-schema (dev + prod).
- [x] **Pure shuffle** — [`presentation_shuffle.py`](infrastructure/lambda/catalog/services/question_banks/presentation_shuffle.py): `shuffle_question_order`, `shuffle_choice_orders_for_questions`, `apply_presentation_shuffle` (injectable `random.Random`).
- [x] **Domain** — [`models.py`](infrastructure/lambda/catalog/services/question_banks/models.py): `ModuleQuizAttempt`, `BoundQuestion`.
- [x] **Repo** — [`rds_repo.py`](infrastructure/lambda/catalog/services/question_banks/rds_repo.py): attempt insert/load (`get_open_attempt`, `get_latest_attempt`, `insert_attempt_with_shuffle`, `mark_attempt_submitted` for tests); concurrent first-open re-read on unique violation (mirror QB-F binding).
- [x] **Service** — [`service.py`](infrastructure/lambda/catalog/services/question_banks/service.py): extended `start_module_quiz` — binding draw unchanged; resolve/create `in_progress` attempt; stable shuffle on re-`start`; QB-F binding-only upgrade creates attempt **1** without redraw.
- [x] **HTTP contract** — [`contracts.py`](infrastructure/lambda/catalog/services/question_banks/contracts.py): `StudentQuizStartDto` adds `attemptId`, `attemptNumber`, `questionIds`.
- [x] **Tests** — [`tests/unit/test_question_bank_migration_ddl.py`](tests/unit/test_question_bank_migration_ddl.py) (009); [`test_presentation_shuffle.py`](tests/unit/services/question_banks/test_presentation_shuffle.py), [`test_question_bank_attempts_repo.py`](tests/unit/services/question_banks/test_question_bank_attempts_repo.py), [`test_question_bank_attempts.py`](tests/unit/services/question_banks/test_question_bank_attempts.py); updated [`test_question_bank_start.py`](tests/unit/services/question_banks/test_question_bank_start.py), [`test_question_bank_controller_start.py`](tests/unit/services/question_banks/test_question_bank_controller_start.py); [`tests/integration/test_question_bank_start.py`](tests/integration/test_question_bank_start.py) (attempt metadata, stable in-progress shuffle).

### Verify

```bash
pytest tests/unit/services/question_banks/test_presentation_shuffle.py tests/unit/services/question_banks/test_question_bank_attempts.py tests/unit/services/question_banks/test_question_bank_attempts_repo.py -q
python scripts/check_lambda_boundaries.py
```

```bash
./scripts/run-local-integration-tests.sh tests/integration/test_question_bank_start.py -q
```

(Requires dev deploy, migrations **008+009**, **CatalogApiDeploymentV21+**, `.env.local` / `LOCAL_COGNITO_PASSWORD` per [`tests/integration/README.md`](tests/integration/README.md); do not log JWTs.)

### Scope note

- **QB-G** adds attempts + shuffle on **QB-F** `POST .../quiz/start`. **Submit**, `latest_results` / **`retake`**, and **`POST .../quiz/submit`** shipped in **2026-05-15 — QB-H / QB-I** above. Earlier plan detail: [`plans/question-banks-qb-g-plan.md`](plans/question-banks-qb-g-plan.md).

---

## 2026-05-15 — QB-F: binding and student start

### Completed

- [x] **Migration** — [`infrastructure/database/migrations/008_student_module_quiz_bindings.sql`](infrastructure/database/migrations/008_student_module_quiz_bindings.sql): `student_module_quiz_bindings` + `student_module_quiz_binding_questions` (per-student draw order; `UNIQUE (module_quiz_id, user_sub)`).
- [x] **Pure draw** — [`infrastructure/lambda/catalog/services/question_banks/binding_draw.py`](infrastructure/lambda/catalog/services/question_banks/binding_draw.py): `draw_question_ids` (`random.sample`; injectable RNG in service).
- [x] **Repo** — [`rds_repo.py`](infrastructure/lambda/catalog/services/question_banks/rds_repo.py): `list_published_question_ids`, binding insert/load; concurrent first-start re-read on `UniqueViolation`.
- [x] **Service + ports** — [`service.py`](infrastructure/lambda/catalog/services/question_banks/service.py) `start_module_quiz` (QB-D gate via published course + lesson access); [`ports.py`](infrastructure/lambda/catalog/services/question_banks/ports.py) `StudentLessonAccessPort`, `CourseReadPort`; [`bootstrap.py`](infrastructure/lambda/catalog/bootstrap.py) `_StudentLessonAccessAdapter`, `_CourseReadAdapter`.
- [x] **HTTP** — [`controller.py`](infrastructure/lambda/catalog/services/question_banks/controller.py) `POST .../modules/{mid}/quiz/start` (matched **before** `POST .../quiz`); [`contracts.py`](infrastructure/lambda/catalog/services/question_banks/contracts.py) `StudentQuizStartDto` (no `correctOptionKey` / bank ids).
- [x] **API Gateway** — [`infrastructure/templates/api-stack.yaml`](infrastructure/templates/api-stack.yaml): `CourseModuleQuizStartResource`; deployment **CatalogApiDeploymentV21** (Cognito on POST).
- [x] **Tests** — [`tests/unit/test_question_bank_migration_ddl.py`](tests/unit/test_question_bank_migration_ddl.py) (008); [`test_question_bank_bindings_repo.py`](tests/unit/services/question_banks/test_question_bank_bindings_repo.py), [`test_binding_draw.py`](tests/unit/services/question_banks/test_binding_draw.py), [`test_question_bank_start.py`](tests/unit/services/question_banks/test_question_bank_start.py), [`test_question_bank_controller_start.py`](tests/unit/services/question_banks/test_question_bank_controller_start.py); [`tests/integration/test_question_bank_start.py`](tests/integration/test_question_bank_start.py) (idempotency, 404 gates, leak scan, IDOR).
- [x] **Frontend** — [`frontend/src/lib/api.ts`](frontend/src/lib/api.ts) `startModuleQuiz`; **Start quiz** on [`CourseDetailPage.tsx`](frontend/src/pages/CourseDetailPage.tsx) when `moduleQuiz.available`; [`ModuleQuizPage.tsx`](frontend/src/pages/ModuleQuizPage.tsx) behind [`StudentModuleQuizAuth.tsx`](frontend/src/components/auth/StudentModuleQuizAuth.tsx) at `/courses/:courseId/modules/:moduleId/quiz` (prompts + MCQ selection at ship time; submit/results in **QB-H/I** entry above).
- [x] **Response invariants** — `start_module_quiz` returns **409** `conflict` if binding row count or loaded question rows do not match `servedCountN` (never **200** with a short question list).

### Verify

```bash
pytest tests/unit/services/question_banks/ -q
python scripts/check_lambda_boundaries.py
```

```bash
./scripts/run-local-integration-tests.sh tests/integration/test_question_bank_start.py -q
```

(Requires dev deploy, migration **008**, **CatalogApiDeploymentV21+**, `.env.local` / `LOCAL_COGNITO_PASSWORD` per [`tests/integration/README.md`](tests/integration/README.md); do not log JWTs.)

```bash
cd frontend ; npm run test -- src/pages/CourseDetailPage.dom.test.tsx src/pages/ModuleQuizPage.dom.test.tsx
```

### Scope note

- **QB-F** is binding draw + student quiz shell entry; presentation shuffle and attempts shipped in **2026-05-15 — QB-G** above. Submit, scoring, `latest_results`, and **`retake`** shipped in **2026-05-15 — QB-H / QB-I** above.

---

## 2026-05-15 — QB-D: module quiz visibility on course modules list

### Completed

- [x] **Repo** — [`infrastructure/lambda/catalog/services/question_banks/rds_repo.py`](infrastructure/lambda/catalog/services/question_banks/rds_repo.py): `list_module_quiz_visibility_for_course` (batch join `module_quizzes` + `question_banks`; published bank + non-null `served_count_n`; course-scoped).
- [x] **Pure gating** — [`infrastructure/lambda/catalog/services/question_banks/visibility.py`](infrastructure/lambda/catalog/services/question_banks/visibility.py): `apply_module_quiz_visibility` (published course + lesson access).
- [x] **Port + wiring** — [`infrastructure/lambda/catalog/services/course_management/ports.py`](infrastructure/lambda/catalog/services/course_management/ports.py) `ModuleQuizVisibilityPort`; [`bootstrap.py`](infrastructure/lambda/catalog/bootstrap.py) `_ModuleQuizVisibilityAdapter`; [`service.py`](infrastructure/lambda/catalog/services/course_management/service.py) `list_course_modules_public` adds optional `moduleQuiz` on module rows; [`contracts.py`](infrastructure/lambda/catalog/services/course_management/contracts.py) `ModuleQuizDto`.
- [x] **Tests** — [`tests/unit/services/question_banks/test_question_bank_visibility.py`](tests/unit/services/question_banks/test_question_bank_visibility.py); repo visibility cases in [`test_question_bank_rds_repo.py`](tests/unit/services/question_banks/test_question_bank_rds_repo.py); [`tests/unit/test_course_management_service.py`](tests/unit/test_course_management_service.py); [`tests/unit/test_bootstrap.py`](tests/unit/test_bootstrap.py) (`TestModuleQuizVisibilityAdapter`); [`tests/integration/test_question_bank_visibility.py`](tests/integration/test_question_bank_visibility.py) (6 scenarios: draft bank, published+enrolled, unenrolled, owner without enrollment, leak scan, student publish denied).
- [x] **Frontend** — [`frontend/src/lib/api.ts`](frontend/src/lib/api.ts) `CourseModule.moduleQuiz`; passive **Module quiz** badge on [`CourseDetailPage.tsx`](frontend/src/pages/CourseDetailPage.tsx) when enrolled and `moduleQuiz.available` (no Start control).
- [x] **Docs** — [`design.md`](design.md) course-modules API + §13; [`plans/architecture/module-map.md`](plans/architecture/module-map.md).

### Verify

```bash
pytest tests/unit/services/question_banks/test_question_bank_visibility.py tests/unit/test_course_management_service.py -q
```

```bash
./scripts/run-local-integration-tests.sh tests/integration/test_question_bank_visibility.py -q
```

(Requires dev deploy, `.env.local` / `LOCAL_COGNITO_PASSWORD` per [`tests/integration/README.md`](tests/integration/README.md); do not log JWTs.)

```bash
cd frontend && npm run test -- src/pages/CourseDetailPage.dom.test.tsx -q
```

### Scope note

- **QB-D** is visibility/gating + passive badge only. **QB-F** (first start, binding, student shell) shipped in the **2026-05-15 — QB-F** entry above.

---

## 2026-05-15 — QB-C/E hardening: MCQ validation + test coverage

### Completed

- [x] **MCQ validation** — [`infrastructure/lambda/catalog/services/question_banks/mcq_validation.py`](infrastructure/lambda/catalog/services/question_banks/mcq_validation.py): `optionsJson` must include ≥1 choice with a `key`; when set, `correctOptionKey` must match a choice key; used on draft create, publish (service), and inside [`publish_bank_transaction`](infrastructure/lambda/catalog/services/question_banks/rds_repo.py).
- [x] **Service** — [`service.py`](infrastructure/lambda/catalog/services/question_banks/service.py): `update_question` accepts optional fields with merged validation; `courseId` checked on update/delete.
- [x] **Unit tests** — [`tests/unit/services/question_banks/test_mcq_validation.py`](tests/unit/services/question_banks/test_mcq_validation.py), expanded [`test_question_bank_service.py`](tests/unit/services/question_banks/test_question_bank_service.py), [`test_question_bank_rds_repo.py`](tests/unit/services/question_banks/test_question_bank_rds_repo.py) (`publish_bank_transaction` TX paths), [`test_question_bank_controller.py`](tests/unit/services/question_banks/test_question_bank_controller.py).
- [x] **Integration tests** — [`tests/integration/test_question_bank_publish.py`](tests/integration/test_question_bank_publish.py): publish without linked module quiz (**400**), double publish (**409**); [`tests/integration/helpers/api.py`](tests/integration/helpers/api.py) `create_module_quiz(..., question_bank_id=...)`, `create_draft_question`, `publish_question_bank`.
- [x] **Docs** — [`design.md`](design.md) §7/§13, [`roadmap.md`](roadmap.md) MVP baseline + bridge row 4 synced.

---

## 2026-05-14 — QB-C / QB-E: `questions` migration, publish + N, draft create HTTP

### Completed

- [x] **Migration** — [`infrastructure/database/migrations/007_question_bank_questions.sql`](infrastructure/database/migrations/007_question_bank_questions.sql): `questions` (composite FK to `question_banks`, `DRAFT`/`PUBLISHED`, MCQ JSON + `correct_option_key`); bundled in [`scripts/deploy-rds-stack.sh`](scripts/deploy-rds-stack.sh), [`.github/workflows/deploy-backend.yml`](.github/workflows/deploy-backend.yml), [`infrastructure/deploy.ps1`](infrastructure/deploy.ps1) with **006**.
- [x] **Service** — [`infrastructure/lambda/catalog/services/question_banks/service.py`](infrastructure/lambda/catalog/services/question_banks/service.py): `publish_question_bank` (§9.3 / §5 validation + auth), `create_draft_question`, `add_published_question`, `update_question`, `delete_question` (published immutable).
- [x] **Repo** — [`infrastructure/lambda/catalog/services/question_banks/rds_repo.py`](infrastructure/lambda/catalog/services/question_banks/rds_repo.py): draft CRUD, `publish_bank_transaction` (single TX, bank `FOR UPDATE`, flips drafts → `PUBLISHED`, bank → `PUBLISHED`, `module_quizzes.served_count_n = n`).
- [x] **HTTP** — [`infrastructure/lambda/catalog/services/question_banks/controller.py`](infrastructure/lambda/catalog/services/question_banks/controller.py): `POST .../question-banks/{bid}/questions`, `POST .../publish` (+ OPTIONS); [`infrastructure/lambda/catalog/services/common/validation.py`](infrastructure/lambda/catalog/services/common/validation.py) `require_json_array_or_object`.
- [x] **API Gateway** — [`infrastructure/templates/api-stack.yaml`](infrastructure/templates/api-stack.yaml): nested resources; deployment **CatalogApiDeploymentV20** (Cognito on new `POST` methods).
- [x] **Tests** — [`tests/unit/services/question_banks/test_question_bank_service.py`](tests/unit/services/question_banks/test_question_bank_service.py); [`tests/unit/test_question_bank_migration_ddl.py`](tests/unit/test_question_bank_migration_ddl.py); [`tests/unit/test_rds_schema_apply.py`](tests/unit/test_rds_schema_apply.py); [`tests/integration/helpers/api.py`](tests/integration/helpers/api.py); [`tests/integration/test_question_bank_publish.py`](tests/integration/test_question_bank_publish.py). *(Further MCQ/repo/controller tests: **2026-05-15** entry above.)*

### Ops / verify

- **Local HTTPS** against **current dev**: run [`./scripts/run-local-integration-tests.sh`](./scripts/run-local-integration-tests.sh) `tests/integration/test_question_bank_publish.py` **after** dev has **API deployment V20** (or newer) and RDS schema includes **007**; otherwise `POST .../questions` / `.../publish` can return API Gateway **403** (“Invalid key=value pair … Authorization header”) because the stage snapshot predates the Cognito methods.

### Scope note

- **QB-D** (student quiz visibility / §6–7) shipped in the **2026-05-15 — QB-D** entry above. **QB-F+** (binding, attempts) was **not** this slice.

---

## 2026-05-14 — QB-B: Question bank + module quiz create APIs (publisher authz)

### Completed

- [x] **Port + service** — [`infrastructure/lambda/catalog/services/question_banks/ports.py`](infrastructure/lambda/catalog/services/question_banks/ports.py) (`CourseMutateAuthorizerPort`), [`.../service.py`](infrastructure/lambda/catalog/services/question_banks/service.py) (`QuestionBankService`: authorizer before RDS; IDOR guard when `questionBankId` is supplied).
- [x] **Composition root** — [`infrastructure/lambda/catalog/bootstrap.py`](infrastructure/lambda/catalog/bootstrap.py): `_CourseMutateAuthorizerAdapter` delegates to `CourseManagementService.ensure_can_modify_course`; `AwsDeps.question_bank_service`; `lambda_bootstrap` fifth return value.
- [x] **HTTP** — [`infrastructure/lambda/catalog/services/question_banks/controller.py`](infrastructure/lambda/catalog/services/question_banks/controller.py); [`infrastructure/lambda/catalog/index.py`](infrastructure/lambda/catalog/index.py) dispatches before `course_management_handle`.
- [x] **API Gateway** — [`infrastructure/templates/api-stack.yaml`](infrastructure/templates/api-stack.yaml): `POST` + `OPTIONS` on `/courses/{courseId}/question-banks` and `/courses/{courseId}/modules/{moduleId}/quiz` (Cognito for `POST`); deployment bumped **V18 → V19**.
- [x] **Tests** — [`tests/unit/services/question_banks/test_question_bank_service.py`](tests/unit/services/question_banks/test_question_bank_service.py) (authorizer ordering); [`tests/integration/test_question_bank_permissions.py`](tests/integration/test_question_bank_permissions.py) (owner **201** for bank + module-quiz create; alt teacher **403** + `code: forbidden`; student **401/403** + `unauthorized`/`forbidden` for **both** routes); [`tests/integration/helpers/api.py`](tests/integration/helpers/api.py) (`create_question_bank`, `create_module_quiz`); [`tests/unit/test_bootstrap.py`](tests/unit/test_bootstrap.py) / [`tests/unit/test_index.py`](tests/unit/test_index.py) / [`tests/unit/test_index_logging.py`](tests/unit/test_index_logging.py) (`lambda_bootstrap` fifth tuple element).

### Scope note

- **QB-B** covered create bank + module quiz only. **QB-C/QB-E** (publish, `questions`, `served_count_n`, draft HTTP) are in the **2026-05-14 — QB-C / QB-E** entry above. **QB-D** (student visibility) shipped **2026-05-15** (entry above).

---

## 2026-05-14 — QB-A: RDS `question_banks` + `module_quizzes` + repository

### Completed

- [x] **Migration** — [`infrastructure/database/migrations/006_question_banks_module_quizzes.sql`](infrastructure/database/migrations/006_question_banks_module_quizzes.sql): course-scoped `question_banks` (`DRAFT` / `PUBLISHED`), `module_quizzes` with `UNIQUE(module_id)`, nullable `served_count_n` (≥1 when set), composite `FOREIGN KEY (course_id, question_bank_id)` → `question_banks(course_id, id)` for cross-course attach prevention.
- [x] **Deploy bundle** — [`scripts/deploy-rds-stack.sh`](scripts/deploy-rds-stack.sh) and [`.github/workflows/deploy-backend.yml`](.github/workflows/deploy-backend.yml) concatenate **006** into `schema.sql` alongside 001+003+004.
- [x] **Catalog adapter** — [`infrastructure/lambda/catalog/services/question_banks/rds_repo.py`](infrastructure/lambda/catalog/services/question_banks/rds_repo.py): `QuestionBankRdsRepository` (`insert_question_bank`, `insert_module_quiz`, getters); maps `UniqueViolation` → `Conflict`, `ForeignKeyViolation` → `BadRequest`.
- [x] **Tests** — [`tests/unit/test_question_bank_migration_ddl.py`](tests/unit/test_question_bank_migration_ddl.py), [`tests/unit/services/question_banks/test_question_bank_rds_repo.py`](tests/unit/services/question_banks/test_question_bank_rds_repo.py), [`tests/unit/test_rds_schema_apply.py`](tests/unit/test_rds_schema_apply.py) (006 split + concatenated bundle).
- [x] **CI boundaries** — [`scripts/check_lambda_boundaries.py`](scripts/check_lambda_boundaries.py) allows `psycopg2` in `question_banks/rds_repo.py`.
- [x] **Docs** — [`plans/architecture/module-map.md`](plans/architecture/module-map.md) `services/question_banks/` row; [`design.md`](design.md) §13 RDS / near-term row (question banks schema + follow-on HTTP).

### Scope note

- **HTTP / API Gateway:** `POST /courses/{id}/question-banks` and `POST /courses/{id}/modules/{mid}/quiz` shipped in **QB-B** (2026-05-14 entry above); QB-A delivered schema + repository only.

---

## 2026-05-09 — Site-wide cool theme + lesson player shell refresh (frontend-only)

### Completed

- [x] **Design tokens / canvas** — [`frontend/src/style.css`](frontend/src/style.css): cool neutrals, blue-tinted borders; fixed radial washes on `body`; [`frontend/src/components/layout/Layout.tsx`](frontend/src/components/layout/Layout.tsx) uses a transparent main shell so the canvas shows through.
- [x] **Chrome** — [`frontend/src/components/layout/Footer.tsx`](frontend/src/components/layout/Footer.tsx) light gradient footer; [`frontend/src/student-app/StudentHeader.tsx`](frontend/src/student-app/StudentHeader.tsx) and [`frontend/src/teacher-app/TeacherHeader.tsx`](frontend/src/teacher-app/TeacherHeader.tsx) opaque white headers; [`frontend/tailwind.config.js`](frontend/tailwind.config.js) slightly softer `dot-grid`.
- [x] **Lesson playback** — [`frontend/src/pages/LessonPlayerPage.tsx`](frontend/src/pages/LessonPlayerPage.tsx): professional blue lesson UI (sidebar, alerts, toolbar, primary column), shared progress gradient constants, subtler video container (no heavy bezel).

### Scope note

- **Backend / Lambda / API:** unchanged.

---

## 2026-05-09 — Student SPA: Home (`/`), catalog at `/catalog`, My Course hub, course detail + pricing UI (frontend-only)

### Completed

- [x] **Routing** — Student shell: dedicated **Home** at **`/`**; published course grid moved to **`/catalog`**; signed-in **My Course** hub at **`/my-course`** (course detail and lesson player paths unchanged: **`/courses/:courseId`**, **`/courses/:courseId/lessons/:lessonId`**).
- [x] **Course detail** — Visual/styling refresh on the student course detail page; **pricing** UI extracted into a reusable section component (still **MVP-free** presentation; no new backend pricing or checkout).
- [x] **Figma gap tracking** — New **`TODO(figma-backend) GAP-S2-…`** IDs in student UI with a single normative row table in **[`reports/figma-student-ui-gap-report.md`](reports/figma-student-ui-gap-report.md)** (shared mock literals in **`frontend/src/lib/figma-mocks.ts`**; do not duplicate the report table here).

### Scope note

- **Backend / Lambda / API:** unchanged in this slice (documentation only here; implementation was frontend-only).

---

## 2026-05-08 — Public catalog GETs: permissive REQUEST authorizer + `/review` evidence bar + commit HTTPS guidance

### API stack (`infrastructure/templates/api-stack.yaml`)

- **`CatalogApiPublicReadAuthorizer`** — `REQUEST` Lambda authorizer (same **`catalog_token_authorizer`** zip as **`TokenAuthorizerLambda`**): permissive **`Allow`** with anonymous context when `Authorization` missing/invalid/non–id-token; valid Cognito Id token → **`sub`** / **`role`** / **`email`** in API Gateway **`context`**.
- **GET wiring** — `GET /courses/{courseId}`, `GET …/modules`, `GET …/lessons` use **`AuthorizationType: CUSTOM`** + **`AuthorizerId`** above (replacing pool-only auth on those reads so anonymous catalog works without Gateway 401, while Bearer still hydrates Lambda claims).
- **Deployment** — Logical id bumps **`CatalogApiDeploymentV14` → … → `V18`** with **`DependsOn`** including the public-read authorizer so the stage picks up snapshot changes.
- **`IdentitySource`** (**follow-up**) — **`method.request.header.Authorization`** caused API Gateway to return **401** without invoking the Lambda when the header was absent (anonymous catalog). **`method.request.path.courseId`** is **not allowed** by API Gateway REQUEST authorizers (only header/query/stage/context). Use **`method.request.header.Host`** (always present); handler still reads **`Authorization`** from the full request when present. **`AuthorizerResultTtlInSeconds: 0`** — cache key uses identity sources only (**Host** alone would otherwise collapse TTL>0 caches across callers) (**cfn-lint** clean).

### Cursor

- **[`.cursor/commands/review.md`](.cursor/commands/review.md)** — Expanded **evidence-only** rule: severity labels require demonstrable defects; forbid hypothetical “might/could” padding; **`Out of scope`** tail without severity.
- **[`.cursor/skills/review-and-commit/SKILL.md`](.cursor/skills/review-and-commit/SKILL.md)** — Phase 1 aligns with **`/review`**; severity quick-reference applies only when evidence-backed.
- **[`.cursor/skills/commit/SKILL.md`](.cursor/skills/commit/SKILL.md)** — When **`./scripts/run-local-integration-tests.sh`** may be omitted: deploy mismatch vs **dev**, user waiver, typo-only Markdown; distinguishes static **`pytest --collect-only`** from HTTPS live-dev tests.

---

## 2026-05-08 — Cognito JWT audience deploy + Gateway claims fallback + `/review` command

### Auth / catalog

- **[`services/common/http.py`](infrastructure/lambda/catalog/services/common/http.py)** — `_claims_with_principal_fallback`: when **`requestContext.authorizer.sub`** is empty, copy **`principalId`** into **`sub`** (gateway-trusted); tolerate non-dict authorizer payloads.
- **[`catalog_token_authorizer/index.py`](infrastructure/lambda/catalog_token_authorizer/index.py)** — Document and keep **IdToken-only** JWT validation (**`token_use == id`**): pool **access tokens** typically omit **`custom:role`**; accepting them mapped callers to **`student`** and diverged from Id-token RBAC.

### Deploy

- **`scripts/deploy-backend.sh`** — Resolve **`TeacherUserPoolClientId`** and **`StudentUserPoolClientId`** from **`StreamMyCourse-Auth-${ENV}`**, pass **`CognitoClientId`** as CSV to the API stack; stderr **Warning** / **Note** when the parameter override is omitted (stack keeps prior value).

### Tests

- [`tests/unit/services/common/test_http.py`](tests/unit/services/common/test_http.py) — flattened and nested **`authorizer`** + **`principalId`** cases.
- [`tests/unit/services/token_authorizer/test_token_authorizer.py`](tests/unit/services/token_authorizer/test_token_authorizer.py) — access JWT → empty context; unknown **`token_use`** (e.g. refresh) unchanged.

### Tooling

- [`.cursor/commands/review.md`](.cursor/commands/review.md) — project **`/review`** command (severity-only findings, no hypothetical futures as ranked issues).
- [`.cursor/skills/review-and-commit/SKILL.md`](.cursor/skills/review-and-commit/SKILL.md) — links review-only flows to **`/review`** (**`../../commands/review.md`**).

---

## 2026-05-08 — Authorization hardening: createdBy invariant + privilege-escalation fix

### Security fix

- **Privilege escalation (now closed):** `_can_manage_course_unenrolled` previously returned `True` for any teacher when `createdBy` was blank, letting any teacher read draft lessons, bypass the enrollment gate for playback, and appear as the owner in `ensure_can_modify_course`. The same blank-owner path in `ensure_can_modify_course` returned early (allow). Both are now `Forbidden`/`BadRequest` respectively; blank `createdBy` is now treated as a data-integrity error, not a grant of universal teacher access.

---

## 2026-05-08 — Auth: remove in-VPC JWT verification (REQUEST authorizer)

### Why

- The catalog Lambda runs in a private VPC subnet without internet egress; JWKS fetch/token verification inside the Lambda caused timeouts on public read routes when callers supplied `Authorization` headers.

### What shipped

- **API Gateway** — [`infrastructure/templates/api-stack.yaml`](infrastructure/templates/api-stack.yaml)
  - `CatalogApiTokenAuthorizer` switched to **`Type: REQUEST`**
  - Public GET methods now use **`AuthorizationType: CUSTOM`** with the permissive authorizer:
    - `GET /courses`
    - `GET /courses/{id}`
    - `GET /courses/{id}/modules`
    - `GET /courses/{id}/lessons`
- **Token authorizer Lambda** — [`infrastructure/lambda/catalog_token_authorizer/index.py`](infrastructure/lambda/catalog_token_authorizer/index.py)
  - Reads bearer token from `event.headers.Authorization` (REQUEST event shape), still **Allow**-by-default with empty context for anonymous/invalid tokens.
- **Catalog Lambda (in VPC)** — `infrastructure/lambda/catalog/`
  - Deleted `services/common/jwt_verify.py` and removed the Authorization-header fallback from `services/common/http.py`
  - Removed Cognito JWT config parsing/wiring from `config.py` and `index.py`
  - Dropped `cryptography` from `infrastructure/lambda/catalog/requirements.txt`

### What shipped

- **`Course.createdBy`** promoted to a required positional field (no `= ""` default). Any construction without an owner now fails at the Python type level rather than silently producing phantom ownership.
- **`CourseCatalogRepositoryPort.create_course`** — `created_by` parameter loses its `= ""` default.
- **`rds_repo.py`** — `_row_to_course` uses `str(created_by or "")` (consistent defensive coercion); `_create_course_atomic` drops the `or ""` fallback since the DB column is now `NOT NULL`.
- **`001_initial_schema.sql`** — `courses.created_by` changed from `NOT NULL DEFAULT ''` to `NOT NULL` + `CONSTRAINT courses_created_by_not_blank CHECK (btrim(created_by) <> '')` for fresh installs.
- **`004_enforce_course_created_by.sql`** — In-place upgrade for existing DBs. Uses a `DO $$ ... $$` block that emits a `RAISE WARNING` and skips `ADD CONSTRAINT` instead of aborting deployment when blank-owner rows exist; operators must repair those rows and redeploy.
- **`rds_schema_apply/index.py`** — `_split_sql_statements` upgraded from naive `;` split to a character-level scanner that respects `$$` dollar-quoted blocks, enabling PL/pgSQL `DO` blocks in future migrations.
- **`scripts/migrate-dynamodb-to-rds.py`** — Deleted (one-shot DynamoDB→RDS migration complete).
- **Service comments** — `get_course_detail_with_enrollment` documents that `enrolled` means "has lesson access" (True for enrolled students, owner-teachers, and admins) to clarify the intentional overloading of the field name.

### Test coverage added

- `TestListCourseModulesPublic` — 6 new cases (previously zero coverage for this service method).
- `TestEnsureCanViewLessonsAndPlayback.test_anonymous_blank_sub_raises_forbidden` — pins that blank sub is always denied playback at the service layer.
- `TestGetCourseDetailPublicCatalog` — non-owner teacher on draft → NotFound; admin on draft → sees it with `enrolled=True`.
- `TestListLessonsPublic` — non-owner teacher on draft → NotFound; admin on draft → returns lessons.
- `test_rds_schema_apply.py` — two new splitter tests for `$$` dollar-quote handling; 004 migration test updated for the DO-block structure.

---

## 2026-05-07 — Course modules: HTTPS integration + API deploy + schema tightening

### Completed

- [x] **Integration coverage** — [`tests/integration/test_course_modules.py`](tests/integration/test_course_modules.py) (modules CRUD/sort, lesson `moduleId`, draft parity, publish + student `GET …/modules`, negatives). Helpers: [`tests/integration/helpers/module_contract.py`](tests/integration/helpers/module_contract.py). Extended [`tests/integration/test_access_control.py`](tests/integration/test_access_control.py), [`tests/integration/test_student_permissions_denials.py`](tests/integration/test_student_permissions_denials.py), [`tests/integration/test_rds_path.py`](tests/integration/test_rds_path.py); README module + troubleshooting bullets ([`tests/integration/README.md`](tests/integration/README.md)).

- [x] **API Gateway** — [`infrastructure/templates/api-stack.yaml`](infrastructure/templates/api-stack.yaml): module REST resources/methods wired into **`CatalogApiDeploymentV10`** `DependsOn`; stage **`DeploymentId`** updated (`V9` → `V10`) so template-only route changes replace the stage snapshot.

- [x] **Schema (`001`)** — [`infrastructure/database/migrations/001_initial_schema.sql`](infrastructure/database/migrations/001_initial_schema.sql): **`UNIQUE (course_id, id)`** on **`course_modules`**; **`lessons`** use **`FOREIGN KEY (course_id, module_id) REFERENCES course_modules (course_id, id)`**. Operator note in-file for older DBs.

- [x] **Catalog** — Default module row title **`Overview`** on course create ([`rds_repo.py`](infrastructure/lambda/catalog/services/course_management/rds_repo.py)). **`as_lesson_dto`** requires non-empty **`moduleId`** and **`moduleOrder`** ([`contracts.py`](infrastructure/lambda/catalog/services/course_management/contracts.py)).

- [x] **Module delete semantics** — `DELETE /courses/{id}/modules/{mid}` is **idempotent** for unknown ids (`200` + `deleted: false`) and rejects deleting the last module (`400`).

- [x] **Docs** — [`design.md`](design.md) **`CatalogApiDeploymentV10`** + module-delete / media-queue **503** note.

---

## 2026-05-07 — Frontend: course modules in student + teacher SPA

### Completed

- [x] **API client** — [`frontend/src/lib/api.ts`](frontend/src/lib/api.ts): `listCourseModules`, `createCourseModule`, `deleteCourseModule`, lesson create body supports optional `moduleId` (ordering per API).
- [x] **Teacher** — [`frontend/src/pages/CourseManagement.tsx`](frontend/src/pages/CourseManagement.tsx): draft-only **Modules / Sections** panel (create with title/description, delete non-last module); **Add Lesson** supports optional **`moduleId`** when the course has more than one module.
- [x] **Student** — [`frontend/src/pages/CourseDetailPage.tsx`](frontend/src/pages/CourseDetailPage.tsx) and [`frontend/src/pages/LessonPlayerPage.tsx`](frontend/src/pages/LessonPlayerPage.tsx): lessons listed under module headers; ordering uses `moduleOrder` then `order`; combined course load surfaces an error if **`GET /courses/{id}/modules`** fails (empty lists + message); removed redundant per-row “Lesson N” subtitle so the title line is not duplicated.

---

## 2026-05-06 — Developer experience: Vitest coverage, teacher Vite parity, Cognito localhost callbacks

### Completed

- [x] **Vitest coverage (opt-in)** — [`frontend/package.json`](frontend/package.json) **`test:coverage`**, devDependency [`@vitest/coverage-v8`](frontend/package.json); [`frontend/vitest.config.ts`](frontend/vitest.config.ts): **`coverage.enabled: false`** by default (**`vitest run --coverage`** opt-in, v8 **text-summary** / **json-summary**); **`frontend/coverage/`** gitignored ([`frontend/.gitignore`](frontend/.gitignore)). Pre-merge note in [`AGENTS.md`](AGENTS.md).

- [x] **Teacher dev server SPA entry** — [`frontend/vite.teacher.config.ts`](frontend/vite.teacher.config.ts): dev middleware serves **`teacher.html`** for document navigations (so **`/`** matches production teacher SPA instead of falling through to student **`index.html`**).

- [x] **Cognito Hosted UI local URLs** — [`infrastructure/templates/auth-stack.yaml`](infrastructure/templates/auth-stack.yaml): default **student / teacher** **CallbackUrls** + **LogoutUrls** include **`127.0.0.1`** alongside **`localhost`** (ports **5173** / **5174**); runbook **§ `error=redirect_mismatch`** + LAN caveats in [`infrastructure/docs/admin-auth-runbook.md`](infrastructure/docs/admin-auth-runbook.md); **`frontend/.env.example`** Hosted UI bullets cross-reference [`frontend/src/lib/auth.ts`](frontend/src/lib/auth.ts).

- [x] **Dispatch dev backend-only deploy via GitHub** — [`scripts/backend-dev/README.md`](scripts/backend-dev/README.md) + [`Backend-dev-via-GitHub.sh`](scripts/backend-dev/Backend-dev-via-GitHub.sh) / [`.ps1`](scripts/backend-dev/Backend-dev-via-GitHub.ps1): `gh workflow run` for **[`deploy-backend-dev-only.yml`](.github/workflows/deploy-backend-dev-only.yml)** (video + Cognito auth + `./scripts/deploy-backend.sh dev`), using Environment **dev** secrets on GitHub — no AWS creds pulled locally.

---

## 2026-05-06 — Frontend: course load hardening, Unsorted lessons, code-first API errors

### Completed

- [x] **CourseManagement loader** — [`frontend/src/pages/CourseManagement.tsx`](frontend/src/pages/CourseManagement.tsx): on failed load, clear course, lessons, modules, editor fields, and module selection so a `:courseId` change cannot leave stale form data; **404** uses `notFound` + existing not-found UI; other errors use a dedicated **`ErrorView`** (message + back) instead of masking as “Course not found”; **`void`**-wrap **`handleDeleteLesson`** in JSX. Coverage: [`CourseManagement.dom.test.tsx`](frontend/src/pages/CourseManagement.dom.test.tsx).

- [x] **Student pages** — [`frontend/src/pages/CourseDetailPage.tsx`](frontend/src/pages/CourseDetailPage.tsx) and [`frontend/src/pages/LessonPlayerPage.tsx`](frontend/src/pages/LessonPlayerPage.tsx): **`setCourse(null)`** on load failure (player also clears video **`src`** where applicable) so failed navigation does not show the previous course in hero, breadcrumb, or player. Coverage: [`CourseDetailPage.dom.test.tsx`](frontend/src/pages/CourseDetailPage.dom.test.tsx), [`LessonPlayerPage.dom.test.tsx`](frontend/src/pages/LessonPlayerPage.dom.test.tsx).

- [x] **`lessonGrouping` + Unsorted** — [`frontend/src/lib/lessonGrouping.ts`](frontend/src/lib/lessonGrouping.ts) groups lessons by known modules; lessons with a **`moduleId`** not returned by **`GET /courses/{id}/modules`** appear under an **Unsorted** section on detail and player (no silent drop). Unit tests: [`lessonGrouping.test.ts`](frontend/src/lib/lessonGrouping.test.ts).

- [x] **Code-first error classification** — [`frontend/src/lib/api.ts`](frontend/src/lib/api.ts): **`isLastModuleDeleteError`** and **`isMediaCleanupUnavailableError`** check **`ApiError.code`** first (`last_module_required`, `media_cleanup_unavailable`), then fall back to status + message regex. Tests: [`api.test.ts`](frontend/src/lib/api.test.ts).

---

## 2026-05-06 — Integration Test Suite: 95 Tests + UUID Validation + Multi-Principal Security

### Completed

- [x] **Integration Test Suite** — 95 HTTPS integration tests (consolidated from 100 via parameterization):
  - `test_access_control.py` — 8 parameterized IDOR/BOLA cross-teacher security tests
  - `test_auth_gateway.py` — Cognito authorizer + API Gateway integration
  - `test_bootstrap_edges.py` — Lambda cold-start, CORS, malformed input handling
  - `test_course_thumbnail.py` — Thumbnail upload/presigned URL tests
  - `test_courses.py` — Course CRUD + lesson update tests
  - `test_enrollment.py` — Enrollment flow, idempotency, draft rejection, 404 handling
  - `test_instructor_dashboard.py` — `/courses/mine` endpoint + sorting tests
  - `test_lesson_not_found.py` — 7 tests for non-existent lesson ID 404 responses
  - `test_lesson_ordering.py` — Lesson sequence integrity
  - `test_playback_auth.py` — 4 enrollment-gated playback authorization tests
  - `test_playback_upload.py` — Upload URL generation + content-type validation
  - `test_progress.py` — 7 progress tracking + aggregation tests
  - `test_publish.py` — Draft/publish workflow, idempotency, validation edge cases
  - `test_rds_path.py` — RDS connectivity (removed 1 duplicate test)
  - `test_s3_cleanup.py` — S3 media deletion via SQS worker
  - `test_student_permissions_allowed.py` — 5 positive student permission tests
  - `test_student_permissions_denials.py` — 10 parameterized student→instructor denial tests

- [x] **Backend UUID Validation** — [`infrastructure/lambda/catalog/services/course_management/service.py`](infrastructure/lambda/catalog/services/course_management/service.py):
  - Added `_is_valid_uuid()` helper with `UUID` stdlib validation
  - 16 public methods now validate UUID format before database queries
  - Returns 404 `not_found` for malformed IDs instead of 500 `internal_error`
  - Prevents PostgreSQL type errors on invalid input

- [x] **Unit Test Additions** — [`tests/unit/test_integration_api_client.py`](tests/unit/test_integration_api_client.py): API client contract validation + 23 new UUID validation tests in [`test_service.py`](tests/unit/services/course_management/test_service.py)

- [x] **Multi-Principal Test Infrastructure** — [`tests/integration/conftest.py`](tests/integration/conftest.py):
  - `alt_api` fixture — Teacher B for cross-user access control tests
  - `student_api` fixture — Student principal for permission tests
  - `alt_course_factory`, `alt_lesson_factory` — Teacher B resource creation
  - `enrolled_course` fixture — Published course with student enrollment
  - Multi-principal cleanup: safety net cleans up for ALL 3 principals

- [x] **Test Parameterization** — Reduced test count from 100→88 (now 95) while maintaining coverage:
  - 10 student denial tests → 1 parameterized test
  - 8 IDOR tests → 1 parameterized test  
  - 2 upload-url validation tests → 1 parameterized test

- [x] **3-Principal CI Matrix** — GitHub Actions workflow [`deploy-backend.yml`](.github/workflows/deploy-backend.yml) orchestrates:
  1. **dev** — Edge + RDS + Backend deploy on main push
  2. **integration** — HTTPS pytest against dev (95 integration tests)
  3. **verify-rds** — Database verification with Cognito credentials
  4. **prod** — Sequential prod deploy only after dev + tests pass

- [x] **Security Test Coverage** — Cross-cutting validations:
  - Authentication: Token handling, missing Authorization header
  - Authorization: IDOR (Teacher A → Teacher B), BFLA (Student → Instructor), role boundaries
  - Input validation: UUID format, SQL injection resistance, path traversal
  - CORS: Preflight handling, origin enforcement
  - Presigned URLs: Scoping, content-type restrictions

### Technical Notes

- Integration tests require `LOCAL_COGNITO_PASSWORD` + `LOCAL_COGNITO_PASSWORD_ALT` + `LOCAL_COGNITO_PASSWORD_STUDENT` in `.env.local`
- Test helpers in [`tests/integration/helpers/api.py`](tests/integration/helpers/api.py): `ApiClient` with methods for all catalog endpoints
- All integration tests run against **deployed** dev environment (no local mocks)
- Cleanup: Per-test finalizers + session-end safety net with dual-prefix support (`integration-test-` and `[TEST]`)
- CI gate: Prod deploy blocked if any of 95 integration tests fail

---

## 2026-05-06 — MVP Phase Complete

### Completed

- [x] **MVP Core Features**
  - Course catalog (browse, search) — [`CourseCatalogPage.tsx`](frontend/src/pages/CourseCatalogPage.tsx)
  - Course detail with lesson list — [`CourseDetailPage.tsx`](frontend/src/pages/CourseDetailPage.tsx)
  - Video playback with progress tracking — [`LessonPlayerPage.tsx`](frontend/src/pages/LessonPlayerPage.tsx)
  - Instructor dashboard and course management — [`InstructorDashboard.tsx`](frontend/src/pages/InstructorDashboard.tsx), [`CourseManagement.tsx`](frontend/src/pages/CourseManagement.tsx)
  - Draft/publish workflow — [`PUT /courses/{id}/publish`](infrastructure/lambda/catalog/services/course_management/controller.py)
  - S3 presigned upload/playback — [`upload-url`](infrastructure/lambda/catalog/services/course_management/controller.py), [`playback`](infrastructure/lambda/catalog/services/playback/controller.py)
- [x] **Authentication** — Cognito with Google-only federation; [`auth-stack.yaml`](infrastructure/templates/auth-stack.yaml), [`SignIn.tsx`](frontend/src/components/auth/SignIn.tsx)
- [x] **Data Layer** — RDS PostgreSQL (`db.t4g.micro`) with VPC; [`rds-stack.yaml`](infrastructure/templates/rds-stack.yaml); fully migrated from DynamoDB per [ADR-0008](plans/architecture/adr-0008-dynamodb-to-rds-migration.md)
- [x] **Lesson Progress Tracking** — 15s heartbeat + circuit breaker + checkpoints; [`services/progress/`](infrastructure/lambda/catalog/services/progress/) per [ADR-0010](plans/architecture/adr-0010-lesson-progress-rds.md)
- [x] **Media Cleanup** — Async S3 deletion via SQS worker; [`media-cleanup-stack.yaml`](infrastructure/templates/media-cleanup-stack.yaml)
- [x] **CI/CD** — GitHub Actions: [`ci.yml`](.github/workflows/ci.yml), [`deploy-backend.yml`](.github/workflows/deploy-backend.yml); OIDC deploy role [`github-deploy-role-stack.yaml`](infrastructure/templates/github-deploy-role-stack.yaml)
- [x] **Security** — CORS hardened, presigned URL scoping, security headers, DeletionPolicy: Retain on all stateful resources

### Phase 2 Ready

All MVP backlog items from [design.md §13](./design.md) are complete:
1. Video CDN (CloudFront + OAC) — shipped
2. Frontend hosting (dual SPAs on S3 + CloudFront + Route 53) — shipped
3. Auth (Cognito + Google IdP + API authorizer) — shipped
4. RDS PostgreSQL (catalog + lesson_progress) — shipped

### Next Phase

Per [roadmap.md](./roadmap.md):
- Security scanning in CI
- Automated dependency upgrades
- Phase 2 monetization (Stripe, Kinescope DRM, reviews, analytics)

---

## 2026-05-05 — Progress tracking: 15s heartbeat, circuit breaker, checkpoints

### Completed

- [x] **15-second heartbeat throttle** — Changed from 12s to 15s minimum between progress update attempts; tracks last attempt time (not success time) to prevent failure-induced Lambda spam ([`LessonPlayerPage.tsx`](frontend/src/pages/LessonPlayerPage.tsx)).
- [x] **Circuit breaker** — After 10 consecutive failures, progress updates stop until page refresh; prevents runaway Lambda costs during outages ([`LessonPlayerPage.tsx`](frontend/src/pages/LessonPlayerPage.tsx)).
- [x] **Pause checkpoint** — Video `pause` event triggers immediate progress save (ignores 15s throttle, respects circuit breaker) ([`LessonPlayerPage.tsx`](frontend/src/pages/LessonPlayerPage.tsx)).
- [x] **Visibility checkpoint** — `visibilitychange` to `hidden` triggers immediate save (tab switch / minimize) ([`LessonPlayerPage.tsx`](frontend/src/pages/LessonPlayerPage.tsx)).
- [x] **Pagehide checkpoint** — `pagehide` event triggers best-effort save on tab close ([`LessonPlayerPage.tsx`](frontend/src/pages/LessonPlayerPage.tsx)).
- [x] **Consistent failure handling** — `handleVideoEnded` and `handleMarkIncomplete` now use same circuit breaker pattern as heartbeat/checkpoints ([`LessonPlayerPage.tsx`](frontend/src/pages/LessonPlayerPage.tsx)).
- [x] **Tests** — 6 new Vitest DOM tests: circuit breaker (2 tests), 15s throttle, pause checkpoint, visibility checkpoint, pagehide checkpoint, markIncomplete failure path ([`LessonPlayerPage.dom.test.tsx`](frontend/src/pages/LessonPlayerPage.dom.test.tsx)).

### Technical notes

- CORS verified working for progress endpoint (`OPTIONS` at `/courses/{id}/lessons/{lid}/progress` returns proper headers)
- Used `useCallback` for checkpoint handlers to satisfy React hooks lint rules
- All progress update paths (`timeUpdate`, `videoEnded`, `markIncomplete`, checkpoints) now respect both circuit breakers
- Same-position circuit breaker: stops after 20 identical timestamps (handles "paused for 24h" case)
- Failure circuit breaker: stops after 10 consecutive failures
- Console hygiene: only operational warnings kept (breaker trips), per-request spam removed
- Code consistency: using captured `now` variable for timestamp instead of duplicate `Date.now()` calls
- 75 tests pass (18 LessonPlayerPage tests); lint clean

---

## 2026-05-06 — Ops: catalog TRUNCATE (keep users), schema applier, API stage refresh

### Completed

- [x] **RDS Query (dev + prod)** — Mutating `TRUNCATE enrollments, lessons, courses RESTART IDENTITY CASCADE` with `allow_mutating_sql` (runbook selective clear; `users` untouched; no `wipe_catalog`; no RDS snapshots).
- [x] **Schema applier** — Local [`scripts/deploy-rds-stack.sh`](scripts/deploy-rds-stack.sh) for **dev** and **prod** (uploads new `schema.sql` zip from repo `001`), then `aws lambda invoke` on **StreamMyCourse-RdsSchemaApplier-dev** / **prod** with `{}` → `{"ok": true}`.
- [x] **Read-back** — `lesson_progress` present in `information_schema` on both envs; catalog row counts zero except `users` (dev 5, prod 7).
- [x] **API Gateway** — `aws apigateway create-deployment` on **prod** (`hf8fcfj66g`, stage `prod`) and **dev** (`qstuxlbcp4`, stage `dev`); dev required `update-stage` patch to new `deploymentId` so public `GET …/progress` stopped returning `MissingAuthenticationTokenException` (now **401** without JWT, consistent with Cognito authorizer).
- [x] **Backend deploy** — [`scripts/deploy-backend.sh`](scripts/deploy-backend.sh) **dev** and **prod** with `COGNITO_USER_POOL_ARN` from respective Auth stacks (Lambda zip refresh; CF reported no template changes).

---

## 2026-05-06 — Agent tooling: `/commit` local HTTPS gate

### Completed

- [x] **Skills** — [`.cursor/skills/commit/SKILL.md`](.cursor/skills/commit/SKILL.md) and [`.cursor/skills/review-and-commit/SKILL.md`](.cursor/skills/review-and-commit/SKILL.md): when material changes warrant [`./scripts/run-local-integration-tests.sh`](scripts/run-local-integration-tests.sh), verify **`.env.local`** at the repo root defines **`LOCAL_COGNITO_PASSWORD`** (see **`.env.local.example`**) before running (no silent skip on missing credentials); narrow omit only for typo-only / non-runtime markdown paths per skill text.
- [x] **`AGENTS.md`** — “Before merging” aligned with that expectation (local HTTPS against dev).

---

## 2026-05-06 — Lesson progress UX and validation

### Completed

- [x] **`LessonProgressService._validate_position`** — When **`duration <= 0`** (unknown length on the client), skip **`duration + slack`** cap so updates are not rejected at ~30s; known duration behavior unchanged ([`services/progress/service.py`](infrastructure/lambda/catalog/services/progress/service.py), unit test in [`test_progress_service.py`](tests/unit/services/progress/test_progress_service.py)).
- [x] **Course detail** — Signed-in learners see per-lesson watch progress (bar under each lesson row): [`getCourseProgress`](frontend/src/lib/api.ts) + [`CourseDetailPage.tsx`](frontend/src/pages/CourseDetailPage.tsx); expected 503/403 cases ignored without noisy warnings.

---

## 2026-05-05 — RDS: lesson_progress DDL folded into 001_initial_schema

### Completed

- [x] **Schema** — Appended former `002_lesson_progress.sql` DDL to [`001_initial_schema.sql`](infrastructure/database/migrations/001_initial_schema.sql); removed `002` so the schema-applier bundle (copy of `001` only) applies `lesson_progress` on deploy.
- [x] **Tests** — [`tests/unit/test_rds_schema_apply.py`](tests/unit/test_rds_schema_apply.py) asserts split/join of `001` includes `lesson_progress`, `idx_lesson_progress_course_user`, and `chk_lesson_progress_position_nonneg` (TDD red → green).

### Verification

- `python -m pytest tests/unit/test_rds_schema_apply.py -q`

### Operational follow-up (manual)

_Superseded by **2026-05-06 — Ops** above (schema applier invoked, RDS verified, API stages refreshed, `curl` returns 401 without JWT on `/progress`)._

---

## 2026-05-05 — Integration suite: CORS, lesson delete latency, scoped S3 cleanup

### Completed

- [x] **HTTP integration** — `INTEGRATION_EXPECTED_CORS_ORIGIN` (CI resolves first `CorsAllowOrigin` CSV segment in `deploy-backend.yml`; local runner can resolve from stack). OPTIONS CORS assertions use that value (`tests/integration/test_bootstrap_edges.py`).
- [x] **S3 integration** — Lesson delete test waits for async worker (`test_s3_cleanup.py`).
- [x] **Catalog** — Lesson delete enqueues media cleanup like course delete when the queue is configured (`services/course_management/service.py`); avoids API Gateway timeouts from synchronous S3 on the request path.
- [x] **Deploy scripts** — `deploy-backend.sh` / `deploy-media-cleanup.sh`: Python `zipfile` fallback when `zip(1)` is missing (Git Bash on Windows); `validate-template` uses `cygpath -m` for media-cleanup on MSYS.
- [x] **Session safety net** — `tests/integration/helpers/cleanup.py`: S3 deletes only under `{courseId}/` for courses whose titles matched `integration-test-` on that sweep (no full dev bucket wipe). `log_integration_cleanup_error` logs at ERROR and emits GitHub `::error::` when cleanup is skipped or fails, so CI surfaces it without failing pytest.
- [x] **Docs / operator hints** — `AGENTS.md` links `scripts/run-local-integration-tests.sh`; added `.env.local.example` for local Cognito env.

---

## 2026-05-05 — DynamoDB Catalog Fully Removed (RDS-Only)

### Completed

- [x] **Infrastructure** — Removed `CatalogTable` from `api-stack.yaml`; RDS is now the only persistence path
- [x] **Parameters** — Removed `UseRds` parameter and `USE_RDS` env var from Lambda
- [x] **Repositories** — Deleted DynamoDB repo implementations (`services/*/repo.py`); only `rds_repo.py` implementations remain
- [x] **Bootstrap** — Catalog Lambda now requires `RdsStackName` (RDS stack must exist); returns 503 `catalog_unconfigured` when unavailable
- [x] **Deploy script** — Added pre-flight validation for RDS stack existence in `deploy-backend.sh`
- [x] **Tests** — Added progress endpoint 503 test; added dev backend job contract test
- [x] **Code quality** — Removed dangerous `assert progress_service is not None` from production handler

### Operational Note

Existing stacks may have orphaned DynamoDB tables from previous deployments (retained by `DeletionPolicy: Retain`). After confirming RDS migration is stable, manually delete these tables in the AWS console:
- `StreamMyCourse-Catalog-dev`
- `StreamMyCourse-Catalog-prod`

---

## 2026-05-05 — Lesson Progress Tracking (RDS)

### Completed

- [x] **Database** — `lesson_progress` in [`001_initial_schema.sql`](infrastructure/database/migrations/001_initial_schema.sql) — FKs to users, lessons, courses; index on (course_id, user_sub); previously shipped as `002_lesson_progress.sql` until folded into `001` (see Implementation History entry **RDS: lesson_progress DDL folded into 001_initial_schema**).
- [x] **Backend Service** — `services/progress/` bounded context:
  - `ports.py` — Repository protocol
  - `contracts.py` — API DTOs
  - `service.py` — Business logic (authorization, auto-complete at 92%, position validation)
  - `rds_repo.py` — PostgreSQL adapter with ON CONFLICT UPDATE
  - `controller.py` — HTTP routing for GET/PUT endpoints
- [x] **Wiring** — `config.py`, `bootstrap.py`, `index.py` — Progress service integrated as optional 4th tuple member in AwsDeps
- [x] **Infrastructure** — `api-stack.yaml` — CloudFormation resources for endpoints, Lambda env vars
- [x] **Frontend** — `api.ts` types/functions, `LessonPlayerPage.tsx` integration with progress bar, completion badges, resume position
- [x] **Tests** — 37 backend unit tests, 19 frontend tests (68 total), all passing
- [x] **Documentation** — ADR-0010, module-map.md update

### Technical Notes

- RDS-only: Returns 503 `progress_requires_rds` when USE_RDS=false
- Authorization: enrollment OR course ownership required
- Auto-complete: position/duration >= PROGRESS_COMPLETE_RATIO (default 0.92)
- Position slack: allows up to 30 seconds past video duration
- No throttling in MVP (deferred)

### Verification

- All CI checks pass (vulture, boundary checks, lint, knip, build, test)
- CloudFormation template parses successfully

---

## 2026-05-05 — SQS Interface VPC Endpoint for Catalog Lambda

### Problem
Catalog Lambda running in private subnets (via RDS stack VPC config) could not reach SQS to send media cleanup messages. The VPC had Interface endpoints for Secrets Manager and CloudWatch Logs, plus Gateway endpoints for S3 and DynamoDB, but **SQS does not support Gateway endpoints** (only Interface). Without a NAT Gateway, there was no route from the private subnet to `sqs.eu-west-1.amazonaws.com`.

### Solution
Added `SqsEndpoint` Interface VPC endpoint to [`infrastructure/templates/rds-stack.yaml`](infrastructure/templates/rds-stack.yaml) following the existing pattern for Secrets Manager and CloudWatch Logs endpoints:
- Type: `AWS::EC2::VPCEndpoint` with `VpcEndpointType: Interface`
- `PrivateDnsEnabled: true` so the Lambda SDK uses standard SQS hostnames
- Attached to `PrivateSubnet` and `EndpointSecurityGroup` (existing security group already allows ingress from Lambda SG on 443)

### Verification
- CloudFormation template validation: `YAML_OK`
- After CI/CD deploy to dev/prod: Catalog Lambda can successfully `sqs:SendMessage` to the media cleanup queue
- Media cleanup worker receives and processes deletion messages

### Cost Impact
~$7.20/month per environment (same as existing Secrets Manager and Logs endpoints); significantly cheaper than NAT Gateway (~$32+/month).

---

## 2026-05-04 — CloudFormation DeletionPolicy audit and S3 data-loss fix

### Incident

Investigation of recurring "all S3 data deleted on deploy" reports identified the **VideoBucket** in [`infrastructure/templates/video-stack.yaml`](infrastructure/templates/video-stack.yaml) as **lacking `DeletionPolicy`/`UpdateReplacePolicy: Retain`**. Any CloudFormation operation that requires bucket replacement (certain property changes), or a stack delete, would destroy the bucket and **all uploaded course/lesson media** — with **no versioning** to recover from. The `CatalogTable` (DynamoDB) and `DbInstance` (RDS) were already protected (`Retain` and `Snapshot` respectively); the audit found four other unprotected resources that warranted the same hardening.

### Completed

- [x] **Video bucket (CRITICAL)** — [`infrastructure/templates/video-stack.yaml`](infrastructure/templates/video-stack.yaml) — `VideoBucket` now has `DeletionPolicy: Retain` and `UpdateReplacePolicy: Retain`. Prevents bucket and media destruction on stack delete or property-driven replacement.
- [x] **SPA hosting buckets (MEDIUM)** — [`infrastructure/templates/edge-hosting-stack.yaml`](infrastructure/templates/edge-hosting-stack.yaml) — `SiteBucket` and `TeacherSiteBucket` retain on delete/replace. Contents are rebuildable from source, but retention prevents service downtime while CloudFront origin churns.
- [x] **Async cleanup queues (LOW)** — [`infrastructure/templates/media-cleanup-stack.yaml`](infrastructure/templates/media-cleanup-stack.yaml) — `MediaCleanupQueue` and `MediaCleanupDlq` retain on delete so in-flight cleanup jobs and forensic DLQ messages survive a stack teardown.
- [x] **Billing alerts (LOW)** — [`infrastructure/templates/billing-alarm.yaml`](infrastructure/templates/billing-alarm.yaml) — `BillingAlertTopic` retains on delete to preserve email subscriptions and operator pager wiring.

### Verification

- `aws cloudformation validate-template` passes for all four modified templates (`video-stack.yaml`, `edge-hosting-stack.yaml`, `media-cleanup-stack.yaml`, `billing-alarm.yaml`).
- `cfn-lint` passes for all modified templates (`./scripts/cfn-lint-templates.sh`).
- No existing data needs migration — `Retain` policies are inert until a delete/replace event.

### Ops / Rollout

- Next deploy via [`scripts/deploy-backend.sh`](scripts/deploy-backend.sh) / [`scripts/deploy-edge.sh`](scripts/deploy-edge.sh) attaches the new policies to the live stacks (no resource replacement; CFN treats DeletionPolicy as metadata).
- Existing dev/prod video buckets continue to hold their data; the new policies guard them against the next incident.
- **Convention going forward:** any new `AWS::S3::Bucket`, `AWS::DynamoDB::Table`, `AWS::RDS::DBInstance`, `AWS::SQS::Queue`, or `AWS::SNS::Topic` resource MUST set `DeletionPolicy: Retain` (or `Snapshot` for RDS) unless it provably holds only ephemeral state.

---

## 2026-05-04 — iOS Safari video playback fix

### Completed

- [x] **Lesson Player** — [`frontend/src/pages/LessonPlayerPage.tsx`](frontend/src/pages/LessonPlayerPage.tsx) — Added `preload="metadata"` and `crossOrigin="anonymous"` to the video element to fix iOS Safari playback (muted speaker icon / black screen). iOS Safari requires explicit preload metadata and CORS handling for cross-origin video sources (S3/CloudFront presigned URLs).

---

## 2026-05-05 — Deploy workflow OIDC uses repository Actions variable for role ARN

### Completed

- [x] **GitHub Actions** — [`.github/workflows/deploy-backend.yml`](.github/workflows/deploy-backend.yml) — `configure-aws-credentials` `role-to-assume` and reusable-workflow `AWS_DEPLOY_ROLE_ARN` inputs now use **`${{ vars.AWS_DEPLOY_ROLE_ARN }}`** (not **`secrets.AWS_DEPLOY_ROLE_ARN`**), aligned with [`AGENTS.md`](AGENTS.md) and the **verify-rds** callers. Jobs that need Cognito secrets still use **`environment: dev`**, while **`resolve-oidc-deploy-role`** pins the backend OIDC role from the **repository** variable so Environment-scoped secrets cannot shadow **`AWS_DEPLOY_ROLE_ARN`** with a web-only role (same **`sqs:CreateQueue` AccessDenied** symptom when misconfigured).
- [x] **Contract test** — [`tests/unit/test_deploy_backend_workflow_contract.py`](tests/unit/test_deploy_backend_workflow_contract.py) — asserts the workflow contains no `secrets.AWS_DEPLOY_ROLE_ARN` and that **`integration-http-tests`** assumes the role output from **`resolve-oidc-deploy-role`**.

### Ops

- **Repository → Settings → Secrets and variables → Actions → Variables:** set **`AWS_DEPLOY_ROLE_ARN`** to the IAM role ARN that carries **backend** deploy permissions ([`infrastructure/iam-policy-github-deploy-backend.json`](infrastructure/iam-policy-github-deploy-backend.json) on the OIDC role, or the unified stack output). Re-run **Deploy** after merge if the failed media-cleanup stack left **`ROLLBACK_COMPLETE`**; delete that stack in CloudFormation before retry if a clean create is required.

---

## 2026-05-04 — Async S3 media cleanup (SQS + worker) for course delete

### Completed

- [x] **SQS client** — [`infrastructure/lambda/catalog/services/common/sqs_client.py`](infrastructure/lambda/catalog/services/common/sqs_client.py) — `send_media_cleanup_job` (JSON payload `courseId` / `keys` / `timestamp`; splits messages if body would exceed SQS size; **propagates** SQS API errors; on a failed chunk after earlier sends succeed, logs `media_cleanup_sqs_partial_send` with chunk index, `course_id`, and a truncated queue URL prefix, then re-raises; empty queue URL with non-empty keys raises `BadRequest`; oversized single key raises `BadRequest`).
- [x] **Catalog service** — [`infrastructure/lambda/catalog/services/course_management/service.py`](infrastructure/lambda/catalog/services/course_management/service.py) — If the course has deduplicated media keys and `MEDIA_CLEANUP_QUEUE_URL` is empty, **`ServiceUnavailable` (503) before** `delete_course_and_lessons` (no partial DB delete on misconfiguration). After DB delete, enqueues when keys exist and the queue is configured (no synchronous `_delete_media_keys` fallback for course delete). Other code paths (e.g. lesson delete) still use `_delete_media_keys` where applicable.
- [x] **Errors** — [`infrastructure/lambda/catalog/services/common/errors.py`](infrastructure/lambda/catalog/services/common/errors.py) — `ServiceUnavailable` for misconfigured queue on course delete with media.
- [x] **Config / bootstrap** — [`infrastructure/lambda/catalog/config.py`](infrastructure/lambda/catalog/config.py), [`infrastructure/lambda/catalog/bootstrap.py`](infrastructure/lambda/catalog/bootstrap.py) — `MEDIA_CLEANUP_QUEUE_URL` env wiring.
- [x] **Worker Lambda** — [`infrastructure/lambda/media_cleanup/worker.py`](infrastructure/lambda/media_cleanup/worker.py) — SQS batch handler, `delete_objects` in chunks of 1000, `ReportBatchItemFailures` on errors; if `VIDEO_BUCKET` is unset, returns **per-record** `batchItemFailures` for every `messageId` so messages are not silently acknowledged.
- [x] **CloudFormation** — [`infrastructure/templates/media-cleanup-stack.yaml`](infrastructure/templates/media-cleanup-stack.yaml); **API stack** — [`infrastructure/templates/api-stack.yaml`](infrastructure/templates/api-stack.yaml) — optional `MediaCleanupQueueUrl` / `MediaCleanupQueueArn` + `sqs:SendMessage` when ARN set + `MEDIA_CLEANUP_QUEUE_URL` on catalog Lambda.
- [x] **Deploy** — [`scripts/deploy-media-cleanup.sh`](scripts/deploy-media-cleanup.sh); [`scripts/deploy-backend.sh`](scripts/deploy-backend.sh) — deploys media-cleanup stack after the video stack for **dev** and **prod**, then passes queue URL/ARN into the API deploy.
- [x] **Tests** — [`tests/unit/test_sqs_client.py`](tests/unit/test_sqs_client.py), [`tests/unit/test_media_cleanup.py`](tests/unit/test_media_cleanup.py), service tests in [`tests/unit/services/course_management/test_service.py`](tests/unit/services/course_management/test_service.py); [`tests/unit/test_config.py`](tests/unit/test_config.py) for `MEDIA_CLEANUP_QUEUE_URL`; [`tests/integration/test_s3_cleanup.py`](tests/integration/test_s3_cleanup.py) polls S3 until async cleanup removes the object after course delete.
- [x] **CI** — [`.github/workflows/ci.yml`](.github/workflows/ci.yml) parses `media-cleanup-stack.yaml`; [`scripts/check_lambda_boundaries.py`](scripts/check_lambda_boundaries.py) allows boto3 in `sqs_client.py`.
- [x] **Docs** — [`design.md`](design.md) §10 backend note; [`plans/architecture/module-map.md`](plans/architecture/module-map.md) lists `sqs_client.py`.

### Ops / IAM

- **GitHub deploy role:** [`infrastructure/iam-policy-github-deploy-backend.json`](infrastructure/iam-policy-github-deploy-backend.json) — **`SqsStreamMyCourseQueues`** plus **`lambda:*`** on both **`function:StreamMyCourse-*`** and **`event-source-mapping:*`** (SQS + worker deploy). [`infrastructure/templates/github-deploy-role-stack.yaml`](infrastructure/templates/github-deploy-role-stack.yaml) mirrors the same statements with **`!Sub`**. JSON files keep **`YOUR_AWS_ACCOUNT_ID`**; [`scripts/apply-github-deploy-role-policies.sh`](scripts/apply-github-deploy-role-policies.sh) / [`.ps1`](scripts/apply-github-deploy-role-policies.ps1) substitute it from **`sts get-caller-identity`** before **`put-role-policy`**. Sync the live role or redeploy the IAM stack if deploy fails with SQS/Lambda mapping access denied.
- **Manual verification:** Deploy via pipeline or `./scripts/deploy-backend.sh <dev|prod>`; delete a course with uploaded media; API returns 200 only after enqueue succeeds; S3 objects disappear once the worker runs. **Rollback:** redeploy a catalog build that restores prior behavior, or fix queue permissions / worker; there is **no** silent sync-delete fallback for course delete when keys exist.

---

## 2026-05-05 — RDS enrollments FK: ON DELETE CASCADE with course delete

### Completed

- [x] **Schema** — [`infrastructure/database/migrations/001_initial_schema.sql`](infrastructure/database/migrations/001_initial_schema.sql) — `enrollments.course_id` references `courses(id) ON DELETE CASCADE` (same idea as `lessons.course_id`).
- [x] **Catalog RDS repo** — [`infrastructure/lambda/catalog/services/course_management/rds_repo.py`](infrastructure/lambda/catalog/services/course_management/rds_repo.py) — `delete_course_and_lessons` uses a single `DELETE FROM courses`; enrollments and lessons are removed by FK cascade.
- [x] **Tests** — [`tests/unit/test_rds_repos.py`](tests/unit/test_rds_repos.py) — `test_delete_course_and_lessons_single_transaction` asserts no separate `DELETE FROM enrollments` SQL.

### Ops

- **Existing** dev/prod RDS: upgrade `enrollments_course_id_fkey` with mutating SQL via **`StreamMyCourse-RdsQuery-<env>`** (see [`RDS_QUERY_RUNBOOK.md`](infrastructure/database/RDS_QUERY_RUNBOOK.md)) — `DROP CONSTRAINT IF EXISTS` then `ADD CONSTRAINT … ON DELETE CASCADE`; `CREATE TABLE IF NOT EXISTS` in `001` does not alter an already-created table.
- Redeploy **catalog** Lambda after merge so deployed code matches repo.

---

## 2026-05-05 — Public catalog reads: course detail + lesson list (remove `/preview`)

### Completed

- [x] **Service** — [`infrastructure/lambda/catalog/services/course_management/service.py`](infrastructure/lambda/catalog/services/course_management/service.py) — Added **`list_lessons_public`** (gate-before-query: `get_course` then DRAFT visibility via `_can_manage_course_unenrolled` before `repo.list_lessons`). Removed **`get_course_preview`**. Existing **`get_course_detail_with_enrollment`** already sets **`enrolled=false`** for anonymous callers on **PUBLISHED** courses.
- [x] **Controller** — [`infrastructure/lambda/catalog/services/course_management/controller.py`](infrastructure/lambda/catalog/services/course_management/controller.py) — **`GET /courses/{id}`** and **`GET /courses/{id}/lessons`** no longer call **`_require_authenticated`** or **`ensure_can_view_lessons_and_playback`**; lessons use **`list_lessons_public`**. **`GET /playback/...`** unchanged (still authenticated + enrollment when enforced). Removed **`/preview`** route and handler.
- [x] **API Gateway** — [`infrastructure/templates/api-stack.yaml`](infrastructure/templates/api-stack.yaml) — Removed **`/courses/{courseId}/preview`** resource and methods; **`GET /courses/{courseId}`** and **`GET /courses/{courseId}/lessons`** use **`AuthorizationType: NONE`**; deployment logical id **`CatalogApiDeploymentV8` → `CatalogApiDeploymentV9`** (stage **`DeploymentId`** updated; **`DependsOn`** no longer references preview methods).
- [x] **Frontend** — [`frontend/src/lib/api.ts`](frontend/src/lib/api.ts) — Removed **`getCoursePreview`** / **`lessonPreviewsToStubLessons`**. [`CourseDetailPage.tsx`](frontend/src/pages/CourseDetailPage.tsx) / [`LessonPlayerPage.tsx`](frontend/src/pages/LessonPlayerPage.tsx) always use **`getCourse` + `listLessons`**; **`previewOnly`** = not signed in, **`needsEnrollment`** = signed in and **`enrolled === false`**; playback enrollment errors load sidebar from **`listLessons`** (thumbnails visible).
- [x] **Tests** — [`tests/unit/services/course_management/test_service.py`](tests/unit/services/course_management/test_service.py), [`test_controller.py`](tests/unit/services/course_management/test_controller.py); [`tests/integration/test_publish.py`](tests/integration/test_publish.py) (anonymous **`httpx.Client`** without `Authorization`); [`frontend/src/lib/api.test.ts`](frontend/src/lib/api.test.ts); removed **`get_course_preview`** from [`tests/integration/helpers/api.py`](tests/integration/helpers/api.py).
- [x] **Docs** — [`design.md`](design.md) §7 API + §9 security + §10 deployment note (**`CatalogApiDeploymentV9`**).

### Ops

- **Deploy backend** after merge so API Gateway stage picks up **`CatalogApiDeploymentV9`** (otherwise anonymous **`GET /courses/.../lessons`** can still return **403 Missing Authentication Token** from a stale stage snapshot). Smoke: anonymous `curl` to **`/courses/{published-id}`** and **`/lessons`** without **`Authorization`** → **200**; DRAFT id → **404**; **`/preview`** path removed at gateway (404 from API GW or Lambda **`not_found`**).

---

## 2026-05-04 — Lesson video upload: second presign no longer deletes prior S3 object

### Completed

- [x] **`get_upload_url` behavior** — [`infrastructure/lambda/catalog/services/course_management/service.py`](infrastructure/lambda/catalog/services/course_management/service.py) — After a successful conditional DB update to a new lesson `videoKey`, the service **no longer** deletes the previous S3 key on presign. A second presign could race with a client still `PUT`ting the first URL, which made the first object disappear while the DB pointed at the new key.
- [x] **Conflict path unchanged** — On `Conflict` from `set_lesson_video_if_video_key_matches`, the service still deletes **only** the newly presigned key (unused by DB) and re-raises.
- [x] **Tests** — [`tests/unit/services/course_management/test_service.py`](tests/unit/services/course_management/test_service.py) — `test_second_presign_does_not_delete_previous_video_key_in_s3`; `test_conflict_deletes_only_new_presigned_key_not_previous`.

### Tradeoffs / ops

- **Orphan objects:** Abandoned lesson-video keys under `{courseId}/lessons/{lessonId}/video/` may remain in the private bucket until a future lifecycle rule or sweeper; accepted for MVP.
- **Rollback:** Reverting the service commit restores eager deletion of the prior key (only if that tradeoff is preferable operationally).

---

## 2026-05-05 — Catalog Lambda: API Gateway fields in structured logs

### Completed

- [x] **Request context** — [`infrastructure/lambda/catalog/services/common/runtime_context.py`](infrastructure/lambda/catalog/services/common/runtime_context.py) — `extract_apigw_public_fields` (HTTP API + REST), `set_request_path`, `set_upload_kind`; `bind_from_lambda_event` binds stage, domain, route key, client IP, truncated User-Agent.
- [x] **JSON logs** — [`infrastructure/lambda/catalog/services/common/logging_setup.py`](infrastructure/lambda/catalog/services/common/logging_setup.py) — Formatter emits non-empty context fields (including `request_path`, `upload_kind` when set).
- [x] **Handler** — [`infrastructure/lambda/catalog/index.py`](infrastructure/lambda/catalog/index.py) — Sets `request_path` after `apigw_routing_path`.
- [x] **Upload-url branch labels** — [`infrastructure/lambda/catalog/services/course_management/controller.py`](infrastructure/lambda/catalog/services/course_management/controller.py) — `upload_kind` context: `lessonVideo`, `courseThumbnail`, `lessonThumbnail`.
- [x] **Tests** — [`tests/unit/services/common/test_runtime_context.py`](tests/unit/services/common/test_runtime_context.py), [`tests/unit/services/common/test_logging_setup.py`](tests/unit/services/common/test_logging_setup.py).

### Ops

- CloudWatch JSON lines for catalog invocations can include `client_ip` and `user_agent_snippet`; align log retention and access with your privacy posture.

---

## 2026-05-05 — RDS Query runbook: selective catalog clear, ops learnings, users policy

### Completed

- [x] **Runbook** — [`infrastructure/database/RDS_QUERY_RUNBOOK.md`](infrastructure/database/RDS_QUERY_RUNBOOK.md) — Section for clearing `enrollments` / `lessons` / `courses` while keeping `users`; verifying `AllowMutatingSql`; `TRUNCATE` vs `DELETE` fallback on statement timeout; `aws lambda invoke --cli-read-timeout`; timestamp casts for read-backs; tighten note to disable **`ALLOW_MUTATING_SQL`** after maintenance alongside catalog wipe.
- [x] **Policy** — Same runbook: **Policy: `users` table`** — assistants and operators must not delete or truncate `users` (including via `wipe_catalog`); refuse chat-driven user deletion and route legal erasure outside ad-hoc RDS Query.
- [x] **Cursor skill** — [`.cursor/skills/query-rds/SKILL.md`](.cursor/skills/query-rds/SKILL.md) — Agent bullet mirroring the users-table refusal for `/query_rds`.

---

## 2026-05-04 — Pre-public release: Security hardening and professional README

### Completed

- [x] **Professional README** — [`README.md`](README.md) — Complete rewrite transforming internal-facing documentation into product-focused presentation; includes architecture mermaid diagram, feature overview for students/instructors, tech stack table, quick start guide, and security section with proprietary notice.
- [x] **Security hardening — IAM policy JSON sanitization** — [`infrastructure/iam-policy-github-deploy-web.json`](infrastructure/iam-policy-github-deploy-web.json), [`infrastructure/iam-policy-github-deploy-backend.json`](infrastructure/iam-policy-github-deploy-backend.json), [`infrastructure/iam-trust-github-oidc.json`](infrastructure/iam-trust-github-oidc.json) — Replaced hardcoded AWS account id with **`YOUR_AWS_ACCOUNT_ID`** placeholder in IAM policy files; [`scripts/apply-github-deploy-role-policies.sh`](scripts/apply-github-deploy-role-policies.sh) / [`.ps1`](scripts/apply-github-deploy-role-policies.ps1) substitute it from `sts get-caller-identity` before `put-role-policy`.
- [x] **Security hardening — GitHub variable setup** — Set `AWS_ACCOUNT_ID` GitHub Actions variable on **dev** and **prod** environments via `/use-cli` (AWS) and `/github-cli` (GitHub CLI); same value used for both environments.
- [x] **Security hardening — ImplementationHistory sanitization** — Redacted specific AWS resource identifiers (CloudFront domain, distribution ID, S3 bucket names, account ID references) from historical entries while preserving engineering narrative.
- [x] **Security policy** — [`SECURITY.md`](SECURITY.md) — Created security policy document with vulnerability reporting guidelines, supported versions table, AWS account ID placeholder instructions, and security best practices for operators.

### Ops

- When deploying IAM policies from the JSON files, operators run [`scripts/apply-github-deploy-role-policies.sh`](scripts/apply-github-deploy-role-policies.sh) / [`.ps1`](scripts/apply-github-deploy-role-policies.ps1) (substitutes **`YOUR_AWS_ACCOUNT_ID`**) or replace that placeholder manually before upload.
- The `AWS_ACCOUNT_ID` GitHub variable is set on both dev and prod environments for workflow use.

---

## 2026-05-04 — Operator RDS query Lambda (replaces standalone wipe)

### Completed

- [x] **RDS query / wipe** — [`infrastructure/lambda/rds_query/index.py`](infrastructure/lambda/rds_query/index.py), [`infrastructure/templates/rds-query-stack.yaml`](infrastructure/templates/rds-query-stack.yaml), [`scripts/deploy-rds-query-stack.sh`](scripts/deploy-rds-query-stack.sh), runbook [`infrastructure/database/RDS_QUERY_RUNBOOK.md`](infrastructure/database/RDS_QUERY_RUNBOOK.md) — invoke-only in-VPC Lambda: read-only SQL (allowlisted first-token prefixes), mutating SQL gated by **`allow_mutating_sql`** + stack parameter **`AllowMutatingSql`**, catalog wipe via **`wipe_catalog`** + **`AllowCatalogWipe`**; **`confirm`** matches **`EXPECTED_ENVIRONMENT`**; **`wipe_catalog`** and **`sql`** mutually exclusive; no API Gateway or function URL.
- [x] **Removed standalone wipe** — deleted `infrastructure/lambda/rds_wipe/`, `rds-wipe-stack.yaml`, `deploy-rds-wipe-stack.sh`, `RDS_WIPE_RUNBOOK.md`, and [`tests/unit/test_rds_wipe.py`](tests/unit/test_rds_wipe.py).

### Ops

- Single operator entry point: [**RDS_QUERY_RUNBOOK.md**](infrastructure/database/RDS_QUERY_RUNBOOK.md). Delete legacy CloudFormation stack **`StreamMyCourse-RdsWipe-<env>`** in AWS if it still exists.

- [x] **Read-path DML guard** — same Lambda: `sql_contains_mutating_clause` (regex) blocks **`WITH … DELETE/UPDATE`**, **`SELECT … INTO`**, and other common DML/DDL on the read-only invoke path; see [`tests/unit/test_rds_query.py`](tests/unit/test_rds_query.py).

---

## 2026-05-04 — Video stack: CloudFront OAC + invalidation Lambda wired

### Completed

- [x] **Private S3 via OAC** — [`infrastructure/templates/video-stack.yaml`](infrastructure/templates/video-stack.yaml) — `AWS::CloudFront::OriginAccessControl`; S3 origin uses **`OriginAccessControlId`** and **`S3OriginConfig: {}`**; **`AWS::S3::BucketPolicy`** grants **`s3:GetObject`** to **`cloudfront.amazonaws.com`** with **`AWS:SourceArn`** = this distribution only.
- [x] **Invalidation Lambda in template** — `StreamMyCourse-CfInvalidate-<env>` (`Handler: index.lambda_handler`), IAM **`cloudfront:CreateInvalidation`** scoped to that distribution ARN; [`scripts/deploy-backend.sh`](scripts/deploy-backend.sh) and [`infrastructure/deploy.ps1`](infrastructure/deploy.ps1) zip/upload [`cloudfront_invalidation/index.py`](infrastructure/lambda/cloudfront_invalidation/index.py) and pass **`InvalidationLambdaCodeS3Bucket`** / **`InvalidationLambdaCodeS3Key`**; CloudFormation deploy uses **`CAPABILITY_NAMED_IAM`** for named Lambda execution roles.

---

## 2026-05-04 — CloudFront CDN for video streaming (PriceClass_200)

### Completed

- [x] **CloudFront Distribution** — [`infrastructure/templates/video-stack.yaml`](infrastructure/templates/video-stack.yaml) — Added `AWS::CloudFront::Distribution` with:
  - **PriceClass_200**: Covers North America, Europe, Asia, Middle East (free tier eligible: 1TB/month data transfer)
  - **HTTP/2 and HTTP/3**: `HttpVersion: http2and3` for modern performance
  - **CORS passthrough**: Forwards `Origin`, `Access-Control-Request-Headers`, `Access-Control-Request-Method`, `Range`, `If-Range` headers to S3 for HTML5 video streaming
  - **Long cache**: `DefaultTTL: 31536000` (1 year) — videos are immutable at unique UUID-based keys
  - **Query string forwarding**: Enables S3 presigned URL compatibility through CloudFront
  - **HTTPS only**: `ViewerProtocolPolicy: redirect-to-https`

- [x] **S3 CORS update** — Enhanced CORS configuration with extended headers for cross-origin `<video>` element byte-range requests (progressive MP4 playback)

- [x] **Cache invalidation Lambda** — [`infrastructure/lambda/cloudfront_invalidation/index.py`](infrastructure/lambda/cloudfront_invalidation/index.py) — Later **deployed with the video stack** (see **Video stack: CloudFront OAC + invalidation Lambda wired** entry same day); invoke-only `CreateInvalidation` for emergency takedown and future lesson replacement flows.

### Dev Stack Outputs

| Output | Value |
|--------|-------|
| **CloudFront Domain** | `[REDACTED-dev-cf-domain]` |
| **Distribution ID** | `[REDACTED-dev-distribution-id]` |
| **S3 Bucket** | `[REDACTED-dev-video-bucket]` |

### Deploy

- Local dev deploy validated CloudFront distribution creation (10-15 min propagation)
- CI/CD [`deploy-backend.yml`](.github/workflows/deploy-backend.yml) progressed through backend deploy phases for non-prod then prod stacks (historical ordering — see live workflow **`needs`** graph)
- All environments now serve video through CloudFront CDN

---

## 2026-05-04 — Video bucket CORS: allow `Range` for cross-origin MP4 playback

### Completed

- [x] **S3 CORS `AllowedHeaders`** — [`infrastructure/templates/video-stack.yaml`](infrastructure/templates/video-stack.yaml) — added **`Range`** and **`If-Range`** so browser preflight succeeds for presigned GET playback from student/teacher origins. Without these, clients may not issue byte-range requests and can buffer for a long time on large MP4s (especially when `moov` is late in the file).

### Ops

- Redeploy **`StreamMyCourse-Video-<env>`** (or equivalent) so the bucket CORS updates; **no** video re-upload required.

---

## 2026-05-04 — Course-scoped S3 keys (`{courseId}/lessons/...`) + optional RDS wipe stack

### Completed

- [x] **S3 object keys** — [`infrastructure/lambda/catalog/services/course_management/storage.py`](infrastructure/lambda/catalog/services/course_management/storage.py) — lesson video `{courseId}/lessons/{lessonId}/video/{uuid}.{ext}`, lesson thumbnail `.../thumbnail/{uuid}.{ext}`, course cover `{courseId}/thumbnail/{uuid}.{ext}`; strict **`presign_get`** full-key patterns (UUID segments); [`service.py`](infrastructure/lambda/catalog/services/course_management/service.py) validator prefixes; [`ports.py`](infrastructure/lambda/catalog/services/course_management/ports.py) `presign_put` gains `course_id` / `lesson_id`.
- [x] **Catalog IAM** — [`infrastructure/templates/api-stack.yaml`](infrastructure/templates/api-stack.yaml) — `S3PresignedUrl` resource ARN widened from `${bucket}/uploads/*` to **`${bucket}/*`** so presigned PUT/GET/DELETE work for the new prefixes (mitigated by Lambda-side key validation).
- [x] **Operator wipe tooling** (superseded by **RDS query Lambda** entry same day) — was a dedicated `rds_wipe` stack + **`RDS_WIPE_RUNBOOK`**; catalog TRUNCATE now runs via **`rds_query`** with **`wipe_catalog`** (see [**RDS_QUERY_RUNBOOK.md**](infrastructure/database/RDS_QUERY_RUNBOOK.md)).
- [x] **Integration cleanup** — [`tests/integration/helpers/cleanup.py`](tests/integration/helpers/cleanup.py) — session safety net empties the **whole** configured non-prod video bucket (not only legacy `uploads/` prefixes).

### Ops

- Before first deploy of this layout to an environment with legacy **`uploads/`** data: follow [**RDS_QUERY_RUNBOOK.md**](infrastructure/database/RDS_QUERY_RUNBOOK.md) (empty video bucket → invoke catalog wipe via **`rds_query`** → deploy catalog). Order matters so mixed old keys + new `presign_get` never coexist.

---

## 2026-05-04 — Display name without Cognito GetUser; resilient enrollment preview detection

### Completed

- [x] **Header profile** — [`frontend/src/lib/cognito-display-name.ts`](frontend/src/lib/cognito-display-name.ts) — build merged profile from the **ID token** only; removed **`fetchUserAttributes()`** (Cognito **GetUser**, `POST` to `cognito-idp`) so localhost/DevTools no longer shows **400** for display-name resolution when access-token scopes omit **`aws.cognito.signin.user.admin`**. Optional **`poolAttrs`** argument preserves merge tests without a network call. [`cognito-display-name.test.ts`](frontend/src/lib/cognito-display-name.test.ts), [`StudentHeader.dom.test.tsx`](frontend/src/student-app/StudentHeader.dom.test.tsx).
- [x] **Enrollment + preview** — [`frontend/src/lib/api.ts`](frontend/src/lib/api.ts) — **`isEnrollmentRequiredError`** (`code: enrollment_required` or **403** + enrollment message); **`lessonPreviewsToStubLessons`** accepts null/undefined/empty. [`CourseDetailPage.tsx`](frontend/src/pages/CourseDetailPage.tsx), [`LessonPlayerPage.tsx`](frontend/src/pages/LessonPlayerPage.tsx).

---

## 2026-05-04 — Cognito OAuth scopes + enrollment-gated lesson preview UI

### Completed

- [x] **Cognito app clients** — [`infrastructure/templates/auth-stack.yaml`](infrastructure/templates/auth-stack.yaml) — `AllowedOAuthScopes` includes **`aws.cognito.signin.user.admin`** for student and teacher Hosted UI clients so the access token satisfies **GetUser** (Amplify **`fetchUserAttributes`**) and clears **`NotAuthorizedException` / `Access Token does not have required scopes`** on load.
- [x] **SPA Amplify** — [`frontend/src/lib/auth.ts`](frontend/src/lib/auth.ts) — OAuth **`scopes`** list matches the app client; [`SignIn.dom.test.tsx`](frontend/src/components/auth/SignIn.dom.test.tsx) test config aligned.
- [x] **Enrollment-required flows** — [`frontend/src/lib/api.ts`](frontend/src/lib/api.ts) — shared **`lessonPreviewsToStubLessons`** for anonymous **`GET /courses/:id/preview`** outline rows. [`CourseDetailPage.tsx`](frontend/src/pages/CourseDetailPage.tsx) and [`LessonPlayerPage.tsx`](frontend/src/pages/LessonPlayerPage.tsx) load that preview when **`enrollment_required`** so users still see lesson titles; lesson player disables sidebar links and prev/next until enrolled, and sets **course** from preview when **`getCourse`** never ran.

### Ops

- Deploy **auth stack** and **rebuild student + teacher SPAs** after merge; users should **sign out and sign in again** so tokens are minted with the new scope.

---

## 2026-05-04 — Enrollment reliability: Cognito PostAuthentication user sync + enroll-time profile upsert

### Completed

- [x] **Cognito → RDS** — New Lambda [`infrastructure/lambda/cognito_user_profile_sync/handler.py`](infrastructure/lambda/cognito_user_profile_sync/handler.py) (`PostAuthentication`): idempotent `users` UPSERT (same SQL contract as catalog `UserProfileRdsRepository.put_profile`); failures are logged and **do not** block login.
- [x] **IaC** — [`infrastructure/templates/auth-stack.yaml`](infrastructure/templates/auth-stack.yaml) — optional VPC Lambda, IAM, `LambdaConfig.PostAuthentication`, parameters `RdsStackName`, `EnableUserProfileSync`, `CognitoUserProfileSyncCodeS3Bucket` / `Key`.
- [x] **CI** — [`.github/workflows/deploy-backend.yml`](.github/workflows/deploy-backend.yml) — package sync zip, deploy auth with RDS + sync flags (**dev** / **prod**); **`CAPABILITY_NAMED_IAM`** for named sync role. [`.github/workflows/ci.yml`](.github/workflows/ci.yml) — Vulture/Radon include the new Lambda tree.
- [x] **Catalog API** — [`services/course_management/controller.py`](infrastructure/lambda/catalog/services/course_management/controller.py) — required [`UserProfileProvisioner`](infrastructure/lambda/catalog/services/course_management/ports.py); **enroll** calls `get_or_create_profile` before `enroll_in_published_course`. [`index.py`](infrastructure/lambda/catalog/index.py) passes `auth_service` into `handle`.
- [x] **Boundaries** — [`scripts/check_lambda_boundaries.py`](scripts/check_lambda_boundaries.py) scans `cognito_user_profile_sync`; `repo.py` holds boto3 + psycopg2.
- [x] **Student SPA** — [`StudentProfileBootstrap`](frontend/src/components/auth/StudentProfileBootstrap.tsx) + Vitest; mounted in [`student-app/App.tsx`](frontend/src/student-app/App.tsx).
- [x] **Local deploy** — [`infrastructure/deploy.ps1`](infrastructure/deploy.ps1) — optional auth params for sync Lambda + `CAPABILITY_NAMED_IAM` on auth template.

### Ops

- First deploy with sync needs **RDS stack exports** present in the account (same region as auth). Re-deploy **auth** after changing sync code so `CognitoUserProfileSyncCodeS3Key` updates.

---

## 2026-05-04 — Instructor dashboard: GET /courses/mine (draft + published)

### Completed

- [x] **API** — [`infrastructure/lambda/catalog/services/course_management/controller.py`](infrastructure/lambda/catalog/services/course_management/controller.py) — `GET /courses/mine` (routed before `/courses/{id}`) returns `as_course_list` for **teachers** (filter `created_by` = Cognito `sub`) and **admins** (all courses); when auth is not enforced, same “dev” behavior as other routes (full `list_courses()`).
- [x] **Service** — [`service.py`](infrastructure/lambda/catalog/services/course_management/service.py) — `list_instructor_courses` uses `_public_course_dict` + lesson-thumbnail fallback for hero images.
- [x] **Repo** — [`ports.py`](infrastructure/lambda/catalog/services/course_management/ports.py), [`rds_repo.py`](infrastructure/lambda/catalog/services/course_management/rds_repo.py), [`repo.py`](infrastructure/lambda/catalog/services/course_management/repo.py) — `list_courses_by_instructor` (RDS `ORDER BY created_at ASC`; Dynamo filter + sort by `createdAt`).
- [x] **API Gateway** — [`infrastructure/templates/api-stack.yaml`](infrastructure/templates/api-stack.yaml) — resource `/courses/mine`, `GET` + `OPTIONS`, Cognito authorizer wiring; deployment logical id **CatalogApiDeploymentV8** (bump so stage picks up new methods).
- [x] **Teacher UI** — [`frontend/src/lib/api.ts`](frontend/src/lib/api.ts) `listInstructorCourses`, [`InstructorDashboard.tsx`](frontend/src/pages/InstructorDashboard.tsx) uses it instead of public `GET /courses`.
- [x] **Tests** — [`tests/unit/services/course_management/test_service.py`](tests/unit/services/course_management/test_service.py), [`test_controller.py`](tests/unit/services/course_management/test_controller.py), [`test_repo.py`](tests/unit/services/course_management/test_repo.py), [`test_rds_repos.py`](tests/unit/test_rds_repos.py).

### Ops

- Deploy **API stack** after merge so API Gateway exposes `GET /courses/mine` before relying on the new teacher build in a given environment.

---

## 2026-05-04 — Docs: deployed dev/prod use RDS only; DynamoDB catalog deprecated

### Completed

- [x] **Contract alignment** — [`design.md`](design.md), [`roadmap.md`](roadmap.md) — **managed dev and prod** run the catalog API on **RDS PostgreSQL** (`USE_RDS=true`); **DynamoDB** is **deprecated** there and is **not** used for application traffic. The Lambda still implements the DynamoDB repo path for **local / emergency rollback** only. Linked [ADR-0008](plans/architecture/adr-0008-dynamodb-to-rds-migration.md), [`001_initial_schema.sql`](infrastructure/database/migrations/001_initial_schema.sql), and deploy pipeline job names (`deploy-rds-dev` / `deploy-rds-prod`, etc.).

---

## 2026-05-04 — Repo root: product readme, proprietary license, remove actionlint vendor docs

### Completed

- [x] **Root readme** — [`README.md`](README.md) — replaced mistaken upstream **actionlint** readme with a short StreamMyCourse overview, maintainer pointers (`AGENTS.md`, `design.md`), and layout table; states the repository is not for public redistribution.
- [x] **License** — [`LICENSE.txt`](LICENSE.txt) — **proprietary / all rights reserved** (replaces rhysd MIT text that shipped with the old readme).
- [x] **Cleanup** — removed repository root **`docs/*.md`** files that were **vendored actionlint documentation** (`checks.md`, `install.md`, `usage.md`, etc.). Product docs remain under [`infrastructure/docs/`](infrastructure/docs/).
- [x] **Cursor skill** — [`.cursor/skills/review-and-commit/SKILL.md`](.cursor/skills/review-and-commit/SKILL.md) — **`/review_and_commit`** workflow (review pending changes, fix findings, then **`/commit`** without push unless asked).

---

## 2026-05-04 — Auth UI: consistent header display name (Cognito profile merge)

### Completed

- [x] **Display name** — [`frontend/src/lib/cognito-display-name.ts`](frontend/src/lib/cognito-display-name.ts) — if the user pool returns **empty** profile strings, **restore non-empty ID token claims** (e.g. `given_name` from hosted UI) after merge so student and teacher chrome match; for **email-shaped** Cognito usernames, the short label uses the **local part** of the address.
- [x] **Tests** — [`frontend/src/lib/cognito-display-name.test.ts`](frontend/src/lib/cognito-display-name.test.ts) — token `given_name` kept when pool sends blank `given_name`; email-username case expects local part.

---

## 2026-05-04 — Course delete: DB-first, NotFound for missing id, S3 client timeouts

### Completed

- [x] **Service** — [`infrastructure/lambda/catalog/services/course_management/service.py`](infrastructure/lambda/catalog/services/course_management/service.py) — `delete_course` raises **`NotFound`** when the course id does not exist (fixes **admin** `DELETE` on a random UUID previously returning `deleted: true`). **Persist `delete_course_and_lessons` before S3 cleanup** so the catalog updates even if S3 is slow; S3 remains best-effort via `_delete_media_keys`.
- [x] **Storage** — [`infrastructure/lambda/catalog/services/course_management/storage.py`](infrastructure/lambda/catalog/services/course_management/storage.py) — S3 client **`connect_timeout=5`**, **`read_timeout=15`** to reduce unbounded hangs on `delete_objects`.
- [x] **Tests** — [`tests/unit/services/course_management/test_service.py`](tests/unit/services/course_management/test_service.py), [`tests/unit/services/course_management/test_storage.py`](tests/unit/services/course_management/test_storage.py), [`tests/unit/services/course_management/test_controller.py`](tests/unit/services/course_management/test_controller.py) — NotFound, DB-before-S3 order, controller **404**, Config timeouts.

### Ops note

- Prod **`DELETE`** can still hit the **30s Lambda limit** if many/large S3 deletes exceed wall-clock budget; the **RDS row is removed first**, so **`GET /courses`** reflects the delete even when the invocation errors with timeout. Optional follow-up: raise **`Timeout`** in [`infrastructure/templates/api-stack.yaml`](infrastructure/templates/api-stack.yaml) or shorten/async S3 cleanup.

---

## 2026-05-04 — API and client: no-store for JSON (stale course list after delete)

### Completed

- [x] **Lambda** — [`infrastructure/lambda/catalog/services/common/http.py`](infrastructure/lambda/catalog/services/common/http.py) — `Cache-Control: no-store` on **all** successful JSON responses (not only 4xx/5xx), so `GET /courses` and other catalog reads are not served from HTTP caches after mutations (e.g. `DELETE /courses/{id}`).
- [x] **Frontend** — [`frontend/src/lib/api.ts`](frontend/src/lib/api.ts) — `fetch` with `cache: 'no-store'` for API calls (including `getUploadUrl`).
- [x] **Tests** — [`tests/unit/services/common/test_http.py`](tests/unit/services/common/test_http.py) — assert `no-store` on 200/201 JSON responses.

---

## 2026-05-04 — RDS verify: reusable workflow + unified Environment secrets

### Completed

- [x] **Reusable workflow** — [`.github/workflows/verify-rds-reusable.yml`](.github/workflows/verify-rds-reusable.yml) — single implementation for stack resolution, Cognito mint / JWT fallback, and **`pytest test_rds_path.py`**. Job attaches **`environment: ${{ inputs.github_environment }}`** so secrets/vars resolve per **dev** or **prod** without cross-environment names in YAML. **OIDC role** is passed as input **`aws_deploy_role_arn`** from caller **`${{ vars.AWS_DEPLOY_ROLE_ARN }}`** (repository **Actions variable**; `secrets` is not available in `workflow_call` `with:` on the caller). **Fix (2026-05-04):** first Deploy run failed **`configure-aws-credentials`** empty role — resolved by repository variable + input wiring.
- [x] **Deploy workflow** — [`.github/workflows/deploy-backend.yml`](.github/workflows/deploy-backend.yml) — **`verify-dev-rds`** / **`verify-prod-rds`** only pass **`github_environment`** plus **CloudFormation stack inputs** (no `workflow_call` secret mapping; avoids invalid `environment` + `uses` on the same job).
- [x] **GitHub naming** — **dev** and **prod** environments each expose the **same keys**: **`COGNITO_RDS_VERIFY_TEST_PASSWORD`**, optional **`COGNITO_RDS_VERIFY_JWT`**, optional variable **`COGNITO_RDS_VERIFY_TEST_USERNAME`** (values differ per environment). Retired per-environment-suffixed **`COGNITO_RDS_VERIFY_DEV_*` / `COGNITO_RDS_VERIFY_PROD_*`** for verify jobs, and legacy **`INTEG_*_COGNITO_*`**.
- [x] **Contract tests** — [`tests/unit/test_deploy_backend_workflow_contract.py`](tests/unit/test_deploy_backend_workflow_contract.py) — reusable has no literal dev/prod stack names; callers wire stacks + **`github_environment`** only.
- [x] **Docs / script** — [`tests/integration/README.md`](tests/integration/README.md), [`design.md`](design.md), [`scripts/ensure-ci-rds-verify-cognito-user.sh`](scripts/ensure-ci-rds-verify-cognito-user.sh), [`tests/integration/conftest.py`](tests/integration/conftest.py), [`infrastructure/templates/auth-stack.yaml`](infrastructure/templates/auth-stack.yaml) comment.

### Operator rollout

1. On GitHub **dev** and **prod** environments: create **`COGNITO_RDS_VERIFY_TEST_PASSWORD`**, optional **`COGNITO_RDS_VERIFY_JWT`**, optional variable **`COGNITO_RDS_VERIFY_TEST_USERNAME`** (copy from vault; GitHub does not reveal old secrets after delete).
2. Merge workflow to **`main`**, confirm **Verify dev RDS** / **Verify prod RDS** green.
3. Delete obsolete suffixed secrets/variables (**`COGNITO_RDS_VERIFY_DEV_*`**, **`COGNITO_RDS_VERIFY_PROD_*`**, and any remaining **`INTEG_*_COGNITO_*`**) with `gh secret delete` / `gh variable delete` and `-e dev` / `-e prod`.

---

## 2026-05-04 — Option B: layout `chromeHeader`, remove legacy `Header`

### Completed

- [x] **`Layout`** — [`frontend/src/components/layout/Layout.tsx`](frontend/src/components/layout/Layout.tsx) — optional **`chromeHeader`** (fixed app nav); main column uses **`pt-20`** when set (clears **`h-16`** bar plus air gap so content does not sit flush under the header); removed legacy **`showMarketingHeader`** / marketing **`Header`** integration.
- [x] **Student / teacher shells** — [`frontend/src/student-app/App.tsx`](frontend/src/student-app/App.tsx), [`frontend/src/teacher-app/App.tsx`](frontend/src/teacher-app/App.tsx) — pass **`chromeHeader={<StudentHeader />}`** / **`<TeacherHeader />`**; routes + **`PostLoginRedirect`** live inside **`Layout`** children only.
- [x] **`LessonPlayerPage`** — [`frontend/src/pages/LessonPlayerPage.tsx`](frontend/src/pages/LessonPlayerPage.tsx) — dropped standalone **`Header`** and duplicate full-page gradient; uses the same student shell as catalog/detail.
- [x] **Removed** — **`Header.tsx`** and **`Header.dom.test.tsx`** from **`frontend/src/components/layout/`** — superseded by **`StudentHeader`** + tests in [`frontend/src/student-app/StudentHeader.dom.test.tsx`](frontend/src/student-app/StudentHeader.dom.test.tsx); layout contract tests in [`frontend/src/components/layout/Layout.dom.test.tsx`](frontend/src/components/layout/Layout.dom.test.tsx).
- [x] **`useCognitoDisplayName`** — [`frontend/src/lib/cognito-display-name.ts`](frontend/src/lib/cognito-display-name.ts) — **`ready`** until merged profile attributes resolve; [`StudentHeader`](frontend/src/student-app/StudentHeader.tsx) / [`TeacherHeader`](frontend/src/teacher-app/TeacherHeader.tsx) hide the label until ready to avoid flashing raw federated **`Google_…`** usernames; hook tests in [`cognito-display-name.test.ts`](frontend/src/lib/cognito-display-name.test.ts).

---

## 2026-05-04 — Remove legacy unified SPA entry (dual-build only)

### Completed

- [x] **Deleted** — `frontend/src/main.tsx`, `frontend/src/App.tsx`, `frontend/vite.config.ts` — the old combined app duplicated student + teacher routes (including **unprotected `/instructor`** on the student bundle). Production already used `student-main.tsx` / `teacher-main.tsx` only; knip entry points matched that reality.
- [x] **`frontend/index.html` restored (minimal)** — Vite **`npm run dev`** serves **`/`** from root **`index.html`**; without it the app was a blank page. The file now mirrors **`student.html`** (loads **`student-main.tsx`** only); it is **not** the legacy **`App.tsx`** entry. Production **`build:student`** still uses **`student.html`** → **`dist/student/index.html`** only.
- [x] **Student Vite** — [`frontend/vite.student.config.ts`](frontend/vite.student.config.ts) — explicit **`student.html`** Rollup input + **`closeBundle`** rename to **`dist/student/index.html`** (parity with teacher build), so the student build no longer depends on a root `index.html`.
- [x] **Scripts** — [`frontend/package.json`](frontend/package.json) — **`dev`**, **`build`**, and **`preview`** use **`vite.student.config.ts`**; local default dev is the student site (port 5173).
- [x] **Docs / env** — [`design.md`](design.md) component tree + §10 notes; [`frontend/.env.example`](frontend/.env.example) proxy comment now references **`vite.student.config.ts`**.

### Notes

- **`npm run dev:teacher`** unchanged (port 5174). **`LessonPlayerPage`** shell alignment and **`Layout`** **`chromeHeader`** shipped in **Option B** (same-day entry above).

### Follow-up (same day) — duplicate student / teacher headers (superseded by Option B)

- [x] **`Layout`** — interim **`showMarketingHeader={false}`** so marketing **`Header`** did not stack with **`StudentHeader`** / **`TeacherHeader`**; superseded by **`chromeHeader`** + removal of **`Header.tsx`**.
- [x] **Pages** — removed nested **`Layout`** from **`CourseCatalogPage`**, **`CourseDetailPage`**, **`InstructorDashboard`**, **`CourseManagement`** so route content is not wrapped in a second full chrome stack.

---

## 2026-05-04 — Artifact Janitor Lambda for S3 cleanup

### Completed

- [x] **Lambda** — [`infrastructure/lambda/artifact_janitor/index.py`](infrastructure/lambda/artifact_janitor/index.py) — Python 3.11 scheduled cleanup of old Lambda deployment artifacts; groups by `(type, environment)`, keeps 2 most recent, deletes rest; configurable via `KEEP_COUNT` and `DRY_RUN` env vars.
- [x] **Infrastructure** — [`infrastructure/templates/artifact-janitor-stack.yaml`](infrastructure/templates/artifact-janitor-stack.yaml) — CloudFormation stack with Lambda, IAM role (S3 List/Delete), EventBridge `rate(1 day)` schedule, CloudWatch logs, and error alarm.
- [x] **Deployment scripts** — [`scripts/deploy-janitor.sh`](scripts/deploy-janitor.sh) (Linux/macOS) and [`scripts/deploy-janitor.ps1`](scripts/deploy-janitor.ps1) (Windows) — package Lambda, create/update stack, deploy code.
- [x] **S3 Lifecycle backup** — 90-day retention rule on artifact bucket as safety net if Lambda fails.

### Ops

- Deployed to dev: `StreamMyCourse-ArtifactJanitor-dev` with daily schedule.
- First run cleaned **186 artifacts** (~104 MB), leaving 11 objects (2 per group + edge cases).
- Manual trigger: `aws lambda invoke --function-name StreamMyCourse-ArtifactJanitor-dev --region eu-west-1 response.json`
- View logs: `aws logs tail /aws/lambda/StreamMyCourse-ArtifactJanitor-dev --region eu-west-1 --follow`

---

## 2026-05-04 — Prod RDS PostgreSQL via Deploy workflow

### Completed

- [x] **CI/CD** — [`.github/workflows/deploy-backend.yml`](.github/workflows/deploy-backend.yml) — **`deploy-rds-prod`** (schema-applier zip + `StreamMyCourse-Rds-prod` + wait **`streammycourse-prod`**) → **`apply-schema-prod`** (Lambda invoke, assert `{"ok":true}`) → **`deploy-backend-prod`** gains **`needs`** on both jobs, **`env`** **`RDS_STACK_NAME` / `USE_RDS=true`**, and stricter **`if`** on RDS/schema success → **`verify-prod-rds`** (pytest **`test_rds_path.py`** vs **`StreamMyCourse-Api-prod`** via **`verify-rds-reusable.yml`**; GitHub **prod** Environment secrets **`COGNITO_RDS_VERIFY_*`** unified keys; see **2026-05-04 — RDS verify: reusable workflow + unified Environment secrets**).
- [x] **Workflow contract tests** — [`tests/unit/test_deploy_backend_workflow_contract.py`](tests/unit/test_deploy_backend_workflow_contract.py) — asserts prod RDS job names and **`deploy-backend-prod`** block contents (no PyYAML).
- [x] **Bootstrap script** — [`scripts/ensure-ci-rds-verify-cognito-user.sh`](scripts/ensure-ci-rds-verify-cognito-user.sh) — **`CI_RDS_VERIFY_AUTH_STACK`** `*-prod` vs dev prints hint to store password in **`COGNITO_RDS_VERIFY_TEST_PASSWORD`** on the matching GitHub Environment.
- [x] **Local RDS deploy** — [`scripts/deploy-rds-stack.sh`](scripts/deploy-rds-stack.sh) mirrors CI packaging + deploy + `aws rds wait` (Git Bash on Windows; Python zip fallback if `zip` missing); guard [`tests/unit/test_deploy_rds_stack_script.py`](tests/unit/test_deploy_rds_stack_script.py) (`bash -n`).
- [x] **Docs** — [`tests/integration/README.md`](tests/integration/README.md) prod verify + migration window + local preflight; [`design.md`](design.md) §10 prod RDS bullets.

### Operator checklist (before first green **verify-prod-rds**)

1. **`CI_RDS_VERIFY_AUTH_STACK=StreamMyCourse-Auth-prod`** + password → **`ensure-ci-rds-verify-cognito-user.sh`**.
2. GitHub **prod** Environment secret **`COGNITO_RDS_VERIFY_TEST_PASSWORD`** (and optional **`COGNITO_RDS_VERIFY_JWT`**).
3. (Legacy) DynamoDB migration is complete; no `migrate-dynamodb-to-rds.py` step remains.
4. Push **`main`** (or **Deploy** `workflow_dispatch` **full**) and confirm **Verify prod RDS** is green; smoke teacher site → catalog / playback.

---

## 2026-05-04 — CORS fail-secure, CSP headers, and audit logging

### Completed

- [x] **CORS defaults** — [`infrastructure/lambda/catalog/config.py`](infrastructure/lambda/catalog/config.py) — `ALLOWED_ORIGINS` unset, whitespace-only, or comma-only CSV yields an **empty** allowlist (no implicit `*`); explicit `ALLOWED_ORIGINS=*` still maps to wildcard for deliberate dev/tools.
- [x] **Handler gate** — [`infrastructure/lambda/catalog/index.py`](infrastructure/lambda/catalog/index.py) — after `load_config()`, empty allowlist returns **503** with `code: cors_misconfigured`, omits CORS response headers, logs **WARNING**, and **does not** call `lambda_bootstrap()`.
- [x] **HTTP helpers** — [`infrastructure/lambda/catalog/services/common/http.py`](infrastructure/lambda/catalog/services/common/http.py) — `pick_origin([])` returns `None`; `json_response` / `options_response` accept optional origin and omit CORS keys when `None`; conservative **`Content-Security-Policy`** on JSON and OPTIONS responses.
- [x] **Audit events** — [`infrastructure/lambda/catalog/services/course_management/controller.py`](infrastructure/lambda/catalog/services/course_management/controller.py) — INFO `audit_event` after successful **enrollment** and **course delete** with `audit_action`, `course_id`, `user_sub_prefix` (first 8 chars of Cognito `sub` only).
- [x] **Typing** — [`infrastructure/lambda/catalog/services/auth/controller.py`](infrastructure/lambda/catalog/services/auth/controller.py) — `handle_users_me` accepts optional origin for consistency with `json_response`.

### Tests

- Updated [`tests/unit/test_config.py`](tests/unit/test_config.py); expanded [`tests/unit/services/common/test_http.py`](tests/unit/services/common/test_http.py); [`tests/unit/test_index.py`](tests/unit/test_index.py) + autouse `ALLOWED_ORIGINS` for handler tests; [`tests/unit/test_index_logging.py`](tests/unit/test_index_logging.py) + misconfig warning test; [`tests/unit/services/course_management/test_controller_logging.py`](tests/unit/services/course_management/test_controller_logging.py) audit assertions.

### Docs

- [`design.md`](design.md) — CORS misconfiguration and security bullets updated.

### Ops

- Deployed stacks already pass `ALLOWED_ORIGINS` from `CorsAllowOrigin`; local invokes and tests must set the env explicitly.

---

## 2026-05-03 — Structured JSON Logging for Lambda

### Completed

- [x] **Common logging modules** — [`infrastructure/lambda/catalog/services/common/logging_setup.py`](infrastructure/lambda/catalog/services/common/logging_setup.py) — JSON formatter with `timestamp`, `level`, `logger`, `message`, `lambda_request_id`, `api_request_id`, `action`, `duration_ms`, `status_code` fields. `configure_logging()` reads `LOG_LEVEL` env var (default INFO). Debug warning emitted at startup when level is DEBUG.
- [x] **Runtime context** — [`infrastructure/lambda/catalog/services/common/runtime_context.py`](infrastructure/lambda/catalog/services/common/runtime_context.py) — `contextvars` for correlation IDs (`lambda_request_id` from Lambda context, `api_request_id` from API Gateway), `http_method`, `route_or_action`. Helpers: `bind_request_context()`, `clear_request_context()`, `bind_from_lambda_event()`, `update_action()`.
- [x] **Handler wireup** — [`infrastructure/lambda/catalog/index.py`](infrastructure/lambda/catalog/index.py) — calls `configure_logging()` at module load (cold start), `bind_from_lambda_event()` at request start, logs request completion with `method`, `path`, `status_code`, `duration_ms`, cleans up context in `finally`.
- [x] **Controller action logging** — [`services/course_management/controller.py`](infrastructure/lambda/catalog/services/course_management/controller.py) and [`services/auth/controller.py`](infrastructure/lambda/catalog/services/auth/controller.py) — call `update_action(action)` after routing; log `HttpError` at INFO with `status_code` and `error_code`; log unexpected exceptions at ERROR with `exc_info`.
- [x] **rds_schema_apply alignment** — [`infrastructure/lambda/rds_schema_apply/index.py`](infrastructure/lambda/rds_schema_apply/index.py) — duplicated JSON logging setup (~40 lines), `LOG_LEVEL` support, structured logs for DDL execution and completion.
- [x] **CloudFormation** — [`infrastructure/templates/api-stack.yaml`](infrastructure/templates/api-stack.yaml) — new parameter `LogLevel` (DEBUG/INFO/WARNING/ERROR/CRITICAL) passed to Lambda as `LOG_LEVEL` env var.
- [x] **Config** — [`infrastructure/lambda/catalog/config.py`](infrastructure/lambda/catalog/config.py) — `AppConfig.log_level` field populated from `LOG_LEVEL` env var.

### Security / Design Decisions

- **PII handling**: Per user requirement, PII (emails, JWTs, request bodies) is **logged as-is** without redaction at all levels (DEBUG/INFO/WARNING/ERROR). This simplifies debugging but requires operator awareness when enabling DEBUG in production.
- **JSON structure**: One JSON object per line; CloudWatch Logs Insights compatible fields (`timestamp`, `level`, `action`, `status_code`, `duration_ms`).
- **No new dependencies**: Uses stdlib `logging`, `json`, `contextvars` only (no Powertools).
- **Boundary compliance**: New modules stay in `services/common/`; no `boto3` outside repo/storage per existing rules.

### Tests

- 12 tests for `logging_setup.py` (JSON format, exception handling, log injection protection)
- 13 tests for `runtime_context.py` (binding, clearing, request ID extraction, isolation)
- 8 tests for `index.py` logging integration (context binding, cleanup, request completion)
- 6 tests for controller logging (action field, HTTP error logging, exception handling)
- 10 tests for PII handling (verification that data is logged as-is)
- **Total**: 366 unit tests passing; boundary check passes.

### Operational Notes

- Set environment variable `LOG_LEVEL=DEBUG` (via stack parameter or env) to enable verbose logging with startup warning.
- Sample CloudWatch Logs Insights query: `fields @timestamp, level, action, status_code, duration_ms | filter action == "get_course" | sort @timestamp desc | limit 20`

---

## 2026-05-03 — Verify dev RDS: mint Cognito JWT in Deploy (password secret + legacy fallback)

### Completed

- [x] **Deploy workflow** — Historically **`verify-dev-rds`** inlined Cognito mint against **`StreamMyCourse-Auth-dev`**. **Current shape:** [`.github/workflows/verify-rds-reusable.yml`](.github/workflows/verify-rds-reusable.yml) + unified GitHub Environment keys — see **2026-05-04 — RDS verify: reusable workflow + unified Environment secrets**.
- [x] **Operator bootstrap script** — [`scripts/ensure-ci-rds-verify-cognito-user.sh`](scripts/ensure-ci-rds-verify-cognito-user.sh) — creates **`ci-rds-verify@noreply.local`** (if missing), sets permanent password when **`CI_RDS_VERIFY_PASSWORD`** is set, ensures **`custom:role=teacher`**.
- [x] **Docs** — [`tests/integration/README.md`](tests/integration/README.md) — operator steps for RDS verify + bootstrap.

### IAM

- **No template/JSON change** — OIDC deploy role already includes **`cognito-idp:*`** in **`eu-west-1`** in [`infrastructure/iam-policy-github-deploy-backend.json`](infrastructure/iam-policy-github-deploy-backend.json) / [`infrastructure/templates/github-deploy-role-stack.yaml`](infrastructure/templates/github-deploy-role-stack.yaml). After policy edits, sync live IAM with [`scripts/apply-github-deploy-role-policies.sh`](scripts/apply-github-deploy-role-policies.sh) or redeploy the bootstrap stack.

### Operator checklist (GitHub **dev** environment)

1. Run **`CI_RDS_VERIFY_PASSWORD='…' ./scripts/ensure-ci-rds-verify-cognito-user.sh`** (AWS admin) once.
2. Set **`COGNITO_RDS_VERIFY_TEST_PASSWORD`** on the **dev** environment to the same password; optional variable **`COGNITO_RDS_VERIFY_TEST_USERNAME`** (defaults to **`ci-rds-verify@noreply.local`**).
3. Optional: **`COGNITO_RDS_VERIFY_JWT`** for emergency fallback; refresh when it expires if minting is broken.
4. After merge to **`main`**, confirm **Deploy** → **Verify dev RDS** is green (canary).

---

## 2026-05-03 — Resilient thumbnail presigning in course/lesson lists

### Completed

- [x] **Service hardening** — [`infrastructure/lambda/catalog/services/course_management/service.py`](infrastructure/lambda/catalog/services/course_management/service.py) — added **`_safe_presign_get`** so one invalid or legacy S3 key does not make **`GET /courses/{id}/lessons`** or published catalog payloads fail with **400** for the whole list; **`get_playback_url`** still calls strict **`presign_get`** so invalid **video** keys fail on the playback route only.
- [x] **Regression tests** — [`tests/unit/test_course_management_service.py`](tests/unit/test_course_management_service.py) — covers mixed good/bad lesson thumbnails, bad course cover keys, and unchanged strict playback signing.

### Context

- **Symptom cluster (historical):** “Thumbnails and playback broke together” often traced to **`list_lessons` returning 400** when **`CourseMediaStorage.presign_get`** rejected a key; **`_safe_presign_get`** (2026-05-03) and later **course-scoped key validation** (2026-05-04) address this—separate from API Gateway **OPTIONS** on **`/playback/...`** (already fixed in the template).

---

## 2026-05-03 — API Gateway OPTIONS for playback (CORS preflight)

### Completed

- [x] **Playback CORS** — [`infrastructure/templates/api-stack.yaml`](infrastructure/templates/api-stack.yaml) — added **`PlaybackOptionsMethod`** (`OPTIONS` on `/playback/{courseId}/{lessonId}`, `AuthorizationType: NONE`, AWS_PROXY to the catalog Lambda) so browsers get a **204** CORS response before credentialed **`GET`**; renamed deployment **`CatalogApiDeploymentV6` → `CatalogApiDeploymentV7`** and pointed **`CatalogApiStage`** at the new snapshot so the stage picks up the method.

### Context

- **Symptom:** Student SPA (`https://dev.streammycourse.click`) called **`GET /playback/...`** with **`Authorization`**; the browser’s **OPTIONS** preflight hit API Gateway with **no** `OPTIONS` method on that resource, so DevTools showed CORS failures and **`net::ERR_FAILED`** even though **`GET`** remained the authorized path.

---

## 2026-05-03 — VPC schema-applier Lambda (CI `apply-schema-dev` without runner → RDS TCP)

### Completed

- [x] **In-VPC migrator** — [`infrastructure/lambda/rds_schema_apply/index.py`](infrastructure/lambda/rds_schema_apply/index.py) — Lambda handler reads **`SECRET_ARN`**, pulls RDS JSON from Secrets Manager, runs bundled **`schema.sql`** (copy of [`001_initial_schema.sql`](infrastructure/database/migrations/001_initial_schema.sql) at zip build time) via **`psycopg2`** with **`sslmode=require`**, statement-splitting safe for the current DDL file.
- [x] **`rds-stack.yaml`** — parameters **`SchemaApplierCodeS3Bucket`** / **`SchemaApplierCodeS3Key`** (optional; both empty skips the Lambda); resources **`SchemaApplierLambdaRole`** + **`SchemaApplierLambda`** (`StreamMyCourse-RdsSchemaApplier-${Environment}`, same private subnet + Lambda SG as the catalog function); export **`SchemaApplierFunctionName`** when present.
- [x] **Deploy workflow** — [`.github/workflows/deploy-backend.yml`](.github/workflows/deploy-backend.yml) — `deploy-rds-dev` builds the zip (Linux **`psycopg2-binary`** wheel), uploads to **`streammycourse-artifacts-<account>-eu-west-1`**, passes bucket/key into **`aws cloudformation deploy`**; `apply-schema-dev` replaces **`psql`** with **`aws lambda invoke`** + **`jq`** assert on **`{"ok":true}`**.

---

## 2026-05-03 — RDS PostgreSQL dev rollout via CI/CD (deploy pipeline + smoke tests)

### Completed

- [x] **CI validation** — [`.github/workflows/ci.yml`](.github/workflows/ci.yml) — added [`infrastructure/templates/rds-stack.yaml`](infrastructure/templates/rds-stack.yaml) to the CloudFormation parse step so RDS template breakage is caught pre-merge.
- [x] **Deploy pipeline (dev)** — [`.github/workflows/deploy-backend.yml`](.github/workflows/deploy-backend.yml) — three RDS-focused jobs added alongside existing backend + HTTPS pytest gates:
  - **`deploy-rds-dev`** — builds a **schema-applier** zip (`infrastructure/lambda/rds_schema_apply/index.py` + vendored **`psycopg2-binary`** + copied **`001_initial_schema.sql`** as `schema.sql`), uploads to **`streammycourse-artifacts-<account>-<region>`**, then `aws cloudformation deploy` for `StreamMyCourse-Rds-dev` with **`SchemaApplierCodeS3Bucket`** / **`SchemaApplierCodeS3Key`**, then `aws rds wait db-instance-available` on `streammycourse-dev`.
  - **`apply-schema-dev`** — resolves **`SchemaApplierFunctionName`** from stack outputs and runs **`aws lambda invoke`** (payload `{}`); the Lambda runs in the **private subnet** with the catalog **Lambda SG**, reads **`SECRET_ARN`** from env, fetches JSON from Secrets Manager, and executes the bundled DDL with **`psycopg2`** + **`sslmode=require`** (no credentials on the GitHub runner, no TCP 5432 from the runner).
  - **`verify-dev-rds`** — calls **`verify-rds-reusable.yml`** with **`github_environment: dev`** and dev stack inputs; exports **`INTEGRATION_*`** pytest env vars + **`INTEGRATION_COGNITO_JWT`**, then runs **`test_rds_path.py`**.
- [x] **Dev backend wiring** — [`deploy-backend-dev`](.github/workflows/deploy-backend.yml) job now sets **`RDS_STACK_NAME=StreamMyCourse-Rds-dev`** + **`USE_RDS=true`** as job-level env vars and depends on `deploy-rds-dev` + `apply-schema-dev`. [`scripts/deploy-backend.sh`](scripts/deploy-backend.sh) already forwards both to `aws cloudformation deploy` as `RdsStackName` / `UseRds` parameter overrides (no script change needed).
- [x] **Integration smoke tests** — [`tests/integration/test_rds_path.py`](tests/integration/test_rds_path.py) — catalog smoke using the existing `api` / `course_factory` / `lesson_factory` fixtures (POST/GET round-trip, PUT persistence, lesson FK).

### Infra follow-up (manual / non-CI deploys)

- **`rds-stack.yaml`** parameters **`SchemaApplierCodeS3Bucket`** / **`SchemaApplierCodeS3Key`** default to empty — omitting them skips the applier Lambda (useful for accounts that only want VPC+RDS and will run **`psql`** from a bastion). CI always passes both so **`StreamMyCourse-RdsSchemaApplier-dev`** exists and **`apply-schema-dev`** can invoke it.

### Decisions

- **Dev over a new `beta` environment** — no users means no maintenance window is needed; existing `dev` GitHub Environment already has OIDC + secrets.
- **No dedicated health endpoint** — integration tests against the deployed API are a stronger signal (exercise real adapters, FKs, and serializers) than a `/health` probe and don't grow the public surface.
- **Feature flag remains the rollback path** — `USE_RDS=false` + redeploy reverts in minutes; the DynamoDB stack stays intact until the operator explicitly tears it down.

### Deferred to operator (post-merge)

- First full **dev** pipeline run on AWS (RDS stack + schema Lambda + `USE_RDS=true` + `verify-dev-rds`) and a rollback drill. Plan: [`.cursor/plans/rds_dev_rollout_ci_cd_39a30e0b.plan.md`](.cursor/plans/rds_dev_rollout_ci_cd_39a30e0b.plan.md).

---

## 2026-05-03 — RDS PostgreSQL migration scaffold (feature-flagged, `USE_RDS=false` default)

### Completed

- [x] **Infra (new stack)** — [`infrastructure/templates/rds-stack.yaml`](infrastructure/templates/rds-stack.yaml) — 1-AZ VPC (public + private subnets, no NAT), **private** RDS **PostgreSQL 16** **`db.t4g.micro`** (encrypted, `DeletionProtection: true`), **Secrets Manager** secret attached via **`SecretTargetAttachment`** (auto-generated password), Security Groups for **RDS** / **Lambda** / **VPC endpoints**, **Interface** endpoints (`secretsmanager`, `logs`) + **Gateway** endpoints (`s3`, `dynamodb`). Exports **VPC id**, **private subnet id**, **Lambda SG id**, **DB secret ARN**, **DB host/port/name** for cross-stack consumption.
- [x] **Infra (api stack wiring)** — [`infrastructure/templates/api-stack.yaml`](infrastructure/templates/api-stack.yaml) — added parameters **`RdsStackName`** + **`UseRds`**; Lambda gets `VpcConfig` (SubnetIds + SecurityGroupIds imported from `RdsStackName`), RDS-related env vars (**`USE_RDS`**, **`DB_HOST`**, **`DB_PORT`**, **`DB_NAME`**, **`DB_SECRET_ARN`**), and IAM for `ec2:*NetworkInterface*` (VPC ENIs) + `secretsmanager:GetSecretValue` scoped to the RDS secret. **Lambda timeout** raised **15s → 30s** to absorb VPC cold start + Secrets Manager fetch.
- [x] **Schema** — [`infrastructure/database/migrations/001_initial_schema.sql`](infrastructure/database/migrations/001_initial_schema.sql) — **`uuid-ossp`** extension + **`users`** / **`courses`** / **`lessons`** / **`enrollments`** tables with **`TIMESTAMPTZ`**, **`UUID PRIMARY KEY`**, **`snake_case`** columns, **`ON DELETE CASCADE`** for `lessons → courses`, and **`idx_enrollments_course_id`** for future dashboard queries.
- [x] **RDS adapters (Clean Architecture — ports unchanged)** — new `rds_repo.py` modules implementing existing repo ports:
  - [`services/course_management/rds_repo.py`](infrastructure/lambda/catalog/services/course_management/rds_repo.py) — `CourseCatalogRdsRepository` (`CourseCatalogRepositoryPort`)
  - [`services/enrollment/rds_repo.py`](infrastructure/lambda/catalog/services/enrollment/rds_repo.py) — `EnrollmentRdsRepository` (`EnrollmentRepositoryPort`); idempotent upsert via `ON CONFLICT (user_sub, course_id) DO NOTHING`
  - [`services/auth/rds_repo.py`](infrastructure/lambda/catalog/services/auth/rds_repo.py) — `UserProfileRdsRepository` (new [`services/auth/ports.py::UserProfileRepositoryPort`](infrastructure/lambda/catalog/services/auth/ports.py))
  - All use **`psycopg2`** directly with **parameterized SQL**, handle `UUID` ↔ `str`, `datetime` ↔ ISO string, and **`snake_case`** ↔ **`camelCase`** mapping; connections cached per warm Lambda container with a retry on `psycopg2.OperationalError`.
- [x] **Auth service decoupled from repo class** — [`services/auth/service.py`](infrastructure/lambda/catalog/services/auth/service.py) now depends on **`UserProfileRepositoryPort`** (structural), enabling DynamoDB / RDS swap via wiring only.
- [x] **Config + wiring** — [`config.py`](infrastructure/lambda/catalog/config.py) adds **`use_rds`** / **`db_host`** / **`db_name`** / **`db_port`** / **`db_secret_arn`** (defaults keep existing tests green). [`bootstrap.py`](infrastructure/lambda/catalog/bootstrap.py) gains `_build_rds_connection_factory` (Secrets Manager fetch + `psycopg2.connect(sslmode='require')`) and `_build_course_repo` / `_build_enrollment_repo` / `_build_auth_repo` that return the RDS or DynamoDB adapter based on **`USE_RDS`**. `TABLE_NAME` becomes optional when `USE_RDS=true`.
- [x] **Packaging (native deps for Lambda x86_64)** — [`infrastructure/lambda/catalog/requirements.txt`](infrastructure/lambda/catalog/requirements.txt) pins **`psycopg2-binary==2.9.9`**; [`_vendor_bootstrap.py`](infrastructure/lambda/catalog/_vendor_bootstrap.py) prepends `_vendor/` to `sys.path` (imported first from [`index.py`](infrastructure/lambda/catalog/index.py)). [`scripts/deploy-backend.sh`](scripts/deploy-backend.sh) and [`infrastructure/deploy.ps1`](infrastructure/deploy.ps1) build the Lambda zip in a temp dir and run `pip install -t _vendor --platform manylinux2014_x86_64 --only-binary=:all: --python-version 3.11 --implementation cp`. **`.gitignore`** excludes `infrastructure/lambda/catalog/_vendor/`.
- [x] **Data migration tool (legacy, removed)** — `scripts/migrate-dynamodb-to-rds.py` — one-shot idempotent DynamoDB → RDS copy used during cutover; deleted after migration completion.
- [x] **IAM (GitHub deploy role)** — [`infrastructure/iam-policy-github-deploy-backend.json`](infrastructure/iam-policy-github-deploy-backend.json) + [`infrastructure/templates/github-deploy-role-stack.yaml`](infrastructure/templates/github-deploy-role-stack.yaml) — added **`RdsStackManage`**, **`Ec2VpcStackManage`**, **`SecretsManagerRdsCredentials`**, **`SecretsManagerRotationAndList`** statements so CI can deploy `StreamMyCourse-Rds-*`.
- [x] **Boundary check** — [`scripts/check_lambda_boundaries.py`](scripts/check_lambda_boundaries.py) — `bootstrap.py` added to `allowed_boto3_files`; new `allowed_psycopg2_files` (`bootstrap.py` + the three `rds_repo.py`); HTTP-import guard extended to all `rds_repo.py`. CI parity: **28 files pass**.
- [x] **Tests (TDD)** — [`tests/unit/test_config.py`](tests/unit/test_config.py) (new `TestRdsFields`), [`tests/unit/test_rds_repos.py`](tests/unit/test_rds_repos.py) (54 assertions across the three RDS adapters with a `FakeCursor`/`FakeConn` driver mock), [`tests/unit/test_bootstrap.py`](tests/unit/test_bootstrap.py) (`TestBuildAwsDepsWithRds` + `TestRdsConnectionFactory` covering Secrets Manager failure modes and `sslmode=require`). Full suite: **311 passed**, **vulture min-confidence 61 clean**.
- [x] **Docs** — new ADR [`plans/architecture/adr-0008-dynamodb-to-rds-migration.md`](plans/architecture/adr-0008-dynamodb-to-rds-migration.md); [`plans/architecture/module-map.md`](plans/architecture/module-map.md) updated for the new adapters + psycopg2/boto3 boundaries; [`tests/integration/README.md`](tests/integration/README.md) gained an **RDS cutover runbook** (deploy `rds-stack` → apply schema → run migrator dry-run/live → redeploy api stack with `UseRds=true` → HTTPS integration suite → rollback by flipping `UseRds=false` and redeploying).

### Decisions (see [ADR-0008](plans/architecture/adr-0008-dynamodb-to-rds-migration.md))

- **RDS** on `db.t4g.micro` (free-tier friendly) over Aurora Serverless v2 (no scale-to-zero, pricier minimum).
- **Lambda in VPC** with Gateway endpoints for S3/DynamoDB so DynamoDB repos keep working during rollback with no NAT cost.
- **Direct psycopg2** (no SQLAlchemy) — matches the thin-adapter style of the existing DynamoDB repos.
- **Feature flag `USE_RDS` off by default** — ports/contracts unchanged, rollback is a parameter flip + one `deploy.ps1 -Template api` redeploy.
- **Phase 2 groundwork, not a cost-down move.** DynamoDB is fine for MVP; RDS unlocks relational dashboards, payments/enrollments reporting, and richer joins planned in [`roadmap.md`](./roadmap.md) Phase 2.

### Deferred to operator (post-code-merge)

- Deploy `StreamMyCourse-Rds-<env>` stack; apply [`001_initial_schema.sql`](infrastructure/database/migrations/001_initial_schema.sql) via bastion/psql; flip `UseRds=true` on `StreamMyCourse-Api-<env>` when ready. Runbook: [`tests/integration/README.md`](tests/integration/README.md).

---

## 2026-05-03 — Security hardening (infra, IAM, CI, HTTPS integration smoke)

### Completed

- [x] **CloudFront response headers** — [`infrastructure/templates/edge-hosting-stack.yaml`](infrastructure/templates/edge-hosting-stack.yaml) — **`SpaSecurityHeadersPolicy`** (HSTS, **`nosniff`**, **`DENY`** frame options, referrer policy) attached to student + teacher default cache behaviors.
- [x] **GitHub Actions** — [`deploy-web-reusable.yml`](.github/workflows/deploy-web-reusable.yml) / [`deploy-teacher-web-reusable.yml`](.github/workflows/deploy-teacher-web-reusable.yml) declare **`workflow_call.secrets`**; [`deploy-backend.yml`](.github/workflows/deploy-backend.yml) passes explicit **`secrets:`** maps (no **`secrets: inherit`** on those calls).
- [x] **GitHub deploy role (backend policy)** — [`github-deploy-role-stack.yaml`](infrastructure/templates/github-deploy-role-stack.yaml) + [`iam-policy-github-deploy-backend.json`](infrastructure/iam-policy-github-deploy-backend.json) — CloudFormation scoped to **`StreamMyCourse-*`** stacks (eu-west-1 + us-east-1) with **`ValidateTemplate`** / **`ListStacks`** on **`*`**; Lambda / DynamoDB / log groups scoped to **`StreamMyCourse-*`**; API Gateway + Cognito remain regional with conditions where applicable; S3 still account-scoped for artifact + dynamic bucket names.
- [x] **Dev env docs** — [`frontend/.env.example`](frontend/.env.example) — **`VITE_API_PROXY_TARGET`** documented as required for Vite dev when using **`/api`** proxy.
- [x] **Tests** — [`tests/unit/services/course_management/test_service.py`](tests/unit/services/course_management/test_service.py) (**`set_lesson_video_if_video_key_matches`**), [`test_storage.py`](tests/unit/services/course_management/test_storage.py) (sanitized filenames); [`tests/integration/test_playback_upload.py`](tests/integration/test_playback_upload.py) (**invalid video / image content types** → **400**).
- [x] **Follow-up (presign + Gateway CORS)** — [`storage.py`](infrastructure/lambda/catalog/services/course_management/storage.py): removed invalid **`Conditions=`** kwargs from **`generate_presigned_url`** (boto3 does not support them; caused **500** on **`POST /upload-url`** against deployed stacks). [`test_bootstrap_edges.py`](tests/integration/test_bootstrap_edges.py): OPTIONS / GatewayResponse expectations aligned with explicit **`GatewayResponseAllowOrigin`** (**`http://localhost:5173`**).

---

## 2026-05-03 — Google sign-in UX, post-login return path, and header sign-out

### Completed

- [x] **Return path helper** — [`frontend/src/lib/post-login-return.ts`](frontend/src/lib/post-login-return.ts) — **`POST_LOGIN_RETURN_TO_KEY`**, **`sanitizeReturnPath`**, **`persistReturnPathBeforeHostedUi`** (same-origin relative paths; rejects **`//`**, **`\`**, and **`/login`**); Vitest coverage in [`frontend/src/lib/post-login-return.test.ts`](frontend/src/lib/post-login-return.test.ts).
- [x] **`PostLoginRedirect`** — [`frontend/src/components/auth/PostLoginRedirect.tsx`](frontend/src/components/auth/PostLoginRedirect.tsx) — after **`authStatus === 'authenticated'`**, restores **`sessionStorage`** target via **`navigate(..., { replace: true })`** and clears storage once the router location matches (safe with React StrictMode); mounted from [`frontend/src/student-app/App.tsx`](frontend/src/student-app/App.tsx), [`frontend/src/teacher-app/App.tsx`](frontend/src/teacher-app/App.tsx); tests in [`frontend/src/components/auth/PostLoginRedirect.dom.test.tsx`](frontend/src/components/auth/PostLoginRedirect.dom.test.tsx).
- [x] **`SignIn.tsx`** — [`frontend/src/components/auth/SignIn.tsx`](frontend/src/components/auth/SignIn.tsx) — calls **`persistReturnPathBeforeHostedUi`** before **`signInWithRedirect`**; refreshed card layout + Google mark; tests extended in [`frontend/src/components/auth/SignIn.dom.test.tsx`](frontend/src/components/auth/SignIn.dom.test.tsx).
- [x] **`StudentLoginPage`** — [`frontend/src/pages/StudentLoginPage.tsx`](frontend/src/pages/StudentLoginPage.tsx) — **`Navigate to="/"`** when already authenticated (fixes blank signed-in **`/login`**); tests in [`frontend/src/pages/StudentLoginPage.dom.test.tsx`](frontend/src/pages/StudentLoginPage.dom.test.tsx).
- [x] **Marketing `Header`** — *(removed 2026-05-04 — Option B; student shell uses [`StudentHeader`](frontend/src/student-app/StudentHeader.tsx) only; coverage in [`StudentHeader.dom.test.tsx`](frontend/src/student-app/StudentHeader.dom.test.tsx).)* Previously **`Header.tsx`** + **`Header.dom.test.tsx`** under **`frontend/src/components/layout/`**.
- [x] **`main.tsx`** (removed 2026-05-04) — legacy combined entry; **`student-main.tsx`** / **`teacher-main.tsx`** now wrap **`AuthenticatorProvider`** + **`BrowserRouter`** for each SPA.

---

## 2026-05-03 — Custom Google-only SignIn (Amplify Authenticator UI removed)

### Completed

- [x] **`SignIn.tsx`** ([`frontend/src/components/auth/SignIn.tsx`](frontend/src/components/auth/SignIn.tsx)) — **`Continue with Google`** button → **`signInWithRedirect({ provider: 'Google' })`** (**`aws-amplify/auth`**); **`useAuthenticator`** **`authStatus`** gates **`children`**; **`configuring`** shows **Signing in…** (**`GOOGLE_SIGN_IN_LABEL`** exported for tests).
- [x] **`AuthenticatorProvider`** — [`frontend/src/teacher-main.tsx`](frontend/src/teacher-main.tsx) wraps **BrowserRouter** (parity with [`student-main.tsx`](frontend/src/student-main.tsx)); removed **`@aws-amplify/ui-react/styles.css`** imports from SPA entrypoints (hooks-only **`useAuthenticator`**).
- [x] **`TeacherRoleGate`** ([`frontend/src/components/auth/TeacherRoleGate.tsx`](frontend/src/components/auth/TeacherRoleGate.tsx)) — gate on **`authStatus === 'authenticated'`** instead of **`route`**.
- [x] **Removed** Amplify **`Authenticator`** shell hacks: deleted [`frontend/src/components/auth/sign-in-federated-shell.css`](frontend/src/components/auth/sign-in-federated-shell.css) and [`frontend/src/components/auth/signInAmplifyUi.ts`](frontend/src/components/auth/signInAmplifyUi.ts).
- [x] **Tests** — [`frontend/src/components/auth/SignIn.dom.test.tsx`](frontend/src/components/auth/SignIn.dom.test.tsx) (**`vi.mock('aws-amplify/auth')`**, **`AuthenticatorProvider`** wrapper, **`fireEvent.click`**).

---

## 2026-05-03 — Google-federation-only Cognito (template, deploy gates, SignIn shell)

### Completed

- [x] **[`infrastructure/templates/auth-stack.yaml`](infrastructure/templates/auth-stack.yaml)** — Removed **`Conditions` / `HasGoogle`**; **`GoogleIdentityProvider`** always; student/teacher **`SupportedIdentityProviders: [Google]`**; **`GoogleClientId` / `GoogleClientSecret`** required (**`MinLength: 1`**); app clients **`ExplicitAuthFlows`** → **`ALLOW_REFRESH_TOKEN_AUTH`** only (OAuth code + refresh).
- [x] **[`.github/workflows/deploy-backend.yml`](.github/workflows/deploy-backend.yml)** — **`Require Google OAuth`** step before **Deploy auth** (dev + prod); **`parameter-overrides`** always passes **`GoogleClientId`** / **`GoogleClientSecret`** from secrets (no **`${VAR:+…}`** omission).
- [x] **[`infrastructure/deploy.ps1`](infrastructure/deploy.ps1)** — **`-Template auth`** fails fast without **`GoogleClientId`** and **`GoogleClientSecret`**; both always included in overrides.
- [x] **Frontend** — **`SignIn.tsx`** + Authenticator shell (later **superseded** by **Custom Google-only SignIn** entry below: `signInWithRedirect`, no `<Authenticator>`); originally shipped with `signInAmplifyUi.ts` + `sign-in-federated-shell.css`. Call sites: [`StudentLoginPage.tsx`](frontend/src/pages/StudentLoginPage.tsx), [`StudentLessonAuth.tsx`](frontend/src/components/auth/StudentLessonAuth.tsx), [`teacher-app/App.tsx`](frontend/src/teacher-app/App.tsx); removed **`frontend/src/styles/federated-only-authenticator.css`** global import + file.
- [x] **Tests** — [`frontend/src/components/auth/SignIn.dom.test.tsx`](frontend/src/components/auth/SignIn.dom.test.tsx) (**Testing Library** + **`@vitest-environment jsdom`**); devDependencies **`@testing-library/react`**, **`jsdom`**.
- [x] **Docs** — [`infrastructure/docs/admin-auth-runbook.md`](infrastructure/docs/admin-auth-runbook.md), [`design.md`](design.md), [`roadmap.md`](roadmap.md) — no **`HasGoogle`** / COGNITO-bootstrap path for this template.

---

## 2026-05-03 — Documentation: post-MVP stance and engineering quality bar

### Completed

- [x] **`design.md`** — Header clarifies **MVP contract is shipped**; ongoing evolution and quality expectations point to roadmap and Implementation History (no change to MVP requirement tables unless a future RFC updates them).
- [x] **`roadmap.md`** — Status line set to **post-MVP evolution**; explicit **engineering bar**: prefer **supported auth UI patterns** over brittle **CSS masking** (later superseded by **Custom Google-only SignIn** — no CSS hiding; see history entry same day).
- [x] **`AGENTS.md`** — Index note for contributors: post-MVP **clean code / no hacks** default.

---

## 2026-05-03 — Strict SPA Cognito runtime (Hosted UI domain; no Amplify native email fallback)

### Completed

- [x] **`frontend/src/lib/auth.ts`** — Amplify **`loginWith.oauth`** only; **`isAuthConfigured()`** requires **pool id**, **client id**, and **`VITE_COGNITO_DOMAIN`** trimmed non-empty (parity with **`scripts/check-cognito-spa-env.mjs`**).
- [x] **`frontend/src/lib/cognito-hosted-ui-env.ts`** — Pure predicate **`cognitoHostedUiEnvComplete`**, exercised by **`frontend/src/lib/cognito-hosted-ui-env.test.ts`** (**Vitest**).
- [x] **`frontend/package.json`** — **`npm run test`** (**`vitest run`**); **`frontend/vitest.config.ts`** (**Node** environment).
- [x] **`.github/workflows/ci.yml`** — **Frontend checks** runs **`npm run test`** after **`npm run build:all`**.
- [x] **Copy / ops / contract** — [`frontend/.env.example`](frontend/.env.example); [`infrastructure/docs/admin-auth-runbook.md`](infrastructure/docs/admin-auth-runbook.md) **Deprecated workflows** + anchor link to clean slate; [`design.md`](design.md), [`roadmap.md`](roadmap.md) runtime parity wording.

---

## 2026-05-03 — Google-only federated auth (student + teacher SPAs)

### Completed

- [x] **[`infrastructure/templates/auth-stack.yaml`](infrastructure/templates/auth-stack.yaml)** — **(Superseded by unconditional Google-only template same day — see history entry *Google-federation-only Cognito*.)** Earlier revision used **`HasGoogle`** so clients could stay **`COGNITO`**-only without Google secrets.
- [x] **[`scripts/check-cognito-spa-env.mjs`](scripts/check-cognito-spa-env.mjs)** + **[`frontend/package.json`](frontend/package.json)** **`prebuild:student`** / **`prebuild:teacher`** — build fails if pool id + client id are set without **`VITE_COGNITO_DOMAIN`**; loads **`frontend/.env*`** like Vite production.
- [x] **[`tests/unit/test_cognito_spa_env_contract.py`](tests/unit/test_cognito_spa_env_contract.py)** — subprocess contract tests for the checker.
- [x] **Frontend** — [`frontend/src/lib/auth.ts`](frontend/src/lib/auth.ts) Hosted UI **`loginWith.oauth`** for Google flows; **`hideSignUp`** + Google on login surfaces — later replaced by **[`SignIn.tsx`](frontend/src/components/auth/SignIn.tsx)** shell + scoped CSS; strict domain + OAuth-only SPA config (see **`2026-05-03 — Strict SPA Cognito runtime`** above).
- [x] **Removed** `scripts/create-first-admin.py` (native bootstrap incompatible with Google-only public clients).
- [x] **Runbook** — [`infrastructure/docs/admin-auth-runbook.md`](infrastructure/docs/admin-auth-runbook.md) pre-launch wipe (DynamoDB → S3 → Cognito order), Google Cloud / GitHub secrets, smoke verification, rollback, future IdPs.
- [x] **Contract docs** — [`design.md`](design.md), [`roadmap.md`](roadmap.md) MVP baseline / §13 auth row.

---

## 2026-05-03 — CD: unified edge hosting (`StreamMyCourse-EdgeHosting-*`) and required Cognito

### Completed

- [x] **[`infrastructure/templates/github-deploy-role-stack.yaml`](infrastructure/templates/github-deploy-role-stack.yaml)** — CloudFormation bootstrap for GitHub OIDC deploy role + inline policies (manual `deploy-github-iam-stack` scripts; **not** wired into CI/CD). JSON policy files remain mirrors for review / `apply-github-deploy-role-policies` path.
- [x] **[`infrastructure/templates/edge-hosting-stack.yaml`](infrastructure/templates/edge-hosting-stack.yaml)** — Single **`us-east-1`** stack: ACM + student + teacher S3/OAC/CloudFront/Route 53; both distributions **`!Ref Certificate`**.
- [x] **[`scripts/deploy-edge.sh`](scripts/deploy-edge.sh)** — One **`aws cloudformation deploy`** for **`StreamMyCourse-EdgeHosting-{env}`**; env **`ROUTE53_HOSTED_ZONE_ID`**, **`STUDENT_WEB_DOMAIN`**, **`TEACHER_WEB_DOMAIN`**, optional **`WEB_CERT_DOMAIN`** / **`WEB_CERT_SANS`**.
- [x] **[`.github/workflows/deploy-backend.yml`](.github/workflows/deploy-backend.yml)** — **`deploy-edge-*`** job graph; edge steps run unified script. Dev **`deploy-backend-*`** gates on **`deploy-edge-dev`** (plus RDS/schema); student/teacher SPA jobs gate on **`integration-http-tests`** among other **`needs`** (see live YAML); **prod** app jobs **`needs`** **`deploy-edge-prod`** and the full predecessor graph; **auth** fail-fast if **`COGNITO_DOMAIN_PREFIX`** unset.
- [x] **[`.github/workflows/deploy-web-reusable.yml`](.github/workflows/deploy-web-reusable.yml)** / **[`deploy-teacher-web-reusable.yml`](.github/workflows/deploy-teacher-web-reusable.yml)** — **`AWS_REGION: us-east-1`**; stack **`StreamMyCourse-EdgeHosting-${env}`**; outputs **`StudentBucketName`**, **`StudentDistributionId`**, **`StudentSiteUrl`** / teacher equivalents.
- [x] **[`infrastructure/iam-policy-github-deploy-web.json`](infrastructure/iam-policy-github-deploy-web.json)** — **`DescribeStacks`** ARNs for **`StreamMyCourse-EdgeHosting-*`** (**`us-east-1`**).
- [x] **[`infrastructure/iam-policy-github-deploy-backend.json`](infrastructure/iam-policy-github-deploy-backend.json)** — *(unchanged this session; already had ACM / Route53 / CloudFront for edge.)*
- [x] **[`infrastructure/deploy.ps1`](infrastructure/deploy.ps1)** — **`-Template edge-hosting`**, **`TeacherDomainName`**, optional **`CertPrimaryDomain`**.
- [x] **[`.github/workflows/ci.yml`](.github/workflows/ci.yml)** — Parse **`edge-hosting-stack.yaml`**; **`workflow-lint`** unchanged.
- [x] **[`tests/unit/test_deploy_edge_script.py`](tests/unit/test_deploy_edge_script.py)** — **`bash -n`** + single-stack **`us-east-1`** contract.
- [x] Docs: [`infrastructure/docs/edge-hosting-migration.md`](infrastructure/docs/edge-hosting-migration.md), [`plans/architecture/adr-0007-web-hosting.md`](plans/architecture/adr-0007-web-hosting.md) addendum, [`design.md`](design.md), [`roadmap.md`](roadmap.md), [`AGENTS.md`](AGENTS.md), [`infrastructure/README.md`](infrastructure/README.md), [`admin-auth-runbook.md`](infrastructure/docs/admin-auth-runbook.md).
- [x] **Prod app deploy gate** — **`deploy-backend-prod`**, **`deploy-web-prod`**, **`deploy-teacher-web-prod`** **`needs`** **`integration-http-tests`** (HTTPS pytest gate), **`verify-dev-rds`**, **`deploy-edge-dev`**, **`deploy-backend-dev`**, **`deploy-web-dev`**, **`deploy-teacher-web-dev`**, **`deploy-edge-prod`**, and related RDS predecessors so prod never ships early. (**Historical note:** predecessor pipelines sometimes modeled an extra standalone backend deploy stage before SPA work.)
- [x] **OIDC CloudFormation type** — [`github-deploy-role-stack.yaml`](infrastructure/templates/github-deploy-role-stack.yaml) uses **`AWS::IAM::OIDCProvider`** (not `OIDCIdentityProvider`). **[`scripts/deploy-github-iam-stack`](scripts/deploy-github-iam-stack.sh)** / [`.ps1`](scripts/deploy-github-iam-stack.ps1) exit non-zero when **`aws cloudformation deploy`** fails.
- [x] **README (GitHub OIDC)** — documents **one** `token.actions.githubusercontent.com` provider per account, **`ExistingGithubOidcProviderArn`** for brownfield, and that **stack delete** does not remove a pre-existing OIDC registration.
- [x] **[`.cursor/skills/watch-ci-after-push/SKILL.md`](.cursor/skills/watch-ci-after-push/SKILL.md)** — after a green **CI** run on `main`, resolve and **`gh run watch`** the **Deploy** workflow run matching **`headSha`** ([`deploy-backend.yml`](.github/workflows/deploy-backend.yml)).

---

## 2026-05-03 — EdgeHosting migration completed (retire legacy Web/TeacherWeb/Cert)

### Completed

- [x] **Retired legacy stacks (eu-west-1):** deleted `StreamMyCourse-Web-{dev|prod}` and `StreamMyCourse-TeacherWeb-{dev|prod}` after emptying **versioned** S3 buckets (must delete all versions + delete markers before stack deletion succeeds).
- [x] **Retired legacy stacks (us-east-1):** deleted `StreamMyCourse-Cert-{dev|prod}` after cutover succeeded.
- [x] **Edge aliases enabled by default:** removed `EDGE_ATTACH_CF_ALIASES=false` overrides in **[`deploy-backend.yml`](.github/workflows/deploy-backend.yml)** so `StreamMyCourse-EdgeHosting-{env}` attaches custom domain aliases and manages Route 53 records.
- [x] **Removed legacy IaC + workflows:** deleted `infrastructure/templates/{web-stack,teacher-web-stack,web-cert-stack}.yaml` and the manual `.github/workflows/deploy-web.yml` / `deploy-teacher-web.yml` entrypoints; SPA deploys run only via **[`deploy-backend.yml`](.github/workflows/deploy-backend.yml)** using the reusable workflows.
- [x] **IAM narrowed to EdgeHosting only:** updated **[`infrastructure/iam-policy-github-deploy-web.json`](infrastructure/iam-policy-github-deploy-web.json)** and **[`infrastructure/templates/github-deploy-role-stack.yaml`](infrastructure/templates/github-deploy-role-stack.yaml)** to target `StreamMyCourse-EdgeHosting-*` and the `us-east-1` student/teacher site buckets.

### Notes

- DNS may briefly return **NXDOMAIN** during cutover due to negative caching; authoritative Route 53 name servers resolve immediately once records exist.

## 2026-04-30 — Project Initialization

### ✅ Completed

#### Design & Planning
- [x] Created `design.md` — MVP architecture and requirements
- [x] Created `roadmap.md` — Full future vision and phases
- [x] Locked MVP design decisions (8 questions answered)
  - Auth: AWS Cognito with Google OAuth
  - Lambda runtime: Python
  - Admin: DynamoDB Console for MVP
  - Upload limits: 10GB per file
  - Local testing: Yes with AWS dev credentials
  - Course status: Draft → Published (2 states)

#### MVP Scope Change
- [x] Re-scoped MVP to frontend-first demo with **no auth** and **MP4 playback**
- [x] MVP backend will be a single API-invoked Lambda behind API Gateway (no triggers)

#### AWS Infrastructure Setup
- [x] Installed AWS CLI v2.34.39
- [x] Configured AWS credentials (eu-west-1)
- [x] Verified connectivity: `aws sts get-caller-identity`
- [x] Created CloudFormation dummy stack (`streammycourse-dummy`)
  - S3 bucket: `streammycourse-test-dev-[REDACTED]`
  - DynamoDB table: `TestTable-dev`
  - IAM role: `StreamMyCourse-LambdaRole-dev`

#### Version Control
- [x] Initialized Git repository
- [x] Created `.gitignore` (Node, Python, AWS, IDE)
- [x] Pushed to GitHub: `https://github.com/Ahmed-Wesam/StreamMyCourse`
- [x] Set `main` as default branch (deleted `master`)

#### Infrastructure as Code
- [x] Created `infrastructure/` directory structure
- [x] Created `infrastructure/templates/dummy-stack.yaml`
- [x] Created `infrastructure/deploy.ps1` deployment script
- [x] Created `infrastructure/README.md` documentation

#### Frontend Development
- [x] Scaffolded React with Vite (React + TypeScript template)
- [x] Installed and configured Tailwind CSS v3
- [x] Installed React dependencies (react, react-dom, types)
- [x] Created App.tsx with basic landing page
- [x] Configured Tailwind directives in style.css
- [x] Added React Router
- [x] Implemented pages: course catalog, course detail, lesson player (MP4)
- [x] Added API client (`VITE_API_BASE_URL` required at runtime; see `frontend/.env.example`)
- [x] Dev server running at http://localhost:5173/
- [x] Committed frontend code to git

### ✅ Completed (MVP Infrastructure)
- [x] Created minimal Lambda API (courses/lessons/playback/upload-url)
- [x] Created CloudFormation template for API Gateway + Lambda (no event sources)
- [x] Deployed S3 bucket for video hosting with public access
- [x] Connected frontend to AWS API (VITE_API_BASE_URL configured)
- [x] Implemented instructor upload flow with presigned S3 URLs

---

## 2026-05-01 — MVP Completion & Cleanup

### ✅ Completed

#### Infrastructure & Backend
- [x] **Fixed CORS issues** on `/upload-url` endpoint (OPTIONS method + echo Origin)
- [x] **Added S3 bucket CORS** for browser PUT uploads via presigned URLs
- [x] **Refactored Lambda code** out of inline YAML into `infrastructure/lambda/catalog/index.py`
- [x] **Updated deployment** to package Lambda zip and upload to S3 before CloudFormation deploy
- [x] **Increased Lambda resources** (timeout: 15s, memory: 512MB) for stable presign generation
- [x] **Hardened request parsing** for `/upload-url` (base64, quoted JSON, simple key:value)
- [x] **Tightened IAM permissions** (initially scoped `s3:PutObject` to `${bucket}/uploads/*`; later **2026-05-04** widened to `${bucket}/*` for course-scoped keys—see current `api-stack.yaml`)
- [x] **Added configurable CORS** via `ALLOWED_ORIGINS` environment variable
- [x] **Deleted dummy-stack.yaml** (cleanup unused test resources)

#### Frontend
- [x] **Improved UI** on all pages (CourseCatalog, CourseDetail, LessonPlayer)
- [x] **Added skeleton loading** states and better error handling
- [x] **Removed console.log leaks** from instructor upload UI (security cleanup; page later replaced by course management flow)
- [x] **Fixed Tailwind CSS loading** (added missing import to main.tsx)

#### Security Audit
- [x] IAM: Removed overly broad S3 permissions, scoped to specific bucket/prefix
- [x] CORS: Origin validation with configurable allowlist
- [x] Error handling: No sensitive data in error responses or logs
- [x] Frontend: No console logs leaking to user

### 📋 Next priority (superseded)

Superseded by the **2026-05-01 (later)** section below (DynamoDB + instructor flows shipped). Use that section’s “Next priority (revised)” list.

### 📋 Later (Optional)
- [ ] User authentication (Cognito or OAuth)
- [ ] Video transcoding (MediaConvert)
- [ ] Progress tracking for students
- [ ] Reviews & ratings
- [ ] Analytics dashboard

### 📝 Notes
- Region: `eu-west-1` (Ireland)
- Account: `[REDACTED]`
- Video stacks: **`StreamMyCourse-Video-dev`** / **`StreamMyCourse-Video-prod`** (bucket names from stack outputs; legacy `streammycourse-video` removed 2026-05-02)
- API endpoint: `https://qstuxlbcp4.execute-api.eu-west-1.amazonaws.com/dev`
- **Current status:** MVP fully functional (browse, watch, instructor course/lesson management, publish, presigned upload)
- **DRM:** Deferred (Phase 2)

---

## 2026-05-01 (later) — DynamoDB, modular Lambda, CORS hardening, CI guardrails

### ✅ Completed

#### Data & API
- [x] **DynamoDB catalog table** in `api-stack.yaml` (`StreamMyCourse-Catalog-{env}`); Lambda `TABLE_NAME` wired
- [x] **Course CRUD + publish**, **lesson CRUD**, **playback** (requires `videoStatus=ready`), **`POST /upload-url`** with `courseId` + `lessonId`
- [x] **`PUT /courses/{id}/lessons/{lid}/video-ready`** so client can mark video ready after S3 upload (enables publish workflow)
- [x] **Strict JSON body parsing** (no “repair malformed JSON”); validation errors return 400

#### Architecture (modular monolith in one Lambda)
- [x] **Layered package:** `services/course_management/` (controller → service → repo/storage), **`Protocol` ports** (`ports.py`), domain **`models.py`**, API **`contracts.py`** (TypedDict DTOs at controller boundary)
- [x] **Composition root:** [`bootstrap.py`](infrastructure/lambda/catalog/bootstrap.py); thin [`index.py`](infrastructure/lambda/catalog/index.py) (503 `catalog_unconfigured` when `TABLE_NAME` unset; no mock catalog)
- [x] Stub bounded context [`services/auth/`](infrastructure/lambda/catalog/services/auth/) for future work
- [x] **Cursor rule** [`.cursor/rules/clean-architecture-boundaries.mdc`](.cursor/rules/clean-architecture-boundaries.mdc) documenting layer rules

#### CORS & API Gateway
- [x] **`CorsAllowOrigin` CloudFormation parameter** → Lambda `ALLOWED_ORIGINS`
- [x] **GatewayResponses** (`DEFAULT_4XX`, `DEFAULT_5XX`) so CORS headers appear on gateway error responses, not only Lambda success paths
- [x] **Lesson routes** on API Gateway aligned with Lambda (POST/PUT/DELETE lessons + OPTIONS + `video-ready`)

#### Frontend
- [x] **Instructor dashboard** (`/instructor`) and **course management** (`/instructor/courses/:id`) — create course, lessons, upload, publish, mark video ready after upload
- [x] **Removed** standalone `InstructorUploadPage` and `/instructor/upload` route; catalog links point to `/instructor`
- [x] **Vite dev proxy** ([`frontend/vite.student.config.ts`](frontend/vite.student.config.ts) / [`frontend/vite.teacher.config.ts`](frontend/vite.teacher.config.ts)) + `.env` pattern for local API without CORS friction

#### CI & quality
- [x] **GitHub Actions** [`.github/workflows/ci.yml`](.github/workflows/ci.yml): frontend build, Lambda compile-all, CloudFormation YAML parse
- [x] **Import boundary script** [`scripts/check_lambda_boundaries.py`](scripts/check_lambda_boundaries.py) (e.g. `boto3` only in adapters; no `course_management` ↔ `auth` cross-imports)

#### Documentation (repo)
- [x] **Module map + ADRs** under [`plans/architecture/`](plans/architecture/) (single-table Dynamo, versioning, trust model, future auth, CI enforcement, data access evolution)

#### Deployment note
- [x] Lambda code updates: use **unique S3 artifact key** or `aws lambda update-function-code` when CloudFormation reports “no changes” but code changed

### 📋 Next priority (revised)

**Option A — CloudFront (video)**  
CDN for MP4; tighten S3 direct access when ready.

**Option B — Frontend hosting**  
Build + deploy SPA to S3; optional CloudFront + custom domain.

**Option C — Auth**  
Cognito / API Gateway authorizer; implement `services/auth` boundary per ADR.

### 📋 Later (unchanged themes)
- [ ] Progress, reviews, analytics, transcoding, etc. (see `roadmap.md`)

---

## 2026-05-02 — No mock catalog; API URL required; static analysis in CI

### Completed

- [x] **Lambda:** Removed `mock_router.py`; catalog requires `TABLE_NAME` — handler returns **503** `catalog_unconfigured` when unset (OPTIONS unchanged); removed dead `mock_mode` path from controller
- [x] **Frontend:** Removed embedded mock data in `api.ts`; **`VITE_API_BASE_URL` required** at runtime; added [`frontend/.env.example`](frontend/.env.example)
- [x] **Instructor dashboard:** Lesson counts from **`listLessons`** per course (parallel fetch)
- [x] **CI / tooling:** ESLint (incl. `complexity` warn), Knip, Vulture (blocking), Radon `cc` (informational); updated [`design.md`](design.md), [`AGENTS.md`](AGENTS.md), module map, DynamoDB plan notes

---

## 2026-05-02 — Frontend Hosting (Priority 2 from design.md §13)

### Completed

#### Infrastructure
- [x] **ACM certificate stack** ([`infrastructure/templates/web-cert-stack.yaml`](infrastructure/templates/web-cert-stack.yaml)): DNS-validated cert in **us-east-1** (CloudFront requirement)
- [x] **Web hosting stack** ([`infrastructure/templates/web-stack.yaml`](infrastructure/templates/web-stack.yaml)): Private S3 bucket + CloudFront OAC + Route 53 alias records
  - SPA error mappings: 403/404 → `/index.html` (200) for client-side routing
  - Cache policies: `CachingOptimized` for assets, custom headers for `index.html` (no-cache)
  - PriceClass 100 (North America/Europe), TLS 1.2+, HTTP/2+HTTP/3, IPv6
- [x] **Deploy script** ([`infrastructure/deploy.ps1`](infrastructure/deploy.ps1)): Extended with `web` and `web-cert` templates
  - Cross-region handling (us-east-1 for ACM, eu-west-1 for web)
  - SPA build with `VITE_API_BASE_URL` injection
  - S3 sync with cache-control headers (immutable for assets, no-cache for index.html)
  - CloudFront invalidation after deploy

#### API CORS fix
- [x] **GatewayResponse parameter separation** ([`infrastructure/templates/api-stack.yaml`](infrastructure/templates/api-stack.yaml))
  - `CorsAllowOrigin`: CSV supported for Lambda success responses (e.g., "https://app.example.com,https://dev.example.com,http://localhost:5173")
  - `GatewayResponseAllowOrigin`: Single value for API Gateway error responses (must be valid HTTP header)

#### CI/CD
- [x] **Deploy workflow** ([`.github/workflows/deploy-web.yml`](.github/workflows/deploy-web.yml)): OIDC-based deployment
  - Triggers on push to `main` or manual (`workflow_dispatch`)
  - Reads stack outputs (bucket, distribution ID)
  - Builds with `VITE_API_BASE_URL` from secrets
  - Syncs to S3 with proper cache headers
  - Invalidates CloudFront distribution

#### Documentation
- [x] Updated [`design.md`](design.md) §10 with web hosting deployment steps and CORS guidance
- [x] Updated [`AGENTS.md`](AGENTS.md) code anchors to include web stacks and deploy workflow

### Deployment notes
- Requires Route 53 domain registration (manual, one-time)
- Subdomains per environment: e.g., `dev.yourdomain.com`, `app.yourdomain.com`
- GitHub repository secrets needed: `AWS_DEPLOY_ROLE_ARN`, `VITE_API_BASE_URL` (per env)

---

## 2026-05-02 — Teacher web prod mirror + CI invalidation permissions

### ✅ Completed

#### Teacher SPA build correctness
- [x] Fixed teacher production build to use `frontend/teacher.html` → `frontend/src/teacher-main.tsx` (was implicitly building the student entry via default `index.html`). **Student build** later gained explicit **`student.html`** input + rename to **`dist/student/index.html`** when root **`index.html`** / legacy **`App.tsx`** were removed (2026-05-04).
- [x] Teacher build now emits `dist/teacher/index.html` (CloudFront `DefaultRootObject`) by renaming the emitted `teacher.html` in the build output (see `frontend/vite.teacher.config.ts`).
- [x] Teacher header “View Student Site” points to `VITE_STUDENT_SITE_URL` (CI sets prod to `https://app.streammycourse.click`) with a safe fallback for local/dev.

#### Prod deployment + CORS
- [x] Deployed updated teacher SPA to prod S3 bucket (`StreamMyCourse-TeacherWeb-prod` outputs) and invalidated CloudFront cache.
- [x] Updated prod API Lambda `StreamMyCourse-Catalog-prod` `ALLOWED_ORIGINS` to include `https://teach.streammycourse.click` so the teacher site can call the API.

#### CI/CD permission fix
- [x] Fixed GitHub Actions OIDC deploy role permissions: `infrastructure/iam-policy-github-deploy-web.json` now allows `cloudfront:CreateInvalidation` on the **teacher** distributions and S3 access to the teacher site buckets, in addition to the student site.
- [x] This unblocked `.github/workflows/deploy-teacher-web-reusable.yml` invalidation step (previously `AccessDenied` on teacher distribution).

---

## 2026-05-02 — Cognito auth (optional) + integration runner + login UX fixes

### ✅ Completed

#### Cognito + API (optional enforcement)
- [x] Added Cognito auth stack template [`infrastructure/templates/auth-stack.yaml`](infrastructure/templates/auth-stack.yaml); **deploy** is the **Deploy** workflow’s auth step before [`scripts/deploy-backend.sh`](scripts/deploy-backend.sh) when `COGNITO_DOMAIN_PREFIX` is set on the matching GitHub Environment (**`dev`** / **`prod`**) per job ([`.github/workflows/deploy-backend.yml`](.github/workflows/deploy-backend.yml)).
- [x] API Gateway authorizer wiring in [`infrastructure/templates/api-stack.yaml`](infrastructure/templates/api-stack.yaml) gated by `CognitoUserPoolArn` (empty keeps API open).
- [x] Lambda auth bounded context: [`infrastructure/lambda/catalog/services/auth/`](infrastructure/lambda/catalog/services/auth/) with `GET /users/me` profile creation/lookup in DynamoDB (`USER#<sub>`).
- [x] Course authorization when enabled: teacher/admin role checks + course ownership via `createdBy` in `services/course_management`.
- [x] Admin bootstrap + runbook: ~~`scripts/create-first-admin.py`~~ (removed 2026-05-03 in favor of Google-only break-glass); [`infrastructure/docs/admin-auth-runbook.md`](infrastructure/docs/admin-auth-runbook.md).

#### Frontend auth (Amplify)
- [x] Added Amplify configuration + helpers in [`frontend/src/lib/auth.ts`](frontend/src/lib/auth.ts).
- [x] Added JWT attachment to API requests and `/users/me` client call in [`frontend/src/lib/api.ts`](frontend/src/lib/api.ts).
- [x] Student + teacher auth UI / route gating: `frontend/src/components/auth/*`, [`frontend/src/pages/StudentLoginPage.tsx`](frontend/src/pages/StudentLoginPage.tsx), student/teacher headers.

#### Local dev + integration testing
- [x] Added PowerShell runner [`scripts/run-integration-tests.ps1`](scripts/run-integration-tests.ps1) to deploy **dev**/**prod** backends, export **`INTEGRATION_*`** pytest env vars, and run `python -m pytest tests/integration`.
- [x] Added auth probes integration tests: [`tests/integration/test_auth_gateway.py`](tests/integration/test_auth_gateway.py).
- [x] Deployment correctness: `infrastructure/deploy.ps1` now strips `__pycache__`/`*.pyc` and includes a zip content hash in the Lambda artifact key so CloudFormation updates code even without a new git commit.
- [x] Fixed public header “Log In” routing to `/login` and ensured the dev entrypoint supports `/login` without redirect loops.
- [x] Note: Early CloudFormation deploys failed with `AWS::EarlyValidation::PropertyValidation` until the user pool custom attribute was corrected to `custom:role` in the template; user pool display name is `${AWS::StackName}-users` to avoid clashing with any legacy manually created pools.

## 2026-05-02 (session) — Backend CI, S3 presign hardening, legacy stack removal, `update_docs` skill

### CI / deploy
- [x] **[`.github/workflows/deploy-backend.yml`](.github/workflows/deploy-backend.yml)** — OIDC deploy of video + API (`scripts/deploy-backend.sh`); **dev** then **prod** (`needs`); every push to `main`; concurrency **queues** (`cancel-in-progress: false`)
- [x] **[`deploy-web.yml`](.github/workflows/deploy-web.yml)** + **[`deploy-web-reusable.yml`](.github/workflows/deploy-web-reusable.yml)** — SPA **dev** then **prod** on `main`; manual dispatch (both / dev / prod-only)
- [x] **Unique Lambda artifact keys** — `catalog-{env}-{gitSha12}.zip` in [`deploy-backend.sh`](scripts/deploy-backend.sh) and [`deploy.ps1`](infrastructure/deploy.ps1) so CloudFormation updates Lambda each run
- [x] **IAM:** inline policy **`StreamMyCourseGitHubDeployBackend`** from [`iam-policy-github-deploy-backend.json`](infrastructure/iam-policy-github-deploy-backend.json) on OIDC role (same `AWS_DEPLOY_ROLE_ARN`)

### S3 / Lambda / frontend
- [x] **Presigned URLs:** SigV4 + regional S3 endpoint in [`storage.py`](infrastructure/lambda/catalog/services/course_management/storage.py); `presign_get` for playback; **`s3:GetObject`** on API Lambda role; video bucket CORS (origins + range headers)
- [x] **Upload UI:** stable `Content-Type` for presign match ([`CourseManagement.tsx`](frontend/src/pages/CourseManagement.tsx)); empty `contentType` → `video/mp4` in controller

### AWS cleanup (CLI)
- [x] Deleted **`streammycourse-dummy`** (emptied `streammycourse-test-dev-[REDACTED]` first)
- [x] Deleted legacy **`streammycourse-video`** stack and bucket contents (test data)

### Docs / tooling
- [x] [`infrastructure/README.md`](infrastructure/README.md) — removed dummy-stack quick start; stack deletion notes; typo fix
- [x] **Cursor skill** [`.cursor/skills/update-docs/SKILL.md`](.cursor/skills/update-docs/SKILL.md) — invoke **`/update_docs`** to refresh `design.md`, `roadmap.md`, `ImplementationHistory.md` from session work

---

## 2026-05-02 — Lesson SK refactor + Integration test environment

### Lesson SK refactor (data-loss bug fix)
- [x] **Bug:** [`repo.create_lesson`](infrastructure/lambda/catalog/services/course_management/repo.py) used `next_order = len(existing) + 1`, so deleting a middle lesson and creating a new one silently overwrote an existing lesson via `LESSON#{order:03d}` SK collision.
- [x] **Fix:** SK is now `LESSON#{lesson_id}` (UUID-based, collision-free). `order` is stored as an explicit attribute. `next_order = max(existing.order, default=0) + 1`. `list_lessons` sorts by `order` after query. `_format_lesson` keeps a backward-compat path for any legacy `LESSON#NNN` rows.
- [x] **API surface change:** `update_lesson_title`, `delete_lesson`, `set_lesson_video`, `set_lesson_video_status` now key by `lesson_id` instead of `order`.
- [x] **New repo method** `set_lesson_orders(course_id, orders)` for bulk reorder; aliases reserved word `order` via `ExpressionAttributeNames`. Not yet wired through controller.

### Third-backend integration experiment (removed)
- Historical note: StreamMyCourse briefly modeled a dedicated extra backend stack deployed before dev/prod SPA work so HTTPS pytest could target it. **Managed CI now targets dev stacks only** (`streammycourse-api`, `StreamMyCourse-Video-dev`, RDS-backed catalog); integration pytest env vars live under **`INTEGRATION_*`**; see [`tests/integration/README.md`](tests/integration/README.md) + **`.github/workflows/deploy-backend.yml`**.

### Test harness (HTTP via httpx + pytest)
- [x] **Layout:** [`tests/integration/`](tests/integration/) at repo root (outside the Lambda zip; not scanned by `check_lambda_boundaries.py` or vulture).
- [x] **Fixtures** in [`conftest.py`](tests/integration/conftest.py): `api_base_url`, `http_client`, `api`, `course_factory`, `lesson_factory`. Course teardown deletes via `DELETE /courses/{id}`; lesson cleanup is implicit (course delete cascades).
- [x] **Helpers:** [`api.py`](tests/integration/helpers/api.py) (typed httpx wrapper per endpoint), [`factories.py`](tests/integration/helpers/factories.py) (UUID-prefixed titles), [`cleanup.py`](tests/integration/helpers/cleanup.py) (HTTPS `GET /courses/mine` + `DELETE` for prefixed titles, plus dev-only S3 sweep).
- [x] **Session-end safety net:** `pytest_sessionfinish` calls [`cleanup.run_safety_net`](tests/integration/helpers/cleanup.py) — API course cleanup when `INTEGRATION_API_BASE_URL` and `INTEGRATION_COGNITO_JWT` are set, then empties the allowed **dev** video bucket pattern via boto3; logs to `$GITHUB_STEP_SUMMARY` but **never fails** the job.

### Test scenarios (28 collected)
- [x] **Smoke** ([`test_smoke.py`](tests/integration/test_smoke.py)) — harness wiring + cleanup proof.
- [x] **S1 edges** ([`test_bootstrap_edges.py`](tests/integration/test_bootstrap_edges.py)) — OPTIONS preflight, origin echo, 404 unknown route/method, 400 malformed JSON / array body, 400 missing required `courseId`/`lessonId` on `/upload-url`.
- [x] **S2 courses** ([`test_courses.py`](tests/integration/test_courses.py)) — CRUD + draft-not-in-public-catalog filter + delete cascades to lessons.
- [x] **S3 publish** ([`test_publish.py`](tests/integration/test_publish.py)) — publish-without-ready-lesson 400, video-ready-without-upload 400, full publish flow appears in catalog.
- [x] **S4 playback / upload** ([`test_playback_upload.py`](tests/integration/test_playback_upload.py)) — playback gating, presigned URL shape, full S3 round-trip (`@pytest.mark.slow`) verifying PUT then GET via presigned URLs.
- [x] **S5 lesson ordering regression** ([`test_lesson_ordering.py`](tests/integration/test_lesson_ordering.py)) — delete-middle-then-create no longer collides; `list_lessons` returns sorted by `order`.

### Static-check coverage in PR/push CI
- [x] [`/.github/workflows/ci.yml`](.github/workflows/ci.yml): new `integration-tests-static` job — installs test deps, py-compiles `tests/integration/**/*.py`, and runs `pytest --collect-only` to surface import errors before they hit a real deploy. `cloudformation` job now also parses `video-stack.yaml`.

---

## 2026-05-02 — Lambda unit-test suite + CI gate

### Test harness
- [x] **Layout:** [`tests/unit/`](tests/unit/) at repo root, mirroring `infrastructure/lambda/catalog/` (one test module per source module). `pytest.ini` adds the Lambda src to `pythonpath` so tests import `services.common.errors`, `bootstrap`, `index`, etc. directly.
- [x] **Hermetic by design:** no boto3/httpx in `tests/unit/requirements.txt` — only `pytest` and `coverage`. `boto3`, `Attr`, `Key`, and `botocore.config.Config` are patched at the module level inside [`repo.py`](infrastructure/lambda/catalog/services/course_management/repo.py) and [`storage.py`](infrastructure/lambda/catalog/services/course_management/storage.py); `lambda_bootstrap` is patched on the [`index`](infrastructure/lambda/catalog/index.py) module to control whether the handler sees a configured service. `uuid4` is patched in storage tests for deterministic key strings.

### Coverage by file
- [x] **`services/common`** — `test_errors.py` (10), `test_http.py` (10), `test_validation.py` (20).
- [x] **`services/course_management`** — `test_contracts.py` (14), `test_service.py` (30), `test_repo.py` (30) including the **lesson-SK regression pin** (`max(order)+1`, not `len(existing)+1`), `test_storage.py` (11), `test_controller.py` (50) covering the route table, `_api_error_response` mapping (`BadRequest`/`NotFound`/`Conflict`/generic 500 → `internal_error`), and per-action dispatch.
- [x] **Top-level** — `test_config.py` (13), `test_bootstrap.py` (10) including warm-cache identity, `test_index.py` (6) including 503 `catalog_unconfigured` and OPTIONS preflight when `service is None`.
- [x] **Total: 204 tests, suite under 0.5s, 100% statement coverage** of `infrastructure/lambda/catalog/**` (informational; no enforced threshold).

### CI
- [x] **`lambda-unit-tests` job** in [`.github/workflows/ci.yml`](.github/workflows/ci.yml) (PR + push gate). Runs `coverage run -m pytest tests/unit -q --junitxml=...`, prints a coverage report, appends the totals line to `$GITHUB_STEP_SUMMARY`, and uploads JUnit results as an `actions/upload-artifact@v4` artifact (`if: always()`). Not added to `deploy-backend.yml` — `main` is gated transitively via the existing CI workflow.

---

## 2026-05-03 — Post-auth deploy: SPA secrets checklist + output scripts

### Completed

- [x] Operator checklist in [`infrastructure/docs/admin-auth-runbook.md`](infrastructure/docs/admin-auth-runbook.md): map **`StreamMyCourse-Auth-<env>`** outputs → GitHub Environment secrets (including **`VITE_API_BASE_URL`** from **`ApiEndpoint`** on **`streammycourse-api`** / **`StreamMyCourse-Api-prod`**), redeploy by pushing **`main`** (**Deploy** workflow); manual web workflows documented as optional.
- [x] [`scripts/set-github-auth-secrets-from-stack.ps1`](scripts/set-github-auth-secrets-from-stack.ps1) reads CloudFormation outputs and runs **`gh secret set … --env dev|prod`** for Cognito + API URL (`-WhatIf` / `-SkipApiBaseUrl` supported).
- [x] Helper scripts [`scripts/print-auth-stack-outputs.ps1`](scripts/print-auth-stack-outputs.ps1) and [`scripts/print-auth-stack-outputs.sh`](scripts/print-auth-stack-outputs.sh) print outputs plus suggested secret names and `.env` lines.
- [x] [`design.md`](design.md) §10 backend bullet on SPA Cognito secrets; [`roadmap.md`](roadmap.md) MVP baseline auth line; [`frontend/.env`](frontend/.env) comments pointing at the script and `VITE_COGNITO_DOMAIN`.

---

## 2026-05-03 — Teacher hosting in eu-west-1

### Completed

- [x] **Teacher CloudFormation** (`StreamMyCourse-TeacherWeb-dev` / `prod`) recreated in **`eu-west-1`**; ACM cert parameters remain **`us-east-1`** ARNs. **S3 bucket** naming in [`teacher-web-stack.yaml`](infrastructure/templates/teacher-web-stack.yaml) now includes **`${AWS::Region}`** in the global bucket name so a move between regions does not hit prolonged S3 name reuse conflicts.
- [x] **GitHub OIDC** inline policy **`StreamMyCourseGitHubDeployWeb`**: `cloudformation:DescribeStacks` for teacher stacks in **`eu-west-1`**, teacher S3 ARNs for `streammycourse-teacher-{env}-eu-west-1-{account}`, `cloudfront:CreateInvalidation` on **`arn:aws:cloudfront::YOUR_AWS_ACCOUNT_ID:distribution/*`** (repo file [`iam-policy-github-deploy-web.json`](infrastructure/iam-policy-github-deploy-web.json) applied to the role).
- [x] **Workflow / script:** [`.github/workflows/deploy-teacher-web-reusable.yml`](.github/workflows/deploy-teacher-web-reusable.yml) **`AWS_REGION: eu-west-1`**; [`deploy.ps1`](infrastructure/deploy.ps1) no longer overrides teacher stacks to **`us-east-1`** ( **`web-cert`** still does). **CI** parses additional templates including teacher / web-cert / billing ([`ci.yml`](.github/workflows/ci.yml)).
- [x] **Docs:** [`infrastructure/README.md`](infrastructure/README.md), [`design.md`](design.md) (teacher deploy example), [`plans/architecture/adr-0007-web-hosting.md`](plans/architecture/adr-0007-web-hosting.md).

---

## 2026-05-03 — Teacher/prod CORS, Cognito callbacks, API Gateway stage drift

### Completed

- [x] **Prod API CORS:** [`scripts/deploy-backend.sh`](scripts/deploy-backend.sh) and [`infrastructure/deploy-environment.ps1`](infrastructure/deploy-environment.ps1) prod `CorsAllowOrigin` / `CORS=` now include **`https://teach.streammycourse.click`** alongside the student app and localhost; [`infrastructure/README.md`](infrastructure/README.md) dev example includes **`https://teach.dev.streammycourse.click`**. (Commit `f95c6a1` on `main`.)
- [x] **Prod Cognito:** Teacher (and student) app clients updated for hosted **`https://teach.streammycourse.click/`** and **`https://app.streammycourse.click/`**; GitHub Environment **`prod`** variables `TEACHER_*` / `STUDENT_*` callback and logout URL lists; **`StreamMyCourse-Auth-prod`** CloudFormation redeployed so parameters match.
- [x] **Dev verification:** Confirmed dev catalog **`ALLOWED_ORIGINS`**, **`streammycourse-api`** `CorsAllowOrigin`, GitHub **`dev`** Cognito URL variables, and dev teacher pool client include **`https://teach.dev.streammycourse.click/`**.
- [x] **Symptom `Authentication required` / `unauthorized` with Cognito on:** Caused when the **API Gateway stage** served an **old deployment** (methods in the API definition had Cognito, but the live stage did not). Mitigations: **`aws apigateway create-deployment`** for the REST API + stage when fixing drift; template fix **`CatalogApiDeploymentV5.Properties.Description: !Sub 'catalog-${LambdaCodeS3Key}'`** in [`infrastructure/templates/api-stack.yaml`](infrastructure/templates/api-stack.yaml) so each catalog zip change forces a **new deployment** (commit `bbf0b58`).
- [x] **Lambda:** [`infrastructure/lambda/catalog/services/common/http.py`](infrastructure/lambda/catalog/services/common/http.py) **`apigw_cognito_claims`** parses **`authorizer.claims`** when it is a **JSON string**; unit test in [`tests/unit/services/common/test_http.py`](tests/unit/services/common/test_http.py).

---

## Legend

| Symbol | Meaning |
|--------|---------|
| ✅ | Completed |
| 🔄 | In Progress |
| ⏳ | Pending |
| 📝 | Notes/Context |
| ⚠️ | Issues/Blockers |

---

*Last updated: 2026-05-16 (question bank names docs + final verification)*
