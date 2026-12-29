"""How long artifacts are kept, and the pass that deletes them (ADR-0012).

An artifact gets its expiry when it is recorded. Once that has passed the API no
longer shows it, and the clean-up deletes its object and then its row. The same pass
deletes uploads that no report ever recorded. Every step can be repeated, so several
API processes may run it at once and a crash at any point is finished by the next one.
"""

import logging
import os
import threading
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager, suppress
from datetime import UTC, datetime, timedelta
from itertools import batched
from uuid import UUID

from sqlalchemy import ColumnElement, delete, func, literal, or_, select, tuple_, update
from sqlalchemy.orm import Session, sessionmaker

from browserfleet_api.artifacts.keys import (
    SESSION_UPLOAD_PREFIX,
    UPLOAD_PREFIX,
    UploadIdentity,
    parse_upload_key,
)
from browserfleet_api.artifacts.kinds import ArtifactKind
from browserfleet_api.artifacts.storage import (
    ArtifactStore,
    BucketMissingError,
    StorageRefusedError,
    StorageUnavailableError,
    Upload,
)
from browserfleet_api.db.models import (
    MAX_ARTIFACT_RETENTION_DAYS,
    Artifact,
    JobAttempt,
    Tenant,
)
from browserfleet_api.structured_logs import log_context

logger = logging.getLogger(__name__)

RETENTION_DAYS_ENV = "BROWSERFLEET_ARTIFACT_RETENTION_DAYS"
TRACE_RETENTION_DAYS_ENV = "BROWSERFLEET_TRACE_RETENTION_DAYS"
DEFAULT_TRACE_RETENTION_DAYS = 7
# In ``tenants.artifact_retention_days``; null there means the platform default.
KEEP_FOREVER = 0

# How long after its expiry an artifact is deleted: a download link given out just
# before the expiry works for five more minutes.
DELETE_DELAY = timedelta(minutes=10)
# How long an upload that nothing recorded is kept. Far longer than an upload is
# accepted for (``storage.UPLOAD_ACCEPTED_FOR``), so none is recorded while deleted.
UPLOAD_KEPT_FOR = timedelta(hours=24)

_PAGE = 100
# After this many failures in a row a pass asks for the bucket itself, and gives up if
# that fails too: objects that always fail must not hold up the others, and storage
# that is down must.
_FAILURES_IN_A_ROW = 3
_FAILURES_LOGGED = 5


def default_retention_days() -> int | None:
    """The platform default in days, or ``None`` to keep artifacts forever."""
    return _days_setting(RETENTION_DAYS_ENV, unset="to keep artifacts forever")


def trace_retention_days() -> int:
    """The most days a trace is kept, whatever the tenant's own period says."""
    days = _days_setting(
        TRACE_RETENTION_DAYS_ENV, unset=f"for {DEFAULT_TRACE_RETENTION_DAYS} days"
    )
    return DEFAULT_TRACE_RETENTION_DAYS if days is None else days


def _days_setting(name: str, *, unset: str) -> int | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        days = int(raw)
    except ValueError:
        days = 0
    # At least a day: the metrics exporter counts the artifacts of the day (ADR-0011).
    if not 1 <= days <= MAX_ARTIFACT_RETENTION_DAYS:
        raise ValueError(
            f"{name} must be a whole number of days from 1 to "
            f"{MAX_ARTIFACT_RETENTION_DAYS}, or unset {unset}"
        )
    return days


def log_retention_default() -> None:
    days = default_retention_days()
    if days is None:
        logger.info(
            "artifacts are kept forever unless their tenant has a retention period: "
            "%s is not set",
            RETENTION_DAYS_ENV,
        )
    else:
        logger.info(
            "artifacts are kept for %d day(s) unless their tenant has another "
            "retention period",
            days,
        )
    logger.info("traces are kept for at most %d day(s)", trace_retention_days())


def kept_days(tenant_days: int | None) -> int | None:
    """How long a new artifact is kept, or ``None`` for forever.

    ``tenant_days`` is ``tenants.artifact_retention_days``.
    """
    days = default_retention_days() if tenant_days is None else tenant_days
    return None if days == KEEP_FOREVER else days


def trace_kept_days(tenant_days: int | None) -> int:
    """How long a new trace is kept. It always expires: it is a store of logins.

    A shorter period of the tenant, or the platform's, holds for it too.
    """
    days, limit = kept_days(tenant_days), trace_retention_days()
    return limit if days is None else min(days, limit)


def new_artifact_expiry(
    session: Session, tenant_id: UUID, kind: ArtifactKind | None = None
) -> ColumnElement[datetime] | None:
    """When an artifact recorded in this transaction expires, by the database clock."""
    tenant_days = session.scalar(
        select(Tenant.artifact_retention_days).where(Tenant.id == tenant_id)
    )
    if kind is ArtifactKind.TRACE:
        days = trace_kept_days(tenant_days)
    else:
        days = kept_days(tenant_days)
    if days is None:
        return None
    return func.now() + timedelta(days=days)


def not_expired() -> ColumnElement[bool]:
    """The artifacts that may be shown."""
    return or_(
        Artifact.retention_until.is_(None), Artifact.retention_until > func.now()
    )


def expire_logs(session: Session, tenant_id: UUID, job_ids: Sequence[UUID]) -> int:
    """Let the logs of these jobs expire now; return of how many jobs.

    The caller holds the job rows, so no other artifact of theirs can be recorded. Never
    puts an expiry off, and waits for no artifact: one that is locked is left out.
    """
    artifacts = session.execute(
        select(Artifact.id, Artifact.job_id)
        .where(
            Artifact.tenant_id == tenant_id,
            Artifact.job_id.in_(job_ids),
            Artifact.artifact_type == ArtifactKind.LOG.value,
            not_expired(),
        )
        .with_for_update(skip_locked=True, key_share=True)
    ).all()
    if not artifacts:
        return 0
    session.execute(
        update(Artifact)
        .where(
            Artifact.tenant_id == tenant_id,
            Artifact.id.in_([artifact_id for artifact_id, _ in artifacts]),
        )
        # The clock now, for links given out until this moment. LEAST ignores a null.
        .values(
            retention_until=func.least(Artifact.retention_until, func.clock_timestamp())
        )
        .execution_options(synchronize_session=False)
    )
    return len({job_id for _, job_id in artifacts})


class ArtifactCleanUp:
    """One pass over expired artifacts and left-over uploads each time it is called.

    It holds no database connection while it talks to storage, and locks one
    ``artifacts`` row at a time and nothing else.
    """

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        store: ArtifactStore,
        *,
        stopping: Callable[[], bool] = lambda: False,
    ) -> None:
        self._session_factory = session_factory
        self._store = store
        self._stopping = stopping
        self._versioning_checked = False
        self._foreign = 0
        self._elsewhere: dict[str, int] = {}
        self._not_found = 0
        self._failures = 0
        self._failures_in_a_row = 0
        # Of the row whose unexpected error ended the last pass, for the log.
        self.failed_ids: dict[str, UUID | None] = {}

    def __call__(self) -> None:
        self._failures = self._failures_in_a_row = 0
        self.failed_ids = {}
        try:
            self._check_versioning()
            for part in (self._delete_expired, self._delete_leftovers):
                # Refused one of them (listing, say), the key may still do the other.
                try:
                    part()
                except StorageRefusedError as error:
                    logger.warning("artifact clean-up refused by storage: %s", error)
        except BucketMissingError:
            return  # created on first use: nothing is stored yet
        except StorageUnavailableError as error:
            logger.warning(
                "artifact storage unavailable, clean-up ended early: %s", error
            )
        finally:
            if self._failures:
                logger.warning(
                    "%d object(s) could not be deleted; the next clean-up tries again",
                    self._failures,
                )

    def _check_versioning(self) -> None:
        if self._versioning_checked:
            return
        try:
            keeps = self._store.keeps_old_versions()
        except BucketMissingError:
            return
        except StorageRefusedError as error:
            logger.warning(
                "could not check whether the artifact bucket keeps old versions: %s",
                error,
            )
        except StorageUnavailableError as error:
            # Asked again next time. Not a reason to end the pass: some storage
            # has no such request and answers it badly.
            logger.warning(
                "no answer whether the artifact bucket keeps old versions: %s", error
            )
            return
        else:
            if keeps:
                logger.warning(
                    "the artifact bucket keeps old versions: artifacts past their "
                    "retention stay readable by version until a rule of the bucket "
                    "expires them"
                )
        self._versioning_checked = True

    @contextmanager
    def _run_ids(
        self, *, tenant_id: UUID, job_id: UUID, attempt_id: UUID | None
    ) -> Generator[None]:
        """Log what happens to one artifact or upload with the IDs of its run."""
        ids = {"tenant_id": tenant_id, "job_id": job_id, "attempt_id": attempt_id}
        with log_context(**ids):
            try:
                yield
            except Exception:
                self.failed_ids = ids
                raise

    # -------------------------------------------------------------------- expired

    def _delete_expired(self) -> None:
        self._report_other_buckets()
        not_found = 0
        cursor: tuple[datetime, UUID] | None = None
        while not self._stopping():
            page = self._expired_page(cursor)
            for tenant_id, artifact_id, key, bucket, _, job_id, attempt_id in page:
                if self._stopping():
                    return
                try:
                    with self._run_ids(
                        tenant_id=tenant_id, job_id=job_id, attempt_id=attempt_id
                    ):
                        if bucket is None:
                            found = self._ask(key, self._store.holds)
                            not_found += found is False
                            if not found or self._stopping():
                                continue
                            # Before the object goes: a crash after that would leave
                            # a row whose object is found nowhere.
                            self._name_bucket(tenant_id, artifact_id)
                        if self._delete_object(key) and not self._stopping():
                            self._delete_row(tenant_id, artifact_id)
                except BucketMissingError as error:
                    # Not "already gone": the bucket may come back, and only these
                    # rows still say where the objects are.
                    logger.warning(
                        "expired artifacts were not deleted, the bucket does not "
                        "exist: %s",
                        error,
                    )
                    raise
            if len(page) < _PAGE:
                break
            # By key, past the ones that could not be deleted.
            cursor = (page[-1][4], page[-1][1])
        else:
            return
        if not_found and not_found != self._not_found:
            logger.warning(
                "%d expired artifact(s) with no recorded bucket were not found in the "
                "bucket %s; any rows still there are kept",
                not_found,
                self._store.bucket,
            )
        self._not_found = not_found

    def _report_other_buckets(self) -> None:
        """Say how many expired artifacts another bucket holds, when that changes."""
        with self._session_factory() as session:
            rows = session.execute(
                select(Artifact.bucket, func.count())
                .where(_due(), Artifact.bucket != self._store.bucket)
                .group_by(Artifact.bucket)
                .order_by(Artifact.bucket)
            )
            elsewhere = {name: count for name, count in rows if name is not None}
        if elsewhere and elsewhere != self._elsewhere:
            logger.warning(
                "expired artifacts in another bucket than %s are kept: %s",
                self._store.bucket,
                ", ".join(f"{count} in {name}" for name, count in elsewhere.items()),
            )
        self._elsewhere = elsewhere

    def _expired_page(
        self, after: tuple[datetime, UUID] | None
    ) -> Sequence[tuple[UUID, UUID, str, str | None, datetime, UUID, UUID | None]]:
        """Expired artifacts of every tenant, the oldest expiry first.

        Without those of another bucket: deleting there would "succeed", since an
        object that is not there counts as deleted.
        """
        query = (
            select(
                Artifact.tenant_id,
                Artifact.id,
                Artifact.object_key,
                Artifact.bucket,
                Artifact.retention_until,
                Artifact.job_id,
                Artifact.attempt_id,
            )
            .where(
                _due(),
                or_(Artifact.bucket.is_(None), Artifact.bucket == self._store.bucket),
            )
            .order_by(Artifact.retention_until, Artifact.id)
            .limit(_PAGE)
        )
        if after is not None:
            query = query.where(
                tuple_(Artifact.retention_until, Artifact.id)
                > tuple_(literal(after[0]), literal(after[1]))
            )
        with self._session_factory() as session:
            return [
                (tenant_id, artifact_id, key, bucket, until, job_id, attempt_id)
                for (
                    tenant_id,
                    artifact_id,
                    key,
                    bucket,
                    until,
                    job_id,
                    attempt_id,
                ) in session.execute(query)
                if until is not None
            ]

    def _name_bucket(self, tenant_id: UUID, artifact_id: UUID) -> None:
        with self._session_factory.begin() as session:
            session.execute(
                update(Artifact)
                .where(
                    Artifact.tenant_id == tenant_id,
                    Artifact.id == artifact_id,
                    Artifact.bucket.is_(None),
                )
                .values(bucket=self._store.bucket)
                .execution_options(synchronize_session=False)
            )

    def _delete_row(self, tenant_id: UUID, artifact_id: UUID) -> None:
        with self._session_factory.begin() as session:
            session.execute(
                delete(Artifact)
                .where(
                    Artifact.tenant_id == tenant_id,
                    Artifact.id == artifact_id,
                    _due(),
                )
                .execution_options(synchronize_session=False)
            )

    # ------------------------------------------------------------------ left over

    def _delete_leftovers(self) -> None:
        foreign = 0
        for page in batched(self._store.uploads(), _PAGE):
            foreign += self._delete_leftover_page(page)
            if self._stopping():
                return
        if foreign != self._foreign:
            logger.info(
                "%d object(s) under %s are not of a run in this database; left alone",
                foreign,
                UPLOAD_PREFIX,
            )
            self._foreign = foreign

    def _delete_leftover_page(self, page: Sequence[Upload]) -> int:
        """Delete what is left over on the page; return how many are not ours."""
        ours = [
            (upload, identity)
            for upload in page
            if (identity := parse_upload_key(upload.key)) is not None
        ]
        recorded, attempts = self._known([identity for _, identity in ours])
        # Session states have a clean-up of their own (``sessions/cleanup.py``).
        sessions = sum(u.key.startswith(SESSION_UPLOAD_PREFIX) for u in page)
        foreign = len(page) - len(ours) - sessions
        for upload, identity in ours:
            if self._stopping():
                break
            with self._run_ids(
                tenant_id=identity.tenant_id,
                job_id=identity.job_id,
                attempt_id=identity.attempt_id,
            ):
                if (identity.tenant_id, identity.artifact_id) in recorded:
                    self._delete_object(upload.key)
                elif (
                    identity.tenant_id,
                    identity.job_id,
                    identity.attempt_id,
                ) not in attempts:
                    # Another installation, or worktree, may share the bucket.
                    foreign += 1
                elif (
                    datetime.now(UTC) - upload.last_modified > UPLOAD_KEPT_FOR
                    # Read again, and after the age: one that is old by now and has no
                    # row is past being recorded, however long this process stood still.
                    and not self._known([identity])[0]
                    # The copy first: the upload is what lets a later pass find it.
                    and self._delete_object(identity.object_key)
                ):
                    self._delete_object(upload.key)
        return foreign

    def _known(
        self, identities: Sequence[UploadIdentity]
    ) -> tuple[set[tuple[UUID, UUID]], set[tuple[UUID, UUID, UUID]]]:
        """Which of them are recorded, and which are of an attempt we have."""
        if not identities:
            return set(), set()
        artifact = tuple_(Artifact.tenant_id, Artifact.id)
        attempt = tuple_(JobAttempt.tenant_id, JobAttempt.job_id, JobAttempt.id)
        with self._session_factory() as session:
            recorded = session.execute(
                select(Artifact.tenant_id, Artifact.id).where(
                    artifact.in_([(i.tenant_id, i.artifact_id) for i in identities])
                )
            )
            attempts = session.execute(
                select(JobAttempt.tenant_id, JobAttempt.job_id, JobAttempt.id).where(
                    attempt.in_(
                        [(i.tenant_id, i.job_id, i.attempt_id) for i in identities]
                    )
                )
            )
            return {(t, a) for t, a in recorded}, {(t, j, a) for t, j, a in attempts}

    # --------------------------------------------------------------------- shared

    def _delete_object(self, key: str) -> bool:
        """Whether the object is gone. Raises once storage seems to be down."""

        def delete_it(key: str) -> bool:
            self._store.delete(key)
            return True

        return self._ask(key, delete_it) is True

    def _ask(self, key: str, request: Callable[[str], bool]) -> bool | None:
        """The answer about one object, or ``None`` if there was none.

        Raises once storage seems to be down.
        """
        try:
            answer = request(key)
        except StorageRefusedError as error:
            self._failures_in_a_row = 0  # it did answer
            self._note_failure(key, error)
            return None
        except StorageUnavailableError as error:
            self._failures_in_a_row += 1
            self._note_failure(key, error)
            if self._failures_in_a_row >= _FAILURES_IN_A_ROW:
                # Refused is an answer too.
                with suppress(StorageRefusedError):
                    self._store.check_bucket()
                self._failures_in_a_row = 0
            return None
        self._failures_in_a_row = 0
        return answer

    def _note_failure(self, key: str, error: Exception) -> None:
        self._failures += 1
        if self._failures <= _FAILURES_LOGGED:
            logger.warning("could not check or delete the object %s: %s", key, error)


def _due() -> ColumnElement[bool]:
    return Artifact.retention_until <= func.now() - DELETE_DELAY


class CleanUpThread(threading.Thread):
    """Runs the clean-up beside the API until stopped.

    A daemon thread of its own: storage can take long to answer, and neither a
    request, the shutdown nor the exit of the process may wait for it.
    """

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        store: ArtifactStore,
        *,
        interval_seconds: float,
    ) -> None:
        super().__init__(name="artifact-clean-up", daemon=True)
        self._stop_asked = threading.Event()
        self._interval = interval_seconds
        self._clean_up = ArtifactCleanUp(
            session_factory, store, stopping=self._stop_asked.is_set
        )

    def run(self) -> None:
        while not self._stop_asked.wait(self._interval):
            try:
                self._clean_up()
            except Exception:
                # A database outage must not end clean-up for the process's life.
                if not self._stop_asked.is_set():
                    with log_context(**self._clean_up.failed_ids):
                        logger.exception(
                            "artifact clean-up failed; retrying next interval"
                        )

    def stop(self) -> None:
        """Ask it to end after the storage request it is in, without waiting."""
        self._stop_asked.set()
