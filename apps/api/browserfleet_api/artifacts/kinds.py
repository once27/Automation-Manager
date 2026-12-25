"""The files a worker uploads after a job's result, and the rules of each kind.

A screenshot is not one of them: it is uploaded before the result, with a link made at
dispatch (``jobs/dispatch_message.py``).
"""

import codecs
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum

from sqlalchemy.orm import Session

from browserfleet_api.db.models import Job


class ArtifactKind(StrEnum):
    """Stored as ``artifacts.artifact_type``, which metrics count by these names."""

    LOG = "log"


# Told each part of the file in turn, and whether it was the last: may it be kept?
ContentCheck = Callable[[bytes, bool], bool]


@dataclass(frozen=True, slots=True)
class KindRules:
    max_bytes: int
    content_type: str
    # For the API to read the upload back, copy it and read the copy.
    deadline_seconds: float
    content_check: Callable[[], ContentCheck]


def _utf8_text() -> ContentCheck:
    decoder = codecs.getincrementaldecoder("utf-8")()

    def check(part: bytes, last: bool) -> bool:
        try:
            decoder.decode(part, last)
        except UnicodeDecodeError:
            return False
        return True

    return check


KIND_RULES = {
    ArtifactKind.LOG: KindRules(
        max_bytes=1024 * 1024,
        content_type="text/plain; charset=utf-8",
        deadline_seconds=30.0,
        content_check=_utf8_text,
    ),
}


def artifact_kinds(session: Session, job: Job) -> tuple[ArtifactKind, ...]:
    """The kinds that the worker running this job may upload.

    The one place that decides it. Asked when the job is dispatched, and again before
    links are made, so that a permission withdrawn meanwhile counts. Whether the worker
    can upload at all, and whether storage is on, is for the callers.

    Every job has a log. A kind that depends on the job (``job.artifact_policy``) or on
    its tenant (read with ``session``) gets its condition here.
    """
    del session, job  # the log has no condition
    return (ArtifactKind.LOG,)
