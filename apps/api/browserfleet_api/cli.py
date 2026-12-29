"""Local administration commands for the BrowserFleet API."""

import argparse
import re
import sys
from collections.abc import Callable
from uuid import UUID

from sqlalchemy import select

from browserfleet_api.api_keys.cli import (
    add_api_key_commands,
    add_scope_choice,
    chosen_scopes,
)
from browserfleet_api.api_keys.service import create_key
from browserfleet_api.artifacts.cli import add_artifact_commands
from browserfleet_api.audit.actions import Action
from browserfleet_api.audit.cli import add_audit_commands
from browserfleet_api.audit.log import cli_actor, record
from browserfleet_api.db.config import get_database_url
from browserfleet_api.db.models import Tenant
from browserfleet_api.db.session import create_engine, create_session_factory
from browserfleet_api.login.cli import add_login_commands
from browserfleet_api.scopes import SCOPES
from browserfleet_api.sessions.cli import add_session_commands
from browserfleet_api.tenants_cli import add_tenant_commands
from browserfleet_api.workers.credentials_cli import add_worker_credential_commands
from browserfleet_api.workers.pools import MAX_CONCURRENCY, find_pool
from browserfleet_api.workers.pools_cli import add_pool_commands, pool_name, region
from browserfleet_api.workers.provisioning import (
    WORKER_ENVIRONMENTS,
    WORKER_PLATFORMS,
    check_compatible,
    create_worker,
)
from browserfleet_api.workflow_checksums_cli import add_workflow_checksum_commands
from browserfleet_api.workflow_result_access_cli import (
    add_workflow_result_access_commands,
)

_BOOTSTRAP_SCOPES = ("workflow:read", "workflow:write")
_AVAILABLE_SCOPES = SCOPES
_SLUG_PATTERN = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*\Z")


def _text_argument(max_length: int) -> Callable[[str], str]:
    def parse(value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise argparse.ArgumentTypeError("must not be empty")
        if len(normalized) > max_length:
            raise argparse.ArgumentTypeError(f"must be at most {max_length} characters")
        return normalized

    return parse


def _tenant_slug(value: str) -> str:
    slug = _text_argument(100)(value)
    if not _SLUG_PATTERN.fullmatch(slug):
        raise argparse.ArgumentTypeError(
            "must use lowercase letters, numbers, and single hyphens"
        )
    return slug


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="browserfleet-api")
    commands = parser.add_subparsers(dest="command", required=True)
    bootstrap = commands.add_parser(
        "bootstrap-tenant",
        help="create or reuse a tenant and issue a one-time client API key",
    )
    bootstrap.add_argument("--tenant-name", required=True, type=_text_argument(160))
    bootstrap.add_argument("--tenant-slug", required=True, type=_tenant_slug)
    bootstrap.add_argument(
        "--key-name", default="local-bootstrap", type=_text_argument(120)
    )
    add_scope_choice(
        bootstrap,
        required=False,
        scope_help=(
            "scope to grant (repeat for multiple scopes; "
            "defaults to workflow read/write)"
        ),
    )
    provision_worker = commands.add_parser(
        "provision-worker",
        help="create a worker identity and issue a one-time worker credential",
    )
    provision_worker.add_argument("--tenant-slug", required=True, type=_tenant_slug)
    provision_worker.add_argument(
        "--worker-name", required=True, type=_text_argument(120)
    )
    provision_worker.add_argument(
        "--platform", required=True, choices=WORKER_PLATFORMS
    )
    provision_worker.add_argument(
        "--environment", required=True, choices=WORKER_ENVIRONMENTS
    )
    provision_worker.add_argument("--hostname", type=_text_argument(255))
    provision_worker.add_argument(
        "--max-concurrency", required=True, type=_positive_int
    )
    provision_worker.add_argument(
        "--pool", type=pool_name, help="name of an existing worker pool"
    )
    provision_worker.add_argument("--region", type=region)
    add_pool_commands(
        commands, tenant_slug=_tenant_slug, positive_int=_positive_int
    )
    add_workflow_checksum_commands(commands, tenant_slug=_tenant_slug)
    add_workflow_result_access_commands(commands, tenant_slug=_tenant_slug)
    add_artifact_commands(commands, tenant_slug=_tenant_slug)
    add_audit_commands(commands, tenant_slug=_tenant_slug)
    add_api_key_commands(commands, tenant_slug=_tenant_slug)
    add_worker_credential_commands(commands, tenant_slug=_tenant_slug)
    add_tenant_commands(commands, tenant_slug=_tenant_slug)
    add_login_commands(commands, tenant_slug=_tenant_slug)
    add_session_commands(commands)
    tenant_limit = commands.add_parser(
        "set-tenant-limit",
        help="limit how many of a tenant's jobs may be on workers at once",
    )
    tenant_limit.add_argument("--tenant-slug", required=True, type=_tenant_slug)
    choice = tenant_limit.add_mutually_exclusive_group(required=True)
    choice.add_argument(
        "--max-concurrent-jobs",
        type=_positive_int32,
        help="jobs already running are never stopped, even above the new limit",
    )
    choice.add_argument("--unlimited", action="store_true", help="remove the limit")
    return parser


def _provision_tenant_key(
    *,
    tenant_name: str,
    tenant_slug: str,
    key_name: str,
    scopes: list[str] | None = None,
) -> tuple[UUID, str]:
    """Create or reuse an active tenant and issue one secret API key."""
    granted_scopes = _select_scopes(scopes)
    actor = cli_actor()
    engine = create_engine(get_database_url())
    session_factory = create_session_factory(engine)
    try:
        with session_factory.begin() as session:
            tenant = session.scalar(select(Tenant).where(Tenant.slug == tenant_slug))
            is_new = tenant is None
            if tenant is None:
                tenant = Tenant(name=tenant_name, slug=tenant_slug)
                session.add(tenant)
                session.flush()
            elif tenant.status != "active":
                raise ValueError(
                    f"Tenant '{tenant_slug}' exists but is not active; "
                    "refusing to issue a key"
                )

            if is_new:
                record(
                    session,
                    actor,
                    tenant_id=tenant.id,
                    action=Action.TENANT_CREATED,
                    target_id=tenant.id,
                )
            issued = create_key(
                session,
                actor,
                tenant_id=tenant.id,
                name=key_name,
                scopes=granted_scopes,
                expires_at=None,
            )
            tenant_id = tenant.id
    finally:
        engine.dispose()

    # Return the secret only after the transaction committed successfully.
    return tenant_id, issued.secret


def _select_scopes(scopes: list[str] | None) -> list[str]:
    if scopes is None:
        return list(_BOOTSTRAP_SCOPES)
    if len(scopes) != len(set(scopes)):
        raise ValueError("scope values must not be repeated")
    if any(scope not in _AVAILABLE_SCOPES for scope in scopes):
        raise ValueError("one or more scope values are not supported")
    return list(scopes)


def _positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("must be an integer") from error
    if number <= 0:
        raise argparse.ArgumentTypeError("must be greater than zero")
    if number > MAX_CONCURRENCY:
        raise argparse.ArgumentTypeError(f"must be at most {MAX_CONCURRENCY}")
    return number


def _positive_int32(value: str) -> int:
    """What a PostgreSQL ``integer`` column can hold."""
    number = _positive_int(value)
    if number > 2_147_483_647:
        raise argparse.ArgumentTypeError("must be at most 2147483647")
    return number


def _set_tenant_limit(*, tenant_slug: str, limit: int | None) -> int | None:
    """Set or clear (``None``) the tenant's limit; returns the one it replaced."""
    engine = create_engine(get_database_url())
    session_factory = create_session_factory(engine)
    try:
        with session_factory.begin() as session:
            # NO KEY UPDATE: a plain FOR UPDATE would wait for, and hold up, every
            # insert that names the tenant.
            tenant = session.scalar(
                select(Tenant)
                .where(Tenant.slug == tenant_slug)
                .with_for_update(key_share=True)
            )
            if tenant is None:
                raise ValueError(f"Tenant '{tenant_slug}' does not exist")
            previous = tenant.max_concurrent_jobs
            tenant.max_concurrent_jobs = limit
            if previous != limit:
                record(
                    session,
                    cli_actor(),
                    tenant_id=tenant.id,
                    action=Action.TENANT_JOB_LIMIT_CHANGED,
                    target_id=tenant.id,
                    old_limit=previous,
                    new_limit=limit,
                )
    finally:
        engine.dispose()
    return previous


def _limit_text(limit: int | None) -> str:
    return "unlimited" if limit is None else str(limit)


def _provision_worker(
    *,
    tenant_slug: str,
    worker_name: str,
    platform: str,
    environment: str,
    hostname: str | None,
    max_concurrency: int,
    pool: str | None = None,
    region: str | None = None,
) -> tuple[UUID, UUID, str]:
    """Create an offline worker and return its one-time machine credential."""
    check_compatible(platform, environment)
    engine = create_engine(get_database_url())
    session_factory = create_session_factory(engine)
    try:
        with session_factory.begin() as session:
            tenant = session.scalar(select(Tenant).where(Tenant.slug == tenant_slug))
            if tenant is None:
                raise ValueError(
                    f"Tenant '{tenant_slug}' does not exist; bootstrap it before provisioning a worker"
                )
            if tenant.status != "active":
                raise ValueError(
                    f"Tenant '{tenant_slug}' exists but is not active; refusing to provision a worker"
                )

            worker, raw_credential = create_worker(
                session,
                tenant_id=tenant.id,
                worker_name=worker_name,
                platform=platform,
                environment=environment,
                hostname=hostname,
                max_concurrency=max_concurrency,
                pool_id=(
                    None
                    if pool is None
                    else find_pool(session, tenant_id=tenant.id, name=pool).id
                ),
                region=region,
            )
            record(
                session,
                cli_actor(),
                tenant_id=tenant.id,
                action=Action.WORKER_REGISTERED,
                target_id=worker.id,
                platform=platform,
                environment=environment,
                max_concurrency=max_concurrency,
                pool_id=worker.pool_id,
            )
            tenant_id = tenant.id
            worker_id = worker.id
    finally:
        engine.dispose()

    # Return the machine secret only after its transaction commits.
    return tenant_id, worker_id, raw_credential


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "bootstrap-tenant":
        try:
            tenant_id, raw_key = _provision_tenant_key(
                tenant_name=args.tenant_name,
                tenant_slug=args.tenant_slug,
                key_name=args.key_name,
                scopes=chosen_scopes(args),
            )
        except ValueError as error:
            print(f"error: {error}", file=sys.stderr)
            return 1

        print(f"Tenant ID: {tenant_id}")
        print("API key (shown once; store it securely):")
        print(raw_key)
        return 0

    if args.command == "provision-worker":
        try:
            tenant_id, worker_id, raw_credential = _provision_worker(
                tenant_slug=args.tenant_slug,
                worker_name=args.worker_name,
                platform=args.platform,
                environment=args.environment,
                hostname=args.hostname,
                max_concurrency=args.max_concurrency,
                pool=args.pool,
                region=args.region,
            )
        except ValueError as error:
            print(f"error: {error}", file=sys.stderr)
            return 1

        print(f"Tenant ID: {tenant_id}")
        print(f"Worker ID: {worker_id}")
        print("Worker credential (shown once; store it securely):")
        print(raw_credential)
        return 0

    if hasattr(args, "run"):
        try:
            print(args.run(args))
        except ValueError as error:
            print(f"error: {error}", file=sys.stderr)
            return 1
        return 0

    if args.command == "set-tenant-limit":
        try:
            previous = _set_tenant_limit(
                tenant_slug=args.tenant_slug, limit=args.max_concurrent_jobs
            )
        except ValueError as error:
            print(f"error: {error}", file=sys.stderr)
            return 1

        print(
            f"Tenant '{args.tenant_slug}' jobs at once: "
            f"{_limit_text(previous)} -> {_limit_text(args.max_concurrent_jobs)}"
        )
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
