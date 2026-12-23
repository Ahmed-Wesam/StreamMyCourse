"""Bank al Etihad credentials: Secrets Manager loader + billing edge wiring.

Prod reads the Payments+ API key from Secrets Manager instead of inline Lambda
env, mirroring the loader the retired HyperPay adapter used. The rules these
tests pin:

* the secret is JSON ``{auth_token, base_url?, capture_path?}`` and ``auth_token``
  is the only required key;
* a missing/empty/malformed secret degrades to ``None`` (never an exception, so a
  Secrets Manager outage surfaces as 503 ``billing_unconfigured``, not a 500);
* the token never reaches a log record;
* inline env still wins, so local runs need no AWS access at all.
"""

from __future__ import annotations

import json
import logging
import sys
from typing import Any, Dict, List

import pytest

import edge_config as billing_edge_config
from bank_al_etihad_secrets import (
    BankAlEtihadCredentials,
    clear_bank_al_etihad_secret_cache,
    load_bank_al_etihad_from_secret,
)
from edge_config import (
    get_payment_provider,
    load_billing_edge_config,
    resolve_bank_al_etihad_credentials,
)
from providers.bank_al_etihad_adapter import BankAlEtihadAdapter
from providers.mock_adapter import MockPaymentAdapter

_SECRET_ID = "streammycourse/bank-al-etihad/prod"
_SECRET_ARN = "arn:aws:secretsmanager:eu-west-1:123456789012:secret:bank-al-etihad-AbCdEf"
_AUTH_TOKEN = "bae-api-key-value-do-not-log"
_BASE_URL = "https://bankaletihad.example.com"
_CAPTURE_PATH = "/payments/v1/capture-contexts"

_BANK_AL_ETIHAD_ENV = (
    "DEPLOYMENT_ENVIRONMENT",
    "PAYMENT_PROVIDER",
    "BANK_ALETIHAD_SECRET_ARN",
    "BANK_ALETIHAD_AUTH_TOKEN",
    "BANK_ALETIHAD_BASE_URL",
    "BANK_ALETIHAD_CAPTURE_PATH",
    "BILLING_SHOPPER_RESULT_URL",
)


@pytest.fixture(autouse=True)
def _clear_secret_cache() -> None:
    """The cache is process-global; every test starts from a cold cache."""
    clear_bank_al_etihad_secret_cache()
    yield
    clear_bank_al_etihad_secret_cache()


class _FakeSecretClient:
    """Stand-in for ``boto3.client("secretsmanager")``; records lookups."""

    def __init__(self, secret_string: str | None = None) -> None:
        self._secret_string = secret_string
        self.calls: List[str] = []

    def get_secret_value(self, *, SecretId: str) -> Dict[str, Any]:
        self.calls.append(SecretId)
        if self._secret_string is None:
            return {}
        return {"SecretString": self._secret_string}


class _FakeBoto3:
    def __init__(self, client: Any) -> None:
        self._client = client

    def client(self, service_name: str) -> Any:
        assert service_name == "secretsmanager"
        return self._client


def _install_boto3(
    monkeypatch: pytest.MonkeyPatch,
    secret_string: str | None,
) -> _FakeSecretClient:
    client = _FakeSecretClient(secret_string)
    monkeypatch.setitem(sys.modules, "boto3", _FakeBoto3(client))
    return client


def _secret_json(**overrides: Any) -> str:
    payload: Dict[str, Any] = {
        "auth_token": _AUTH_TOKEN,
        "base_url": _BASE_URL,
        "capture_path": _CAPTURE_PATH,
    }
    payload.update(overrides)
    for key, value in list(payload.items()):
        if value is None:
            payload.pop(key)
    return json.dumps(payload)


def _clear_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in _BANK_AL_ETIHAD_ENV:
        monkeypatch.delenv(key, raising=False)


# ---------------------------------------------------------------------------
# Loader
# ---------------------------------------------------------------------------


def test_loads_credentials_from_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _install_boto3(monkeypatch, _secret_json())

    creds = load_bank_al_etihad_from_secret(_SECRET_ARN)

    assert creds == BankAlEtihadCredentials(
        auth_token=_AUTH_TOKEN,
        base_url=_BASE_URL,
        capture_path=_CAPTURE_PATH,
    )
    assert client.calls == [_SECRET_ARN]


def test_optional_keys_default_to_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """``auth_token`` alone is a valid secret; routing keys are optional."""
    _install_boto3(monkeypatch, json.dumps({"auth_token": _AUTH_TOKEN}))

    creds = load_bank_al_etihad_from_secret(_SECRET_ID)

    assert creds is not None
    assert creds.auth_token == _AUTH_TOKEN
    assert creds.base_url is None
    assert creds.capture_path is None


def test_returns_none_when_auth_token_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_boto3(monkeypatch, json.dumps({"base_url": _BASE_URL}))

    assert load_bank_al_etihad_from_secret(_SECRET_ID) is None


def test_returns_none_when_auth_token_blank(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_boto3(monkeypatch, json.dumps({"auth_token": "   "}))

    assert load_bank_al_etihad_from_secret(_SECRET_ID) is None


def test_returns_none_on_malformed_json(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_boto3(monkeypatch, "{not json")

    assert load_bank_al_etihad_from_secret(_SECRET_ID) is None


def test_returns_none_for_non_object_json(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_boto3(monkeypatch, json.dumps(["auth_token", _AUTH_TOKEN]))

    assert load_bank_al_etihad_from_secret(_SECRET_ID) is None


def test_returns_none_for_empty_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_boto3(monkeypatch, None)

    assert load_bank_al_etihad_from_secret(_SECRET_ID) is None


def test_returns_none_for_blank_secret_id(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _install_boto3(monkeypatch, _secret_json())

    assert load_bank_al_etihad_from_secret("") is None
    assert load_bank_al_etihad_from_secret("   ") is None
    assert client.calls == []


def test_returns_none_when_fetch_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """A Secrets Manager failure is configuration absence, never a 500."""

    class _FailingClient:
        def get_secret_value(self, *, SecretId: str) -> Dict[str, Any]:
            raise RuntimeError(f"secret {SecretId} unavailable")

    monkeypatch.setitem(sys.modules, "boto3", _FakeBoto3(_FailingClient()))

    assert load_bank_al_etihad_from_secret(_SECRET_ID) is None


def test_caches_by_secret_id(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _install_boto3(monkeypatch, _secret_json())

    first = load_bank_al_etihad_from_secret(_SECRET_ID)
    second = load_bank_al_etihad_from_secret(_SECRET_ID)

    assert first is second
    assert client.calls == [_SECRET_ID]


def test_cache_does_not_leak_across_secret_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _install_boto3(monkeypatch, _secret_json())

    load_bank_al_etihad_from_secret(_SECRET_ID)
    load_bank_al_etihad_from_secret(_SECRET_ARN)

    assert client.calls == [_SECRET_ID, _SECRET_ARN]


def test_does_not_log_token(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    _install_boto3(monkeypatch, _secret_json())

    load_bank_al_etihad_from_secret(_SECRET_ID)

    assert _AUTH_TOKEN not in caplog.text


def test_failure_log_does_not_leak_token_or_secret_id(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)

    class _FailingClient:
        def get_secret_value(self, *, SecretId: str) -> Dict[str, Any]:
            raise RuntimeError("AccessDeniedException")

    monkeypatch.setitem(sys.modules, "boto3", _FakeBoto3(_FailingClient()))

    load_bank_al_etihad_from_secret(_SECRET_ARN)

    assert _AUTH_TOKEN not in caplog.text
    assert _SECRET_ARN not in caplog.text
    assert any(record.levelno >= logging.WARNING for record in caplog.records)


# ---------------------------------------------------------------------------
# edge_config wiring
# ---------------------------------------------------------------------------


def test_config_prefers_inline_env_over_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv("PAYMENT_PROVIDER", "bank_al_etihad")
    monkeypatch.setenv("BANK_ALETIHAD_AUTH_TOKEN", "inline-token")
    monkeypatch.setenv("BANK_ALETIHAD_BASE_URL", _BASE_URL)
    monkeypatch.setenv("BANK_ALETIHAD_CAPTURE_PATH", _CAPTURE_PATH)
    monkeypatch.setenv("BANK_ALETIHAD_SECRET_ARN", _SECRET_ARN)

    def _fail_load(_secret_id: str) -> BankAlEtihadCredentials | None:
        raise AssertionError("inline env credentials must not hit Secrets Manager")

    monkeypatch.setattr(billing_edge_config, "load_bank_al_etihad_from_secret", _fail_load)

    creds = resolve_bank_al_etihad_credentials(load_billing_edge_config())

    assert creds == BankAlEtihadCredentials(
        auth_token="inline-token",
        base_url=_BASE_URL,
        capture_path=_CAPTURE_PATH,
    )


def test_config_returns_none_provider_when_unconfigured(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv("PAYMENT_PROVIDER", "bank_al_etihad")

    cfg = load_billing_edge_config()

    assert resolve_bank_al_etihad_credentials(cfg) is None
    assert get_payment_provider(cfg) is None
    assert cfg.is_configured() is False


def test_config_returns_none_provider_when_secret_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv("PAYMENT_PROVIDER", "bank_al_etihad")
    monkeypatch.setenv("BANK_ALETIHAD_SECRET_ARN", _SECRET_ARN)
    monkeypatch.setattr(
        billing_edge_config,
        "load_bank_al_etihad_from_secret",
        lambda _secret_id: None,
    )

    assert get_payment_provider(load_billing_edge_config()) is None


@pytest.mark.parametrize("missing", ["base_url", "capture_path", "auth_token"])
def test_config_returns_none_provider_when_credentials_incomplete(
    monkeypatch: pytest.MonkeyPatch,
    missing: str,
) -> None:
    """Routing keys and the token are all required to reach the acquirer."""
    _clear_env(monkeypatch)
    monkeypatch.setenv("PAYMENT_PROVIDER", "bank_al_etihad")
    monkeypatch.setenv("BANK_ALETIHAD_SECRET_ARN", _SECRET_ARN)
    loaded: Dict[str, Any] = {
        "auth_token": _AUTH_TOKEN,
        "base_url": _BASE_URL,
        "capture_path": _CAPTURE_PATH,
    }
    loaded[missing] = ""
    monkeypatch.setattr(
        billing_edge_config,
        "load_bank_al_etihad_from_secret",
        lambda _secret_id: BankAlEtihadCredentials(**loaded),
    )

    assert get_payment_provider(load_billing_edge_config()) is None


def test_config_builds_adapter_from_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv("PAYMENT_PROVIDER", "bank_al_etihad")
    monkeypatch.setenv("BANK_ALETIHAD_SECRET_ARN", _SECRET_ARN)
    seen: List[str] = []

    def _fake_load(secret_id: str) -> BankAlEtihadCredentials:
        seen.append(secret_id)
        return BankAlEtihadCredentials(
            auth_token=_AUTH_TOKEN,
            base_url=_BASE_URL,
            capture_path=_CAPTURE_PATH,
        )

    monkeypatch.setattr(billing_edge_config, "load_bank_al_etihad_from_secret", _fake_load)

    provider = get_payment_provider(load_billing_edge_config())

    assert isinstance(provider, BankAlEtihadAdapter)
    assert seen == [_SECRET_ARN]
    # The token must reach the adapter (it is the ``Authorization`` header value).
    assert provider._auth_token == _AUTH_TOKEN
    assert provider._capture_url() == f"{_BASE_URL}{_CAPTURE_PATH}"


def test_config_mock_provider_still_works(monkeypatch: pytest.MonkeyPatch) -> None:
    """``PAYMENT_PROVIDER=mock`` stays the dev/CI path and ignores secrets."""
    _clear_env(monkeypatch)
    monkeypatch.setenv("PAYMENT_PROVIDER", "mock")
    monkeypatch.setenv("BANK_ALETIHAD_SECRET_ARN", _SECRET_ARN)

    def _fail_load(_secret_id: str) -> BankAlEtihadCredentials | None:
        raise AssertionError("mock provider must not read Secrets Manager")

    monkeypatch.setattr(billing_edge_config, "load_bank_al_etihad_from_secret", _fail_load)

    provider = get_payment_provider(load_billing_edge_config())

    assert isinstance(provider, MockPaymentAdapter)


def test_config_unknown_provider_is_unconfigured(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv("PAYMENT_PROVIDER", "paytabs")
    monkeypatch.setenv("BANK_ALETIHAD_AUTH_TOKEN", "inline-token")
    monkeypatch.setenv("BANK_ALETIHAD_BASE_URL", _BASE_URL)
    monkeypatch.setenv("BANK_ALETIHAD_CAPTURE_PATH", _CAPTURE_PATH)

    assert get_payment_provider(load_billing_edge_config()) is None


def test_resolver_uses_inline_base_url_when_secret_omits_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Secret-provided fields win per field; inline env fills the gaps."""
    _clear_env(monkeypatch)
    monkeypatch.setenv("PAYMENT_PROVIDER", "bank_al_etihad")
    monkeypatch.setenv("BANK_ALETIHAD_BASE_URL", _BASE_URL)
    monkeypatch.setenv("BANK_ALETIHAD_SECRET_ARN", _SECRET_ARN)
    monkeypatch.setattr(
        billing_edge_config,
        "load_bank_al_etihad_from_secret",
        lambda _secret_id: BankAlEtihadCredentials(
            auth_token=_AUTH_TOKEN,
            capture_path=_CAPTURE_PATH,
        ),
    )

    creds = resolve_bank_al_etihad_credentials(load_billing_edge_config())

    assert creds is not None
    assert creds.auth_token == _AUTH_TOKEN
    assert creds.base_url == _BASE_URL
    assert creds.capture_path == _CAPTURE_PATH
