"""Admin CLI commands for a worker's credentials."""

import argparse
from collections.abc import Callable
from datetime import UTC, datetime
from uuid import UUID

from browserfleet_api.api_keys.cli import (
    add_overlap,
    overlap_seconds,
    tenant_transaction,
    time_text,
)
from browserfleet_api.audit.log import cli_actor
from browserfleet_api.db.models import WorkerCredential
from browserfleet_api.workers.credentials import (
    credential_status,
    list_credentials,
    revoke_all_credentials,
    revoke_credential,
    rotate_credential,
)

_CUT_OFF = (
    "A connection that used it is closed within seconds if the publisher and RabbitMQ "
    "run, and otherwise at the worker's next heartbeat."
)


def add_worker_credential_commands(
    commands: "argparse._SubParsersAction[argparse.ArgumentParser]",  # pyright: ignore[reportPrivateUsage]
    *,
    tenant_slug: Callable[[str], str],
) -> None:
    """Add the commands; each sets ``run``, which returns the lines to print."""

    def add(name: str, help_text: str) -> argparse.ArgumentParser:
        parser = commands.add_parser(name, help=help_text)
        parser.add_argument("--tenant-slug", required=True, type=tenant_slug)
        parser.add_argument("--worker-id", required=True, type=UUID)
        return parser

    show = add(
        "list-worker-credentials",
        "show a worker's credentials, oldest first, without secrets",
    )
    show.set_defaults(run=_list_worker_credentials)

    rotate = add(
        "rotate-worker-credential",
        "issue a new credential for a worker and end the earlier ones",
    )
    add_overlap(rotate, what="earlier credentials")
    rotate.set_defaults(run=_rotate_worker_credential)

    revoke = add("revoke-worker-credential", "end a worker's credential at once")
    which = revoke.add_mutually_exclusive_group(required=True)
    which.add_argument("--credential-id", type=UUID)
    which.add_argument(
        "--all", action="store_true", help="every credential of the worker"
    )
    revoke.set_defaults(run=_revoke_worker_credential)


def _list_worker_credentials(args: argparse.Namespace) -> str:
    # Also of a suspended tenant: what could still be used once it is resumed?
    with tenant_transaction(args.tenant_slug, active_only=False) as (session, tenant):
        found = list_credentials(session, tenant_id=tenant, worker_id=args.worker_id)
    return "\n".join(map(_line, found)) or "no credentials"


def _rotate_worker_credential(args: argparse.Namespace) -> str:
    with tenant_transaction(args.tenant_slug, active_only=True) as (session, tenant):
        issued = rotate_credential(
            session,
            cli_actor(),
            tenant_id=tenant,
            worker_id=args.worker_id,
            overlap_seconds=overlap_seconds(args),
        )
    earlier = (
        f"revoked. {_CUT_OFF}"
        if args.now
        else f"work for at most {args.overlap_hours} more hour(s)"
    )
    # Only now: the transaction has committed.
    return (
        f"Worker credential ID: {issued.credential.id}\n"
        f"Earlier credentials: {earlier}\n"
        "Worker credential (shown once; store it securely):\n"
        f"{issued.secret}"
    )


def _revoke_worker_credential(args: argparse.Namespace) -> str:
    # Also of a suspended tenant, whose credentials work again when it is resumed.
    with tenant_transaction(args.tenant_slug, active_only=False) as (session, tenant):
        if args.all:
            count = revoke_all_credentials(
                session, cli_actor(), tenant_id=tenant, worker_id=args.worker_id
            )
            return (
                f"{count} credential(s) of worker {args.worker_id} revoked. None works "
                f"now; rotate-worker-credential issues a new one. {_CUT_OFF}"
            )
        changed = revoke_credential(
            session,
            cli_actor(),
            tenant_id=tenant,
            worker_id=args.worker_id,
            credential_id=args.credential_id,
        )
        now = datetime.now(UTC)
        left = [
            f"Credential {other.id} ({other.key_prefix}) of this worker still works"
            f"{_until(other)}. After a leak, use --all."
            for other in list_credentials(
                session, tenant_id=tenant, worker_id=args.worker_id
            )
            if credential_status(other, now) == "active"
        ]
    done = f"revoked. {_CUT_OFF}" if changed else "was already revoked"
    return "\n".join([f"Worker credential {args.credential_id} {done}", *left])


def _until(credential: WorkerCredential) -> str:
    if credential.expires_at is None:
        return ""
    return f" until {time_text(credential.expires_at)}"


def _line(credential: WorkerCredential) -> str:
    parts = [
        str(credential.id),
        credential.key_prefix,
        credential_status(credential, datetime.now(UTC)),
        f"created {time_text(credential.created_at)}",
        f"used {time_text(credential.last_used_at)}",
        f"expires {time_text(credential.expires_at)}",
    ]
    if credential.revoked_at is not None:
        parts.append(f"revoked {time_text(credential.revoked_at)}")
    return "  ".join(parts)
