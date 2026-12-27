"""Who may see what the jobs of a workflow version bring back (ADR-0014).

``workflows.result_access`` says it for each version. Null, as for every version that
nobody has marked, and ``job_readers`` ask for no more than ``job:read``. For anything
else a caller also needs ``result:read``: for the result, and for the files that show
the pages it was read from.

It is looked up at each request, so a change counts at once, for jobs that have already
run too.
"""

from collections.abc import Collection
from typing import Literal

ResultAccess = Literal["job_readers", "restricted"]
RESULT_ACCESS: tuple[ResultAccess, ...] = ("job_readers", "restricted")
RESULT_SCOPE = "result:read"


def is_restricted(result_access: str | None) -> bool:
    return result_access not in (None, "job_readers")


def may_see_results(scopes: Collection[str], result_access: str | None) -> bool:
    """For a caller who may read the job."""
    return RESULT_SCOPE in scopes or not is_restricted(result_access)
