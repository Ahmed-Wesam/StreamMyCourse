-- 0006 — Bank al Etihad checkout binding columns on app.purchases.
--
-- The billing edge has no DB access, so the per-checkout JWK and its single-use
-- consumption marker live on the purchase row (see services/purchases/repo.py).
-- ``checkout_jwk`` holds the provider session JWK the result token is verified
-- against; ``checkout_consumed_at`` is the NULL -> NOW() guard that makes one
-- checkout binding redeemable exactly once.
--
-- ``provider`` default moves off the retired HyperPay default so rows created
-- without an explicit provider belong to the live Bank al Etihad flow.
--
-- app.purchases was empty when this migration was written (pre-launch, no
-- customer data), so no backfill is required for either new column.
--
-- Aurora DSQL: one DDL statement per transaction; the applier
-- (scripts/apply-dsql-schema.py) splits this file and commits each statement
-- separately, so these four statements must not be merged.

ALTER TABLE app.purchases ADD COLUMN IF NOT EXISTS checkout_jwk JSONB;

ALTER TABLE app.purchases ADD COLUMN IF NOT EXISTS checkout_consumed_at TIMESTAMPTZ;

ALTER TABLE app.purchases ALTER COLUMN provider SET DEFAULT 'bank_al_etihad';

INSERT INTO app.schema_migrations (version) VALUES ('0006') ON CONFLICT (version) DO NOTHING;
