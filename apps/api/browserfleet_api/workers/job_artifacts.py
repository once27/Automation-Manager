"""The files a worker uploads once its job has a result: the job log and a trace.

The worker says what it has (``job.artifacts.ready``) and gets a link for each file that
is wanted. It uploads them and says so (``job.artifacts.uploaded``), and what is in
storage is then checked and recorded. It repeats either message until it is answered,
also on another connection and to another API process, so every step can run twice.

Both need storage or may wait for it, so they run beside the socket, as screenshot
checks do (``screenshots.py``).
"""

import asyncio
import logging
import threading
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import timedelta
from functools import partial
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, sessionmaker

from browserfleet_api.artifacts.keys import artifact_object_key, kind_artifact_id
from browserfleet_api.artifacts.kinds import KIND_RULES, ArtifactKind, artifact_kinds
from browserfleet_api.artifacts.retention import new_artifact_expiry
from browserfleet_api.artifacts.storage import (
    ArtifactStore,
    ChecksumMismatchError,
    StorageUnavailableError,
    UploadRefusedError,
)
from browserfleet_api.db.models import Artifact, Job, JobAttempt, Tenant
from browserfleet_api.structured_logs import bind_log_context
from browserfleet_api.workers.protocol import (
    JobArtifactFile,
    JobArtifactLink,
    JobArtifactsPayload,
    JobArtifactUploadUrlPayload,
    JobReportAckPayload,
    MessageEnvelope,
    server_envelope,
)
from browserfleet_api.workers.provisioning import credential_works
from browserfleet_api.workers.screenshots import on_daemon_thread
from browserfleet_api.workers.service import WorkerPrincipal

logger = logging.getLogger(__name__)

# Beside the four screenshot checks, and with them below the database pool (15).
CONCURRENT_REQUESTS = 4
# Of their own, for files that may take minutes to read back.
CONCURRENT_LARGE_FILES = 2
# A worker sends one file at a time and repeats a request only after a while.
REQUESTS_PER_WORKER = 4
LINK_LIFETIME = timedelta(minutes=15)
# After its dispatch, a run may last an hour, and its worker be away for a while.
UPLOADS_ACCEPTED_FOR = timedelta(hours=24)
_ACTIVE = ("DISPATCHED", "RUNNING")

# Told whether the API is stopping; returns the answer to the worker, if there is one.
Request = Callable[[Callable[[], bool]], MessageEnvelope | None]


@dataclass(frozen=True, slots=True)
class Step:
    """A request, or the part of one that is about large files or about small ones."""

    request: Request
    large: bool = False


class JobArtifacts:
    """The requests of one API process about uploaded files, a few of them at once."""

    def __init__(self) -> None:
        self._slots = asyncio.Semaphore(CONCURRENT_REQUESTS)
        self._large_slots = asyncio.Semaphore(CONCURRENT_LARGE_FILES)
        self._tasks: set[asyncio.Task[None]] = set()
        self._of_worker: Counter[UUID] = Counter()
        self._stopping = threading.Event()

    @property
    def pending(self) -> int:
        """Requests waiting or running."""
        return len(self._tasks)

    def start(
        self,
        steps: Sequence[Step],
        answer: Callable[[MessageEnvelope], Awaitable[object]],
        *,
        worker_id: UUID,
        job_id: UUID,
    ) -> None:
        """Run each step on a thread as soon as there is room, one after the other.

        The answer of the last one is sent, and none if a step has none.
        """
        if self._of_worker[worker_id] >= REQUESTS_PER_WORKER:
            logger.warning(
                "worker %s has %d requests about uploads open; ignoring another",
                worker_id,
                REQUESTS_PER_WORKER,
            )
            return
        self._of_worker[worker_id] += 1
        task = asyncio.create_task(self._run(steps, answer, job_id))
        self._tasks.add(task)
        task.add_done_callback(partial(self._ended, worker_id))

    def _ended(self, worker_id: UUID, task: asyncio.Task[None]) -> None:
        self._tasks.discard(task)
        self._of_worker[worker_id] -= 1
        if not self._of_worker[worker_id]:
            del self._of_worker[worker_id]

    async def _run(
        self,
        steps: Sequence[Step],
        answer: Callable[[MessageEnvelope], Awaitable[object]],
        job_id: UUID,
    ) -> None:
        message: MessageEnvelope | None = None
        try:
            for step in steps:
                async with self._large_slots if step.large else self._slots:
                    message = await on_daemon_thread(
                        partial(step.request, self._stopping.is_set)
                    )
                if message is None:
                    return
            if message is not None:
                await answer(message)
        except Exception:
            # Not answered, so the worker asks again. The job has its result already.
            logger.exception("could not handle the files of job %s", job_id)

    async def close(self) -> None:
        """Give up on what is unfinished, without waiting for storage."""
        self._stopping.set()
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks)


def _ended_run(
    session: Session, principal: WorkerPrincipal, payload: JobArtifactsPayload
) -> tuple[Job, UUID] | None:
    """The job and the attempt's ID, if this worker ran it and it ended not long ago.

    By its IDs, not by a current lease: the run is over, and may have been declared lost.
    """
    found = session.execute(
        select(Job, JobAttempt.id)
        .join(
            JobAttempt,
            (JobAttempt.tenant_id == Job.tenant_id) & (JobAttempt.job_id == Job.id),
        )
        .where(
            JobAttempt.tenant_id == principal.tenant_id,
            JobAttempt.worker_id == principal.worker_id,
            JobAttempt.job_id == payload.job_id,
            JobAttempt.dispatch_id == payload.dispatch_id,
            JobAttempt.lease_id == payload.lease_id,
            JobAttempt.execution_id == payload.execution_id,
            JobAttempt.status.not_in(_ACTIVE),
            JobAttempt.created_at > func.now() - UPLOADS_ACCEPTED_FOR,
        )
    ).one_or_none()
    if found is None:
        logger.warning(
            "files of job %s are not taken: this worker has no such run that ended",
            payload.job_id,
        )
        return None
    job, attempt_id = found
    bind_log_context(attempt_id=attempt_id)
    return job, attempt_id


def _recorded(session: Session, principal: WorkerPrincipal, artifact_id: UUID) -> bool:
    return (
        session.scalar(
            select(Artifact.id).where(
                Artifact.tenant_id == principal.tenant_id, Artifact.id == artifact_id
            )
        )
        is not None
    )


def _by_kind(payload: JobArtifactsPayload) -> dict[ArtifactKind, JobArtifactFile]:
    """The files of the kinds this server knows."""
    return {
        ArtifactKind(file.kind): file
        for file in payload.files
        if file.kind in KIND_RULES
    }


def _may_upload(session: Session, principal: WorkerPrincipal) -> bool:
    """A link is something new to give out, unlike a report, so not to a worker that
    was cut off and whose socket is still open for a moment."""
    status = session.scalar(
        select(Tenant.status).where(Tenant.id == principal.tenant_id)
    )
    return status == "active" and credential_works(
        session,
        tenant_id=principal.tenant_id,
        worker_id=principal.worker_id,
        credential_id=principal.credential_id,
    )


def steps_for(
    message_type: str,
    session_factory: sessionmaker[Session],
    principal: WorkerPrincipal,
    store: ArtifactStore | None,
    message_id: UUID,
    payload: JobArtifactsPayload,
) -> list[Step]:
    """What to do about one message of a worker.

    Uploads are checked with the small files first, so that a log is recorded while the
    trace beside it waits for its turn.
    """

    def step(
        handle: Callable[..., MessageEnvelope | None],
        payload: JobArtifactsPayload,
        *,
        large: bool = False,
    ) -> Step:
        request = partial(
            handle, session_factory, principal, store, message_id, payload
        )
        return Step(request, large)

    if message_type == "job.artifacts.ready":
        return [step(make_links, payload)]
    steps: list[Step] = []
    for large in (False, True):
        files = [file for file in payload.files if _is_large(file) is large]
        if files:
            part = payload.model_copy(update={"files": files})
            steps.append(step(record_uploads, part, large=large))
    return steps


def _is_large(file: JobArtifactFile) -> bool:
    return file.kind in KIND_RULES and KIND_RULES[ArtifactKind(file.kind)].large


def make_links(
    session_factory: sessionmaker[Session],
    principal: WorkerPrincipal,
    store: ArtifactStore | None,
    message_id: UUID,
    payload: JobArtifactsPayload,
    stopping: Callable[[], bool] = lambda: False,
) -> MessageEnvelope:
    """Answer ``job.artifacts.ready`` with a link for each file that is wanted."""
    del stopping  # it writes nothing
    wanted: list[tuple[ArtifactKind, str]] = []
    with session_factory() as session:
        run = _ended_run(session, principal, payload)
        if run is not None:
            job, attempt_id = run
            may_upload = _may_upload(session, principal)
            allowed = artifact_kinds(session, job)
            for kind, file in _by_kind(payload).items():
                artifact_id = kind_artifact_id(attempt_id, kind)
                if kind not in allowed or _recorded(session, principal, artifact_id):
                    continue  # a newer worker, or a repeated request
                size_ok = 0 < file.size_bytes <= KIND_RULES[kind].max_bytes
                if not may_upload or not size_ok:
                    logger.warning(
                        "the %s of job %s gets no upload link: %s",
                        kind.value,
                        payload.job_id,
                        "it is empty or too large"
                        if may_upload
                        else "its worker was cut off",
                        extra={"event": "artifact.refused"},
                    )
                else:
                    key = artifact_object_key(
                        tenant_id=principal.tenant_id,
                        job_id=payload.job_id,
                        attempt_id=attempt_id,
                        artifact_id=artifact_id,
                    )
                    wanted.append((kind, key))
    links: list[JobArtifactLink] = []
    # ``ensure_bucket`` uses the network: no database connection is held here.
    if wanted and store is not None and store.ensure_bucket():
        links = [
            JobArtifactLink(
                kind=kind.value, url=store.upload_url(key, expires=LINK_LIFETIME)
            )
            for kind, key in wanted
        ]
    return server_envelope(
        message_type="job.artifact.upload_url",
        worker_id=principal.worker_id,
        payload=JobArtifactUploadUrlPayload(
            message_id=message_id, job_id=payload.job_id, uploads=links
        ),
        correlation_id=payload.job_id,
    )


def record_uploads(
    session_factory: sessionmaker[Session],
    principal: WorkerPrincipal,
    store: ArtifactStore | None,
    message_id: UUID,
    payload: JobArtifactsPayload,
    stopping: Callable[[], bool] = lambda: False,
) -> MessageEnvelope | None:
    """Record what ``job.artifacts.uploaded`` names, and acknowledge it.

    A file that is refused is acknowledged too: asking again would not help. Without an
    answer the worker asks again, so there is none if storage did not answer.
    """
    with session_factory() as session:
        run = _ended_run(session, principal, payload)
        attempt_id = None if run is None else run[1]
    if attempt_id is not None and store is not None:
        for kind, file in _by_kind(payload).items():
            try:
                _record(
                    session_factory,
                    principal,
                    store,
                    job_id=payload.job_id,
                    attempt_id=attempt_id,
                    kind=kind,
                    file=file,
                    stopping=stopping,
                )
            except UploadRefusedError as error:
                # The upload and any copy are left to the clean-up.
                logger.warning(
                    "the %s of job %s is not recorded: %s",
                    kind.value,
                    payload.job_id,
                    error,
                    extra={
                        "event": "artifact.checksum_mismatch"
                        if isinstance(error, ChecksumMismatchError)
                        else "artifact.refused"
                    },
                )
            except StorageUnavailableError as error:
                logger.warning(
                    "the %s of job %s could not be read; its worker will ask again: %s",
                    kind.value,
                    payload.job_id,
                    error,
                )
                return None
            if stopping():
                return None
    return server_envelope(
        message_type="job.report.ack",
        worker_id=principal.worker_id,
        payload=JobReportAckPayload(message_id=message_id, job_id=payload.job_id),
        correlation_id=payload.job_id,
    )


def _record(
    session_factory: sessionmaker[Session],
    principal: WorkerPrincipal,
    store: ArtifactStore,
    *,
    job_id: UUID,
    attempt_id: UUID,
    kind: ArtifactKind,
    file: JobArtifactFile,
    stopping: Callable[[], bool],
) -> None:
    """Record one file, unless it is recorded already."""
    artifact_id = kind_artifact_id(attempt_id, kind)
    with session_factory() as session:
        if _recorded(session, principal, artifact_id):
            return
    rules = KIND_RULES[kind]
    key = artifact_object_key(
        tenant_id=principal.tenant_id,
        job_id=job_id,
        attempt_id=attempt_id,
        artifact_id=artifact_id,
    )
    # Reads storage, which can be slow: no database connection is held.
    stored = store.take(key, rules, size_bytes=file.size_bytes, checksum=file.checksum)
    if stopping():
        return
    with session_factory.begin() as session:
        # The job before the attempt, as everywhere else (``record_uploaded_screenshot``).
        job = session.scalar(
            select(Job.id)
            .where(Job.tenant_id == principal.tenant_id, Job.id == job_id)
            .with_for_update(read=True, key_share=True)
        )
        if job is None:
            raise UploadRefusedError("the job was deleted meanwhile")
        session.execute(
            insert(Artifact)
            .values(
                id=artifact_id,
                tenant_id=principal.tenant_id,
                job_id=job_id,
                attempt_id=attempt_id,
                artifact_type=kind.value,
                object_key=key,
                bucket=stored.bucket,
                content_type=rules.content_type,
                size_bytes=stored.size_bytes,
                checksum=stored.checksum,
                retention_until=new_artifact_expiry(session, principal.tenant_id, kind),
            )
            # Another check of the same upload may have been quicker.
            .on_conflict_do_nothing()
        )
