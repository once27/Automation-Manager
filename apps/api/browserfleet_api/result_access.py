"""Who may see what the jobs of a workflow version bring back (ADR-0014).

``workflows.result_access`` says it for each version. Null, as for every version that
nobody has marked, and ``job_readers`` ask for no more than ``job:read``. For anything
else a caller also needs ``result:read``: for the job's input and result, and for the
files that show the pages the result was read from.

It is looked up at each request, so a change counts at once, for jobs that have already
run too.

A job with a persistent browser session, or with secrets, is restricted whatever its
version says: its result and screenshots show pages behind a login (ADR-0020, ADR-0019).
"""

from collections.abc import Collection, Mapping
from typing import Literal
from uuid import UUID

from sqlalchemy import and_, case, text
from sqlalchemy.sql.elements import ColumnElement

from browserfleet_api.db.models import Job, Workflow

ResultAccess = Literal["job_readers", "restricted"]
RESULT_ACCESS: tuple[ResultAccess, ...] = ("job_readers", "restricted")
RESULT_SCOPE = "result:read"


def is_restricted(result_access: str | None) -> bool:
    return result_access not in (None, "job_readers")


def effective_result_access(
    result_access: str | None,
    session_id: UUID | None,
    secret_refs: Mapping[str, str],
) -> str | None:
    """What holds for one job: its version's setting, or ``restricted``."""
    return result_access if session_id is None and not secret_refs else "restricted"


def result_access_of_job() -> ColumnElement[str | None]:
    """The same, in a query that joins ``Job`` to its ``Workflow``."""
    behind_no_login = and_(
        Job.session_id.is_(None), Job.secret_refs == text("'{}'::jsonb")
    )
    return case((behind_no_login, Workflow.result_access), else_="restricted").label(
        "result_access"
    )


def may_see_results(scopes: Collection[str], result_access: str | None) -> bool:
    """For a caller who may read the job."""
    return RESULT_SCOPE in scopes or not is_restricted(result_access)
