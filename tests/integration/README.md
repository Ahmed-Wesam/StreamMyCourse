# Integration tests

HTTPS-driven tests that exercise a deployed backend (API Gateway + Lambda + PostgreSQL catalog + S3) end-to-end.

**Deploy CI targets the dev stack** (`StreamMyCourse-Api-dev`, `StreamMyCourse-DevVideo-dev`, `StreamMyCourse-Auth-dev`, `StreamMyCourse-Dsql-dev`, region `eu-west-1`) and prod is deployed only after that suite passes. The job uses GitHub Environment `prod` so Cognito JWT minting uses **`COGNITO_VERIFY_*`** secrets and variables (see below). Local `./scripts/run-local-integration-tests.sh` still targets prod.

## What gets tested

Every test creates state through the public API, asserts on the API responses, and deletes its state at teardown. Lesson and course cleanup happens via `DELETE /courses/{id}` (course delete cascades to lessons). S3 objects from upload-url tests are removed via boto3 in a session-end safety net (warn-only, never fails CI).

Course **modules**: `tests/integration/test_course_modules.py` covers `GET/POST/DELETE …/courses/{id}/modules`, lesson targeting via optional `moduleId`, ordering across modules vs `GET …/lessons`, delete guard when only one module remains, draft parity (404 for non-owning teachers and students, matching lessons), subscribed students listing modules on published courses, and negatives (`POST /lessons` with unknown `moduleId`, `DELETE …/modules/{unknown}` → 404). IDOR/student-role denials extend `test_access_control.py` and `test_student_permissions_denials.py`.

**Kinescope (prod default):** When `INTEGRATION_VIDEO_PROVIDER=kinescope`, `tests/integration/test_kinescope_drm_auth.py` posts the provider-shaped `{id, token}` payload to `POST /webhooks/kinescope/drm-auth` after playback mints `drmAuthToken`. Requires catalog deploy with `KINESCOPE_DRM_JWT_SECRET` and Kinescope project auth URL registered (`scripts/configure-kinescope-drm-auth.sh`, also run from `deploy-backend.sh` on kinescope envs).

## Billing / purchase access (RS-5 + Bank al Etihad)

Catalog lesson access requires a **paid course or bundle purchase** (not enrollment). The provider is **Bank al Etihad Payments+** (CyberSource Unified Checkout, [ADR-0018](../../plans/architecture/adr-0018-bank-al-etihad-unified-checkout.md)). There is **no webhook**: checkout completes through the shopper-returned result token on **`POST /billing/checkout-complete`**, which verifies the JWT against the per-checkout key persisted at session time, consumes the binding, and enqueues `purchase.paid|failed` to SQS.

Integration tests seed access with **`POST /billing/checkout-session`** (response includes **`checkoutId`**, **`sdkUrl`**, **`currency": "JOD"`**, **`amountMinor`** in fils, **`purchaseId`**) followed by **`POST /billing/checkout-complete`**.

- **`PAYMENT_PROVIDER=mock` is required** for the access-granting helpers. The mock adapter accepts the fixed result token `mock-result-token`; the live adapter rejects it. Against a live edge every helper **skips** (it never grants access it did not earn) — see [`helpers/billing_access.py`](helpers/billing_access.py) `skip_if_checkout_complete_unavailable`.
- **`INTEGRATION_BILLING_WEBHOOK`**: set to `0`, `false`, `no`, or `off` to skip tests that need a purchase (including the `subscribed_course` / `enrolled_course` fixture path). The variable name is historical; it now gates the checkout-completion path.
- **`INTEGRATION_BILLING_ENV`**: optional; default `prod` — must match the deployment segment inside v2 cart ids (`v2|{env}|{user_sub}|bundle|{purchaseId}`).
- Tests that assert **403 `purchase_required`** without a purchase may **skip** if the shared student JWT already has bundle access on prod (**`skip_if_student_has_subscription`**).

No `HYPERPAY_*` or webhook-secret variables are needed any more; encrypted-callback helpers were removed with the migration.

If the payments stack is missing or billing is unconfigured, helpers skip with reasons such as **404** (route missing), **503 `billing_unconfigured`**, or **400** (checkout-complete rejected the mock token because the edge is not on `PAYMENT_PROVIDER=mock`).

**Checkout E2E:** `tests/integration/test_billing_catalog_preview.py` covers the public catalog billing route (`GET /billing/bundle`: JOD currency and whole-fils amount). Completion-dependent cases live in the purchase helpers and need **`INTEGRATION_COGNITO_JWT_STUDENT`** plus a mock edge:

```bash
python -m pytest tests/integration/test_billing_catalog_preview.py -q
```

Without a deployed prod API and Cognito student JWT (e.g. via `./scripts/run-local-integration-tests.sh`), collection may still require **`INTEGRATION_API_BASE_URL`** / **`INTEGRATION_VIDEO_BUCKET`** from `conftest.py`; individual tests skip when the student JWT is missing or billing completion is disabled.

**Troubleshooting (module tests):** If `GET …/modules` returns API Gateway JWT/IAM authorization errors (`Invalid key=value pair … Authorization header`), or lesson JSON lacks `moduleId` / `moduleOrder`, the API under test is behind the repo (PostgreSQL modules + `infrastructure/templates/api-stack.yaml`). Deploy tests the dev API before prod, so a local run against prod can still be behind until the prod jobs finish.

**Module delete + media:** `DELETE …/modules/{id}` with lessons carrying **video or thumbnail keys** returns **503** when **`MEDIA_CLEANUP_QUEUE_URL`** is unset (catalog refuses orphan S3 references). Prefer video-free lessons in module-delete tests unless the **`StreamMyCourse-MediaCleanup-*`** stack is deployed.


## Running locally

Deploy **prod** (matches CI):

```bash
./scripts/deploy-backend.sh prod
```

Then export the resource locations and run pytest:

```bash
export INTEGRATION_API_BASE_URL="$(aws cloudformation describe-stacks \
  --stack-name StreamMyCourse-Api-prod \
  --query 'Stacks[0].Outputs[?OutputKey==`ApiEndpoint`].OutputValue' \
  --output text)"
export INTEGRATION_VIDEO_BUCKET="$(aws cloudformation describe-stacks \
  --stack-name StreamMyCourse-Video-prod \
  --query 'Stacks[0].Outputs[?OutputKey==`BucketName`].OutputValue' \
  --output text)"
export INTEGRATION_AWS_REGION=eu-west-1
export INTEGRATION_BILLING_ENV=prod
export INTEGRATION_ALLOW_PROD_CLEANUP=1
export INTEGRATION_AUTH_STACK=StreamMyCourse-Auth-prod

# Required when the pool authorizer protects mutating routes:
# Mint an IdToken (teacher client) or use a static JWT from your Cognito setup.
# export INTEGRATION_COGNITO_JWT='eyJ...'

pip install -r tests/integration/requirements.txt
python -m pytest tests/integration -q
```

**CORS-related assertions:** Lambda OPTIONS uses the API stack’s `CorsAllowOrigin` allowlist; unknown or missing `Origin` echoes the **first** CSV entry. Tests default to `http://localhost:5173` when the variable is unset. **`run-local-integration-tests.sh`** sets `INTEGRATION_EXPECTED_CORS_ORIGIN` from the API stack parameter when it is not already in the environment. For manual pytest, export it to the first allowlisted origin if that is not localhost (CI sets it from CloudFormation in **Deploy** → Integration HTTP tests).

PowerShell equivalent:

```powershell
$env:INTEGRATION_API_BASE_URL = (aws cloudformation describe-stacks --stack-name StreamMyCourse-Api-prod --query 'Stacks[0].Outputs[?OutputKey==`ApiEndpoint`].OutputValue' --output text)
$env:INTEGRATION_VIDEO_BUCKET = (aws cloudformation describe-stacks --stack-name StreamMyCourse-Video-prod --query 'Stacks[0].Outputs[?OutputKey==`BucketName`].OutputValue' --output text)
$env:INTEGRATION_AWS_REGION = 'eu-west-1'
$env:INTEGRATION_BILLING_ENV = 'prod'
$env:INTEGRATION_ALLOW_PROD_CLEANUP = '1'
$env:INTEGRATION_AUTH_STACK = 'StreamMyCourse-Auth-prod'

pip install -r tests\integration\requirements.txt
python -m pytest tests\integration -q
```

Helper (deploys prod by default, then resolves stacks and runs pytest):

```powershell
.\scripts\run-integration-tests.ps1
```

**Prod blast radius:** integration tests mutate prod catalog and S3 test prefixes. Only run when you intend to exercise the live stack (`INTEGRATION_ALLOW_PROD_CLEANUP=1` is set by the helper scripts).

## Quick Local Run (no deploy)

If the prod stacks are already deployed and you want to run tests without redeploying:

### One-time setup: Create the CI Cognito user

You need a dedicated test user in the Cognito pool with a known password:

```bash
# Set a strong password for the CI test user(s)
export CI_RDS_VERIFY_PASSWORD='YourStrongPassword123!'

# Primary teacher (default)
./scripts/ensure-ci-verify-cognito-user.sh

# Alternate teacher (when using INTEGRATION_COGNITO_JWT_ALT / LOCAL_COGNITO_PASSWORD_ALT)
./scripts/ensure-ci-verify-cognito-user.sh --username ci-rds-verify-2@noreply.local

# Student (when using INTEGRATION_COGNITO_JWT_STUDENT / LOCAL_COGNITO_PASSWORD_STUDENT)
./scripts/ensure-ci-verify-cognito-user.sh --role student --username ci-student@noreply.local
```

Each run sets **`given_name`**, **`family_name`**, and **`email`** so integration JWTs satisfy the playback watermark gate (at least one name part + email).

Store the same password in GitHub secret `COGNITO_VERIFY_TEST_PASSWORD` on the `prod` environment if you want CI to use the same credentials.

### Run tests

**With .env.local file (recommended):**

```bash
# Copy the example file and add your password
cp .env.local.example .env.local
# Edit .env.local and set LOCAL_COGNITO_PASSWORD

# Run tests
./scripts/run-local-integration-tests.sh
```

**With environment variable (for one-off runs):**

```bash
LOCAL_COGNITO_PASSWORD='your-password' ./scripts/run-local-integration-tests.sh
```

With custom pytest arguments:

```bash
./scripts/run-local-integration-tests.sh -k test_publish -v
```

### Environment variables

| Variable | Default | Required | Description |
|----------|---------|----------|-------------|
| `LOCAL_COGNITO_PASSWORD` | — | Yes | Password for the CI test user |
| `LOCAL_COGNITO_USERNAME` | `ci-rds-verify@noreply.local` | No | Username for the CI test user |
| `AWS_REGION` | `eu-west-1` | No | AWS region for all API calls |
| `SKIP_SLOW_S3_TESTS` | — | No | Set to `1` to skip S3-heavy tests (faster local runs) |

**Hang diagnostics:** Pytest writes `[integration-diag]` lines to stderr: session start (UTC time, API host, JWT lengths only — never values), collected test count, **`test_start nodeid=…`** the moment each test begins (so a hang in CI pinpoints the responsible nodeid even if the test never completes), **`test_done duration_sec=…`** when each test finishes, and a session-finish line with total elapsed wall time. In GitHub Actions, the integration job also prints UTC wall-clock lines immediately before and after `pytest`.

### What the script does

1. Resolves stack outputs from `StreamMyCourse-Api-prod`, `StreamMyCourse-Video-prod`, and `StreamMyCourse-Auth-prod`
2. Mints a fresh Cognito JWT via `aws cognito-idp admin-initiate-auth` (using `TeacherUserPoolClientId`)
3. Exports required environment variables (`INTEGRATION_API_BASE_URL`, `INTEGRATION_VIDEO_BUCKET`, `INTEGRATION_AWS_REGION`, `INTEGRATION_COGNITO_JWT`, `INTEGRATION_BILLING_ENV=prod`, `INTEGRATION_ALLOW_PROD_CLEANUP=1`, `INTEGRATION_AUTH_STACK=StreamMyCourse-Auth-prod`)
4. Installs test dependencies if missing
5. Runs `pytest tests/integration`

### Security note

- `.local-cognito-password` is in `.gitignore` - it will never be committed
- `.env.local` is in `.gitignore` - it will never be committed  
- Use `.env.local.example` as a template for what variables are available

## AWS permissions for local runs

Your AWS profile needs:

- `cloudformation:DescribeStacks` on **StreamMyCourse-Api-prod**, **StreamMyCourse-Video-prod**, and **StreamMyCourse-Auth-prod**
- `s3:ListBucket`, `s3:DeleteObject` on that environment's video bucket (safety-net cleanup; requires `INTEGRATION_ALLOW_PROD_CLEANUP=1`)
- `cognito-idp:AdminInitiateAuth` on the prod user pool (for JWT minting via `run-local-integration-tests.sh`).
- `cognito-idp:AdminCreateUser`, `AdminSetUserPassword`, and `AdminDeleteUser` on the target pool for throwaway students (certificates, preferences, research-team, integrity). Those tests do **not** call public `sign_up`.

The HTTP test calls themselves only need **`INTEGRATION_COGNITO_JWT`** when routes require auth — they do not otherwise need AWS credentials. AWS credentials power the safety-net cleanup at session end.

## Cognito credentials (CI vs local)

GitHub Deploy workflow **Integration HTTP tests** attaches **`environment: prod`** for **`COGNITO_VERIFY_*`**. It resolves **`StreamMyCourse-Api-dev`**, **`StreamMyCourse-DevVideo-dev`**, and **`StreamMyCourse-Dsql-dev`**, then mints **`INTEGRATION_COGNITO_JWT`** from **`StreamMyCourse-Auth-dev`** with **`ADMIN_USER_PASSWORD_AUTH`** and **`TeacherUserPoolClientId`**. `INTEGRATION_VIDEO_PROVIDER=s3`. Prod stacks are not the target (see **`deploy-backend.yml`**).

**Throwaway students:** [`mint_confirmed_student_tokens`](helpers/cognito_auth.py) creates a confirmed user with **`AdminCreateUser`** (`MessageAction=SUPPRESS`) so Cognito does not send default mail. Certificates, preferences, research-team, and integrity tests use that helper.

**RS-6 native sign-up:** [`test_native_signup_profile.py`](test_native_signup_profile.py) is the only integration file that creates a disposable `rs6-test-*@researchspectrum.org` user via public **`sign_up`** + **`admin_confirm_sign_up`**, then **`PATCH /users/me`** and **`GET /users/me`**; **`admin_delete_user`** in teardown. Skips when the student client lacks SRP/COGNITO, when **`PATCH /users/me`** returns **404** (migration **016** / API method not deployed), or when **`INTEGRATION_API_BASE_URL`** / AWS stack resolution is unavailable.

**3-Principal CI Matrix:** The CI runs tests against three distinct Cognito principals to validate authorization boundaries:

| Principal | Env Var | Role | Typical Test Files |
|-----------|---------|------|-------------------|
| Primary Teacher | `INTEGRATION_COGNITO_JWT` | Course owner, full mutating access | `test_courses.py`, `test_publish.py`, `test_lesson_ordering.py` |
| Alt Teacher | `INTEGRATION_COGNITO_JWT_ALT` | Second teacher (cross-user access control) | `test_access_control.py` |
| Student | `INTEGRATION_COGNITO_JWT_STUDENT` | Enrolled student (limited read/playback) | `test_enrollment.py`, `test_student_permissions_allowed.py`, `test_student_permissions_denials.py`, `test_progress.py`, `test_playback_auth.py`, `test_kinescope_drm_auth.py` |

**On GitHub Environment `prod`** (Integration HTTP tests and persistence smoke):

- **Secret** `COGNITO_VERIFY_TEST_PASSWORD`
- **Variable** `COGNITO_VERIFY_TEST_USERNAME` (optional; defaults to `ci-rds-verify@noreply.local`)
- **Secret** `COGNITO_VERIFY_JWT` (optional fallback if minting fails)

**For multi-principal tests**, the same user pool credentials can mint tokens for different test users (configured in the Cognito pool) via `INTEGRATION_COGNITO_JWT_ALT` and `INTEGRATION_COGNITO_JWT_STUDENT`.

**OIDC:** The Configure AWS Credentials step assumes the **repository** IAM role via job output **`resolve-oidc-deploy-role`** (pins **`vars.AWS_DEPLOY_ROLE_ARN`** in a job without `environment:`) so **`environment: prod`** does not shadow the deploy-role variable.

## Smoke tests (`test_persistence_smoke.py`)

Focused checks for catalog round-trips against Aurora DSQL (create/read, lesson FK, default module, delete). Same fixtures as the rest of the suite.

**Prod CI/CD:** [`.github/workflows/deploy-backend.yml`](../../.github/workflows/deploy-backend.yml) runs **Integration HTTP tests** (includes `test_persistence_smoke.py`) after backend deploy.

**GitHub Actions variable:** Set **`AWS_DEPLOY_ROLE_ARN`** at repo scope (IAM role ARN from **`github-deploy-role-stack.yaml`** output **`GitHubDeployRoleArn`**).

**Bootstrap the CI Cognito user** (operator workstation): see **`scripts/ensure-ci-verify-cognito-user.sh`** and **`COGNITO_VERIFY_TEST_PASSWORD`** on **`prod`**. The script sets **`given_name`**, **`family_name`**, and **`email`** (playback requires at least one name part + email). Re-run it after deploying the watermark gate if existing CI users were created before those attributes were added. **Deploy** also runs **`scripts/ensure-integration-cognito-playback-profiles.sh`** before minting integration JWTs.

## Test layout

```
tests/integration/
  conftest.py                       -- fixtures (api, http_client, course_factory, lesson_factory) + session safety net
  helpers/
    api.py                          -- ApiClient wrapping httpx.Client with one method per route
    kinescope_drm_auth.py           -- POST /webhooks/kinescope/drm-auth (Kinescope `{id, token}` shape)
    kinescope_webhook.py            -- POST /webhooks/kinescope media status callbacks
  test_access_control.py            -- cross-teacher access restrictions (owner vs non-owner)
  test_auth_gateway.py              -- `/users/me`, CORS preflight, POST /courses vs Cognito (optional JWT)
  test_native_signup_profile.py     -- RS-6: Cognito sign_up + PATCH/GET `/users/me` (skips without AWS/API or pre-RS-6 stack)
  test_bootstrap_edges.py           -- cold-start and initialization edge cases
  test_courses.py                   -- course CRUD operations
  test_course_thumbnail.py          -- thumbnail upload and retrieval
  test_enrollment.py                -- student enrollment flows
  test_instructor_dashboard.py      -- instructor analytics and dashboard endpoints
  test_lesson_ordering.py           -- lesson sequence management
  test_playback_auth.py             -- video playback authorization (teacher + student principals)
  test_kinescope_drm_auth.py        -- Kinescope DRM auth webhook (subscription/owner via `{id, token}`)
  test_kinescope_webhook.py         -- Kinescope transcoding status webhook
  test_billing_catalog_preview.py   -- GET /billing/bundle (JOD whole fils)
  test_playback_upload.py           -- video upload and processing
  test_progress.py                  -- student progress tracking
  test_publish.py                   -- course publish/unpublish lifecycle
  test_persistence_smoke.py         -- catalog DSQL round-trips (course, lesson, module, delete)
  test_s3_cleanup.py                -- S3 object lifecycle and cleanup verification
  test_smoke.py                     -- basic connectivity and health checks
  test_student_permissions_allowed.py -- student-positive authorization tests
  test_student_permissions_denials.py -- student-negative authorization tests
```

## Cleanup contract

- **Per-test cleanup** is the primary path. The `course_factory` fixture registers a finalizer that calls `DELETE /courses/{id}` for every course it created. Lessons are deleted transitively.
- **Session-end safety net** runs in `pytest_sessionfinish`.
  - **Courses:** lists the CI user's courses with `GET /courses/mine` (requires `INTEGRATION_COGNITO_JWT`) and `DELETE`s any whose title still starts with `integration-test-`. No direct Postgres from the runner.
  - **S3:** deletes objects only under ``{courseId}/`` for each course whose title matched ``integration-test-`` on that sweep (see **`helpers.cleanup.delete_orphan_media_for_course_prefixes`**). The prod video-bucket name pattern is enforced when ``INTEGRATION_ALLOW_PROD_CLEANUP=1``; without that flag, prod buckets are refused. Other teachers' keys in the same bucket are left intact.
  - Findings go to stderr and `$GITHUB_STEP_SUMMARY` when present but **never fail** CI.
  - If API credentials are missing, the HTTP/S3 safety net cannot run: **`log_integration_cleanup_error`** logs at **ERROR** and emits a GitHub Actions **`::error::`** annotation when **`GITHUB_ACTIONS=true`**, so skipped deletes surface in the workflow log without failing pytest.

## Writing new tests

Use the `api` fixture and the factories rather than calling httpx directly. Example:

```python
def test_publish_requires_ready_lesson(api, course_factory, lesson_factory):
    course = course_factory()
    lesson_factory(course.course_id)
    resp = api.publish_course(course.course_id)
    assert resp.status_code == 400
    assert resp.json()["code"] == "bad_request"
```

Always title test-created entities with `make_test_title(...)` (the factories do this for you) so the safety net can identify and remove leftovers.
