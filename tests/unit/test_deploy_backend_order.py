"""Contract tests: deploy-backend.sh ships the catalog before the billing edge (flaw 16).

``checkout-complete`` reads the per-checkout bindings through the catalog's
``billing.checkout_binding`` invoke. The ``bindings`` list and the ``settle`` op
landed together (commit ``43a2653``), so a new edge pointed at an old catalog
cannot verify anything: ``settle`` raises inside the catalog, the edge sees
``CatalogInvokeError`` and answers a hard ``503`` for every completion.

Ordering is therefore a correctness property, not tidiness: the catalog deploy
(``_deploy_api_stack "phase A"``) must come first, and a second API deploy after
the payments deploy wires the ``BillingEdgeLambdaArn`` the payments stack just
produced. These are text assertions on the script, in the style of
``tests/unit/test_dev_stage_contract.py``.
"""

from __future__ import annotations

from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]

_PHASE_A = '_deploy_api_stack "phase A"'
_WIRE_BILLING_EDGE = '_deploy_api_stack "wire billing edge"'
# The one invocation shape every deploy-payments.sh call in this script uses.
_PAYMENTS_INVOCATION = '"$PAY_SCRIPT" "$ENV" "$REGION" "$ARTIFACT_BUCKET" "$SUFFIX"'


def _deploy_backend_sh_text() -> str:
    path = _REPO / "scripts" / "deploy-backend.sh"
    assert path.is_file(), f"missing {path}"
    return path.read_text(encoding="utf-8")


def test_api_stack_deploys_before_the_first_payments_deploy() -> None:
    """No deploy-payments.sh call may ship the edge code before the catalog code."""
    text = _deploy_backend_sh_text()
    phase_a = text.index(_PHASE_A)
    first_payments = text.index(_PAYMENTS_INVOCATION)
    assert phase_a < first_payments, (
        "the catalog (phase A) must deploy before the first deploy-payments.sh call; "
        "an edge-first window makes every checkout-complete fail with 503 because the "
        "live catalog does not answer the 'bindings' shape or the 'settle' op"
    )


def test_api_stack_deploys_again_after_payments_to_wire_the_billing_edge() -> None:
    """The post-payments API deploy is not optional: a first deploy has no ARN yet."""
    text = _deploy_backend_sh_text()
    first_payments = text.index(_PAYMENTS_INVOCATION)
    wire = text.index(_WIRE_BILLING_EDGE)
    assert wire > first_payments, (
        "a second _deploy_api_stack call must follow the payments deploy so the API "
        "stack picks up the BillingEdgeLambdaArn that deploy produced"
    )
