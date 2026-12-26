from __future__ import annotations

import ast
import glob
import os
import sys
from dataclasses import dataclass
from typing import List, Set, Tuple


ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
LAMBDA_GLOB = os.path.join(ROOT, "infrastructure", "lambda", "catalog", "**", "*.py")
COGNITO_SYNC_GLOB = os.path.join(
    ROOT, "infrastructure", "lambda", "cognito_user_profile_sync", "**", "*.py"
)
BILLING_EDGE_GLOB = os.path.join(ROOT, "infrastructure", "lambda", "billing_edge", "**", "*.py")
VIDEO_PROVIDER_EDGE_GLOB = os.path.join(
    ROOT, "infrastructure", "lambda", "video_provider_edge", "**", "*.py"
)
BILLING_FULFILLMENT_GLOB = os.path.join(
    ROOT, "infrastructure", "lambda", "billing_fulfillment", "**", "*.py"
)
BILLING_REDRIVE_GLOB = os.path.join(
    ROOT, "infrastructure", "lambda", "billing_redrive", "**", "*.py"
)
TRANSACTIONAL_MAIL_GLOB = os.path.join(
    ROOT, "infrastructure", "lambda", "transactional_mail", "**", "*.py"
)

# Outbound HTTP (stdlib) — billing_edge: only the provider adapter may import these.
_HTTP_CLIENT_ROOTS = frozenset({"urllib", "http", "httplib"})


def _p(*parts: str) -> str:
    return os.path.normpath(os.path.join(ROOT, *parts)).replace("\\", "/")


_CATALOG_BOTO3_ALLOWED = frozenset(
    {
        _p("infrastructure/lambda/catalog/bootstrap.py"),
        _p("infrastructure/lambda/catalog/services/course_management/storage.py"),
        _p("infrastructure/lambda/catalog/services/course_management/image_storage.py"),
        _p("infrastructure/lambda/catalog/services/course_management/s3_common.py"),
        _p("infrastructure/lambda/catalog/services/assignments/storage.py"),
        _p("infrastructure/lambda/catalog/services/common/sqs_client.py"),
        _p("infrastructure/lambda/cognito_user_profile_sync/repo.py"),
    }
)

_AURORA_DSQL_ALLOWED = frozenset(
    {
        _p("infrastructure/lambda/catalog/dsql_connect.py"),
    }
)

_CATALOG_PSYCOPG2_ALLOWED = frozenset(
    {
        _p("infrastructure/lambda/catalog/bootstrap.py"),
        _p("infrastructure/lambda/catalog/services/course_management/rds_repo.py"),
        _p("infrastructure/lambda/catalog/services/auth/rds_repo.py"),
        _p("infrastructure/lambda/catalog/services/progress/rds_repo.py"),
        _p("infrastructure/lambda/catalog/services/lesson_notes/rds_repo.py"),
        _p("infrastructure/lambda/catalog/services/assignments/rds_repo.py"),
        _p("infrastructure/lambda/catalog/services/certificates/rds_repo.py"),
        _p("infrastructure/lambda/catalog/services/research_team/rds_repo.py"),
        _p("infrastructure/lambda/catalog/services/question_banks/rds_repo.py"),
        _p("infrastructure/lambda/catalog/services/purchases/repo.py"),
        _p("infrastructure/lambda/catalog/services/rate_limit/rds_repo.py"),
        _p("infrastructure/lambda/cognito_user_profile_sync/repo.py"),
    }
)

# WS2 billing_edge: boto3 only for Secrets Manager credential load.
_BILLING_EDGE_BOTO3_ALLOWED = frozenset(
    {
        _p("infrastructure/lambda/billing_edge/bank_al_etihad_secrets.py"),
        _p("infrastructure/lambda/billing_edge/catalog_invoke.py"),
        _p("infrastructure/lambda/billing_edge/billing_sqs/enqueue.py"),
    }
)

_BILLING_FULFILLMENT_BOTO3_ALLOWED = frozenset(
    {
        _p("infrastructure/lambda/billing_fulfillment/fulfillment_repo.py"),
        _p("infrastructure/lambda/billing_fulfillment/sqs_scheduled_poll.py"),
        # Lambda adapter: publishes the UnsettleableEvent metric for terminal/alert records.
        _p("infrastructure/lambda/billing_fulfillment/worker.py"),
    }
)

_BILLING_FULFILLMENT_PSYCOPG2_ALLOWED = frozenset(
    {
        _p("infrastructure/lambda/billing_fulfillment/fulfillment_repo.py"),
    }
)

# Slice 3 DLQ redrive: boto3 only in the SQS adapter; the handler stays SDK-free.
_BILLING_REDRIVE_BOTO3_ALLOWED = frozenset(
    {
        _p("infrastructure/lambda/billing_redrive/queue_mover.py"),
    }
)

_BILLING_EDGE_HTTP_ALLOWED = frozenset(
    {
        _p("infrastructure/lambda/billing_edge/providers/bank_al_etihad_adapter.py"),
    }
)

_VIDEO_PROVIDER_EDGE_BOTO3_ALLOWED = frozenset(
    {
        _p("infrastructure/lambda/video_provider_edge/video_catalog_invoke.py"),
    }
)

_VIDEO_PROVIDER_EDGE_HTTP_ALLOWED = frozenset(
    {
        _p("infrastructure/lambda/video_provider_edge/kinescope_http.py"),
    }
)

_CATALOG_SMTP_ALLOWED = frozenset()

_TRANSACTIONAL_MAIL_BOTO3_ALLOWED = frozenset(
    {
        _p("infrastructure/lambda/transactional_mail/smtp_config.py"),
        _p("infrastructure/lambda/transactional_mail/sqs_scheduled_poll.py"),
    }
)

_TRANSACTIONAL_MAIL_SMTP_ALLOWED = frozenset(
    {
        _p("infrastructure/lambda/transactional_mail/mail.py"),
    }
)


@dataclass(frozen=True)
class Violation:
    path: str
    message: str


def _norm_path(path: str) -> str:
    return os.path.normpath(path).replace("\\", "/")


def _module_path_from_file(path: str) -> str:
    rel = _norm_path(os.path.relpath(path, ROOT))
    return rel


def _lambda_package(rel: str) -> str:
    if rel.startswith("infrastructure/lambda/catalog/"):
        return "catalog"
    if rel.startswith("infrastructure/lambda/cognito_user_profile_sync/"):
        return "cognito_sync"
    if rel.startswith("infrastructure/lambda/billing_edge/"):
        return "billing_edge"
    if rel.startswith("infrastructure/lambda/billing_fulfillment/"):
        return "billing_fulfillment"
    if rel.startswith("infrastructure/lambda/billing_redrive/"):
        return "billing_redrive"
    if rel.startswith("infrastructure/lambda/video_provider_edge/"):
        return "video_provider_edge"
    if rel.startswith("infrastructure/lambda/transactional_mail/"):
        return "transactional_mail"
    return "unknown"


def _collect_imports(tree: ast.AST) -> Tuple[Set[str], Set[str]]:
    """
    Returns:
      - absolute module names from `import x`
      - absolute module names from `from x import y` (x only)
    """
    imports: Set[str] = set()
    from_imports: Set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.level and node.level > 0:
                if node.module:
                    from_imports.add(node.module.split(".")[0])
            elif node.module:
                from_imports.add(node.module.split(".")[0])
    return imports, from_imports


def _all_roots(imports: Set[str], from_imports: Set[str]) -> Set[str]:
    return set(imports) | set(from_imports)


def _is_under(rel: str, prefix: str) -> bool:
    return rel.replace("\\", "/").startswith(prefix.rstrip("/") + "/")


def _check_boto3(rel: str, norm: str, roots: Set[str], allowed: frozenset[str], label: str) -> List[Violation]:
    if "boto3" not in roots or norm in allowed:
        return []
    return [
        Violation(
            rel,
            f"boto3 may only be imported in {label} allowlisted files",
        )
    ]


def _check_psycopg2(rel: str, norm: str, roots: Set[str], allowed: frozenset[str], label: str) -> List[Violation]:
    if "psycopg2" not in roots or norm in allowed:
        return []
    return [
        Violation(
            rel,
            f"psycopg2 may only be imported in {label} allowlisted files",
        )
    ]


def _check_aurora_dsql(
    rel: str, norm: str, roots: Set[str], allowed: frozenset[str], label: str
) -> List[Violation]:
    if "aurora_dsql_psycopg2" not in roots or norm in allowed:
        return []
    return [
        Violation(
            rel,
            f"aurora_dsql_psycopg2 may only be imported in {label} allowlisted files",
        )
    ]


def _check_billing_edge_http(rel: str, norm: str, roots: Set[str]) -> List[Violation]:
    bad = sorted(_HTTP_CLIENT_ROOTS & roots)
    if not bad or norm in _BILLING_EDGE_HTTP_ALLOWED:
        return []
    return [
        Violation(
            rel,
            f"HTTP client imports ({', '.join(bad)}) only allowed in providers/bank_al_etihad_adapter.py",
        )
    ]


def _check_smtplib(
    rel: str, norm: str, roots: Set[str], allowed: frozenset[str], label: str
) -> List[Violation]:
    if "smtplib" not in roots or norm in allowed:
        return []
    return [
        Violation(
            rel,
            f"smtplib may only be imported in {label} allowlisted files",
        )
    ]


def _check_catalog_http(rel: str, norm: str, roots: Set[str]) -> List[Violation]:
    bad = sorted(_HTTP_CLIENT_ROOTS & roots)
    if not bad:
        return []
    return [
        Violation(
            rel,
            f"HTTP client imports ({', '.join(bad)}) not allowed in catalog Lambda",
        )
    ]


def _check_video_provider_edge_http(rel: str, norm: str, roots: Set[str]) -> List[Violation]:
    bad = sorted(_HTTP_CLIENT_ROOTS & roots)
    if not bad or norm in _VIDEO_PROVIDER_EDGE_HTTP_ALLOWED:
        return []
    return [
        Violation(
            rel,
            f"HTTP client imports ({', '.join(bad)}) only allowed in kinescope_http.py",
        )
    ]


def check_file(path: str) -> List[Violation]:
    rel = _module_path_from_file(path)
    norm = _norm_path(path)
    violations: List[Violation] = []
    package = _lambda_package(rel)

    with open(path, "rb") as f:
        src = f.read()
    tree = ast.parse(src, filename=path)
    imports, from_imports = _collect_imports(tree)
    roots = _all_roots(imports, from_imports)

    if package in ("catalog", "cognito_sync"):
        violations.extend(
            _check_boto3(rel, norm, roots, _CATALOG_BOTO3_ALLOWED, "catalog/cognito")
        )
        violations.extend(
            _check_psycopg2(rel, norm, roots, _CATALOG_PSYCOPG2_ALLOWED, "catalog/cognito")
        )
        violations.extend(
            _check_aurora_dsql(rel, norm, roots, _AURORA_DSQL_ALLOWED, "catalog/cognito")
        )
        violations.extend(_check_catalog_http(rel, norm, roots))
        if package == "catalog":
            violations.extend(
                _check_smtplib(rel, norm, roots, _CATALOG_SMTP_ALLOWED, "catalog")
            )
    elif package == "billing_edge":
        violations.extend(
            _check_boto3(rel, norm, roots, _BILLING_EDGE_BOTO3_ALLOWED, "billing_edge")
        )
        violations.extend(
            _check_psycopg2(rel, norm, roots, frozenset(), "billing_edge")
        )
        violations.extend(_check_billing_edge_http(rel, norm, roots))
    elif package == "billing_fulfillment":
        violations.extend(
            _check_boto3(rel, norm, roots, _BILLING_FULFILLMENT_BOTO3_ALLOWED, "billing_fulfillment")
        )
        violations.extend(
            _check_psycopg2(
                rel, norm, roots, _BILLING_FULFILLMENT_PSYCOPG2_ALLOWED, "billing_fulfillment"
            )
        )
        violations.extend(
            _check_aurora_dsql(
                rel, norm, roots, _AURORA_DSQL_ALLOWED, "billing_fulfillment"
            )
        )
    elif package == "billing_redrive":
        violations.extend(
            _check_boto3(rel, norm, roots, _BILLING_REDRIVE_BOTO3_ALLOWED, "billing_redrive")
        )
        violations.extend(
            _check_psycopg2(rel, norm, roots, frozenset(), "billing_redrive")
        )
        violations.extend(_check_catalog_http(rel, norm, roots))
    elif package == "video_provider_edge":
        violations.extend(
            _check_boto3(rel, norm, roots, _VIDEO_PROVIDER_EDGE_BOTO3_ALLOWED, "video_provider_edge")
        )
        violations.extend(
            _check_psycopg2(rel, norm, roots, frozenset(), "video_provider_edge")
        )
        violations.extend(_check_video_provider_edge_http(rel, norm, roots))
    elif package == "transactional_mail":
        violations.extend(
            _check_boto3(rel, norm, roots, _TRANSACTIONAL_MAIL_BOTO3_ALLOWED, "transactional_mail")
        )
        violations.extend(
            _check_smtplib(rel, norm, roots, _TRANSACTIONAL_MAIL_SMTP_ALLOWED, "transactional_mail")
        )

    if package != "catalog":
        return violations

    # --- catalog-only rules below ---

    if _is_under(rel, "infrastructure/lambda/catalog/services/course_management"):
        if "services.auth" in roots:
            violations.append(Violation(rel, "course_management must not import services.auth"))
    if _is_under(rel, "infrastructure/lambda/catalog/services/auth"):
        if "services.course_management" in roots:
            violations.append(Violation(rel, "auth must not import services.course_management"))

    if rel.endswith("/services/course_management/service.py"):
        forbidden = {"services.common.http"}
        bad = sorted(forbidden & roots)
        if bad:
            violations.append(Violation(rel, f"service must not import: {', '.join(bad)}"))

    if rel.endswith("/services/auth/service.py"):
        forbidden = {"services.common.http"}
        bad = sorted(forbidden & roots)
        if bad:
            violations.append(Violation(rel, f"auth service must not import: {', '.join(bad)}"))

    if rel.endswith("/services/course_management/controller.py") and "boto3" in roots:
        violations.append(Violation(rel, "controller must not import boto3"))

    if rel.endswith("/services/auth/controller.py") and "boto3" in roots:
        violations.append(Violation(rel, "auth controller must not import boto3"))

    if rel.endswith("/services/progress/controller.py") and "boto3" in roots:
        violations.append(Violation(rel, "progress controller must not import boto3"))

    if rel.endswith("/services/lesson_notes/controller.py") and "boto3" in roots:
        violations.append(Violation(rel, "lesson_notes controller must not import boto3"))

    if rel.endswith("/services/assignments/controller.py") and "boto3" in roots:
        violations.append(Violation(rel, "assignments controller must not import boto3"))

    if rel.endswith("/services/certificates/controller.py") and "boto3" in roots:
        violations.append(Violation(rel, "certificates controller must not import boto3"))

    if rel.endswith("/services/research_team/controller.py") and "boto3" in roots:
        violations.append(Violation(rel, "research_team controller must not import boto3"))

    is_persistence_adapter = (
        rel.endswith("/services/course_management/storage.py")
        or rel.endswith("/services/course_management/image_storage.py")
        or rel.endswith("/services/course_management/rds_repo.py")
        or rel.endswith("/services/auth/rds_repo.py")
        or rel.endswith("/services/progress/rds_repo.py")
        or rel.endswith("/services/lesson_notes/rds_repo.py")
        or rel.endswith("/services/assignments/rds_repo.py")
        or rel.endswith("/services/assignments/storage.py")
        or rel.endswith("/services/certificates/rds_repo.py")
        or rel.endswith("/services/research_team/rds_repo.py")
    )
    if is_persistence_adapter and "services.common.http" in roots:
        violations.append(Violation(rel, "repo/storage must not import services.common.http"))

    return violations


def main() -> int:
    paths = sorted(
        set(
            glob.glob(LAMBDA_GLOB, recursive=True)
            + glob.glob(COGNITO_SYNC_GLOB, recursive=True)
            +             glob.glob(BILLING_EDGE_GLOB, recursive=True)
            + glob.glob(BILLING_FULFILLMENT_GLOB, recursive=True)
            + glob.glob(BILLING_REDRIVE_GLOB, recursive=True)
            + glob.glob(VIDEO_PROVIDER_EDGE_GLOB, recursive=True)
            + glob.glob(TRANSACTIONAL_MAIL_GLOB, recursive=True)
        )
    )
    all_violations: List[Violation] = []
    for p in paths:
        all_violations.extend(check_file(p))

    if all_violations:
        print("Boundary check FAILED", file=sys.stderr)
        for v in all_violations:
            print(f"- {v.path}: {v.message}", file=sys.stderr)
        return 1

    print(f"Boundary check OK ({len(paths)} files)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
