"""DSQL-8/9: deploy-order contracts and auth sync template (DSQL-only)."""

from __future__ import annotations

from pathlib import Path

_REPO = Path(__file__).resolve().parents[3]


def test_auth_sync_condition_requires_dsql_endpoint_not_rds() -> None:
    text = (_REPO / "infrastructure/templates/auth-stack.yaml").read_text(encoding="utf-8")
    assert "HasDsqlEndpoint" in text
    assert "HasRdsStackName" not in text
    assert "ShouldDeployUserProfileSync: !And" in text
    block = text.split("ShouldDeployUserProfileSync", 1)[1][:400]
    assert "HasDsqlEndpoint" in block
    assert "DSQL_ENDPOINT" in text
    assert "DsqlEndpoint" in text


def test_workflow_auth_before_deploy_backend() -> None:
    wf = (_REPO / ".github/workflows/deploy-backend.yml").read_text(encoding="utf-8")
    auth_pos = wf.index("Deploy auth (prod)")
    deploy_pos = wf.index("./scripts/deploy-backend.sh prod")
    assert auth_pos < deploy_pos


def test_deploy_backend_api_before_payments_on_prod_dsql() -> None:
    """DSQL outputs are resolved before the payments deploy; the catalog ships first.

    This test used to assert the inverse (payments before the API stack). That order was
    the flaw-16 window: ``deploy-payments.sh`` ships the billing edge, whose
    ``checkout-complete`` needs a catalog that already answers the ``bindings`` list and
    the ``settle`` op. The DSQL invariant it also protected — payments never deploys
    without resolved cluster outputs — is asserted on its own below.
    """
    sh = (_REPO / "scripts/deploy-backend.sh").read_text(encoding="utf-8")
    api_deploy = sh.index('_deploy_api_stack "phase A"')
    payments_deploy = sh.index('"$PAY_SCRIPT" "$ENV" "$REGION" "$ARTIFACT_BUCKET" "$SUFFIX"')
    assert api_deploy < payments_deploy


def test_deploy_backend_resolves_dsql_before_payments() -> None:
    """The payments stack cannot deploy without DSQL_ENDPOINT / DSQL_CLUSTER_ARN."""
    sh = (_REPO / "scripts/deploy-backend.sh").read_text(encoding="utf-8")
    dsql_resolve = sh.index("_export_dsql_for_payments\nPAY_SCRIPT=")
    payments_deploy = sh.index('"$PAY_SCRIPT" "$ENV" "$REGION" "$ARTIFACT_BUCKET" "$SUFFIX"')
    assert dsql_resolve < payments_deploy
