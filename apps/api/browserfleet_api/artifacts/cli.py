"""Admin CLI commands for which artifacts a tenant has and how long they are kept."""

import argparse
from collections.abc import Callable
from datetime import timedelta
from uuid import UUID

from sqlalchemy import case, func, null, or_, select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from browserfleet_api.artifacts.kinds import ArtifactKind
from browserfleet_api.artifacts.retention import KEEP_FOREVER
from browserfleet_api.audit.actions import Action
from browserfleet_api.audit.log import cli_actor, record
from browserfleet_api.db.config import get_database_url
from browserfleet_api.db.models import MAX_ARTIFACT_RETENTION_DAYS, Artifact, Tenant
from browserfleet_api.db.session import create_engine, create_session_factory

# Below ``retention.DELETE_DELAY``: a change that took longer could extend an
# artifact that expired meanwhile and whose object is already deleted.
APPLY_TIMEOUT = timedelta(minutes=5)


def _days(value: str) -> int:
    try:
        days = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("must be an integer") from error
    # At least a day: the metrics exporter counts the artifacts of the day (ADR-0011).
    if not 1 <= days <= MAX_ARTIFACT_RETENTION_DAYS:
        raise argparse.ArgumentTypeError(
            f"must be from 1 to {MAX_ARTIFACT_RETENTION_DAYS}"
        )
    return days


def add_artifact_commands(
    commands: "argparse._SubParsersAction[argparse.ArgumentParser]",  # pyright: ignore[reportPrivateUsage]
    *,
    tenant_slug: Callable[[str], str],
) -> None:
    """Add the commands; each sets ``run``, which returns the lines to print."""
    capture = commands.add_parser(
        "set-artifact-capture",
        help=(
            "allow or stop Playwright traces of a tenant's jobs; a trace holds "
            "everything the browser saw and typed, passwords and cookies included"
        ),
    )
    capture.add_argument("--tenant-slug", required=True, type=tenant_slug)
    capture.add_argument(
        "--traces",
        required=True,
        choices=("on", "off"),
        help="off until it is set; each job then asks with artifacts.trace",
    )
    capture.set_defaults(run=_set_artifact_capture)

    keep = commands.add_parser(
        "set-artifact-retention",
        help=(
            "set how long a tenant's artifacts are kept before they are deleted "
            "(traces: never longer than the API's BROWSERFLEET_TRACE_RETENTION_DAYS)"
        ),
    )
    keep.add_argument("--tenant-slug", required=True, type=tenant_slug)
    period = keep.add_mutually_exclusive_group(required=True)
    period.add_argument(
        "--days", type=_days, help="days after which a new artifact is deleted"
    )
    period.add_argument("--keep-forever", action="store_true")
    period.add_argument(
        "--use-default",
        action="store_true",
        help="use the API's BROWSERFLEET_ARTIFACT_RETENTION_DAYS",
    )
    keep.add_argument(
        "--apply-to-existing",
        action="store_true",
        help=(
            "also apply it to the artifacts the tenant already has, counted from "
            "their creation; those already too old are deleted within minutes and "
            "cannot be restored; no existing trace is kept longer than before"
        ),
    )
    keep.set_defaults(run=_set_artifact_retention)


def _set_artifact_capture(args: argparse.Namespace) -> str:
    traces = args.traces == "on"
    engine = create_engine(get_database_url())
    try:
        with create_session_factory(engine).begin() as session:
            # NO KEY UPDATE, as below. Also for a suspended tenant.
            tenant = session.scalar(
                select(Tenant)
                .where(Tenant.slug == args.tenant_slug)
                .with_for_update(key_share=True)
            )
            if tenant is None:
                raise ValueError(f"Tenant '{args.tenant_slug}' does not exist")
            previous = tenant.capture_traces
            tenant.capture_traces = traces
            if previous != traces:
                record(
                    session,
                    cli_actor(),
                    tenant_id=tenant.id,
                    action=Action.TENANT_ARTIFACT_CAPTURE_CHANGED,
                    target_id=tenant.id,
                    old_traces=previous,
                    new_traces=traces,
                )
    finally:
        engine.dispose()
    return (
        f"Tenant '{args.tenant_slug}' traces: "
        f"{'on' if previous else 'off'} -> {args.traces}\n"
    ) + (
        "A trace holds everything the browser saw and typed, passwords and cookies "
        "included. Give trace:read only to keys that may see that, and add-access-rule "
        "--read-traces only to such people."
        if traces
        else "Traces that are already stored stay until they expire."
    )


def _set_artifact_retention(args: argparse.Namespace) -> str:
    if args.use_default and args.apply_to_existing:
        raise ValueError(
            "the default is a setting of the API, which this command cannot see; "
            "give --days to change existing artifacts"
        )
    policy: int | None = (
        None if args.use_default else KEEP_FOREVER if args.keep_forever else args.days
    )
    engine = create_engine(get_database_url())
    try:
        with create_session_factory(engine).begin() as session:
            session.execute(
                select(
                    func.set_config(
                        "statement_timeout",
                        str(int(APPLY_TIMEOUT.total_seconds() * 1000)),
                        True,
                    )
                )
            )
            # NO KEY UPDATE: a plain FOR UPDATE would wait for, and hold up, every
            # insert that names the tenant. A suspended tenant's artifacts expire
            # too, so its policy can be set.
            tenant = session.scalar(
                select(Tenant)
                .where(Tenant.slug == args.tenant_slug)
                .with_for_update(key_share=True)
            )
            if tenant is None:
                raise ValueError(f"Tenant '{args.tenant_slug}' does not exist")
            previous = tenant.artifact_retention_days
            tenant.artifact_retention_days = policy
            session.flush()
            text = (
                f"Tenant '{args.tenant_slug}' artifact retention: "
                f"{_policy_text(previous)} -> {_policy_text(policy)}"
            )
            changed = expired = None
            if args.apply_to_existing and policy is not None:
                changed, expired = _apply_to_existing(session, tenant.id, policy)
                text += (
                    f"\n{changed} existing artifact(s) changed; "
                    f"{expired} expired at once"
                )
            if previous != policy or changed:
                record(
                    session,
                    cli_actor(),
                    tenant_id=tenant.id,
                    action=Action.TENANT_ARTIFACT_RETENTION_CHANGED,
                    target_id=tenant.id,
                    old_days=previous,
                    new_days=policy,
                    applied_to_existing=args.apply_to_existing,
                    changed=changed,
                    expired=expired,
                )
    except OperationalError as error:
        # 57014: the statement timeout above.
        if getattr(error.orig, "sqlstate", None) != "57014":
            raise
        raise ValueError(
            "the database took too long, so nothing was changed; try again"
        ) from None
    finally:
        engine.dispose()
    return text


def _apply_to_existing(session: Session, tenant_id: UUID, days: int) -> tuple[int, int]:
    """Recalculate every expiry that has not passed; return changed and expired.

    One that has passed stays: its object may be deleted already. That of a trace only
    comes nearer: it was recorded with the API's limit for traces, which this command
    cannot see (``retention.trace_retention_days``).
    """
    if days == KEEP_FOREVER:
        expiry, of_trace = null(), Artifact.retention_until
    else:
        expiry = Artifact.created_at + timedelta(days=days)
        of_trace = func.least(Artifact.retention_until, expiry)
    expiry = case(
        (Artifact.artifact_type == ArtifactKind.TRACE.value, of_trace), else_=expiry
    )
    # The clock now, not at the start of the transaction, which may have waited.
    clock = func.clock_timestamp()
    changed = (
        update(Artifact)
        .where(
            Artifact.tenant_id == tenant_id,
            or_(Artifact.retention_until.is_(None), Artifact.retention_until > clock),
            Artifact.retention_until.is_distinct_from(expiry),
        )
        .values(retention_until=expiry)
        .returning((Artifact.retention_until <= clock).label("expired"))
        .cte("changed")
    )
    row = session.execute(
        select(func.count(), func.count().filter(changed.c.expired)).select_from(
            changed
        )
    ).one()
    return row[0], row[1]


def _policy_text(days: int | None) -> str:
    if days is None:
        return "platform default"
    return "keep forever" if days == KEEP_FOREVER else f"{days} day(s)"
