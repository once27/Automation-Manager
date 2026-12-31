"""The admin CLI command for who may see the results of a workflow version."""

import argparse
from collections.abc import Callable
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from browserfleet_api.api_keys.cli import tenant_transaction
from browserfleet_api.audit.actions import Action
from browserfleet_api.audit.log import Actor, cli_actor, record
from browserfleet_api.db.models import Workflow
from browserfleet_api.result_access import RESULT_ACCESS, ResultAccess, is_restricted
from browserfleet_api.workflow_locks import lock_family_exclusive

_NOT_STATED = "not_stated"


def add_workflow_result_access_commands(
    commands: "argparse._SubParsersAction[argparse.ArgumentParser]",  # pyright: ignore[reportPrivateUsage]
    *,
    tenant_slug: Callable[[str], str],
) -> None:
    """Add the command; it sets ``run``, which returns the lines to print."""
    change = commands.add_parser(
        "set-workflow-result-access",
        help="say who may see the results and screenshots of a workflow version",
    )
    change.add_argument("--tenant-slug", required=True, type=tenant_slug)
    change.add_argument("--name", required=True, type=str.strip)
    change.add_argument("--version", required=True, type=str.strip)
    change.add_argument(
        "--access",
        required=True,
        choices=(*RESULT_ACCESS, _NOT_STATED),
        help=(
            "restricted: only who has result:read; job_readers: everybody who may "
            "read jobs; not_stated: the same in the API, as before it was set"
        ),
    )
    change.set_defaults(run=_set_workflow_result_access)


def _shown(text: str) -> str:
    """A client's text, without anything that a terminal would act on."""
    return text.encode("unicode_escape").decode("ascii")


def set_result_access(
    session: Session,
    actor: Actor,
    *,
    tenant_id: UUID,
    name: str,
    version: str,
    result_access: ResultAccess | None,
) -> str | None:
    """Change who may see the version's results, and return what it was before.

    Under the family's lock: a version that is being added to a workflow with a
    restricted one becomes restricted too (``workflows.py``).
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
    previous = workflow.result_access
    if previous != result_access:
        workflow.result_access = result_access
        record(
            session,
            actor,
            tenant_id=tenant_id,
            action=Action.WORKFLOW_RESULT_ACCESS_CHANGED,
            target_id=family_id,
            version_id=workflow.id,
            old_access=previous,
            new_access=result_access,
        )
    return previous


def _open_versions(session: Session, tenant_id: UUID, name: str) -> list[str]:
    """The versions of the workflow whose results every reader of jobs sees."""
    found = session.execute(
        select(Workflow.version, Workflow.result_access)
        .where(Workflow.tenant_id == tenant_id, Workflow.name == name)
        .order_by(Workflow.created_at, Workflow.id)
    )
    return [version for version, access in found if not is_restricted(access)]


def _set_workflow_result_access(args: argparse.Namespace) -> str:
    access: ResultAccess | None = None if args.access == _NOT_STATED else args.access
    with tenant_transaction(args.tenant_slug, active_only=False) as (session, tenant):
        previous = set_result_access(
            session,
            cli_actor(),
            tenant_id=tenant,
            name=args.name,
            version=args.version,
            result_access=access,
        )
        others = _open_versions(session, tenant, args.name)
    what = f"Workflow '{_shown(args.name)}' version '{_shown(args.version)}'"
    # The same input can be submitted to another version of the workflow.
    still_open = ""
    if is_restricted(access) and others:
        still_open = (
            "\nNOT restricted, and open to everybody who may read jobs: version(s) "
            + ", ".join(f"'{_shown(version)}'" for version in others)
            + " of this workflow. Restrict each of them too if it shows the same."
        )
    if previous == access:
        return f"{what} result access is already {args.access}{still_open}"
    changed = f"{what} result access: {previous or _NOT_STATED} -> {args.access}\n"
    if is_restricted(access):
        return changed + (
            "Its job input, results, screenshots and traces now need result:read as "
            "well. Roles operator and admin have it; an API key made before has it "
            "only if it was named. Download links already given out work for up to 5 "
            "minutes."
            + still_open
        )
    return changed + (
        "Everybody who may read jobs can see its input, results and screenshots."
    )
