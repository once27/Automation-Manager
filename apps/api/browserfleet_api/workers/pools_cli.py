"""Admin CLI commands for worker pools and worker regions."""

import argparse
from collections.abc import Callable, Generator
from contextlib import contextmanager
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from browserfleet_api.audit.log import cli_actor
from browserfleet_api.db.config import get_database_url
from browserfleet_api.db.models import Tenant
from browserfleet_api.db.session import create_engine, create_session_factory
from browserfleet_api.workers.pools import (
    MAX_POOL_NAME,
    check_description,
    check_labels,
    check_name,
    check_region,
    create_pool,
    find_pool,
    move_worker,
    set_worker_region,
)


def pool_name(value: str) -> str:
    return _checked(lambda: check_name(value.strip(), MAX_POOL_NAME))


def region(value: str) -> str:
    return _checked(lambda: check_region(value.strip()))


def _description(value: str) -> str:
    return _checked(lambda: check_description(value.strip()))


def _label(value: str) -> tuple[str, str]:
    key, separator, text = value.partition("=")
    if not separator:
        raise argparse.ArgumentTypeError("must be key=value")
    return _checked(lambda: next(iter(check_labels({key: text}).items())))


def _checked[T](check: Callable[[], T]) -> T:
    try:
        return check()
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from error


def add_pool_commands(
    commands: "argparse._SubParsersAction[argparse.ArgumentParser]",  # pyright: ignore[reportPrivateUsage]
    *,
    tenant_slug: Callable[[str], str],
    positive_int: Callable[[str], int],
) -> None:
    """Add the commands; each sets ``run``, which returns the line to print."""
    create = commands.add_parser("create-pool", help="create a worker pool")
    create.add_argument("--tenant-slug", required=True, type=tenant_slug)
    create.add_argument("--name", required=True, type=pool_name)
    create.add_argument("--max-concurrency", required=True, type=positive_int)
    create.add_argument("--description", type=_description)
    create.add_argument(
        "--label",
        dest="labels",
        action="append",
        default=[],
        type=_label,
        metavar="KEY=VALUE",
        help="label of the pool (repeat for several)",
    )
    create.set_defaults(run=_create_pool)

    move = commands.add_parser(
        "set-worker-pool", help="move a worker into a pool or out of one"
    )
    move.add_argument("--tenant-slug", required=True, type=tenant_slug)
    move.add_argument("--worker-id", required=True, type=UUID)
    target = move.add_mutually_exclusive_group(required=True)
    target.add_argument("--pool", type=pool_name, help="name of an existing pool")
    target.add_argument("--no-pool", action="store_true")
    move.set_defaults(run=_set_worker_pool)

    place = commands.add_parser(
        "set-worker-region", help="set or clear the region of a worker"
    )
    place.add_argument("--tenant-slug", required=True, type=tenant_slug)
    place.add_argument("--worker-id", required=True, type=UUID)
    value = place.add_mutually_exclusive_group(required=True)
    value.add_argument("--region", type=region)
    value.add_argument("--clear", action="store_true")
    place.set_defaults(run=_set_worker_region)


@contextmanager
def _tenant_transaction(tenant_slug: str) -> Generator[tuple[Session, UUID]]:
    """One transaction for an active tenant, committed when the block ends."""
    engine = create_engine(get_database_url())
    try:
        with create_session_factory(engine).begin() as session:
            tenant = session.scalar(select(Tenant).where(Tenant.slug == tenant_slug))
            if tenant is None:
                raise ValueError(f"Tenant '{tenant_slug}' does not exist")
            if tenant.status != "active":
                raise ValueError(f"Tenant '{tenant_slug}' is not active")
            yield session, tenant.id
    finally:
        engine.dispose()


def _create_pool(args: argparse.Namespace) -> str:
    labels = dict(args.labels)
    if len(labels) != len(args.labels):
        raise ValueError("label keys must not be repeated")
    with _tenant_transaction(args.tenant_slug) as (session, tenant_id):
        pool = create_pool(
            session,
            cli_actor(),
            tenant_id=tenant_id,
            name=args.name,
            max_concurrency=args.max_concurrency,
            description=args.description,
            labels=check_labels(labels),
        )
    return f"Worker pool ID: {pool.id}"


def _set_worker_pool(args: argparse.Namespace) -> str:
    with _tenant_transaction(args.tenant_slug) as (session, tenant_id):
        pool_id = (
            None
            if args.no_pool
            else find_pool(session, tenant_id=tenant_id, name=args.pool).id
        )
        move_worker(
            session,
            cli_actor(),
            tenant_id=tenant_id,
            worker_id=args.worker_id,
            pool_id=pool_id,
        )
    return f"Worker {args.worker_id} pool: {'none' if args.no_pool else args.pool}"


def _set_worker_region(args: argparse.Namespace) -> str:
    with _tenant_transaction(args.tenant_slug) as (session, tenant_id):
        set_worker_region(
            session,
            cli_actor(),
            tenant_id=tenant_id,
            worker_id=args.worker_id,
            region=args.region,
        )
    return f"Worker {args.worker_id} region: {args.region or 'none'}"
