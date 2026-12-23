"""Contract tests: RS-5 purchase checkout routes on api-stack (Bank al Etihad)."""

from __future__ import annotations

from pathlib import Path


def _api_stack_text() -> str:
    path = (
        Path(__file__).resolve().parents[2]
        / "infrastructure"
        / "templates"
        / "api-stack.yaml"
    )
    assert path.is_file(), f"missing {path}"
    return path.read_text(encoding="utf-8")


def _block_between(text: str, start_id: str, end_id: str) -> str:
    return text.split(f"{start_id}:", 1)[1].split(f"{end_id}:", 1)[0]


def test_api_stack_no_legacy_subscription_manage_routes() -> None:
    text = _api_stack_text()
    assert "BillingSubscriptionResource:" not in text
    assert "BillingCancelSubscriptionResource:" not in text
    assert "PathPart: subscription" not in text
    assert "PathPart: cancel-subscription" not in text


def test_api_stack_billing_checkout_on_edge() -> None:
    text = _api_stack_text()
    assert "BillingCheckoutSessionResource:" in text
    post_block = _block_between(
        text, "BillingCheckoutSessionPostMethod", "BillingCheckoutSessionOptionsMethod"
    )
    assert "HttpMethod: POST" in post_block
    assert "Condition: HasBillingEdgeLambdaArn" in post_block
    assert "${BillingEdgeLambdaArn}/invocations" in post_block


def test_api_stack_hyperpay_webhook_route_is_gone() -> None:
    """Bank al Etihad completes via the shopper POST, so the acquirer webhook is deleted."""
    text = _api_stack_text()
    assert "WebhooksHyperpayResource:" not in text
    assert "WebhooksHyperpayPostMethod:" not in text
    assert "WebhooksPaymentsResource:" not in text
    assert "PathPart: hyperpay" not in text
    assert "PathPart: payments" not in text
    assert "/webhooks/payments" not in text
    # The kinescope webhooks stay.
    assert "WebhooksKinescopeResource:" in text
    assert "WebhooksKinescopePostMethod:" in text


def test_api_stack_billing_checkout_complete_route() -> None:
    text = _api_stack_text()
    resource_block = text.split("BillingCheckoutCompleteResource:", 1)[1].split(
        "BillingBundleResource:", 1
    )[0]
    assert "AWS::ApiGateway::Resource" in resource_block
    assert "ParentId: !Ref BillingResource" in resource_block
    assert "PathPart: checkout-complete" in resource_block
    assert "Condition: HasBillingEdgeLambdaArn" in resource_block

    post_block = text.split("BillingCheckoutCompletePostMethod:", 1)[1].split(
        "BillingCheckoutCompleteOptionsMethod:", 1
    )[0]
    assert "ResourceId: !Ref BillingCheckoutCompleteResource" in post_block
    assert "HttpMethod: POST" in post_block
    assert "AuthorizationType: COGNITO_USER_POOLS" in post_block
    assert "AuthorizerId: !Ref CatalogApiTokenAuthorizer" in post_block
    assert "Condition: HasBillingEdgeLambdaArn" in post_block
    assert "${BillingEdgeLambdaArn}/invocations" in post_block

    options_block = text.split("BillingCheckoutCompleteOptionsMethod:", 1)[1].split(
        "BillingBundleGetMethod:", 1
    )[0]
    assert "ResourceId: !Ref BillingCheckoutCompleteResource" in options_block
    assert "HttpMethod: OPTIONS" in options_block
    assert "AuthorizationType: NONE" in options_block
    assert "Condition: HasBillingEdgeLambdaArn" in options_block
    assert "${BillingEdgeLambdaArn}/invocations" in options_block


def test_api_stack_billing_checkout_complete_authorizer_matches_session() -> None:
    """checkout-complete must use the same authorizer as checkout-session.

    API Gateway rejects AuthorizationType CUSTOM with a COGNITO_USER_POOLS authorizer
    ("Invalid authorizer ID specified"), so the pairing must stay COGNITO_USER_POOLS.
    """
    text = _api_stack_text()
    session_block = _block_between(
        text, "BillingCheckoutSessionPostMethod", "BillingCheckoutSessionOptionsMethod"
    )
    complete_block = text.split("BillingCheckoutCompletePostMethod:", 1)[1].split(
        "BillingCheckoutCompleteOptionsMethod:", 1
    )[0]
    for block in (session_block, complete_block):
        assert "AuthorizationType: COGNITO_USER_POOLS" in block
        assert "AuthorizerId: !Ref CatalogApiTokenAuthorizer" in block
    assert "AuthorizationType: CUSTOM" not in complete_block


def test_api_stack_catalog_billing_methods_unconditional() -> None:
    """DSQL-5 S5: catalog-owned billing routes publish without payments edge."""
    text = _api_stack_text()
    pairs = (
        ("BillingBundleGetMethod", "BillingBundleOptionsMethod"),
        ("BillingBundleOptionsMethod", "BillingBundlePatchMethod"),
        ("BillingBundlePatchMethod", "BillingPurchasesGetMethod"),
        ("BillingPurchasesGetMethod", "BillingPurchasesOptionsMethod"),
        ("BillingPurchasesOptionsMethod", "BillingCoursesCourseIdPricePatchMethod"),
        (
            "BillingCoursesCourseIdPricePatchMethod",
            "BillingCoursesCourseIdPriceOptionsMethod",
        ),
    )
    for start_id, end_id in pairs:
        block = _block_between(text, start_id, end_id)
        assert "Condition:" not in block, start_id

    for patch_id, end_id in (
        ("BillingBundleGetMethod", "BillingBundleOptionsMethod"),
        ("BillingPurchasesGetMethod", "BillingPurchasesOptionsMethod"),
        ("BillingBundlePatchMethod", "BillingPurchasesGetMethod"),
        (
            "BillingCoursesCourseIdPricePatchMethod",
            "BillingCoursesCourseIdPriceOptionsMethod",
        ),
    ):
        block = _block_between(text, patch_id, end_id)
        assert "Condition:" not in block, patch_id


def test_api_stack_billing_manage_deployment_v48() -> None:
    text = _api_stack_text()
    assert "CatalogApiDeploymentV46:" not in text
    # V47 is retained (earlier deployment resources are never renamed/removed); V48 is the
    # new snapshot that the stage points at.
    assert "CatalogApiDeploymentV47:" in text
    assert "CatalogApiDeploymentV48:" in text
    deployment_block = text.split("CatalogApiDeploymentV48:", 1)[1].split(
        "CatalogApiStage:", 1
    )[0]
    for legacy in (
        "BillingSubscriptionGetMethod",
        "BillingSubscriptionOptionsMethod",
        "BillingCancelSubscriptionPostMethod",
        "BillingCancelSubscriptionOptionsMethod",
        "WebhooksHyperpayPostMethod",
    ):
        assert legacy not in deployment_block
    for required_method in (
        "BillingBundleGetMethod",
        "BillingBundleOptionsMethod",
        "BillingBundlePatchMethod",
        "BillingPurchasesGetMethod",
        "BillingPurchasesOptionsMethod",
        "BillingCoursesCourseIdPricePatchMethod",
        "BillingCoursesCourseIdPriceOptionsMethod",
    ):
        assert required_method in deployment_block, required_method
    for required in (
        "BillingPurchasesResource:",
        "BillingBundleResource:",
        "BillingPurchasesGetMethod:",
        "BillingBundleGetMethod:",
    ):
        assert required in text
    # The stage selects V48 when there is no billing edge, and the conditional V48Billing
    # companion when there is one (see the deployment comment in the template).
    assert "DeploymentId: !If" in text
    assert "!Ref CatalogApiDeploymentV48" in text
    assert "!Ref CatalogApiDeploymentV48Billing" in text


def test_api_stack_billing_edge_methods_ordered_before_deployment() -> None:
    """The edge-gated billing methods must be ordered before the deployment they land in.

    They carry Condition: HasBillingEdgeLambdaArn, so they cannot appear in the
    unconditional deployment's DependsOn: CloudFormation fails the template with
    "Unresolved resource dependencies" when that condition is false (dev deploys without a
    billing edge). Metadata does not create a dependency, so the methods are ordered by a
    second, condition-gated deployment whose DependsOn names all six of them - legal
    because every target exists whenever that condition is true.
    """
    text = _api_stack_text()
    billing_deployment_block = text.split("CatalogApiDeploymentV48Billing:", 1)[1].split(
        "CatalogApiStage:", 1
    )[0]
    assert "Condition: HasBillingEdgeLambdaArn" in billing_deployment_block
    depends_on_block = billing_deployment_block.split("DependsOn:", 1)[1]
    for logical_id in (
        "BillingCheckoutSessionPostMethod",
        "BillingCheckoutSessionOptionsMethod",
        "BillingCheckoutStatusPostMethod",
        "BillingCheckoutStatusOptionsMethod",
        "BillingCheckoutCompletePostMethod",
        "BillingCheckoutCompleteOptionsMethod",
    ):
        assert f"- {logical_id}" in depends_on_block, logical_id

    # The unconditional deployment must NOT name them (its condition is always true).
    unconditional_block = text.split("CatalogApiDeploymentV48:", 1)[1].split(
        "CatalogApiDeploymentV48Billing:", 1
    )[0]
    for logical_id in (
        "BillingCheckoutSessionPostMethod",
        "BillingCheckoutCompletePostMethod",
    ):
        assert logical_id not in unconditional_block, logical_id

    # The stage binds the billing deployment only when the edge exists.
    stage_block = text.split("CatalogApiStage:", 1)[1]
    assert "HasBillingEdgeLambdaArn" in stage_block
    assert "CatalogApiDeploymentV48Billing" in stage_block
