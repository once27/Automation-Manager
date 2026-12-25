"""Admin CLI commands that compare and correct the checksums of workflow versions."""

import argparse
from collections.abc import Callable
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from browserfleet_api.api_keys.cli import tenant_transaction
from browserfleet_api.audit.actions import Action
from browserfleet_api.audit.log import Actor, cli_actor, record
from browserfleet_api.db.models import Worker, Workflow, WorkflowFamily
from browserfleet_api.scheduler.eligibility import advertised_workflows
from browserfleet_api.workflow_checksums import is_checksum, reported_checksums
from browserfleet_api.workflow_locks import lock_family_exclusive


def _checksum(value: str) -> str:
    text = value.strip()
    if not is_checksum(text):
        raise argparse.ArgumentTypeError(
            "must be 'sha256:' and 64 lowercase hexadecimal digits, as the worker's "
            "checksum command prints it"
        )
    return text


def add_workflow_checksum_commands(
    commands: "argparse._SubParsersAction[argparse.ArgumentParser]",  # pyright: ignore[reportPrivateUsage]
    *,
    tenant_slug: Callable[[str], str],
) -> None:
    """Add the commands; each sets ``run``, which returns the lines to print."""
    show = commands.add_parser(
        "list-workflow-checksums",
        help="compare each registered workflow checksum with what the workers report",
    )
    show.add_argument("--tenant-slug", required=True, type=tenant_slug)
    show.set_defaults(run=_list_workflow_checksums)

    correct = commands.add_parser(
        "set-workflow-checksum",
        help="correct the registered checksum of a workflow version",
    )
    correct.add_argument("--tenant-slug", required=True, type=tenant_slug)
    correct.add_argument("--name", required=True, type=str.strip)
    correct.add_argument("--version", required=True, type=str.strip)
    correct.add_argument("--checksum", required=True, type=_checksum)
    correct.set_defaults(run=_set_workflow_checksum)


def _shown(text: str) -> str:
    """A client's text, without anything that a terminal would act on."""
    return text.encode("unicode_escape").decode("ascii")


def _list_workflow_checksums(args: argparse.Namespace) -> str:
    with tenant_transaction(args.tenant_slug, active_only=False) as (session, tenant):
        versions = session.execute(
            select(Workflow.id, Workflow.name, Workflow.version, Workflow.checksum)
            .join(
                WorkflowFamily,
                (WorkflowFamily.tenant_id == Workflow.tenant_id)
                & (WorkflowFamily.id == Workflow.workflow_family_id),
            )
            .where(
                Workflow.tenant_id == tenant,
                Workflow.enabled.is_(True),
                WorkflowFamily.enabled.is_(True),
            )
            .order_by(Workflow.name, Workflow.created_at, Workflow.id)
        ).all()
        # Offline ones too: they will be back, and then get jobs or do not.
        workers = session.scalars(
            select(Worker.capabilities).where(
                Worker.tenant_id == tenant, Worker.status != "DISABLED"
            )
        ).all()
    if not versions:
        return "no enabled workflow versions"
    known = [
        (advertised_workflows(found.get("workflows")), reported_checksums(found))
        for found in workers
    ]
    lines: list[str] = []
    not_ready = 0
    for version_id, name, version, registered in versions:
        key = (name, version)
        reports = [reported.get(key) for offered, reported in known if key in offered]
        none = reports.count(None)
        match = sum(is_checksum(registered) and x == registered for x in reports)
        differ = len(reports) - none - match
        real = is_checksum(registered)
        not_ready += not real or none + differ > 0
        lines.append(
            f"{_shown(name)}  {_shown(version)}  {_shown(registered)}  "
            f"match {match}  differ {differ}  none {none}  {version_id}"
            + ("" if real else "  (not a SHA-256 checksum)")
        )
    lines.append(f"{not_ready} of {len(versions)} versions are not ready for 'enforce'")
    return "\n".join(lines)


def correct_checksum(
    session: Session,
    actor: Actor,
    *,
    tenant_id: UUID,
    name: str,
    version: str,
    checksum: str,
) -> str:
    """Replace the registered checksum, and return the one before.

    The one thing of a version that can change (ADR-0016). Under the family's lock, so
    that no job is being placed by the old value once this has committed.
    """
    chosen = select(Workflow).where(
        Workflow.tenant_id == tenant_id,
        Workflow.name == name,
        Workflow.version == version,
    )
    family_id = session.scalar(chosen.with_only_columns(Workflow.workflow_family_id))
    if family_id is None:
        raise ValueError(
            f"Workflow '{_shown(name)}' version '{_shown(version)}' does not exist "
            "in this tenant"
        )
    lock_family_exclusive(session, family_id)
    workflow = session.scalars(chosen.with_for_update(key_share=True)).one()
    previous = workflow.checksum
    if previous != checksum:
        workflow.checksum = checksum
        record(
            session,
            actor,
            tenant_id=tenant_id,
            action=Action.WORKFLOW_CHECKSUM_CHANGED,
            target_id=family_id,
            version_id=workflow.id,
            # Anything else is text that somebody typed.
            old_checksum=previous if is_checksum(previous) else None,
            new_checksum=checksum,
        )
    return previous


def _set_workflow_checksum(args: argparse.Namespace) -> str:
    with tenant_transaction(args.tenant_slug, active_only=False) as (session, tenant):
        previous = correct_checksum(
            session,
            cli_actor(),
            tenant_id=tenant,
            name=args.name,
            version=args.version,
            checksum=args.checksum,
        )
    what = f"Workflow '{_shown(args.name)}' version '{_shown(args.version)}'"
    if previous == args.checksum:
        return f"{what} already has the checksum {previous}"
    return f"{what} checksum: {_shown(previous)} -> {args.checksum}"
