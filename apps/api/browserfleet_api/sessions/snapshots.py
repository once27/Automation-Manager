"""The two ends of a run's saved state: what it is given, and what it leaves (ADR-0020).

The grant: a granted persistent run is sent a link and the data key of the current
state, and a link and a new data key for the next one. Both are built when the message
is sent: they are never stored, queued or logged.

The check: the worker's upload replaces the good state only after the API has copied it
out of the worker's reach, compared it with what was reported and opened it. The
plaintext is thrown away at once. Until then, and whatever fails, the last good state
stays.

Neither holds a database lock while it talks to storage.
"""

import base64
import hashlib
import logging
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import timedelta
from uuid import UUID, uuid4

from pydantic import SecretStr, ValidationError
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from browserfleet_api.artifacts.keys import session_object_key, upload_key
from browserfleet_api.artifacts.kinds import KindRules
from browserfleet_api.artifacts.storage import (
    ArtifactStore,
    BucketMissingError,
    StorageRefusedError,
    StorageUnavailableError,
    UploadRefusedError,
)
from browserfleet_api.audit.actions import Action
from browserfleet_api.audit.log import SYSTEM, record
from browserfleet_api.db.models import Job, JobAttempt, SessionSnapshot
from browserfleet_api.sessions.crypto import (
    MAX_SEALED_BYTES,
    SealError,
    associated_data,
    new_data_key,
    open_sealed,
)
from browserfleet_api.sessions.keys import KeyProvider, SessionKeyError
from browserfleet_api.sessions.leases import (
    LeaseOutcome,
    declared_snapshot_of_job,
    end_lease,
    lease_of_attempt,
    lock_session,
)
from browserfleet_api.workers.protocol import (
    SessionBinding,
    SessionGrant,
    SessionRestore,
    SessionSave,
)

logger = logging.getLogger(__name__)

DOWNLOAD_LINK_LIFETIME = timedelta(minutes=5)
# The upload comes after the run: its timeout, and time to pack and send.
_UPLOAD_LINK_MARGIN_SECONDS = 300
_LONGEST_RUN_SECONDS = 3600
_CHECK_SECONDS = 30.0

_SEALED_RULES = KindRules(
    max_bytes=MAX_SEALED_BYTES,
    content_type="application/octet-stream",
    deadline_seconds=_CHECK_SECONDS,
    content_check=lambda: lambda part, last: True,  # ciphertext: nothing to see
    large=True,
)


@dataclass(frozen=True, slots=True)
class GrantMaterial:
    """What the answer to ``job.accepted`` adds for a persistent run.

    ``run`` false: the run must not begin, and its attempt is to be ended as never
    started. A state whose data key does not open is one such case: most likely the
    key file is the wrong one, which is this server's fault, so the session is not
    flagged and its state stays. ``grant`` is None then, and for a job without a
    session.
    """

    run: bool = True
    grant: SessionGrant | None = field(default=None, repr=False)


NO_SESSION = GrantMaterial()
_REFUSED = GrantMaterial(run=False)


@dataclass(frozen=True, slots=True)
class _Stored:
    """One version of a state: where it is and its data key."""

    object_key: str
    version: int
    data_key: bytes = field(repr=False)


@dataclass(frozen=True, slots=True)
class _Prepared:
    session_id: UUID
    generation: int
    browser: str
    origins: list[str]
    restore: _Stored | None
    save: _Stored


def session_grant(
    session_factory: sessionmaker[Session],
    store: ArtifactStore | None,
    keys: KeyProvider | None,
    *,
    tenant_id: UUID,
    worker_id: UUID,
    job_id: UUID,
    dispatch_id: UUID,
    lease_id: UUID,
) -> GrantMaterial:
    """For a run that was just granted. Uses the network: call with no locks held.

    A repeat gets the same keys and version, with newly signed links.
    """
    with session_factory() as session:
        run = session.execute(
            select(Job.session_id, Job.timeout_seconds, JobAttempt.id)
            .join(
                JobAttempt,
                (JobAttempt.tenant_id == Job.tenant_id) & (JobAttempt.job_id == Job.id),
            )
            .where(
                Job.tenant_id == tenant_id,
                Job.id == job_id,
                JobAttempt.worker_id == worker_id,
                JobAttempt.dispatch_id == dispatch_id,
                JobAttempt.lease_id == lease_id,
            )
        ).one_or_none()
    if run is None:
        return _REFUSED
    session_id, timeout_seconds, attempt_id = run
    if session_id is None:
        return NO_SESSION

    def refused(why: str) -> GrantMaterial:
        logger.warning("session %s is not given to job %s: %s", session_id, job_id, why)
        return _REFUSED

    if store is None or keys is None:
        return refused("this API process has no storage or no session keys")
    if not store.ensure_bucket():
        return refused("storage does not answer")
    try:
        with session_factory.begin() as session:
            prepared = _prepare(
                session,
                store,
                keys,
                tenant_id=tenant_id,
                session_id=session_id,
                job_id=job_id,
                attempt_id=attempt_id,
                worker_id=worker_id,
            )
    except SessionKeyError:
        return refused("a master key is not in this process's key file")
    except SealError:
        logger.error(
            "the data key of session %s cannot be opened: is the key file the one "
            "it was saved with?",
            session_id,
        )
        return _REFUSED
    if prepared is None:
        return refused("it was revoked, has expired or is no longer this run's")

    def key_of(stored: _Stored) -> SecretStr:
        return SecretStr(base64.b64encode(stored.data_key).decode())

    upload_seconds = (
        min(timeout_seconds, _LONGEST_RUN_SECONDS) + _UPLOAD_LINK_MARGIN_SECONDS
    )
    restore = prepared.restore
    try:
        grant = SessionGrant(
            session_id=prepared.session_id,
            associated=SessionBinding(
                tenant_id=tenant_id, generation=prepared.generation
            ),
            browser=prepared.browser,
            origins=prepared.origins,
            restore=None
            if restore is None
            else SessionRestore(
                url=store.worker_download_url(
                    restore.object_key, expires=DOWNLOAD_LINK_LIFETIME
                ),
                key=key_of(restore),
                version=restore.version,
            ),
            save=SessionSave(
                url=store.upload_url(
                    prepared.save.object_key,
                    expires=timedelta(seconds=upload_seconds),
                ),
                key=key_of(prepared.save),
                version=prepared.save.version,
            ),
        )
    except ValidationError:
        return refused("its stored browser or websites do not fit a grant")
    return GrantMaterial(grant=grant)


def _prepare(
    session: Session,
    store: ArtifactStore,
    keys: KeyProvider,
    *,
    tenant_id: UUID,
    session_id: UUID,
    job_id: UUID,
    attempt_id: UUID,
    worker_id: UUID,
) -> _Prepared | None:
    """Under the session lock: check it again and make the attempt's pending upload."""
    browser_session = lock_session(session, tenant_id, session_id)
    lease = lease_of_attempt(session, tenant_id, job_id, attempt_id)
    if browser_session is None or lease is None or lease.status != "active":
        return None
    now = session.scalars(select(func.clock_timestamp())).one()
    ends = browser_session.expires_at
    # Not the idle time: a session in use is not idle.
    if browser_session.status != "available" or (ends is not None and now >= ends):
        return None
    if browser_session.restore_failed_at is not None:  # waits for a reset
        return None

    def opened(snapshot: SessionSnapshot, wrapped: bytes) -> _Stored:
        data_key = keys.unwrap(
            snapshot.key_id,
            wrapped,
            associated_data(
                tenant_id=tenant_id,
                session_id=session_id,
                generation=snapshot.generation,
                version=snapshot.version,
            ),
        )
        return _Stored(snapshot.object_key, snapshot.version, data_key)

    pending = session.scalars(
        select(SessionSnapshot).where(
            SessionSnapshot.tenant_id == tenant_id,
            SessionSnapshot.session_id == session_id,
            SessionSnapshot.attempt_id == attempt_id,
        )
    ).one_or_none()
    if pending is not None and (
        pending.status != "pending" or pending.wrapped_key is None
    ):
        return None
    generation = browser_session.generation if pending is None else pending.generation
    current = session.scalars(
        select(SessionSnapshot).where(
            SessionSnapshot.tenant_id == tenant_id,
            SessionSnapshot.session_id == session_id,
            SessionSnapshot.status == "current",
            SessionSnapshot.generation == generation,
        )
    ).one_or_none()
    restore = None
    if current is not None and current.wrapped_key is not None:
        restore = opened(current, current.wrapped_key)

    if pending is not None and pending.wrapped_key is not None:
        save = opened(pending, pending.wrapped_key)
    else:
        version = 1 + max(
            int(browser_session.storage_version or 0),
            0 if current is None else current.version,
        )
        snapshot_id = uuid4()
        data_key = new_data_key()
        key_id, wrapped = keys.wrap(
            data_key,
            associated_data(
                tenant_id=tenant_id,
                session_id=session_id,
                generation=generation,
                version=version,
            ),
        )
        object_key = session_object_key(
            tenant_id=tenant_id, session_id=session_id, snapshot_id=snapshot_id
        )
        session.add(
            SessionSnapshot(
                id=snapshot_id,
                tenant_id=tenant_id,
                session_id=session_id,
                generation=generation,
                version=version,
                object_key=object_key,
                bucket=store.bucket,
                key_id=key_id,
                wrapped_key=wrapped,
                attempt_id=attempt_id,
            )
        )
        record(
            session,
            SYSTEM,
            tenant_id=tenant_id,
            action=Action.SESSION_USED,
            target_id=session_id,
            job_id=job_id,
            worker_id=worker_id,
        )
        save = _Stored(object_key, version, data_key)
    return _Prepared(
        session_id=session_id,
        generation=generation,
        browser=browser_session.browser,
        origins=list(browser_session.allowed_origins),
        restore=restore,
        save=save,
    )


@dataclass(frozen=True, slots=True)
class _Declared:
    """What was read of a declared upload, to check it with no transaction open."""

    snapshot_id: UUID
    session_id: UUID
    attempt_id: UUID
    generation: int
    version: int
    object_key: str
    size_bytes: int
    checksum: str
    key_id: str
    wrapped_key: bytes = field(repr=False)


def check_upload(
    session_factory: sessionmaker[Session],
    store: ArtifactStore,
    keys: KeyProvider,
    *,
    tenant_id: UUID,
    job_id: UUID,
    stopping: Callable[[], bool] = lambda: False,
) -> None:
    """Make the declared upload of this job the session's state, if it is good.

    Safe to repeat and to run twice at once. When storage does not answer or the
    master key is not here, nothing changes: the clean-up tries again until the lease's
    hold ends.
    """
    with session_factory() as session:
        snapshot = declared_snapshot_of_job(session, tenant_id, job_id)
        if (
            snapshot is None
            or snapshot.wrapped_key is None
            or snapshot.size_bytes is None
            or snapshot.checksum is None
        ):
            return
        declared = _Declared(
            snapshot_id=snapshot.id,
            session_id=snapshot.session_id,
            attempt_id=snapshot.attempt_id,
            generation=snapshot.generation,
            version=snapshot.version,
            object_key=snapshot.object_key,
            size_bytes=snapshot.size_bytes,
            checksum=snapshot.checksum,
            key_id=snapshot.key_id,
            wrapped_key=snapshot.wrapped_key,
        )
    try:
        _open_upload(store, keys, tenant_id, declared)
    except SessionKeyError:
        logger.warning(
            "the upload of session %s waits: its master key is not in this process",
            declared.session_id,
        )
        return
    except StorageUnavailableError as error:
        logger.warning(
            "the upload of session %s could not be read yet: %s",
            declared.session_id,
            error,
        )
        return
    except (UploadRefusedError, SealError) as error:
        # Both have texts of their own that hold nothing of the object.
        logger.warning(
            "the upload of session %s by job %s is refused, its last state stays: %s",
            declared.session_id,
            job_id,
            error,
        )
        with session_factory.begin() as session:
            end_lease(
                session,
                tenant_id=tenant_id,
                job_id=job_id,
                attempt_id=declared.attempt_id,
                outcome=LeaseOutcome.REFUSED,
            )
        return
    if stopping():
        return
    with session_factory.begin() as session:
        promoted = _promote(session, store, tenant_id, job_id, declared)
    if promoted:
        # The holding copy is of no more use; the clean-up deletes what stays.
        with suppress(BucketMissingError, StorageRefusedError, StorageUnavailableError):
            store.delete(upload_key(declared.object_key))


def _open_upload(
    store: ArtifactStore, keys: KeyProvider, tenant_id: UUID, declared: _Declared
) -> None:
    """Put the upload in place and prove that it opens. Keeps no plaintext."""
    associated = associated_data(
        tenant_id=tenant_id,
        session_id=declared.session_id,
        generation=declared.generation,
        version=declared.version,
    )
    data_key = keys.unwrap(declared.key_id, declared.wrapped_key, associated)
    # Copied to the key that no link can write to, only if it is what was reported.
    store.take(
        declared.object_key,
        _SEALED_RULES,
        size_bytes=declared.size_bytes,
        checksum=declared.checksum,
    )
    sealed = store.read(
        declared.object_key,
        max_bytes=MAX_SEALED_BYTES,
        deadline_seconds=_CHECK_SECONDS,
    )
    if f"sha256:{hashlib.sha256(sealed).hexdigest()}" != declared.checksum:
        raise UploadRefusedError("the stored copy is not what the worker declared")
    open_sealed(sealed, data_key, associated)


def _promote(
    session: Session,
    store: ArtifactStore,
    tenant_id: UUID,
    job_id: UUID,
    declared: _Declared,
) -> bool:
    """Under the session lock: move the pointer, unless the run lost its right to."""
    browser_session = lock_session(session, tenant_id, declared.session_id)
    lease = lease_of_attempt(session, tenant_id, job_id, declared.attempt_id)
    if browser_session is None or lease is None or lease.status != "active":
        return False
    snapshot = session.scalars(
        select(SessionSnapshot)
        .where(
            SessionSnapshot.tenant_id == tenant_id,
            SessionSnapshot.id == declared.snapshot_id,
            SessionSnapshot.status == "declared",
        )
        .execution_options(populate_existing=True)
    ).one_or_none()
    if snapshot is None:
        return False
    now = session.scalars(select(func.clock_timestamp())).one()
    ends = browser_session.expires_at
    if (
        browser_session.status != "available"
        or browser_session.generation != declared.generation
        or (ends is not None and now >= ends)
    ):
        end_lease(
            session,
            tenant_id=tenant_id,
            job_id=job_id,
            attempt_id=declared.attempt_id,
            outcome=LeaseOutcome.SUPERSEDED,
        )
        return False
    for old in session.scalars(
        select(SessionSnapshot).where(
            SessionSnapshot.tenant_id == tenant_id,
            SessionSnapshot.session_id == declared.session_id,
            SessionSnapshot.status == "current",
        )
    ):
        old.status = "discarded"
        old.wrapped_key = None
    session.flush()  # first: a session has one current snapshot at a time
    snapshot.status = "current"
    snapshot.bucket = store.bucket
    browser_session.storage_ref = declared.object_key
    browser_session.storage_version = str(declared.version)
    session.flush()
    end_lease(
        session,
        tenant_id=tenant_id,
        job_id=job_id,
        attempt_id=declared.attempt_id,
        outcome=LeaseOutcome.SAVED,
        saved_version=declared.version,
    )
    record(
        session,
        SYSTEM,
        tenant_id=tenant_id,
        action=Action.SESSION_STATE_SAVED,
        target_id=declared.session_id,
        job_id=job_id,
        version=declared.version,
    )
    return True
