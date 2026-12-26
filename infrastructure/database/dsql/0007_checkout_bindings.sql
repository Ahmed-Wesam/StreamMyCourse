-- 0007 — one row per capture context: app.checkout_bindings.
--
-- A second ``checkout-session`` for the same pending purchase used to overwrite the
-- row's single ``purchases.checkout_jwk``. Two tabs shared one purchaseId, the row
-- kept only the newest key, and paying on the older form failed forever with
-- ``400 invalid_result_token``. The per-checkout JWK now lives here: one row per
-- capture context, so both forms stay verifiable.
--
-- ``purchases.checkout_jwk`` is **not** dropped here. Both pending-delete statements
-- in services/purchases/repo.py still carry ``checkout_jwk IS NULL`` so no code path
-- can remove a row that reached the acquirer; the repo keeps writing that column as a
-- mirror while the guards depend on it. The column goes in 0008, after 0007 has been
-- live a deploy cycle, so a rollback never needs data restoration.
--
-- ``consumed_at`` is per binding: ``checkout-complete`` marks exactly the binding whose
-- JWK verified the result token. ``purchases.checkout_consumed_at`` stays the
-- "this purchase settled once" guard, so ``409 already_completed`` keeps one source of
-- truth.
--
-- ``app.purchases`` was empty when this migration was written (pre-launch, no customer
-- data), so there is no backfill from the old column.
--
-- Aurora DSQL: one DDL statement per transaction; the applier
-- (scripts/apply-dsql-schema.py) splits this file and commits each statement
-- separately, so these three statements must not be merged.

CREATE TABLE app.checkout_bindings (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    purchase_id UUID NOT NULL REFERENCES app.purchases(id) ON DELETE CASCADE,
    checkout_jwk JSONB NOT NULL,
    consumed_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- The only read path: unconsumed bindings for one purchase, newest first. Partial so
-- consumed rows (kept for audit) never widen the index.
CREATE INDEX ASYNC idx_checkout_bindings_unconsumed
    ON app.checkout_bindings (purchase_id)
    WHERE consumed_at IS NULL;

INSERT INTO app.schema_migrations (version) VALUES ('0007') ON CONFLICT (version) DO NOTHING;
