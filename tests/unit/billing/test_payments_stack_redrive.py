"""Slice 3 (charged-no-access hardening): DLQ redrive path + unsettleable-event alarm.

Template assertions only — the Lambda behaviour lives in
``tests/unit/billing/test_billing_redrive.py`` and the operator script in
``tests/unit/test_billing_redrive_script.py``.
"""

from __future__ import annotations

from pathlib import Path

_NAMESPACE = "StreamMyCourse/BillingFulfillment"


def _payments_stack_text() -> str:
    path = (
        Path(__file__).resolve().parents[3]
        / "infrastructure"
        / "templates"
        / "payments-stack.yaml"
    )
    assert path.is_file(), f"missing {path}"
    return path.read_text(encoding="utf-8")


def _resource_block(text: str, resource: str, next_resource: str) -> str:
    start = text.index(f"  {resource}:")
    end = text.index(f"  {next_resource}:", start)
    return text[start:end]


def test_payments_stack_declares_redrive_code_parameter() -> None:
    text = _payments_stack_text()
    assert "  BillingRedriveCodeS3Key:" in text


def test_payments_stack_declares_redrive_lambda() -> None:
    text = _payments_stack_text()
    block = _resource_block(text, "BillingRedrive", "BillingRedriveScheduleRule")
    assert "StreamMyCourse-BillingRedrive-${Environment}" in block
    assert "Handler: redrive_handler.lambda_handler" in block
    assert "S3Key: !Ref BillingRedriveCodeS3Key" in block
    assert "S3Bucket: !Ref LambdaCodeS3Bucket" in block
    # The Lambda needs both queue identifiers: the DLQ is the move source.
    assert "DLQ_QUEUE_ARN:" in block
    assert "DLQ_QUEUE_URL:" in block
    assert "FULFILLMENT_QUEUE_ARN:" in block
    assert "!GetAtt BillingFulfillmentDlq.Arn" in block
    assert "!GetAtt BillingFulfillmentQueue.Arn" in block
    assert "DEPLOYMENT_ENVIRONMENT:" in block


def test_payments_stack_redrive_rule_is_hourly_and_enabled() -> None:
    text = _payments_stack_text()
    block = _resource_block(text, "BillingRedriveScheduleRule", "BillingRedriveSchedulePermission")
    assert "ScheduleExpression: rate(1 hour)" in block
    assert "State: ENABLED" in block
    assert "!GetAtt BillingRedrive.Arn" in block

    permission = text[text.index("  BillingRedriveSchedulePermission:") :]
    permission = permission[: permission.index("\nOutputs:")]
    assert "Action: lambda:InvokeFunction" in permission
    assert "Principal: events.amazonaws.com" in permission
    assert "SourceArn: !GetAtt BillingRedriveScheduleRule.Arn" in permission


def test_payments_stack_redrive_role_can_start_message_move_task() -> None:
    """AWS documents the minimum DLQ-redrive grants (SQS Developer Guide,
    "Configuring queue permissions for dead-letter queue redrive"): on the DLQ
    ``sqs:StartMessageMoveTask``, ``sqs:ReceiveMessage``, ``sqs:DeleteMessage``
    and ``sqs:GetQueueAttributes``; on the destination ``sqs:SendMessage``.
    Granting only ``StartMessageMoveTask`` fails at runtime with AccessDenied.
    """
    text = _payments_stack_text()
    block = _resource_block(text, "BillingRedriveRole", "BillingRedrive")
    for action in (
        "sqs:StartMessageMoveTask",
        "sqs:ReceiveMessage",
        "sqs:DeleteMessage",
        "sqs:GetQueueAttributes",
        "sqs:SendMessage",
    ):
        assert action in block, f"redrive role must grant {action}"
    assert "!GetAtt BillingFulfillmentDlq.Arn" in block
    assert "!GetAtt BillingFulfillmentQueue.Arn" in block
    # Publishing the redrive metric must stay inside the billing namespace.
    assert "cloudwatch:PutMetricData" in block
    assert f"cloudwatch:namespace: {_NAMESPACE}" in block
    # Logs, like every other Lambda role in this stack.
    assert "logs:PutLogEvents" in block
    assert "StreamMyCourse-BillingRedrive-${Environment}" in block


def test_payments_stack_fulfillment_role_can_publish_metrics_in_billing_namespace() -> None:
    """Slice 4 publishes UnsettleableEvent; without this IAM grant it is silently dropped."""
    text = _payments_stack_text()
    block = _resource_block(text, "BillingFulfillmentRole", "BillingFulfillment")
    assert "cloudwatch:PutMetricData" in block
    assert "Condition:" in block
    assert f"cloudwatch:namespace: {_NAMESPACE}" in block


def test_payments_stack_alarms_on_unsettleable_events() -> None:
    text = _payments_stack_text()
    block = _resource_block(
        text, "BillingFulfillmentUnsettleableAlarm", "BillingEdgeErrorAlarm"
    )
    assert f"Namespace: {_NAMESPACE}" in block
    assert "MetricName: UnsettleableEvent" in block
    assert "Name: Class" in block
    assert "Value: alert" in block
    assert "Statistic: Sum" in block
    assert "ComparisonOperator: GreaterThanThreshold" in block
    assert "TreatMissingData: notBreaching" in block
    assert "AlarmActions:" in block
    assert "BillingFulfillmentAlertTopic" in block
    assert "StreamMyCourse-BillingFulfillment-Unsettleable-${Environment}" in block


def test_payments_stack_alarms_on_double_charges_as_money() -> None:
    """A paid-uniqueness violation is a money event, not DLQ noise.

    Access is already granted by the first paid row, so the second charge is
    purely a refund task for the operator — it must page on its own metric
    instead of sharing the generic DLQ alarm with transient failures.
    """
    text = _payments_stack_text()
    block = _resource_block(text, "BillingDoubleChargeAlarm", "BillingEdgeErrorAlarm")
    assert f"Namespace: {_NAMESPACE}" in block
    assert "MetricName: DoubleChargeDetected" in block
    assert "Statistic: Sum" in block
    assert "ComparisonOperator: GreaterThanThreshold" in block
    assert "TreatMissingData: notBreaching" in block
    assert "AlarmActions:" in block
    assert "BillingFulfillmentAlertTopic" in block
    assert "StreamMyCourse-BillingFulfillment-DoubleCharge-${Environment}" in block
    # The description has to tell the operator what to do: refund the second charge.
    description = block[block.index("AlarmDescription:") : block.index("Namespace:")]
    assert "refund" in description.lower()


def test_payments_stack_double_charge_alarm_is_separate_from_unsettleable() -> None:
    """The two alarms must key on different metrics, or the money signal is lost."""
    text = _payments_stack_text()
    unsettleable = _resource_block(
        text, "BillingFulfillmentUnsettleableAlarm", "BillingDoubleChargeAlarm"
    )
    double_charge = _resource_block(
        text, "BillingDoubleChargeAlarm", "BillingEdgeErrorAlarm"
    )
    assert "MetricName: UnsettleableEvent" in unsettleable
    assert "DoubleChargeDetected" not in unsettleable
    assert "MetricName: DoubleChargeDetected" in double_charge
    # No Class dimension: every occurrence is a double charge, whatever the product.
    assert "Name: Class" not in double_charge


def test_deploy_payments_packages_and_passes_redrive_code_key() -> None:
    script = (
        Path(__file__).resolve().parents[3] / "scripts" / "deploy-payments.sh"
    ).read_text(encoding="utf-8")
    assert "billing_redrive" in script
    assert "REDRIVE_KEY=" in script
    assert "billing-redrive-${ENV}-${SUFFIX}.zip" in script
    assert "BillingRedriveCodeS3Key=${REDRIVE_KEY}" in script
    # The zip must be uploaded before the stack references its key.
    assert script.index('aws s3 cp "$REDRIVE_ZIP"') < script.index(
        "BillingRedriveCodeS3Key=${REDRIVE_KEY}"
    )


def test_queue_names_are_shared_by_deploy_and_operator_scripts() -> None:
    """Both scripts must derive queue names from one helper, so the operator
    script can never target a queue the stack did not create."""
    root = Path(__file__).resolve().parents[3]
    helper = root / "scripts" / "lib" / "billing_queue_names.sh"
    assert helper.is_file(), f"missing {helper}"
    helper_text = helper.read_text(encoding="utf-8")
    assert "StreamMyCourse-BillingFulfillment-DLQ-%s" in helper_text
    assert "StreamMyCourse-BillingFulfillment-%s" in helper_text

    for rel in ("scripts/deploy-payments.sh", "scripts/billing-redrive.sh"):
        text = (root / rel).read_text(encoding="utf-8")
        assert "lib/billing_queue_names.sh" in text, f"{rel} must source the shared helper"
        assert "billing_fulfillment_dlq_queue_name" in text, rel
        assert "billing_fulfillment_queue_name" in text, rel
        # No hand-rolled duplicates reach the AWS CLI: every queue-name value
        # comes from the helper (a literal may still appear in a comment).
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            assert "StreamMyCourse-BillingFulfillment-DLQ-${ENV}" not in stripped, line
            assert 'StreamMyCourse-BillingFulfillment-${ENV}"' not in stripped, line
