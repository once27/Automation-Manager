"""The files a worker uploads after a job's result, and the rules of each kind.

A screenshot is not one of them: it is uploaded before the result, with a link made at
dispatch (``jobs/dispatch_message.py``).
"""

import codecs
from collections.abc import Callable, Collection
from dataclasses import dataclass
from enum import StrEnum

from sqlalchemy import select
from sqlalchemy.orm import Session

from browserfleet_api.db.models import Job, Tenant
from browserfleet_api.result_access import may_see_results


class ArtifactKind(StrEnum):
    """Stored as ``artifacts.artifact_type``, which metrics count by these names."""

    LOG = "log"
    TRACE = "trace"


# Of a zip that has at least one file in it, as every trace does.
_ZIP_START = b"PK\x03\x04"

# Told each part of the file in turn, and whether it was the last: may it be kept?
ContentCheck = Callable[[bytes, bool], bool]


@dataclass(frozen=True, slots=True)
class KindRules:
    max_bytes: int
    content_type: str
    # For the API to read the upload back, copy it and read the copy.
    deadline_seconds: float
    content_check: Callable[[], ContentCheck]
    # Read back in slots of their own, so that they never hold up the small files.
    large: bool = False
    # What a download link needs on top of ``job:read``.
    download_scope: str | None = None
    # Whether it shows the pages that the job's result was read from.
    shows_pages: bool = False


def _utf8_text() -> ContentCheck:
    decoder = codecs.getincrementaldecoder("utf-8")()

    def check(part: bytes, last: bool) -> bool:
        try:
            decoder.decode(part, last)
        except UnicodeDecodeError:
            return False
        return True

    return check


def _zip_file() -> ContentCheck:
    """Its first bytes only. The API never unpacks one: that is for its reader."""
    start = b""

    def check(part: bytes, last: bool) -> bool:
        nonlocal start
        if len(start) < len(_ZIP_START):  # a part can be shorter than that
            start += part[: len(_ZIP_START) - len(start)]
        return start == _ZIP_START if last else _ZIP_START.startswith(start)

    return check


KIND_RULES = {
    ArtifactKind.LOG: KindRules(
        max_bytes=1024 * 1024,
        content_type="text/plain; charset=utf-8",
        deadline_seconds=30.0,
        content_check=_utf8_text,
    ),
    ArtifactKind.TRACE: KindRules(
        max_bytes=50 * 1024 * 1024,
        content_type="application/zip",
        deadline_seconds=120.0,
        content_check=_zip_file,
        large=True,
        download_scope="trace:read",
        shows_pages=True,
    ),
}


def may_download(
    scopes: Collection[str], artifact_type: str, result_access: str | None
) -> bool:
    """Whether a caller who may read the job may have a link to this file of it.

    A file that shows the pages is as restricted as the result (``result_access.py``).
    The log is not: it holds fixed texts, and never what a page said.
    """
    rules = (
        KIND_RULES[ArtifactKind(artifact_type)] if artifact_type in KIND_RULES else None
    )
    if rules is not None and rules.download_scope not in (None, *scopes):
        return False
    shows_pages = rules is None or rules.shows_pages  # it has no rules: a screenshot
    return not shows_pages or may_see_results(scopes, result_access)


def artifact_kinds(session: Session, job: Job) -> tuple[ArtifactKind, ...]:
    """The kinds that the worker running this job may upload.

    The one place that decides it. Asked when the job is dispatched, and again before
    links are made, so that a permission withdrawn meanwhile counts. Whether the worker
    can upload at all, and whether storage is on, is for the callers.

    Every job has a log. A trace needs both the operator, who allows it for the tenant,
    and the job, whose policy asks for one unless it says ``never``. A job with a
    persistent session has none: a trace would hand out the session's cookies
    (ADR-0020). Nor has a job with secrets: a trace holds what was typed (ADR-0019).
    """
    if (
        job.session_id is None
        and not job.secret_refs
        and job.artifact_policy.get("trace") != "never"
        and session.scalar(
            select(Tenant.capture_traces).where(Tenant.id == job.tenant_id)
        )
    ):
        return (ArtifactKind.LOG, ArtifactKind.TRACE)
    return (ArtifactKind.LOG,)
