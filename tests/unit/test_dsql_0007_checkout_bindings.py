"""Slice 2: ``app.checkout_bindings`` — one row per capture context (migration 0007).

The billing edge has no DB access, so the per-checkout JWK is read and written
through the catalog. Migration 0007 moves that key off the purchase row (where a
second ``checkout-session`` overwrote it) into a child table, and adds the partial
index the "unconsumed bindings for this purchase, newest first" query needs.

``purchases.checkout_jwk`` deliberately survives 0007: slice 1's pending-delete
guards key on it, so dropping it before those guards are reworked (0008) would let
the TTL delete and the rollback delete remove a charged row again.
"""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
_DSQL_DIR = _ROOT / "infrastructure" / "database" / "dsql"
_MIGRATION_0007 = _DSQL_DIR / "0007_checkout_bindings.sql"
_MIGRATION_0006 = _DSQL_DIR / "0006_purchases_bank_al_etihad.sql"
_APPLIER = _ROOT / "scripts" / "apply-dsql-schema.py"


def _load_applier():
    spec = importlib.util.spec_from_file_location("apply_dsql_schema_slice2", _APPLIER)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _migration_sql() -> str:
    assert _MIGRATION_0007.is_file(), f"missing {_MIGRATION_0007}"
    return _MIGRATION_0007.read_text(encoding="utf-8")


def test_0007_migration_file_exists() -> None:
    assert _MIGRATION_0007.is_file(), f"missing {_MIGRATION_0007}"


def test_0007_creates_checkout_bindings_table() -> None:
    sql = _migration_sql()
    assert re.search(
        r"CREATE\s+TABLE\s+app\.checkout_bindings\s*\(",
        sql,
        re.IGNORECASE,
    ), sql
    table = re.search(
        r"CREATE\s+TABLE\s+app\.checkout_bindings\b([\s\S]*?)\n\);",
        sql,
        re.IGNORECASE,
    )
    assert table is not None, sql
    body = table.group(1)
    assert re.search(r"id\s+UUID\s+PRIMARY\s+KEY\s+DEFAULT\s+gen_random_uuid\(\)", body, re.I), body
    assert re.search(r"purchase_id\s+UUID\s+NOT\s+NULL", body, re.I), body
    assert re.search(
        r"REFERENCES\s+app\.purchases\(id\)\s+ON\s+DELETE\s+CASCADE", body, re.I
    ), body
    assert re.search(r"checkout_jwk\s+JSONB\s+NOT\s+NULL", body, re.I), body
    assert re.search(r"consumed_at\s+TIMESTAMPTZ", body, re.I), body
    assert re.search(r"created_at\s+TIMESTAMPTZ\s+NOT\s+NULL\s+DEFAULT\s+NOW\(\)", body, re.I), body


def test_0007_adds_partial_async_index_for_unconsumed_bindings() -> None:
    sql = _migration_sql()
    assert re.search(
        r"CREATE\s+INDEX\s+ASYNC\s+idx_checkout_bindings_unconsumed",
        sql,
        re.IGNORECASE,
    ), sql
    index = re.search(r"CREATE\s+INDEX\s+ASYNC[\s\S]*?;", sql, re.IGNORECASE)
    assert index is not None, sql
    statement = " ".join(index.group(0).split())
    assert "ON app.checkout_bindings (purchase_id" in statement, statement
    assert "WHERE consumed_at IS NULL" in statement, statement


def test_0007_records_migration_version() -> None:
    sql = _migration_sql()
    assert re.search(
        r"INSERT\s+INTO\s+app\.schema_migrations.*'0007'",
        sql,
        re.IGNORECASE | re.DOTALL,
    ), sql


def test_0007_splits_into_three_statements_for_one_ddl_per_transaction() -> None:
    """DSQL allows one DDL statement per transaction; the applier commits per statement."""
    applier = _load_applier()
    statements = applier.split_sql_statements(_migration_sql())
    assert len(statements) == 3, statements
    assert statements[0].upper().startswith("CREATE TABLE")
    assert statements[1].upper().startswith("CREATE INDEX ASYNC")
    assert statements[2].upper().startswith("INSERT INTO")
    # No statement may smuggle a second one past the applier's semicolon split.
    assert all(";" not in s.rstrip(";") for s in statements)


def test_0007_does_not_drop_purchases_checkout_jwk() -> None:
    """0008 drops it, after 0007 has been live a deploy cycle (slice-1 guards still use it)."""
    sql = _migration_sql()
    assert not re.search(r"DROP\s+COLUMN", sql, re.IGNORECASE), sql
    assert not re.search(r"DROP\s+TABLE", sql, re.IGNORECASE), sql
    assert not re.search(r"\bTRUNCATE\b", sql, re.IGNORECASE), sql


def test_0007_does_not_backfill_from_the_old_column() -> None:
    """Pre-launch both tables are empty, so a backfill would be untested dead weight."""
    sql = _migration_sql()
    assert not re.search(r"INSERT\s+INTO\s+app\.checkout_bindings[\s\S]*SELECT", sql, re.I), sql


def test_0006_is_unchanged_history() -> None:
    """0007 is additive; 0006 stays exactly as applied on both clusters."""
    sql = _MIGRATION_0006.read_text(encoding="utf-8")
    assert re.search(
        r"ALTER\s+TABLE\s+app\.purchases\s+ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS\s+checkout_jwk\s+JSONB",
        sql,
        re.IGNORECASE,
    ), sql
    assert "checkout_bindings" not in sql, "0006 must not learn about the new table"


def test_applier_discovers_0007_after_0006() -> None:
    applier = _load_applier()
    paths = applier.ordered_migration_sql_files(_DSQL_DIR)
    versions = [applier.migration_version_from_path(p) for p in paths]
    assert versions == sorted(versions)
    assert versions.index("0006") < versions.index("0007")
    assert paths[-1].name == "0007_checkout_bindings.sql"
