"""The pass that finishes and tidies what runs leave of sessions (ADR-0020).

It checks uploads that no process has checked (the API stopped, or storage did not
answer), ends the holds that ran out, expires sessions and destroys their keys, and
deletes objects that are of no more use. Every step can be repeated, so each API
process runs one and a crash at any point is finished by the next pass.

It works across all tenants, as the artifact clean-up does, and never holds a database
lock while it talks to storage.
"""

import logging
import threading
from collections.abc import Callable, Generator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from itertools import batched
from uuid import UUID

from sqlalchemy import and_, delete, exists, func, literal, or_, select, tuple_
from sqlalchemy.orm import Session, sessionmaker

from browserfleet_api.artifacts.keys import (
    parse_session_upload_key,
    session_object_key,
    upload_key,
)
from browserfleet_api.artifacts.storage import (
    ArtifactStore,
    BucketMissingError,
    StorageRefusedError,
    StorageUnavailableError,
    Upload,
)
from browserfleet_api.audit.actions import Action
from browserfleet_api.audit.log import SYSTEM, record
from browserfleet_api.db.models import BrowserSession, SessionLease, SessionSnapshot
from browserfleet_api.sessions.keys import KeyProvider
from browserfleet_api.sessions.leases import (
    LeaseOutcome,
    active_lease,
    end_lease,
    find_overdue_saves,
    lock_session,
    unusable_reason,
)
from browserfleet_api.sessions.snapshots import check_upload

logger = logging.getLogger(__name__)

# Well inside ``leases.SAVE_HOLD``, so that an upload left by a stopped process is
# checked before its hold ends.
SESSION_CLEAN_UP_INTERVAL_SECONDS = 30.0
# A discarded snapshot is deleted this long after it was made: by then its upload link
# has run out (at most 65 minutes) and no check of it can still copy it.
DISCARDED_KEPT_FOR = timedelta(hours=2)
# An upload that no row names.
UNKNOWN_UPLOAD_KEPT_FOR = timedelta(hours=24)

_PAGE = 100
# What says that storage cannot be used at all: it ends the deleting.
_STORAGE_GONE = (BucketMissingError, StorageUnavailableError)


@contextmanager
def _one(
    what: str, item: object, *, ends_pass: tuple[type[Exception], ...] = ()
) -> Generator[None]:
    """One item's work: what fails there must not keep the others from theirs."""
    try:
        yield
    except ends_pass:
        raise
    except Exception:
        logger.exception("session clean-up could not %s %s; going on", what, item)


class SessionCleanUp:
    """One pass each time it is called."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        store: ArtifactStore,
        keys: KeyProvider | None,
        *,
        stopping: Callable[[], bool] = lambda: False,
    ) -> None:
        self._session_factory = session_factory
        self._store = store
        self._keys = keys
        self._stopping = stopping

    def __call__(self) -> None:
        for part in (
            self._check_uploads,
            self._refuse_overdue,
            self._expire_sessions,
            self._discard_unusable,
        ):
            if self._stopping():
                return
            part()
        for part in (self._delete_discarded, self._delete_leftovers):
            if self._stopping():
                return
            try:
                part()
            except BucketMissingError:
                return  # created on first use: nothing is stored yet
            except StorageRefusedError as error:
                logger.warning("session clean-up refused by storage: %s", error)
            except StorageUnavailableError as error:
                logger.warning(
                    "storage unavailable, session clean-up ended early: %s", error
                )
                return

    def _check_uploads(self) -> None:
        if self._keys is None:
            return
        with self._session_factory() as session:
            waiting = session.execute(
                select(SessionLease.tenant_id, SessionLease.job_id)
                .join(
                    SessionSnapshot,
                    and_(
                        SessionSnapshot.tenant_id == SessionLease.tenant_id,
                        SessionSnapshot.session_id == SessionLease.session_id,
                        SessionSnapshot.attempt_id == SessionLease.attempt_id,
                    ),
                )
                .where(
                    SessionLease.status == "active",
                    SessionSnapshot.status == "declared",
                )
                .order_by(SessionLease.expires_at)
                .limit(_PAGE)
            ).all()
        for tenant_id, job_id in waiting:
            if self._stopping():
                return
            with _one("check the upload of job", job_id):
                check_upload(
                    self._session_factory,
                    self._store,
                    self._keys,
                    tenant_id=tenant_id,
                    job_id=job_id,
                    stopping=self._stopping,
                )

    def _refuse_overdue(self) -> None:
        with self._session_factory() as session:
            overdue = [
                (lease.tenant_id, lease.job_id, lease.attempt_id, lease.session_id)
                for lease in find_overdue_saves(session, limit=_PAGE)
            ]
        for tenant_id, job_id, attempt_id, session_id in overdue:
            if attempt_id is None or self._stopping():
                continue
            with (
                _one("end the overdue save of session", session_id),
                self._session_factory.begin() as session,
            ):
                ended = end_lease(
                    session,
                    tenant_id=tenant_id,
                    job_id=job_id,
                    attempt_id=attempt_id,
                    outcome=LeaseOutcome.REFUSED,
                )
                if ended:
                    logger.warning(
                        "the upload of session %s by job %s was not accepted in "
                        "time; its last state stays",
                        session_id,
                        job_id,
                    )

    def _expire_sessions(self) -> None:
        idle_ends = func.coalesce(
            BrowserSession.last_used_at, BrowserSession.created_at
        ) + func.make_interval(0, 0, 0, 0, 0, 0, BrowserSession.idle_timeout_seconds)
        with self._session_factory() as session:
            due = session.execute(
                select(BrowserSession.tenant_id, BrowserSession.id)
                .where(
                    BrowserSession.status == "available",
                    or_(
                        BrowserSession.expires_at <= func.now(),
                        idle_ends <= func.now(),
                    ),
                    ~exists().where(
                        SessionLease.tenant_id == BrowserSession.tenant_id,
                        SessionLease.session_id == BrowserSession.id,
                        SessionLease.status == "active",
                    ),
                )
                .limit(_PAGE)
            ).all()
        for tenant_id, session_id in due:
            if self._stopping():
                return
            with (
                _one("expire session", session_id),
                self._session_factory.begin() as session,
            ):
                browser_session = lock_session(session, tenant_id, session_id)
                now = session.scalars(select(func.clock_timestamp())).one()
                # Again: it may have been taken or revoked meanwhile.
                if (
                    browser_session is None
                    or browser_session.status != "available"
                    or unusable_reason(browser_session, now) != "expired"
                    or active_lease(session, tenant_id, session_id) is not None
                ):
                    continue
                browser_session.status = "expired"
                for snapshot in session.scalars(
                    select(SessionSnapshot).where(
                        SessionSnapshot.tenant_id == tenant_id,
                        SessionSnapshot.session_id == session_id,
                    )
                ):
                    snapshot.status = "discarded"
                    snapshot.wrapped_key = None
                record(
                    session,
                    SYSTEM,
                    tenant_id=tenant_id,
                    action=Action.SESSION_EXPIRED,
                    target_id=session_id,
                )

    def _discard_unusable(self) -> None:
        """Destroy the keys of what nothing can use: left by a revocation, a reset or
        a run that ended. What a run still holds is left for it."""
        held = exists().where(
            SessionLease.tenant_id == SessionSnapshot.tenant_id,
            SessionLease.session_id == SessionSnapshot.session_id,
            SessionLease.attempt_id == SessionSnapshot.attempt_id,
            SessionLease.status == "active",
        )
        unusable = and_(
            SessionSnapshot.status != "discarded",
            ~held,
            or_(
                SessionSnapshot.status.in_(("pending", "declared")),
                exists().where(
                    BrowserSession.tenant_id == SessionSnapshot.tenant_id,
                    BrowserSession.id == SessionSnapshot.session_id,
                    or_(
                        BrowserSession.status != "available",
                        BrowserSession.generation != SessionSnapshot.generation,
                    ),
                ),
            ),
        )
        with self._session_factory() as session:
            found = session.execute(
                select(SessionSnapshot.tenant_id, SessionSnapshot.session_id)
                .where(unusable)
                .distinct()
                .limit(_PAGE)
            ).all()
        for tenant_id, session_id in found:
            if self._stopping():
                return
            with (
                _one("destroy the unusable keys of session", session_id),
                self._session_factory.begin() as session,
            ):
                lock_session(session, tenant_id, session_id)
                # Read again under the lock, which every change of a snapshot takes.
                for snapshot in session.scalars(
                    select(SessionSnapshot).where(
                        SessionSnapshot.tenant_id == tenant_id,
                        SessionSnapshot.session_id == session_id,
                        unusable,
                    )
                ):
                    snapshot.status = "discarded"
                    snapshot.wrapped_key = None

    def _delete_discarded(self) -> None:
        cursor: tuple[datetime, UUID] | None = None
        while not self._stopping():
            query = (
                select(
                    SessionSnapshot.tenant_id,
                    SessionSnapshot.id,
                    SessionSnapshot.object_key,
                    SessionSnapshot.created_at,
                )
                .where(
                    SessionSnapshot.status == "discarded",
                    SessionSnapshot.created_at < func.now() - DISCARDED_KEPT_FOR,
                    or_(
                        SessionSnapshot.bucket.is_(None),
                        SessionSnapshot.bucket == self._store.bucket,
                    ),
                )
                .order_by(SessionSnapshot.created_at, SessionSnapshot.id)
                .limit(_PAGE)
            )
            if cursor is not None:
                query = query.where(
                    tuple_(SessionSnapshot.created_at, SessionSnapshot.id)
                    > tuple_(literal(cursor[0]), literal(cursor[1]))
                )
            with self._session_factory() as session:
                page = session.execute(query).all()
            for tenant_id, snapshot_id, object_key, _ in page:
                if self._stopping():
                    return
                with _one("delete snapshot", snapshot_id, ends_pass=_STORAGE_GONE):
                    # The objects first: the row is what says where they are.
                    if not self._delete_objects(object_key):
                        continue
                    with self._session_factory.begin() as session:
                        session.execute(
                            delete(SessionSnapshot).where(
                                SessionSnapshot.tenant_id == tenant_id,
                                SessionSnapshot.id == snapshot_id,
                                SessionSnapshot.status == "discarded",
                            )
                        )
            if len(page) < _PAGE:
                return
            cursor = (page[-1][3], page[-1][1])

    def _delete_leftovers(self) -> None:
        for page in batched(self._store.session_uploads(), _PAGE):
            if self._stopping():
                return
            self._delete_leftover_page(page)

    def _delete_leftover_page(self, page: tuple[Upload, ...]) -> None:
        named = [
            (upload, ids)
            for upload in page
            if (ids := parse_session_upload_key(upload.key)) is not None
        ]
        if not named:
            return
        with self._session_factory() as session:
            status = {
                (tenant_id, snapshot_id): value
                for tenant_id, snapshot_id, value in session.execute(
                    select(
                        SessionSnapshot.tenant_id,
                        SessionSnapshot.id,
                        SessionSnapshot.status,
                    ).where(
                        tuple_(SessionSnapshot.tenant_id, SessionSnapshot.id).in_(
                            [(tenant, snapshot) for _, (tenant, _, snapshot) in named]
                        )
                    )
                )
            }
            ours = {
                (tenant_id, session_id)
                for tenant_id, session_id in session.execute(
                    select(BrowserSession.tenant_id, BrowserSession.id).where(
                        tuple_(BrowserSession.tenant_id, BrowserSession.id).in_(
                            [(tenant, found) for _, (tenant, found, _) in named]
                        )
                    )
                )
            }
        for upload, (tenant_id, session_id, snapshot_id) in named:
            if self._stopping():
                return
            found = status.get((tenant_id, snapshot_id))
            with _one("delete an upload of session", session_id, ends_pass=_STORAGE_GONE):
                if found == "current":
                    self._delete_object(upload.key)
                elif (
                    found is None
                    # Another installation, or worktree, may share the bucket.
                    and (tenant_id, session_id) in ours
                    and datetime.now(UTC) - upload.last_modified
                    > UNKNOWN_UPLOAD_KEPT_FOR
                ):
                    self._delete_objects(
                        session_object_key(
                            tenant_id=tenant_id,
                            session_id=session_id,
                            snapshot_id=snapshot_id,
                        )
                    )

    def _delete_objects(self, object_key: str) -> bool:
        """The kept copy, then the upload, which is what lets a later pass find it."""
        return self._delete_object(object_key) and self._delete_object(
            upload_key(object_key)
        )

    def _delete_object(self, key: str) -> bool:
        """Whether it is gone. Storage that is down ends the pass."""
        try:
            self._store.delete(key)
        except StorageRefusedError as error:
            logger.warning("could not delete the object %s: %s", key, error)
            return False
        return True


class SessionCleanUpThread(threading.Thread):
    """Runs the session clean-up beside the API until stopped.

    A daemon thread, as ``artifacts.retention.CleanUpThread`` is. Start it in every API
    process that has artifact storage; ``keys`` None means uploads are not checked
    here.
    """

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        store: ArtifactStore,
        keys: KeyProvider | None,
        *,
        interval_seconds: float = SESSION_CLEAN_UP_INTERVAL_SECONDS,
    ) -> None:
        super().__init__(name="session-clean-up", daemon=True)
        self._stop_asked = threading.Event()
        self._interval = interval_seconds
        self._clean_up = SessionCleanUp(
            session_factory, store, keys, stopping=self._stop_asked.is_set
        )

    def run(self) -> None:
        while not self._stop_asked.wait(self._interval):
            try:
                self._clean_up()
            except Exception:
                # A database outage must not end clean-up for the process's life.
                if not self._stop_asked.is_set():
                    logger.exception("session clean-up failed; retrying next interval")

    def stop(self) -> None:
        """Ask it to end after the storage request it is in, without waiting."""
        self._stop_asked.set()
