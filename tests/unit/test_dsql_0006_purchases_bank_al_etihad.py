"""Slice K: Bank al Etihad checkout-binding columns on ``app.purchases`` (migration 0006).

Slice C shipped ``services/purchases/repo.py`` reading and writing
``checkout_jwk`` / ``checkout_consumed_at``, and the billing edge relies on the
``provider`` default. Until 0006 is applied, checkout fails at the DB layer, so
these tests pin the migration contract without touching a live cluster.
"""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
_DSQL_DIR = _ROOT / "infrastructure" / "database" / "dsql"
_MIGRATION_0006 = _DSQL_DIR / "0006_purchases_bank_al_etihad.sql"
_SCHEMA_0001 = _DSQL_DIR / "0001_schema.sql"
_APPLIER = _ROOT / "scripts" / "apply-dsql-schema.py"


def _load_applier():
    spec = importlib.util.spec_from_file_location("apply_dsql_schema_slice_k", _APPLIER)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _migration_sql() -> str:
    assert _MIGRATION_0006.is_file(), f"missing {_MIGRATION_0006}"
    return _MIGRATION_0006.read_text(encoding="utf-8")


def test_0006_migration_file_exists() -> None:
    assert _MIGRATION_0006.is_file(), f"missing {_MIGRATION_0006}"


def test_0006_adds_checkout_jwk_jsonb() -> None:
    sql = _migration_sql()
    assert re.search(
        r"ALTER\s+TABLE\s+app\.purchases\s+ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS\s+checkout_jwk\s+JSONB",
        sql,
        re.IGNORECASE,
    ), sql


def test_0006_adds_checkout_consumed_at_timestamptz() -> None:
    sql = _migration_sql()
    assert re.search(
        r"ALTER\s+TABLE\s+app\.purchases\s+ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS\s+"
        r"checkout_consumed_at\s+TIMESTAMPTZ",
        sql,
        re.IGNORECASE,
    ), sql


def test_0006_switches_provider_default_to_bank_al_etihad() -> None:
    sql = _migration_sql()
    assert re.search(
        r"ALTER\s+TABLE\s+app\.purchases\s+ALTER\s+COLUMN\s+provider\s+SET\s+DEFAULT\s+"
        r"'bank_al_etihad'",
        sql,
        re.IGNORECASE,
    ), sql


def test_0006_records_migration_version() -> None:
    sql = _migration_sql()
    assert re.search(
        r"INSERT\s+INTO\s+app\.schema_migrations.*'0006'",
        sql,
        re.IGNORECASE | re.DOTALL,
    ), sql


def test_0006_has_no_destructive_statements() -> None:
    """No DROP of tables/columns, no data-losing DDL."""
    sql = _migration_sql()
    for pattern in (r"\bDROP\s+TABLE\b", r"\bDROP\s+COLUMN\b", r"\bTRUNCATE\b", r"\bDELETE\s+FROM\b"):
        assert not re.search(pattern, sql, re.IGNORECASE), f"forbidden {pattern} in 0006"


def test_0006_notes_no_backfill_required() -> None:
    sql = _migration_sql()
    assert "empty" in sql.lower(), "0006 must document that app.purchases was empty"
    assert "backfill" in sql.lower(), "0006 must document that no backfill is required"


def test_0006_splits_into_four_statements_for_one_ddl_per_transaction() -> None:
    """DSQL allows one DDL statement per transaction; the applier commits per statement."""
    applier = _load_applier()
    statements = applier.split_sql_statements(_migration_sql())
    assert len(statements) == 4, statements
    ddl = [s for s in statements if s.upper().startswith("ALTER TABLE")]
    assert len(ddl) == 3, statements
    assert all(";" not in s.rstrip(";") for s in statements)


def test_applier_discovers_0006_after_0005() -> None:
    applier = _load_applier()
    paths = applier.ordered_migration_sql_files(_DSQL_DIR)
    versions = [applier.migration_version_from_path(p) for p in paths]
    assert "0006" in versions
    assert versions == sorted(versions)
    assert versions.index("0005") < versions.index("0006")
    assert paths[versions.index("0006")].name == "0006_purchases_bank_al_etihad.sql"


def test_0001_purchases_provider_default_stays_historical() -> None:
    """0001 is frozen history: it still declares the HyperPay default that 0006 overrides."""
    assert _SCHEMA_0001.is_file(), f"missing {_SCHEMA_0001}"
    schema = _SCHEMA_0001.read_text(encoding="utf-8")
    block = re.search(r"CREATE\s+TABLE\s+app\.purchases\b([\s\S]*?)\n\);", schema, re.IGNORECASE)
    assert block is not None, "missing CREATE TABLE app.purchases in 0001_schema.sql"
    table = block.group(1)
    assert re.search(
        r"provider\s+VARCHAR\(32\)\s+NOT\s+NULL\s+DEFAULT\s+'hyperpay'",
        table,
        re.IGNORECASE,
    ), table
    assert "checkout_jwk" not in table, "0001 must not gain the Slice C columns"
    assert "checkout_consumed_at" not in table, "0001 must not gain the Slice C columns"
