"""Admin CLI commands for a tenant's API keys.

They are not bound by the rules for a key that changes another (ADR-0014): this is how
the first key with ``key:write`` is made, and the way back in when it is lost.
"""

import argparse
from collections.abc import Callable, Generator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from browserfleet_api.api_keys.service import (
    MAX_KEY_NAME,
    MAX_OVERLAP_SECONDS,
    ApiKeyError,
    IssuedKey,
    active_successors,
    create_key,
    key_status,
    list_keys,
    revoke_key,
    rotate_key,
)
from browserfleet_api.audit.log import cli_actor
from browserfleet_api.db.config import get_database_url
from browserfleet_api.db.models import ApiKey, Tenant
from browserfleet_api.db.session import create_engine, create_session_factory
from browserfleet_api.scopes import ROLE_SCOPES, SCOPES
from browserfleet_api.workers.pools import check_name

_MAX_EXPIRY_DAYS = 3650
_MAX_OVERLAP_HOURS = MAX_OVERLAP_SECONDS // 3600


def _key_name(value: str) -> str:
    try:
        return check_name(value.strip(), MAX_KEY_NAME)
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from error


def _whole_number(maximum: int) -> Callable[[str], int]:
    def parse(value: str) -> int:
        try:
            number = int(value)
        except ValueError as error:
            raise argparse.ArgumentTypeError("must be an integer") from error
        if not 1 <= number <= maximum:
            raise argparse.ArgumentTypeError(f"must be from 1 to {maximum}")
        return number

    return parse


def add_scope_choice(
    parser: argparse.ArgumentParser, *, required: bool, scope_help: str
) -> None:
    """Take single scopes or one role; ``chosen_scopes`` reads the answer."""
    choice = parser.add_mutually_exclusive_group(required=required)
    choice.add_argument(
        "--scope", dest="scopes", action="append", choices=SCOPES, help=scope_help
    )
    roles = "; ".join(f"{role}: {', '.join(ROLE_SCOPES[role])}" for role in ROLE_SCOPES)
    choice.add_argument(
        "--role",
        choices=tuple(ROLE_SCOPES),
        help=f"grant the scopes of a role instead ({roles})",
    )


def chosen_scopes(args: argparse.Namespace) -> list[str] | None:
    """The scopes to grant; null when neither option was given."""
    return args.scopes if args.role is None else list(ROLE_SCOPES[args.role])


def add_api_key_commands(
    commands: "argparse._SubParsersAction[argparse.ArgumentParser]",  # pyright: ignore[reportPrivateUsage]
    *,
    tenant_slug: Callable[[str], str],
) -> None:
    """Add the commands; each sets ``run``, which returns the lines to print."""
    show = commands.add_parser(
        "list-api-keys", help="show a tenant's API keys, oldest first, without secrets"
    )
    show.add_argument("--tenant-slug", required=True, type=tenant_slug)
    show.set_defaults(run=_list_api_keys)

    create = commands.add_parser(
        "create-api-key", help="issue a one-time API key for an existing tenant"
    )
    create.add_argument("--tenant-slug", required=True, type=tenant_slug)
    create.add_argument("--name", required=True, type=_key_name)
    add_scope_choice(
        create, required=True, scope_help="scope to grant (repeat for multiple scopes)"
    )
    _add_expiry(create, required=True)
    create.set_defaults(run=_create_api_key)

    rotate = commands.add_parser(
        "rotate-api-key", help="replace an API key with a new one of the same scopes"
    )
    rotate.add_argument("--tenant-slug", required=True, type=tenant_slug)
    rotate.add_argument("--key-id", required=True, type=UUID)
    add_overlap(rotate, what="old key")
    _add_expiry(rotate, required=False)
    rotate.set_defaults(run=_rotate_api_key)

    revoke = commands.add_parser("revoke-api-key", help="end an API key at once")
    revoke.add_argument("--tenant-slug", required=True, type=tenant_slug)
    revoke.add_argument("--key-id", required=True, type=UUID)
    revoke.set_defaults(run=_revoke_api_key)


def add_overlap(parser: argparse.ArgumentParser, *, what: str) -> None:
    """Make the caller say how long ``what`` goes on working after a rotation."""
    overlap = parser.add_mutually_exclusive_group(required=True)
    overlap.add_argument(
        "--overlap-hours",
        type=_whole_number(_MAX_OVERLAP_HOURS),
        metavar="N",
        help=f"end the {what} after N more hours (1 to {_MAX_OVERLAP_HOURS})",
    )
    overlap.add_argument("--now", action="store_true", help=f"end the {what} at once")


def overlap_seconds(args: argparse.Namespace) -> int:
    return 0 if args.now else args.overlap_hours * 3600


def _add_expiry(parser: argparse.ArgumentParser, *, required: bool) -> None:
    kept = "" if required else " (left out: as the old key)"
    expiry = parser.add_mutually_exclusive_group(required=required)
    expiry.add_argument(
        "--expires-in-days",
        type=_whole_number(_MAX_EXPIRY_DAYS),
        metavar="N",
        help=f"the new key works for N days, 1 to {_MAX_EXPIRY_DAYS}{kept}",
    )
    expiry.add_argument(
        "--no-expiry", action="store_true", help="the new key never expires"
    )


def _expiry(args: argparse.Namespace) -> datetime | None:
    if args.expires_in_days is None:
        return None
    return datetime.now(UTC) + timedelta(days=args.expires_in_days)


@contextmanager
def tenant_transaction(
    tenant_slug: str, *, active_only: bool
) -> Generator[tuple[Session, UUID]]:
    """One transaction for a tenant, committed when the block ends."""
    engine = create_engine(get_database_url())
    try:
        with create_session_factory(engine).begin() as session:
            tenant = session.scalar(select(Tenant).where(Tenant.slug == tenant_slug))
            if tenant is None:
                raise ValueError(f"Tenant '{tenant_slug}' does not exist")
            if active_only and tenant.status != "active":
                raise ValueError(
                    f"Tenant '{tenant_slug}' is not active; refusing to issue a secret"
                )
            yield session, tenant.id
    except ApiKeyError as error:
        raise ValueError(str(error)) from error
    finally:
        engine.dispose()


def _list_api_keys(args: argparse.Namespace) -> str:
    # Also of a suspended tenant: what could still be used once it is resumed?
    with tenant_transaction(args.tenant_slug, active_only=False) as (session, tenant):
        keys = list_keys(session, tenant_id=tenant)
    return "\n".join(map(key_line, keys)) or "no API keys"


def _create_api_key(args: argparse.Namespace) -> str:
    scopes = chosen_scopes(args) or []
    if len(scopes) != len(set(scopes)):
        raise ValueError("scope values must not be repeated")
    with tenant_transaction(args.tenant_slug, active_only=True) as (session, tenant):
        issued = create_key(
            session,
            cli_actor(),
            tenant_id=tenant,
            name=args.name,
            scopes=scopes,
            expires_at=_expiry(args),
        )
    return _issued_lines(issued)


def _rotate_api_key(args: argparse.Namespace) -> str:
    with tenant_transaction(args.tenant_slug, active_only=True) as (session, tenant):
        issued = rotate_key(
            session,
            cli_actor(),
            tenant_id=tenant,
            key_id=args.key_id,
            overlap_seconds=overlap_seconds(args),
            new_expiry=args.no_expiry or args.expires_in_days is not None,
            expires_at=_expiry(args),
        )
    return _issued_lines(issued)


def _revoke_api_key(args: argparse.Namespace) -> str:
    # Also of a suspended tenant, whose keys work again when it is resumed.
    with tenant_transaction(args.tenant_slug, active_only=False) as (session, tenant):
        changed = revoke_key(session, cli_actor(), tenant_id=tenant, key_id=args.key_id)
        left = active_successors(session, tenant_id=tenant, key_id=args.key_id)
        successors = [key.id for key in left]
    return "\n".join(
        [
            f"API key {args.key_id} {'revoked' if changed else 'was already revoked'}",
            *(
                f"Its successor {key_id} still works. After a leak, revoke that key too."
                for key_id in successors
            ),
        ]
    )


def _issued_lines(issued: IssuedKey) -> str:
    """Only for a key whose transaction has committed."""
    return (
        f"API key ID: {issued.key.id}\n"
        f"Expires: {time_text(issued.key.expires_at)}\n"
        "API key (shown once; store it securely):\n"
        f"{issued.secret}"
    )


def time_text(value: datetime | None) -> str:
    if value is None:
        return "never"
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def key_line(key: ApiKey) -> str:
    """One key as ``list-api-keys`` shows it, without its secret."""
    # ``bootstrap-tenant`` accepts any name; escaped, it cannot steer the terminal.
    name = key.name.encode("unicode_escape").decode("ascii")
    parts = [
        str(key.id),
        key.key_prefix,
        key_status(key, datetime.now(UTC)),
        f"created {time_text(key.created_at)}",
        f"used {time_text(key.last_used_at)}",
        f"expires {time_text(key.expires_at)}",
    ]
    if key.revoked_at is not None:
        parts.append(f"revoked {time_text(key.revoked_at)}")
    if key.replaced_by_id is not None:
        parts.append(f"replaced by {key.replaced_by_id}")
    return "  ".join([*parts, ",".join(key.scopes), name])
