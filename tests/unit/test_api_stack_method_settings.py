"""Contract: CatalogApiStage MethodSettings use valid API Gateway path keys."""

from __future__ import annotations

from pathlib import Path


def _api_stack_text() -> str:
    path = Path(__file__).resolve().parents[2] / "infrastructure" / "templates" / "api-stack.yaml"
    return path.read_text(encoding="utf-8")


def test_webhook_throttles_use_explicit_post_paths_not_star_star() -> None:
    """ResourcePath ending in /* with HttpMethod * is rejected by API Gateway (webhooks/*/*)."""
    text = _api_stack_text()
    assert "ResourcePath: '/webhooks/*'" not in text
    stage_block = text.split("CatalogApiStage:")[1]
    for path in (
        "ResourcePath: '/webhooks/kinescope'",
        "ResourcePath: '/webhooks/kinescope/drm-auth'",
    ):
        assert path in stage_block
    assert stage_block.count("HttpMethod: 'POST'") >= 2


def test_hyperpay_webhook_throttle_setting_is_gone() -> None:
    """The /webhooks/payments/hyperpay route was deleted with the Bank al Etihad migration."""
    text = _api_stack_text()
    stage_block = text.split("CatalogApiStage:")[1].split("CatalogApi4xxAlarm:")[0]
    assert "ResourcePath: '/webhooks/payments/hyperpay'" not in stage_block
    assert "/webhooks/payments" not in stage_block


def test_catalog_api_stage_does_not_enable_per_method_metrics() -> None:
    """Method-level MetricsEnabled publishes billable custom metrics; stage 4XX alarm needs only stage scope."""
    text = _api_stack_text()
    stage_block = text.split("CatalogApiStage:")[1].split("CatalogApi4xxAlarm:")[0]
    assert "MetricsEnabled:" not in stage_block
