"""Deliver dispatch and control messages to the sockets this API process holds.

Each API process owns one exclusive queue bound to the ``worker_id`` of every
worker whose socket it holds (D1). A message reaches every process with a binding
for that worker; only the one whose connection matches the database sends it, the
others drop it. A message is only ever a pointer: the dispatch is built from
PostgreSQL here, so job input and upload URLs never travel through the broker (D2).
Delivery is at-least-once, so everything here is safe to repeat (ADR-0004).
"""

import asyncio
import logging
import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.orm import Session, sessionmaker

from browserfleet_api.artifacts.kinds import ArtifactKind, artifact_kinds
from browserfleet_api.artifacts.storage import ArtifactStore
from browserfleet_api.broker.messages import (
    CancelMessage,
    ControlMessage,
    DispatchMessage,
    MalformedMessage,
    parse_message,
)
from browserfleet_api.broker.transport import (
    ConnectConsumer,
    ConsumerConnection,
    Delivery,
)
from browserfleet_api.db.models import (
    Job,
    JobAttempt,
    Tenant,
    Worker,
    Workflow,
    WorkflowFamily,
)
from browserfleet_api.jobs.dispatch_message import (
    DispatchTooLarge,
    add_context,
    add_upload,
    build_payload,
    declares_checksums,
    declares_feature,
    encode,
    runs_with_leases,
    takes_context,
    uploads_after_result,
)
from browserfleet_api.jobs.service import seconds_until_deadline
from browserfleet_api.scheduler.eligibility import secret_names_of
from browserfleet_api.structured_logs import bind_log_context, log_context
from browserfleet_api.tracing import record_span, trace_id_if_traced
from browserfleet_api.workers.connections import WorkerConnectionRegistry
from browserfleet_api.workers.disabling import (
    disconnect_disabled_worker,
    disconnect_ended_credential,
)
from browserfleet_api.workers.protocol import (
    CANCEL_REQUESTED_REASON,
    FEATURE_JOB_CANCEL,
    JobCancelPayload,
    job_cancel_envelope,
    server_envelope,
)
from browserfleet_api.workers.provisioning import credential_works
from browserfleet_api.workflow_checksums import (
    ChecksumMode,
    checksum_mode,
    reported_checksums,
)

logger = logging.getLogger(__name__)

SEND_TIMEOUT_SECONDS = 10.0
TRANSIENT_RETRY_SECONDS = 1.0
CONSUMER_RETRY_SECONDS = 5.0
RECONCILE_SECONDS = 5.0
_TRANSIENT = (OperationalError, InterfaceError, PoolTimeout)


@dataclass(frozen=True, slots=True)
class _Plan:
    """What the database says about a dispatch, copied out of the session."""

    message: DispatchMessage
    attempt_id: UUID
    attempt_number: int
    lease_expires_at: Any
    workflow_name: str
    workflow_version: str
    execution_config: dict[str, Any]
    timeout_seconds: Any
    input_payload: dict[str, Any]
    artifact_policy: dict[str, Any]
    ask_checksum: bool
    artifact_kinds: tuple[ArtifactKind, ...]
    give_context: bool
    secret_refs: dict[str, str]


def plan_dispatch(
    session_factory: sessionmaker[Session],
    message: DispatchMessage,
    *,
    connection_id: UUID,
    credential_id: UUID,
) -> _Plan | str:
    """Re-read everything the dispatch depends on. A string is the reason to drop it.

    Reads only, with no lock held afterwards. A change after this read is caught by
    the grant (slice 2): a worker is never run for a lease that is no longer current.
    """
    with session_factory() as session:
        tenant = message.tenant_id
        active = session.scalar(select(Tenant.status).where(Tenant.id == tenant))
        if active != "active":
            return "the tenant is not active"
        worker = session.scalar(
            select(Worker).where(
                Worker.tenant_id == tenant, Worker.id == message.worker_id
            )
        )
        if worker is None:
            return "no such worker"
        if worker.status not in ("ONLINE", "BUSY"):
            return f"the worker is {worker.status}"
        if worker.connection_id != connection_id:
            return "the worker is connected elsewhere"
        # The socket may still be open for a moment, and must not get job input.
        if not credential_works(
            session,
            tenant_id=tenant,
            worker_id=worker.id,
            credential_id=credential_id,
        ):
            return "the credential of the connection has ended"
        if not runs_with_leases(worker):
            return "the worker does not support job leases"
        attempt = session.scalar(
            select(JobAttempt).where(
                JobAttempt.tenant_id == tenant,
                JobAttempt.job_id == message.job_id,
                JobAttempt.dispatch_id == message.dispatch_id,
            )
        )
        if attempt is None:
            return "no attempt matches the dispatch"
        if attempt.status != "DISPATCHED" or attempt.worker_id != worker.id:
            return f"the attempt is {attempt.status}"
        if attempt.lease_id != message.lease_id:
            return "the lease does not match the attempt"
        expired = session.scalar(select(attempt.lease_expires_at <= func.now()))
        if attempt.lease_expires_at is None or expired:
            return "the lease has expired"
        job = session.scalar(
            select(Job).where(Job.tenant_id == tenant, Job.id == message.job_id)
        )
        if job is None:
            return "no such job"
        if job.status != "DISPATCHED" or job.current_lease_id != attempt.lease_id:
            return f"the job is {job.status} and no longer holds this lease"
        # The worker may have registered anew since the job was placed. Never send a
        # job to a worker that does not have its secrets.
        if not set(job.secret_refs.values()) <= secret_names_of(worker.capabilities):
            return "the worker no longer has the job's secrets"
        flags = session.execute(
            select(Workflow, WorkflowFamily.enabled)
            .join(
                WorkflowFamily,
                (WorkflowFamily.tenant_id == Workflow.tenant_id)
                & (WorkflowFamily.id == Workflow.workflow_family_id),
            )
            .where(Workflow.tenant_id == tenant, Workflow.id == job.workflow_id)
        ).one_or_none()
        if flags is None:
            return "no such workflow"
        workflow, family_enabled = flags
        if not workflow.enabled or not family_enabled:
            return "the workflow is disabled"
        # It may have registered anew, with other code, since the scheduler looked.
        if checksum_mode() is ChecksumMode.ENFORCE and (
            reported_checksums(worker.capabilities).get(
                (workflow.name, workflow.version)
            )
            != workflow.checksum
        ):
            return "the worker does not report the registered checksum"
        timeout_seconds = job.timeout_seconds
        left = seconds_until_deadline(session, job)
        if left is not None:
            if left <= 0:
                return "the job's deadline has passed"
            # Rounded up, so the worker never ends the run before the deadline.
            timeout_seconds = min(timeout_seconds, math.ceil(left))
        return _Plan(
            message=message,
            attempt_id=attempt.id,
            attempt_number=attempt.attempt_number,
            lease_expires_at=attempt.lease_expires_at,
            workflow_name=workflow.name,
            workflow_version=workflow.version,
            execution_config=dict(job.execution_config),
            timeout_seconds=timeout_seconds,
            input_payload=dict(job.input_payload),
            artifact_policy=dict(job.artifact_policy),
            ask_checksum=declares_checksums(worker),
            artifact_kinds=artifact_kinds(session, job)
            if uploads_after_result(worker)
            else (),
            give_context=takes_context(worker),
            secret_refs=dict(job.secret_refs),
        )


def build_message(plan: _Plan, store: ArtifactStore | None) -> str:
    """The ``job.dispatch`` text, with the upload URL. May use the network."""
    payload = build_payload(
        job_id=plan.message.job_id,
        attempt_number=plan.attempt_number,
        dispatch_id=plan.message.dispatch_id,
        lease_id=plan.message.lease_id,
        lease_expires_at=plan.lease_expires_at,
        workflow_name=plan.workflow_name,
        workflow_version=plan.workflow_version,
        execution_config=plan.execution_config,
        timeout_seconds=plan.timeout_seconds,
        input_payload=plan.input_payload,
        artifact_policy=plan.artifact_policy,
        secret_refs=plan.secret_refs,
    )
    if plan.give_context:
        add_context(
            payload,
            tenant_id=plan.message.tenant_id,
            attempt_id=plan.attempt_id,
            trace_id=trace_id_if_traced(plan.message.job_id),
        )
    # ``ensure_bucket`` is a network call; no database session is open here.
    if store is not None and store.ensure_bucket():
        add_upload(
            payload,
            store,
            tenant_id=plan.message.tenant_id,
            job_id=plan.message.job_id,
            attempt_id=plan.attempt_id,
            ask_checksum=plan.ask_checksum,
        )
        if plan.artifact_kinds:
            payload.artifact_kinds = [kind.value for kind in plan.artifact_kinds]
    return encode(plan.message.worker_id, payload)


def stamp_delivered(
    session_factory: sessionmaker[Session], *, tenant_id: UUID, attempt_id: UUID
) -> None:
    """Record that the dispatch reached a socket. One row, never the job lock."""
    with session_factory.begin() as session:
        session.execute(
            update(JobAttempt)
            .where(
                JobAttempt.tenant_id == tenant_id,
                JobAttempt.id == attempt_id,
                JobAttempt.delivered_at.is_(None),
            )
            .values(delivered_at=func.now())
            .execution_options(synchronize_session=False)
        )


def control_applies(
    session_factory: sessionmaker[Session],
    message: ControlMessage,
    *,
    connection_id: UUID | None,
) -> bool:
    """Whether the stored state still calls for the drain or the disable."""
    with session_factory() as session:
        worker = session.scalar(
            select(Worker).where(
                Worker.tenant_id == message.tenant_id, Worker.id == message.worker_id
            )
        )
        if worker is None:
            return False
        if message.kind == "disable":
            return worker.status == "DISABLED"
        return worker.status == "DRAINING" and worker.connection_id == connection_id


def cancel_applies(
    session_factory: sessionmaker[Session],
    message: CancelMessage,
    *,
    connection_id: UUID,
) -> bool:
    """Whether the worker on this connection still holds the run to be stopped.

    Also false for a worker that did not declare the feature: it would stop for
    good on a message it does not know. Its job runs on and reports as usual.
    """
    with session_factory() as session:
        worker = session.scalar(
            select(Worker)
            .join(
                Job,
                (Job.tenant_id == Worker.tenant_id)
                & (Job.assigned_worker_id == Worker.id),
            )
            .where(
                Worker.tenant_id == message.tenant_id,
                Worker.id == message.worker_id,
                Worker.connection_id == connection_id,
                Job.id == message.job_id,
                Job.status == "CANCEL_REQUESTED",
                Job.current_lease_id == message.lease_id,
            )
        )
        return worker is not None and declares_feature(worker, FEATURE_JOB_CANCEL)


def _record_delivery(
    message: DispatchMessage | CancelMessage, started: int, sent: bool | None
) -> None:
    """The span of one message, in the process that holds the worker's socket."""
    if sent is None:
        return
    what = "dispatch" if isinstance(message, DispatchMessage) else "cancel"
    record_span(
        "job.deliver",
        message.job_id,
        started=started,
        dispatch_id=message.dispatch_id,
        event=f"{what}.{'sent' if sent else 'dropped'}",
    )


class DeliveryHandler:
    """Decide what a message from the broker means, and settle it."""

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session],
        registry: WorkerConnectionRegistry,
        store: Callable[[], ArtifactStore | None],
        send_timeout: float = SEND_TIMEOUT_SECONDS,
        transient_retry: float = TRANSIENT_RETRY_SECONDS,
    ) -> None:
        self._session_factory = session_factory
        self._registry = registry
        self._store = store
        self._send_timeout = send_timeout
        self._transient_retry = transient_retry

    async def handle(self, delivery: Delivery) -> None:
        try:
            message = parse_message(delivery.body)
        except MalformedMessage as error:
            logger.warning("dead-lettering a malformed broker message: %s", error)
            await self._settle(delivery.reject)
            return
        ids = {"tenant_id": message.tenant_id, "worker_id": message.worker_id}
        if not isinstance(message, ControlMessage):
            ids |= {"job_id": message.job_id, "dispatch_id": message.dispatch_id}
        with log_context(**ids):
            await self._apply(message, delivery)

    async def _apply(
        self,
        message: DispatchMessage | CancelMessage | ControlMessage,
        delivery: Delivery,
    ) -> None:
        started = time.time_ns()
        try:
            if isinstance(message, DispatchMessage):
                _record_delivery(message, started, await self._dispatch(message))
            elif isinstance(message, CancelMessage):
                _record_delivery(message, started, await self._cancel(message))
            else:
                await self._control(message)
        except _TRANSIENT:
            logger.warning(
                "database unavailable while handling a broker message; retrying"
            )
            await asyncio.sleep(self._transient_retry)
            await self._settle(delivery.requeue)
            return
        except Exception:
            logger.exception("could not handle a broker message; dead-lettering it")
            await self._settle(delivery.reject)
            return
        await self._settle(delivery.ack)

    @staticmethod
    async def _settle(action: Callable[[], Any]) -> None:
        try:
            await action()
        except Exception:  # noqa: BLE001  (the channel closed: the broker redelivers)
            logger.debug("could not settle a broker message", exc_info=False)

    async def _dispatch(self, message: DispatchMessage) -> bool | None:
        """Whether it was sent; ``None`` if the socket is not held here."""
        held = self._registry.held(message.worker_id)
        if held is None:
            logger.info(
                "dropping dispatch %s: this process does not hold the socket of worker %s",
                message.dispatch_id,
                message.worker_id,
            )
            return None
        plan = await asyncio.to_thread(
            plan_dispatch,
            self._session_factory,
            message,
            connection_id=held.connection_id,
            credential_id=held.credential_id,
        )
        if isinstance(plan, str):
            logger.info(
                "dropping dispatch %s of job %s: %s",
                message.dispatch_id,
                message.job_id,
                plan,
            )
            return False
        bind_log_context(attempt_id=plan.attempt_id)
        try:
            text = await asyncio.to_thread(build_message, plan, self._store())
        except (ValueError, DispatchTooLarge) as error:
            # Q3: a stored job that can never be sent. The lease expires and the
            # job is requeued; nothing counts against it, because it never arrived.
            logger.warning(
                "dispatch %s of job %s cannot be sent (%s); dropping it",
                message.dispatch_id,
                message.job_id,
                type(error).__name__,
            )
            return False
        sent = await self._registry.send_if_current(
            message.worker_id, held.connection_id, text, timeout=self._send_timeout
        )
        if not sent:
            logger.info(
                "dispatch %s of job %s was not sent: the socket changed or failed",
                message.dispatch_id,
                message.job_id,
            )
            return False
        await asyncio.to_thread(
            stamp_delivered,
            self._session_factory,
            tenant_id=message.tenant_id,
            attempt_id=plan.attempt_id,
        )
        logger.info(
            "dispatch %s of job %s sent to worker %s",
            message.dispatch_id,
            message.job_id,
            message.worker_id,
            extra={"event": "dispatch.sent"},
        )
        return True

    async def _cancel(self, message: CancelMessage) -> bool | None:
        """If it is not sent, the worker's next heartbeat finds the request again.

        Returns what ``_dispatch`` does.
        """
        connection_id = self._registry.connection_id_of(message.worker_id)
        if connection_id is None:
            return None
        applies = await asyncio.to_thread(
            cancel_applies, self._session_factory, message, connection_id=connection_id
        )
        if not applies:
            logger.info(
                "not sending the cancel of job %s to worker %s: the run has ended or "
                "moved, or the worker cannot be interrupted",
                message.job_id,
                message.worker_id,
            )
            return False
        text = job_cancel_envelope(
            message.worker_id,
            JobCancelPayload(
                job_id=message.job_id,
                dispatch_id=message.dispatch_id,
                lease_id=message.lease_id,
                reason=CANCEL_REQUESTED_REASON,
            ),
        ).model_dump_json()
        return await self._registry.send_if_current(
            message.worker_id, connection_id, text, timeout=self._send_timeout
        )

    async def _control(self, message: ControlMessage) -> None:
        if message.kind == "credential_revoked":
            await disconnect_ended_credential(
                self._registry,
                self._session_factory,
                tenant_id=message.tenant_id,
                worker_id=message.worker_id,
            )
            return
        connection_id = self._registry.connection_id_of(message.worker_id)
        if connection_id is None:
            return
        applies = await asyncio.to_thread(
            control_applies,
            self._session_factory,
            message,
            connection_id=connection_id,
        )
        if not applies:
            logger.info(
                "dropping %s for worker %s: its state has changed",
                message.kind,
                message.worker_id,
            )
            return
        if message.kind == "disable":
            await disconnect_disabled_worker(
                self._registry,
                self._session_factory,
                tenant_id=message.tenant_id,
                worker_id=message.worker_id,
            )
            return
        text = server_envelope(
            message_type="worker.drain", worker_id=message.worker_id, payload={}
        ).model_dump_json()
        await self._registry.send_if_current(
            message.worker_id, connection_id, text, timeout=self._send_timeout
        )


class BindingManager:
    """Keep the queue bound to exactly the workers whose socket this process holds.

    The wanted set comes from the registry, so a worker that reconnects to this
    process keeps its binding even though its old connection is cleaned up after the
    new one is registered (D55). Binding is done in a task, never in the socket's
    handler, so a broker outage cannot hold up a worker connecting.
    """

    def __init__(
        self,
        registry: WorkerConnectionRegistry,
        *,
        interval: float = RECONCILE_SECONDS,
    ) -> None:
        self._registry = registry
        self._interval = interval
        self._connection: ConsumerConnection | None = None
        self._bound: set[str] = set()
        self._maybe_bound: set[str] = set()
        self._generation = 0
        self._wake = asyncio.Event()
        self._lock = asyncio.Lock()

    def attach(self, connection: ConsumerConnection) -> None:
        self._connection = connection
        self._reset()
        self._wake.set()

    def detach(self) -> None:
        self._connection = None
        self._reset()

    def changed(self) -> None:
        """A worker connected or left. Cheap: the work is done by ``run``."""
        self._wake.set()

    def invalidate(self) -> None:
        """The broker connection was restored: bind everything again."""
        self._reset()
        self._wake.set()

    def _reset(self) -> None:
        """Forget what is bound. A ``sync`` already running must not record anything
        more: its calls were made on the connection that has just been replaced."""
        self._generation += 1
        self._bound = set()
        self._maybe_bound = set()

    async def sync(self) -> None:
        async with self._lock:
            connection = self._connection
            if connection is None:
                return
            generation = self._generation
            wanted = {str(worker_id) for worker_id in self._registry.worker_ids()}
            # A bind or unbind whose reply was lost may still have been applied, so
            # a key whose call failed stays in ``_maybe_bound``: it is unbound if it
            # is no longer wanted, and bound again if it still is (binding twice is
            # harmless). A key leaves ``_maybe_bound`` only after its call succeeded.
            # Stale keys go first, so a bind that keeps failing cannot keep them.
            # After every call, if the connection was replaced meanwhile, stop: the
            # sets now describe the new connection and ``attach`` woke ``run``.
            for key in sorted((self._bound | self._maybe_bound) - wanted):
                self._bound.discard(key)
                self._maybe_bound.add(key)
                await connection.unbind(key)
                if generation != self._generation:
                    return
                self._maybe_bound.discard(key)
            for key in sorted(wanted - self._bound):
                self._maybe_bound.add(key)
                await connection.bind(key)
                if generation != self._generation:
                    return
                self._bound.add(key)
                self._maybe_bound.discard(key)

    async def run(self) -> None:
        failing = False
        while True:
            try:
                await asyncio.wait_for(self._wake.wait(), self._interval)
            except TimeoutError:
                pass
            self._wake.clear()
            try:
                await self.sync()
            except Exception as error:  # noqa: BLE001  (retried at the next wake-up)
                if not failing:
                    logger.warning(
                        "could not update bindings (%s)", type(error).__name__
                    )
                failing = True  # ``_bound`` stays: stale keys are unbound next time
            else:
                failing = False


class DeliveryRuntime:
    """The consumer, its bindings and their tasks, for the life of an API process."""

    def __init__(
        self,
        *,
        connect: ConnectConsumer,
        session_factory: sessionmaker[Session],
        registry: WorkerConnectionRegistry,
        store: Callable[[], ArtifactStore | None],
        retry_seconds: float = CONSUMER_RETRY_SECONDS,
        reconcile_seconds: float = RECONCILE_SECONDS,
        send_timeout: float = SEND_TIMEOUT_SECONDS,
        transient_retry: float = TRANSIENT_RETRY_SECONDS,
    ) -> None:
        self._connect = connect
        self._retry = retry_seconds
        self.handler = DeliveryHandler(
            session_factory=session_factory,
            registry=registry,
            store=store,
            send_timeout=send_timeout,
            transient_retry=transient_retry,
        )
        self.bindings = BindingManager(registry, interval=reconcile_seconds)
        self._tasks: list[asyncio.Task[None]] = []
        self.connected = asyncio.Event()

    def start(self) -> None:
        self._tasks = [
            asyncio.create_task(self._consume()),
            asyncio.create_task(self.bindings.run()),
        ]

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._tasks = []

    async def _consume(self) -> None:
        """Connect, and keep trying while the broker is down (D16)."""
        failing = False
        while True:
            try:
                connection = await self._connect(
                    self.handler.handle, self.bindings.invalidate
                )
            except Exception as error:  # noqa: BLE001  (the broker may come back)
                if not failing:
                    logger.warning(
                        "broker unavailable (%s); dispatches are not delivered "
                        "until it is back",
                        type(error).__name__,
                    )
                failing = True
                await asyncio.sleep(self._retry)
                continue
            logger.info("broker consumer started")
            self.bindings.attach(connection)
            self.connected.set()
            try:
                await asyncio.Event().wait()  # until cancelled
            finally:
                self.connected.clear()
                self.bindings.detach()
                await connection.close()
