"""Admin CLI command that prints a tenant's audit log."""

import argparse
import json
from collections.abc import Callable
from datetime import UTC
from uuid import UUID

from sqlalchemy import select

from browserfleet_api.audit.actions import Action
from browserfleet_api.audit.reader import MAX_PAGE, find_entries
from browserfleet_api.db.config import get_database_url
from browserfleet_api.db.models import AuditLog, Tenant
from browserfleet_api.db.session import create_engine, create_session_factory


def _limit(value: str) -> int:
    try:
        number = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("must be an integer") from error
    if not 1 <= number <= MAX_PAGE:
        raise argparse.ArgumentTypeError(f"must be from 1 to {MAX_PAGE}")
    return number


def add_audit_commands(
    commands: "argparse._SubParsersAction[argparse.ArgumentParser]",  # pyright: ignore[reportPrivateUsage]
    *,
    tenant_slug: Callable[[str], str],
) -> None:
    """Add the command; it sets ``run``, which returns the lines to print."""
    show = commands.add_parser(
        "list-audit-log",
        help="show who changed what in a tenant, newest first",
    )
    show.add_argument("--tenant-slug", required=True, type=tenant_slug)
    show.add_argument("--limit", type=_limit, default=100)
    show.add_argument(
        "--action", choices=[action.value for action in Action], metavar="ACTION"
    )
    show.add_argument("--target-id", type=UUID)
    actor = show.add_mutually_exclusive_group()
    actor.add_argument(
        "--actor-key", type=UUID, help="ID of the API key that made the change"
    )
    actor.add_argument(
        "--actor-user", type=UUID, help="ID of the person who made the change"
    )
    show.set_defaults(run=_list_audit_log)


def _list_audit_log(args: argparse.Namespace) -> str:
    engine = create_engine(get_database_url())
    try:
        with create_session_factory(engine)() as session:
            # Also of a suspended tenant: that is when somebody asks.
            tenant_id = session.scalar(
                select(Tenant.id).where(Tenant.slug == args.tenant_slug)
            )
            if tenant_id is None:
                raise ValueError(f"Tenant '{args.tenant_slug}' does not exist")
            entries = find_entries(
                session,
                tenant_id=tenant_id,
                limit=args.limit,
                action=None if args.action is None else Action(args.action),
                target_id=args.target_id,
                actor_api_key_id=args.actor_key,
                actor_user_id=args.actor_user,
            )
    finally:
        engine.dispose()
    return "\n".join(map(_line, entries)) or "no entries"


def _line(entry: AuditLog) -> str:
    # A user or host name may hold a character that the console cannot write.
    label = (entry.actor_label or "").encode("ascii", "backslashreplace").decode()
    who = entry.actor_api_key_id or entry.actor_user_id or label
    details = json.dumps(entry.metadata_json, sort_keys=True)
    return (
        f"{entry.created_at.astimezone(UTC):%Y-%m-%dT%H:%M:%SZ}  {entry.action}  "
        f"{entry.target_type} {entry.target_id}  "
        f"by {f'{entry.actor_type} {who}'.strip()}  {details}"
    )
