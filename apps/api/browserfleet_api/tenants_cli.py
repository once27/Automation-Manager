"""Admin CLI commands that suspend and resume a tenant."""

import argparse
from collections.abc import Callable, Generator
from contextlib import contextmanager
from uuid import UUID

import psycopg
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from browserfleet_api.api_keys.cli import tenant_transaction
from browserfleet_api.audit.log import cli_actor
from browserfleet_api.tenants import resume_tenant, suspend_tenant


def add_tenant_commands(
    commands: "argparse._SubParsersAction[argparse.ArgumentParser]",  # pyright: ignore[reportPrivateUsage]
    *,
    tenant_slug: Callable[[str], str],
) -> None:
    """Add the commands; each sets ``run``, which returns the lines to print."""
    suspend = commands.add_parser(
        "suspend-tenant",
        help=(
            "refuse a tenant's API keys, workers and people and stop its running jobs; "
            "waiting jobs are kept"
        ),
    )
    suspend.add_argument("--tenant-slug", required=True, type=tenant_slug)
    suspend.set_defaults(run=_suspend_tenant)

    resume = commands.add_parser(
        "resume-tenant",
        help="make a suspended tenant active again; its waiting jobs will run",
    )
    resume.add_argument("--tenant-slug", required=True, type=tenant_slug)
    resume.set_defaults(run=_resume_tenant)


@contextmanager
def _transaction(tenant_slug: str) -> Generator[tuple[Session, UUID]]:
    try:
        with tenant_transaction(tenant_slug, active_only=False) as found:
            yield found
    except OperationalError as error:
        if not isinstance(error.orig, psycopg.errors.LockNotAvailable):
            raise
        raise ValueError(
            f"another command is changing tenant '{tenant_slug}', so nothing was "
            "changed; try again"
        ) from None


def _suspend_tenant(args: argparse.Namespace) -> str:
    with _transaction(args.tenant_slug) as (session, tenant_id):
        done = suspend_tenant(session, cli_actor(), tenant_id=tenant_id)
    state = "suspended" if done.changed else "was already suspended"
    return (
        f"Tenant '{args.tenant_slug}' {state}. Its API keys and worker credentials are "
        "refused.\n"
        f"Worker connections being closed: {done.open_connections}. This takes seconds "
        "if the publisher and RabbitMQ run; otherwise each one ends at the worker's "
        "next heartbeat.\n"
        f"Sessions ended: {done.ended_sessions}. People log in again after the "
        "resume.\n"
        f"Running jobs: {done.running_jobs}. Each ends when its lease runs out (60 "
        "seconds by default): as WORKER_LOST, or as CANCELLED if a cancel was already "
        "asked for. One that is safe to repeat may be retried after the resume.\n"
        "Not every browser is told to stop: not if the publisher or RabbitMQ is down, "
        "and not on a worker that is disconnected or just connecting, or that does not "
        "support job.cancel. Such a browser goes on until its job ends or reaches its "
        "time limit. To stop it now, stop that worker's process.\n"
        f"Waiting jobs: {done.waiting_jobs}. They are kept and run after the resume, "
        "unless their deadline passes.\n"
        "Artifact links that were already given out work until they expire."
    )


def _resume_tenant(args: argparse.Namespace) -> str:
    with _transaction(args.tenant_slug) as (session, tenant_id):
        done = resume_tenant(session, cli_actor(), tenant_id=tenant_id)
    if not done.changed:
        return f"Tenant '{args.tenant_slug}' is already active"
    return (
        f"Tenant '{args.tenant_slug}' resumed. Every API key and worker credential that "
        "is not revoked or expired works again.\n"
        f"Sessions ended: {done.ended_sessions}. People log in again.\n"
        f"Waiting jobs: {done.waiting_jobs}. They run as soon as a worker is online.\n"
        "Workers that stopped when they were refused must be started again."
    )
