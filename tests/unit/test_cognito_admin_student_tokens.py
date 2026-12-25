"""Admin-create student tokens must not call public sign_up (Cognito default mail)."""

from __future__ import annotations

import base64
import json
import logging
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError

_INTEGRATION_DIR = Path(__file__).resolve().parents[1] / "integration"
if str(_INTEGRATION_DIR) not in sys.path:
    sys.path.insert(0, str(_INTEGRATION_DIR))

from helpers.cognito_auth import StudentPoolConfig, mint_confirmed_student_tokens  # noqa: E402

_POOL = StudentPoolConfig(
    user_pool_id="eu-west-1_UNITTEST",
    client_id="unit-student-client",
    region="eu-west-1",
)
_EMAIL = "admin-student-unit@noreply.local"
_PASSWORD = "Unit-Admin-Secret-Aa1!"


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _fake_jwt(payload: dict[str, str]) -> str:
    header = _b64url(b'{"alg":"none","typ":"JWT"}')
    body = _b64url(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    return f"{header}.{body}.unit-sig"


_ID_TOKEN = _fake_jwt({"sub": "unit-student", "token_use": "id"})
_ACCESS_TOKEN = _fake_jwt({"sub": "unit-student", "token_use": "access"})
_REFRESH_TOKEN = "unit-refresh-token-value-not-a-real-jwt"


def _auth_result() -> dict[str, object]:
    return {
        "AuthenticationResult": {
            "IdToken": _ID_TOKEN,
            "AccessToken": _ACCESS_TOKEN,
            "RefreshToken": _REFRESH_TOKEN,
        }
    }


def _mock_cognito(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    cognito = MagicMock()
    cognito.admin_create_user.return_value = {}
    cognito.admin_set_user_password.return_value = {}
    cognito.admin_initiate_auth.return_value = _auth_result()
    monkeypatch.setattr(
        "helpers.cognito_auth.boto3.client",
        lambda *_args, **_kwargs: cognito,
    )
    return cognito


def test_mint_confirmed_student_tokens_uses_admin_create_user_suppress(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cognito = _mock_cognito(monkeypatch)

    mint_confirmed_student_tokens(cfg=_POOL, email=_EMAIL, password=_PASSWORD)

    cognito.admin_create_user.assert_called_once()
    kwargs = cognito.admin_create_user.call_args.kwargs
    assert kwargs["Username"] == _EMAIL
    assert kwargs["MessageAction"] == "SUPPRESS"
    assert kwargs["UserPoolId"] == _POOL.user_pool_id
    attrs = {item["Name"]: item["Value"] for item in kwargs["UserAttributes"]}
    assert attrs["email"] == _EMAIL
    assert attrs["email_verified"] == "true"


def test_mint_confirmed_student_tokens_sets_permanent_password_and_admin_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cognito = _mock_cognito(monkeypatch)
    call_order: list[str] = []

    def _set_password(**_kwargs: object) -> dict[str, object]:
        call_order.append("admin_set_user_password")
        return {}

    def _initiate_auth(**_kwargs: object) -> dict[str, object]:
        call_order.append("admin_initiate_auth")
        return _auth_result()

    cognito.admin_set_user_password.side_effect = _set_password
    cognito.admin_initiate_auth.side_effect = _initiate_auth

    mint_confirmed_student_tokens(cfg=_POOL, email=_EMAIL, password=_PASSWORD)

    cognito.admin_set_user_password.assert_called_once()
    password_kwargs = cognito.admin_set_user_password.call_args.kwargs
    assert password_kwargs["Username"] == _EMAIL
    assert password_kwargs["Password"] == _PASSWORD
    assert password_kwargs["Permanent"] is True
    assert password_kwargs["UserPoolId"] == _POOL.user_pool_id

    cognito.admin_initiate_auth.assert_called_once()
    auth_kwargs = cognito.admin_initiate_auth.call_args.kwargs
    assert auth_kwargs["AuthFlow"] == "ADMIN_USER_PASSWORD_AUTH"
    assert auth_kwargs["UserPoolId"] == _POOL.user_pool_id
    assert auth_kwargs["ClientId"] == _POOL.client_id
    assert auth_kwargs["AuthParameters"]["USERNAME"] == _EMAIL
    assert auth_kwargs["AuthParameters"]["PASSWORD"] == _PASSWORD
    assert call_order == ["admin_set_user_password", "admin_initiate_auth"]


def test_mint_confirmed_student_tokens_does_not_call_sign_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cognito = _mock_cognito(monkeypatch)

    mint_confirmed_student_tokens(cfg=_POOL, email=_EMAIL, password=_PASSWORD)

    cognito.sign_up.assert_not_called()


def test_mint_confirmed_student_tokens_does_not_log_password_or_jwt(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _mock_cognito(monkeypatch)
    caplog.set_level(logging.DEBUG)

    mint_confirmed_student_tokens(cfg=_POOL, email=_EMAIL, password=_PASSWORD)

    captured = capsys.readouterr()
    combined = caplog.text + captured.out + captured.err
    assert _PASSWORD not in combined
    assert _ID_TOKEN not in combined
    assert _ACCESS_TOKEN not in combined
    assert _REFRESH_TOKEN not in combined


def test_mint_confirmed_student_tokens_fails_closed_on_admin_create_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cognito = _mock_cognito(monkeypatch)
    cognito.admin_create_user.side_effect = ClientError(
        {
            "Error": {
                "Code": "UsernameExistsException",
                "Message": "User account already exists",
            }
        },
        "AdminCreateUser",
    )

    with pytest.raises(pytest.fail.Exception) as excinfo:
        mint_confirmed_student_tokens(cfg=_POOL, email=_EMAIL, password=_PASSWORD)

    failure_text = str(excinfo.value)
    assert _PASSWORD not in failure_text
    cognito.admin_set_user_password.assert_not_called()
    cognito.admin_initiate_auth.assert_not_called()
    cognito.sign_up.assert_not_called()
    cognito.admin_delete_user.assert_not_called()


def test_mint_confirmed_student_tokens_deletes_user_when_password_set_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cognito = _mock_cognito(monkeypatch)
    cognito.admin_set_user_password.side_effect = ClientError(
        {
            "Error": {
                "Code": "InvalidPasswordException",
                "Message": "Password did not conform with policy",
            }
        },
        "AdminSetUserPassword",
    )

    with pytest.raises(pytest.fail.Exception) as excinfo:
        mint_confirmed_student_tokens(cfg=_POOL, email=_EMAIL, password=_PASSWORD)

    failure_text = str(excinfo.value)
    assert _PASSWORD not in failure_text
    cognito.admin_delete_user.assert_called_once_with(
        UserPoolId=_POOL.user_pool_id,
        Username=_EMAIL,
    )
    cognito.admin_initiate_auth.assert_not_called()
    cognito.sign_up.assert_not_called()


def test_mint_confirmed_student_tokens_deletes_user_when_id_token_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cognito = _mock_cognito(monkeypatch)
    cognito.admin_initiate_auth.return_value = {"AuthenticationResult": {}}

    with pytest.raises(pytest.fail.Exception):
        mint_confirmed_student_tokens(cfg=_POOL, email=_EMAIL, password=_PASSWORD)

    cognito.admin_delete_user.assert_called_once_with(
        UserPoolId=_POOL.user_pool_id,
        Username=_EMAIL,
    )
