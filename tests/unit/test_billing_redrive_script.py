"""Contract tests for scripts/billing-redrive.sh (operator one-off DLQ redrive).

The script is thin: resolve queue names, print depths, and only move messages
with ``--confirm``. These tests drive it end to end with a stub ``aws`` on PATH
so no AWS call ever leaves the machine.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
_SCRIPT = _REPO / "scripts" / "billing-redrive.sh"


def _bash_executable() -> str:
    for candidate in (
        Path(r"C:\Program Files\Git\bin\bash.exe"),
        Path(r"C:\Program Files (x86)\Git\bin\bash.exe"),
    ):
        if candidate.is_file():
            return str(candidate)
    found = shutil.which("bash")
    assert found, "bash not found for script tests (install Git Bash or WSL)"
    return found


_STUB_AWS = """#!/usr/bin/env bash
# Stub aws CLI: logs every invocation, then answers the calls the script makes.
echo "$*" >> "$STUB_AWS_LOG"
case "$1 $2" in
"sqs get-queue-url")
  # --queue-name NAME -> a deterministic URL
  name=""
  while [[ $# -gt 0 ]]; do
    if [[ "$1" == "--queue-name" ]]; then name="$2"; shift 2; continue; fi
    shift
  done
  echo "https://sqs.eu-west-1.amazonaws.com/111122223333/${name}"
  ;;
"sqs get-queue-attributes")
  # AttributeNames/--attribute-names selects what a real call returns.
  attrs="$*"
  if [[ "$attrs" == *QueueArn* ]]; then
    url=""
    while [[ $# -gt 0 ]]; do
      if [[ "$1" == "--queue-url" ]]; then url="$2"; shift 2; continue; fi
      shift
    done
    echo "arn:aws:sqs:eu-west-1:111122223333:${url##*/}"
    exit 0
  fi
  echo "${STUB_AWS_VISIBLE:-3}"
  ;;
"sqs start-message-move-task")
  if [[ "${STUB_AWS_START_FAILS:-}" == "1" ]]; then
    echo "An error occurred (UnsupportedOperation) when calling the StartMessageMoveTask operation: Unsupported operation." >&2
    exit 254
  fi
  echo "task-handle-stub"
  ;;
esac
exit 0
"""


@pytest.fixture
def stub_aws(tmp_path: Path) -> dict[str, str]:
    """PATH entry containing a fake ``aws`` plus the log it appends to."""
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    stub = stub_dir / "aws"
    stub.write_text(_STUB_AWS, encoding="utf-8", newline="\n")
    os.chmod(stub, 0o755)
    log = tmp_path / "aws-calls.log"
    log.write_text("", encoding="utf-8")
    env = dict(os.environ)
    env["PATH"] = str(stub_dir) + os.pathsep + env["PATH"]
    env["STUB_AWS_LOG"] = str(log)
    env.pop("AWS_PROFILE", None)
    return env


def _run(args: list[str], env: dict[str, str], **extra_env: str) -> subprocess.CompletedProcess[str]:
    assert _SCRIPT.is_file(), f"missing script (implement in Green slice): {_SCRIPT}"
    run_env = dict(env)
    run_env.update(extra_env)
    return subprocess.run(
        [_bash_executable(), str(_SCRIPT), *args],
        cwd=str(_REPO),
        env=run_env,
        capture_output=True,
        text=True,
    )


def _calls(env: dict[str, str]) -> list[str]:
    return Path(env["STUB_AWS_LOG"]).read_text(encoding="utf-8").splitlines()


def test_script_passes_bash_syntax_check() -> None:
    assert _SCRIPT.is_file(), f"missing script (implement in Green slice): {_SCRIPT}"
    subprocess.run([_bash_executable(), "-n", str(_SCRIPT)], check=True, cwd=str(_REPO))


def test_script_defaults_to_dry_run_and_moves_nothing(stub_aws: dict[str, str]) -> None:
    result = _run(["--env", "dev"], stub_aws)

    assert result.returncode == 0, result.stderr
    assert "dry-run" in result.stdout.lower()
    calls = _calls(stub_aws)
    assert any("get-queue-attributes" in call for call in calls), calls
    assert not any("start-message-move-task" in call for call in calls), calls


def test_script_requires_confirm_before_acting(stub_aws: dict[str, str]) -> None:
    """No flag combination other than --confirm may start a move task."""
    for args in (["--env", "dev"], ["--env", "dev", "--dry-run"]):
        result = _run(args, stub_aws)
        assert result.returncode == 0, result.stderr
        assert not any("start-message-move-task" in call for call in _calls(stub_aws))


def test_script_reports_depths_before_and_after(stub_aws: dict[str, str]) -> None:
    result = _run(["--env", "dev", "--confirm"], stub_aws)

    assert result.returncode == 0, result.stderr
    out = result.stdout
    assert "before" in out.lower()
    assert "after" in out.lower()
    # Both queues are inspected, in both phases.
    assert out.count("StreamMyCourse-BillingFulfillment-DLQ-dev") >= 2
    assert out.count("StreamMyCourse-BillingFulfillment-dev") >= 2


def test_script_moves_dlq_messages_to_the_fulfillment_queue(stub_aws: dict[str, str]) -> None:
    result = _run(["--env", "dev", "--confirm"], stub_aws)

    assert result.returncode == 0, result.stderr
    moves = [call for call in _calls(stub_aws) if "start-message-move-task" in call]
    assert len(moves) == 1, moves
    assert "StreamMyCourse-BillingFulfillment-DLQ-dev" in moves[0]
    assert "StreamMyCourse-BillingFulfillment-dev" in moves[0]
    assert "--region eu-west-1" in moves[0]


def test_script_reports_empty_dlq_without_starting_a_move(stub_aws: dict[str, str]) -> None:
    result = _run(["--env", "dev", "--confirm"], stub_aws, STUB_AWS_VISIBLE="0")

    assert result.returncode == 0, result.stderr
    assert "empty" in result.stdout.lower()
    assert not any("start-message-move-task" in call for call in _calls(stub_aws))


def test_script_treats_already_running_as_success(stub_aws: dict[str, str]) -> None:
    result = _run(["--env", "dev", "--confirm"], stub_aws, STUB_AWS_START_FAILS="1")

    assert result.returncode == 0, result.stderr
    assert "already" in (result.stdout + result.stderr).lower()


def test_script_rejects_unknown_environment(stub_aws: dict[str, str]) -> None:
    result = _run(["--env", "staging", "--confirm"], stub_aws)

    assert result.returncode != 0
    assert "prod" in result.stderr and "dev" in result.stderr
