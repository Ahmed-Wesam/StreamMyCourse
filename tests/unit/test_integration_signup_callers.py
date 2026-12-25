"""Public sign_up stays only in the RS-6 native signup integration file."""

from __future__ import annotations

from pathlib import Path

_INTEGRATION_DIR = Path(__file__).resolve().parents[1] / "integration"
_NON_SIGNUP_FILES = (
    "test_certificates.py",
    "test_users_me_preferences.py",
    "test_research_team.py",
    "test_integrity_cascades.py",
)
_NATIVE_SIGNUP_FILE = "test_native_signup_profile.py"


def _read(name: str) -> str:
    return (_INTEGRATION_DIR / name).read_text(encoding="utf-8")


def test_non_signup_files_import_admin_helper_not_native_signup() -> None:
    for name in _NON_SIGNUP_FILES:
        text = _read(name)
        assert "mint_confirmed_student_tokens" in text, (
            f"{name} must import mint_confirmed_student_tokens"
        )
        assert "mint_native_signup_tokens" not in text, (
            f"{name} must not import or call mint_native_signup_tokens"
        )


def test_only_native_signup_profile_imports_mint_native_signup_tokens() -> None:
    importers: list[str] = []
    for path in sorted(_INTEGRATION_DIR.glob("test_*.py")):
        text = path.read_text(encoding="utf-8")
        if "mint_native_signup_tokens" in text:
            importers.append(path.name)
    assert importers == [_NATIVE_SIGNUP_FILE]
    native_text = _read(_NATIVE_SIGNUP_FILE)
    assert "mint_native_signup_tokens" in native_text
