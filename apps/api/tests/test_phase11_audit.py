# ruff: noqa: F811
# pyright: reportPrivateUsage=false, reportUnusedImport=false
"""Phase 11 slice 1a: the audit log of administrative actions."""

import getpass
import hashlib
import io
import socket
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import redirect_stdout
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from typing import Any
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from browserfleet_api import cli
from browserfleet_api.api_keys import cli as api_keys_cli
from browserfleet_api.artifacts import cli as artifacts_cli
from browserfleet_api.audit import cli as audit_cli
from browserfleet_api.audit.actions import SPECS, Action, AuditDetailError
from browserfleet_api.audit.log import SYSTEM, Actor, cli_actor, record
from browserfleet_api.db.models import (
    AccessRule,
    ApiKey,
    Artifact,
    AuditLog,
    BrowserSession,
    Job,
    OutboxEvent,
    Tenant,
    User,
    Worker,
    WorkerPool,
    Workflow,
    WorkflowFamily,
)
from browserfleet_api.db.session import create_session_factory
from browserfleet_api.main import app
from browserfleet_api.sessions.keys import KeyringFile
from browserfleet_api.workers import pools_cli
from browserfleet_api.workers.provisioning import add_credential
from database_support import (  # noqa: F401  (fixtures)
    ALEMBIC_INI,
    fresh_migrated_engine,
    migrated_engine,
)
from fastapi.testclient import TestClient
from log_support import Lines, clean_logging, lines  # noqa: F401  (fixtures)
from retention_support import RecordingStore, make_run
from sqlalchemy import Engine, inspect, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

Factory = sessionmaker[Session]

URL = "/api/v1/audit-logs"
REVISION = "b7d2e5a91c38"
MARK = "zqmarker"  # in every text that somebody could type
SLUG = f"{MARK}-tenant"
OPERATOR = "zqoperator@zqhost"


@dataclass(frozen=True, slots=True)
class World:
    """One tenant, its key with every scope, and both ways to change things."""

    engine: Engine
    factory: Factory
    client: TestClient
    tenant_id: UUID
    key: str
    key_id: UUID

    @property
    def auth(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.key}"}

    def http(self, method: str, path: str, status: int, **options: Any) -> Any:
        headers = {**self.auth, **options.pop("headers", {})}
        answer = self.client.request(
            method, f"/api/v1{path}", headers=headers, **options
        )
        assert answer.status_code == status, answer.text
        return answer

    def cli(self, name: str, *arguments: str, slug: str = SLUG, code: int = 0) -> str:
        output = io.StringIO()
        with redirect_stdout(output):
            assert cli.main([name, "--tenant-slug", slug, *arguments]) == code
        return output.getvalue()

    def rows(self) -> list[AuditLog]:
        """Oldest first."""
        with self.factory() as session:
            return list(
                session.scalars(
                    select(AuditLog).order_by(AuditLog.created_at, AuditLog.id)
                )
            )

    def worker(self, **values: Any) -> UUID:
        with self.factory.begin() as session:
            worker = Worker(
                tenant_id=self.tenant_id,
                name=f"{MARK} worker",
                platform="linux",
                environment="docker",
                max_concurrency=1,
                **values,
            )
            session.add(worker)
            session.flush()
            return worker.id

    def pool(self, name: str = f"{MARK} pool") -> UUID:
        with self.factory.begin() as session:
            pool = WorkerPool(tenant_id=self.tenant_id, name=name, max_concurrency=4)
            session.add(pool)
            session.flush()
            return pool.id

    def workflow(self) -> UUID:
        with self.factory.begin() as session:
            family = WorkflowFamily(tenant_id=self.tenant_id, name=f"{MARK} flow")
            session.add(family)
            session.flush()
            return family.id


def _add_tenant(factory: Factory, slug: str, *scopes: str) -> tuple[UUID, str, UUID]:
    raw = f"bf_{uuid4().hex}"
    with factory.begin() as session:
        tenant = Tenant(name=f"{MARK} name", slug=slug)
        session.add(tenant)
        session.flush()
        key = ApiKey(
            tenant_id=tenant.id,
            name=f"{MARK} key",
            key_prefix=raw[:16],
            secret_hash=hashlib.sha256(raw.encode()).hexdigest(),
            scopes=list(scopes),
        )
        session.add(key)
        session.flush()
        return tenant.id, raw, key.id


def _world(engine: Engine, monkeypatch: pytest.MonkeyPatch) -> World:
    def use_test_schema(_url: str) -> Engine:
        return engine

    for module in (cli, pools_cli, artifacts_cli, audit_cli, api_keys_cli):
        monkeypatch.setattr(module, "create_engine", use_test_schema)
        monkeypatch.setattr(module, "get_database_url", lambda: "unused")
    user, _, host = OPERATOR.partition("@")
    monkeypatch.setattr(getpass, "getuser", lambda: user)
    monkeypatch.setattr(socket, "gethostname", lambda: host)
    factory = create_session_factory(engine)
    monkeypatch.setattr(app.state, "session_factory", factory, raising=False)
    monkeypatch.setattr(app.state, "artifact_store", RecordingStore(), raising=False)
    keys = KeyringFile("k1", {"k1": bytes(32)})
    monkeypatch.setattr(app.state, "session_keys", keys, raising=False)
    tenant_id, key, key_id = _add_tenant(factory, SLUG, *cli._AVAILABLE_SCOPES)
    # Not entered: the lifespan needs a broker.
    client = TestClient(app, raise_server_exceptions=False)
    return World(engine, factory, client, tenant_id, key, key_id)


@pytest.fixture
def world(migrated_engine: Engine, monkeypatch: pytest.MonkeyPatch) -> World:
    return _world(migrated_engine, monkeypatch)


# --------------------------------------------------------------- every action once

# A case makes one change and returns what it is about and the details expected.
Case = Callable[[World], tuple[UUID, dict[str, Any]]]
VERSION = {
    "version": f"{MARK}-1",
    "package_ref": f"{MARK}/package",
    "entrypoint": f"{MARK}.main",
    "checksum": f"{MARK}-sum",
    "retry_safe": True,
}


def _status_change(verb: str, status: int, before: str) -> Case:
    def case(world: World) -> tuple[UUID, dict[str, Any]]:
        worker_id = world.worker(status=before)
        world.http("POST", f"/workers/{worker_id}/{verb}", status)
        return worker_id, {"previous_status": before}

    return case


def _http_register(world: World) -> tuple[UUID, dict[str, Any]]:
    body = {
        "worker_name": f"{MARK} w",
        "platform": "windows",
        "environment": "windows_native",
        "hostname": f"{MARK}-host",
        "max_concurrency": 2,
    }
    made = world.http("POST", "/workers/register", 201, json=body).json()
    return UUID(made["worker"]["id"]), {
        "platform": "windows",
        "environment": "windows_native",
        "max_concurrency": 2,
        "pool_id": None,
    }


def _http_create_pool(world: World) -> tuple[UUID, dict[str, Any]]:
    body = {
        "name": f"{MARK} pool",
        "description": f"{MARK} text",
        "labels": {f"{MARK}k": f"{MARK}v"},
        "max_concurrency": 3,
    }
    made = world.http("POST", "/worker-pools", 201, json=body).json()
    return UUID(made["id"]), {"max_concurrency": 3}


def _edit_pool(world: World, pool_id: UUID, body: dict[str, Any]) -> None:
    path = f"/worker-pools/{pool_id}"
    etag = world.http("GET", path, 200).headers["ETag"]
    world.http("PATCH", path, 200, json=body, headers={"If-Match": etag})


def _http_edit_pool(world: World) -> tuple[UUID, dict[str, Any]]:
    pool_id = world.pool()
    body = {"labels": {f"{MARK}k": f"{MARK}v"}, "max_concurrency": 7}
    _edit_pool(world, pool_id, {**body, "description": None})  # which it is already
    return pool_id, {
        "changed_fields": ["labels", "max_concurrency"],
        "old_max_concurrency": 4,
        "new_max_concurrency": 7,
    }


def _http_move(world: World) -> tuple[UUID, dict[str, Any]]:
    old, new = world.pool(), world.pool(f"{MARK} other")
    worker_id = world.worker(pool_id=old)
    world.http("PUT", f"/workers/{worker_id}/pool", 200, json={"pool_id": str(new)})
    return worker_id, {"old_pool_id": str(old), "new_pool_id": str(new)}


def _version_id(world: World) -> str:
    with world.factory() as session:
        return str(session.scalars(select(Workflow.id)).one())


def _http_create_workflow(world: World) -> tuple[UUID, dict[str, Any]]:
    made = world.http(
        "POST",
        "/workflows",
        201,
        json={"name": f"{MARK} flow", **VERSION, "result_access": "restricted"},
    ).json()
    return UUID(made["id"]), {
        "version_id": _version_id(world),
        "retry_safe": True,
        "result_access": "restricted",
    }


def _http_add_version(world: World) -> tuple[UUID, dict[str, Any]]:
    family_id = world.workflow()
    body = {**VERSION, "result_access": "restricted"}
    world.http("POST", f"/workflows/{family_id}/versions", 201, json=body)
    return family_id, {
        "version_id": _version_id(world),
        "retry_safe": True,
        "result_access": "restricted",
    }


def _http_disable_workflow(world: World) -> tuple[UUID, dict[str, Any]]:
    family_id = world.workflow()
    world.http("POST", f"/workflows/{family_id}/disable", 204)
    return family_id, {}


def _second_key(world: World) -> UUID:
    raw = f"bf_{uuid4().hex}"
    with world.factory.begin() as session:
        key = ApiKey(
            tenant_id=world.tenant_id,
            name=f"{MARK} second",
            key_prefix=raw[:16],
            secret_hash=hashlib.sha256(raw.encode()).hexdigest(),
            scopes=["job:read"],
        )
        session.add(key)
        session.flush()
        return key.id


def _http_create_key(world: World) -> tuple[UUID, dict[str, Any]]:
    # Within the 90 days that a person may give (test_phase11_people_routes.py).
    end = (datetime.now(UTC) + timedelta(days=30)).replace(microsecond=0)
    body = {
        "name": f"{MARK} second",
        "scopes": ["job:read", "audit:read"],
        "expires_at": end.astimezone(timezone(timedelta(hours=2))).isoformat(),
    }
    made = world.http("POST", "/api-keys", 201, json=body).json()
    return UUID(made["api_key"]["id"]), {
        "scopes": ["job:read", "audit:read"],
        "expires_at": end.isoformat().replace("+00:00", "Z"),
    }


def _http_rotate_key(world: World) -> tuple[UUID, dict[str, Any]]:
    key_id = _second_key(world)
    body = {"overlap_seconds": 60}
    made = world.http("POST", f"/api-keys/{key_id}/rotate", 201, json=body).json()
    return key_id, {"new_key_id": made["api_key"]["id"], "overlap_seconds": 60}


def _http_revoke_key(world: World) -> tuple[UUID, dict[str, Any]]:
    key_id = _second_key(world)
    world.http("POST", f"/api-keys/{key_id}/revoke", 204)
    return key_id, {}


def _job(world: World, status: str) -> UUID:
    run = make_run(world.factory, world.tenant_id)
    with world.factory.begin() as session:
        job = session.get_one(Job, run.job_id)
        job.status, job.input_payload = status, {f"{MARK}k": f"{MARK}v"}
    return run.job_id


def _http_cancel_job(world: World) -> tuple[UUID, dict[str, Any]]:
    job_id = _job(world, "QUEUED")
    world.http("POST", f"/jobs/{job_id}/cancel", 202, headers={"If-Match": '"1"'})
    return job_id, {}


def _http_retry_job(world: World) -> tuple[UUID, dict[str, Any]]:
    job_id = _job(world, "FAILED")
    world.http("POST", f"/jobs/{job_id}/retry", 202, headers={"If-Match": '"1"'})
    return job_id, {"confirmed_unknown_outcome": False}


def _http_link(world: World) -> tuple[UUID, dict[str, Any]]:
    run = make_run(world.factory, world.tenant_id)
    run.record(world.factory, RecordingStore())
    world.http("GET", f"/artifacts/{run.artifact_id}/download-url", 200)
    return run.artifact_id, {"job_id": str(run.job_id)}


def _credentials(world: World, worker_id: UUID) -> list[str]:
    page = world.http("GET", f"/workers/{worker_id}/credentials", 200).json()
    return [item["id"] for item in page["items"]]


def _http_rotate_credential(world: World) -> tuple[UUID, dict[str, Any]]:
    worker_id = world.worker()
    path = f"/workers/{worker_id}/credentials/rotate"
    made = world.http("POST", path, 201, json={"overlap_seconds": 60}).json()
    new_id = made["worker_credential"]["id"]
    return worker_id, {"new_credential_id": new_id, "overlap_seconds": 60}


def _with_credential(world: World) -> tuple[UUID, str]:
    """A worker with one, made behind the API's back."""
    worker_id = world.worker()
    with world.factory.begin() as session:
        add_credential(session, session.get_one(Worker, worker_id))
    [credential_id] = _credentials(world, worker_id)
    return worker_id, credential_id


def _http_revoke_credential(world: World) -> tuple[UUID, dict[str, Any]]:
    worker_id, credential_id = _with_credential(world)
    path = f"/workers/{worker_id}/credentials/{credential_id}/revoke"
    world.http("POST", path, 204)
    return worker_id, {"credential_id": credential_id}


def _http_create_session(world: World) -> tuple[UUID, dict[str, Any]]:
    world.workflow()
    body = {
        "name": f"{MARK} login",
        "workflows": [f"{MARK} flow"],
        "origins": [f"https://{MARK}.example.com"],
    }
    made = world.http("POST", "/sessions", 201, json=body).json()
    details = {"expires_at": made["expires_at"], "idle_timeout_seconds": 604800}
    return UUID(made["id"]), details


def _session_change(verb: str) -> Case:
    """For a session made behind the API's back, so that this is the only row."""

    def case(world: World) -> tuple[UUID, dict[str, Any]]:
        with world.factory.begin() as session:
            browser_session = BrowserSession(
                tenant_id=world.tenant_id,
                name=f"{MARK} login",
                browser="chromium",
                session_mode="persistent",
                allowed_workflows=[f"{MARK} flow"],
                allowed_origins=[f"https://{MARK}.example.com"],
            )
            session.add(browser_session)
            session.flush()
            session_id = browser_session.id
        world.http("POST", f"/sessions/{session_id}/{verb}", 200)
        return session_id, {"generation": 2}

    return case


HTTP_CASES: dict[Action, Case] = {
    Action.SESSION_CREATED: _http_create_session,
    Action.SESSION_RESET: _session_change("reset"),
    Action.SESSION_REVOKED: _session_change("revoke"),
    Action.WORKER_CREDENTIAL_ROTATED: _http_rotate_credential,
    Action.WORKER_CREDENTIAL_REVOKED: _http_revoke_credential,
    Action.API_KEY_CREATED: _http_create_key,
    Action.API_KEY_ROTATED: _http_rotate_key,
    Action.API_KEY_REVOKED: _http_revoke_key,
    Action.WORKER_REGISTERED: _http_register,
    Action.WORKER_ENABLED: _status_change("enable", 204, "DISABLED"),
    Action.WORKER_DISABLED: _status_change("disable", 204, "ONLINE"),
    Action.WORKER_DRAIN_REQUESTED: _status_change("drain", 200, "BUSY"),
    Action.WORKER_POOL_CHANGED: _http_move,
    Action.POOL_CREATED: _http_create_pool,
    Action.POOL_UPDATED: _http_edit_pool,
    Action.WORKFLOW_CREATED: _http_create_workflow,
    Action.WORKFLOW_VERSION_CREATED: _http_add_version,
    Action.WORKFLOW_DISABLED: _http_disable_workflow,
    Action.JOB_CANCEL_REQUESTED: _http_cancel_job,
    Action.JOB_RETRY_REQUESTED: _http_retry_job,
    Action.ARTIFACT_LINK_ISSUED: _http_link,
}


def _cli_limit(world: World) -> tuple[UUID, dict[str, Any]]:
    world.cli("set-tenant-limit", "--max-concurrent-jobs", "3")
    return world.tenant_id, {"old_limit": None, "new_limit": 3}


def _cli_retention(world: World) -> tuple[UUID, dict[str, Any]]:
    world.cli("set-artifact-retention", "--days", "30", "--apply-to-existing")
    return world.tenant_id, {
        "old_days": None,
        "new_days": 30,
        "applied_to_existing": True,
        "changed": 0,
        "expired": 0,
    }


def _cli_capture(world: World) -> tuple[UUID, dict[str, Any]]:
    world.cli("set-artifact-capture", "--traces", "on")
    return world.tenant_id, {"old_traces": False, "new_traces": True}


def _cli_key(world: World) -> tuple[UUID, dict[str, Any]]:
    """For a tenant that exists, so that this is the only row."""
    world.cli(
        "bootstrap-tenant", "--tenant-name", f"{MARK} name", "--key-name",
        f"{MARK} second", "--scope", "job:read", "--scope", "audit:read",
    )  # fmt: skip
    with world.factory() as session:
        key_id = session.scalars(
            select(ApiKey.id).where(ApiKey.id != world.key_id)
        ).one()
    return key_id, {"scopes": ["job:read", "audit:read"], "expires_at": None}


def _cli_provision(world: World) -> tuple[UUID, dict[str, Any]]:
    pool_id = world.pool()
    printed = world.cli(
        "provision-worker", "--worker-name", f"{MARK} w", "--platform", "linux",
        "--environment", "docker", "--hostname", f"{MARK}-host",
        "--max-concurrency", "2", "--pool", f"{MARK} pool", "--region", f"{MARK} eu",
    )  # fmt: skip
    assert "bfw_" in printed
    with world.factory() as session:
        worker_id = session.scalars(select(Worker.id)).one()
    return worker_id, {
        "platform": "linux",
        "environment": "docker",
        "max_concurrency": 2,
        "pool_id": str(pool_id),
    }


def _cli_create_pool(world: World) -> tuple[UUID, dict[str, Any]]:
    world.cli(
        "create-pool", "--name", f"{MARK} pool", "--max-concurrency", "5",
        "--description", f"{MARK} text", "--label", f"{MARK}k={MARK}v",
    )  # fmt: skip
    with world.factory() as session:
        return session.scalars(select(WorkerPool.id)).one(), {"max_concurrency": 5}


def _cli_move(world: World) -> tuple[UUID, dict[str, Any]]:
    pool_id = world.pool()
    worker_id = world.worker(pool_id=pool_id)
    world.cli("set-worker-pool", "--worker-id", str(worker_id), "--no-pool")
    return worker_id, {"old_pool_id": str(pool_id), "new_pool_id": None}


def _cli_region(world: World) -> tuple[UUID, dict[str, Any]]:
    worker_id = world.worker()
    world.cli(
        "set-worker-region", "--worker-id", str(worker_id), "--region", f"{MARK} eu"
    )
    return worker_id, {"cleared": False}


def _cli_rotate_key(world: World) -> tuple[UUID, dict[str, Any]]:
    key_id = _second_key(world)
    world.cli("rotate-api-key", "--key-id", str(key_id), "--overlap-hours", "2")
    with world.factory() as session:
        new_id = session.get_one(ApiKey, key_id).replaced_by_id
    return key_id, {"new_key_id": str(new_id), "overlap_seconds": 7200}


def _cli_revoke_key(world: World) -> tuple[UUID, dict[str, Any]]:
    key_id = _second_key(world)
    world.cli("revoke-api-key", "--key-id", str(key_id))
    return key_id, {}


def _cli_rotate_credential(world: World) -> tuple[UUID, dict[str, Any]]:
    worker_id = world.worker()
    world.cli("rotate-worker-credential", "--worker-id", str(worker_id), "--now")
    [new_id] = _credentials(world, worker_id)
    return worker_id, {"new_credential_id": new_id, "overlap_seconds": 0}


def _cli_revoke_credential(world: World) -> tuple[UUID, dict[str, Any]]:
    worker_id, credential_id = _with_credential(world)
    world.cli("revoke-worker-credential", "--worker-id", str(worker_id), "--all")
    return worker_id, {"credential_id": credential_id}


def _cli_suspend(world: World) -> tuple[UUID, dict[str, Any]]:
    world.worker(status="ONLINE", connection_id=uuid4())
    world.worker()  # not connected
    world.cli("suspend-tenant")
    return world.tenant_id, {"open_connections": 1}


def _cli_resume(world: World) -> tuple[UUID, dict[str, Any]]:
    """Suspended with SQL, so that this is the only row."""
    with world.factory.begin() as session:
        session.execute(update(Tenant).values(status="suspended"))
    world.cli("resume-tenant")
    return world.tenant_id, {}


def _with_version(world: World) -> tuple[UUID, UUID]:
    family_id = world.workflow()
    with world.factory.begin() as session:
        version = Workflow(
            tenant_id=world.tenant_id,
            workflow_family_id=family_id,
            name=f"{MARK} flow",
            **VERSION,
        )
        session.add(version)
        session.flush()
        return family_id, version.id


def _cli_result_access(world: World) -> tuple[UUID, dict[str, Any]]:
    family_id, version_id = _with_version(world)
    world.cli(
        "set-workflow-result-access", "--name", f"{MARK} flow",
        "--version", f"{MARK}-1", "--access", "restricted",
    )  # fmt: skip
    return family_id, {
        "version_id": str(version_id),
        "old_access": None,
        "new_access": "restricted",
    }


def _cli_checksum(world: World) -> tuple[UUID, dict[str, Any]]:
    family_id, version_id = _with_version(world)
    checksum = "sha256:" + "ab" * 32
    world.cli(
        "set-workflow-checksum", "--name", f"{MARK} flow", "--version", f"{MARK}-1",
        "--checksum", checksum,
    )  # fmt: skip
    return family_id, {
        "version_id": str(version_id),
        "old_checksum": None,  # it was no checksum
        "new_checksum": checksum,
    }


def _cli_add_rule(world: World) -> tuple[UUID, dict[str, Any]]:
    world.cli(
        "add-access-rule", "--group", f"{MARK} staff", "--role", "operator",
        "--read-traces",
    )  # fmt: skip
    with world.factory() as session:
        rule_id = session.scalars(select(AccessRule.id)).one()
    return rule_id, {"kind": "group", "role": "operator", "read_traces": True}


def _cli_remove_rule(world: World) -> tuple[UUID, dict[str, Any]]:
    with world.factory.begin() as session:
        rule = AccessRule(
            tenant_id=world.tenant_id, kind="subject", value=f"{MARK}-1", role="viewer"
        )
        session.add(rule)
        session.flush()
        rule_id = rule.id
    world.cli("remove-access-rule", "--rule-id", str(rule_id))
    return rule_id, {"kind": "subject", "role": "viewer", "read_traces": False}


def _user_switch(command: str, before: str) -> Case:
    def case(world: World) -> tuple[UUID, dict[str, Any]]:
        with world.factory.begin() as session:
            user = User(
                tenant_id=world.tenant_id,
                oidc_issuer=f"https://{MARK}.test",
                oidc_subject=f"{MARK}-{uuid4().hex}",
                email=f"{MARK}@example.test",
                role="viewer",
                status=before,
            )
            session.add(user)
            session.flush()
            user_id = user.id
        world.cli(command, "--user-id", str(user_id))
        return user_id, {}

    return case


CLI_CASES: dict[Action, Case] = {
    Action.TENANT_SUSPENDED: _cli_suspend,
    Action.TENANT_RESUMED: _cli_resume,
    Action.WORKER_CREDENTIAL_ROTATED: _cli_rotate_credential,
    Action.WORKER_CREDENTIAL_REVOKED: _cli_revoke_credential,
    Action.API_KEY_ROTATED: _cli_rotate_key,
    Action.API_KEY_REVOKED: _cli_revoke_key,
    Action.TENANT_JOB_LIMIT_CHANGED: _cli_limit,
    Action.TENANT_ARTIFACT_RETENTION_CHANGED: _cli_retention,
    Action.TENANT_ARTIFACT_CAPTURE_CHANGED: _cli_capture,
    Action.API_KEY_CREATED: _cli_key,
    Action.WORKER_REGISTERED: _cli_provision,
    Action.WORKER_POOL_CHANGED: _cli_move,
    Action.WORKER_REGION_CHANGED: _cli_region,
    Action.POOL_CREATED: _cli_create_pool,
    Action.WORKFLOW_CHECKSUM_CHANGED: _cli_checksum,
    Action.WORKFLOW_RESULT_ACCESS_CHANGED: _cli_result_access,
    Action.ACCESS_RULE_CREATED: _cli_add_rule,
    Action.ACCESS_RULE_REMOVED: _cli_remove_rule,
    Action.USER_DISABLED: _user_switch("disable-user", "active"),
    Action.USER_ENABLED: _user_switch("enable-user", "disabled"),
}
# A login is neither a request with a key nor a command: test_phase11_access_rules.py
# and test_phase12_result_access.py.
LOGIN_ACTIONS = {
    Action.USER_CREATED,
    Action.USER_ROLE_CHANGED,
    Action.USER_TRACE_ACCESS_CHANGED,
    Action.USER_SIGNED_IN,
}


@pytest.mark.parametrize(
    ("action", "way"),
    [
        *((action, "http") for action in HTTP_CASES),
        *((action, "cli") for action in CLI_CASES),
    ],
    ids=lambda value: str(value),
)
def test_every_administrative_action_writes_one_row(
    world: World, action: Action, way: str
) -> None:
    case = (HTTP_CASES if way == "http" else CLI_CASES)[action]
    before = datetime.now(UTC) - timedelta(minutes=1)
    target_id, details = case(world)

    [row] = world.rows()
    assert (row.tenant_id, row.action) == (world.tenant_id, action.value)
    assert (row.target_type, row.target_id) == (SPECS[action].target_type, target_id)
    assert row.metadata_json == details
    assert before < row.created_at < datetime.now(UTC) + timedelta(minutes=1)
    assert row.actor_user_id is None
    if way == "http":
        assert (row.actor_type, row.actor_api_key_id) == ("api_key", world.key_id)
        assert row.actor_label is None and row.request_id is not None
    else:
        assert (row.actor_type, row.actor_label) == ("cli", OPERATOR)
        assert row.actor_api_key_id is None and row.request_id is None


# No request or command writes these: ``test_phase10_snapshots.py``, and for the expiry
# ``test_phase10_session_api.py``.
SESSION_SYSTEM_ACTIONS = {
    Action.SESSION_EXPIRED,
    Action.SESSION_USED,
    Action.SESSION_STATE_SAVED,
}


def test_every_action_has_a_case() -> None:
    # A new tenant has two rows, so it has a test of its own, below. Old jobs are deleted
    # by the scheduler: ``test_phase9_log_expiry.py``.
    cases = {*HTTP_CASES, *CLI_CASES, *LOGIN_ACTIONS}
    cases |= {Action.TENANT_CREATED, Action.JOB_DELETED, *SESSION_SYSTEM_ACTIONS}
    # Its command takes no tenant: ``test_phase10_session_api.py``.
    cases |= {Action.SESSION_KEY_REWRAPPED}
    # No change makes it: ``test_phase11_refused_keys.py``.
    cases |= {Action.API_KEY_REFUSED}
    assert set(Action) == cases == set(SPECS)


def test_a_new_tenant_and_its_key_are_recorded(world: World) -> None:
    world.cli("bootstrap-tenant", "--tenant-name", "New", slug="brand-new")
    with world.factory() as session:
        tenant_id = session.scalars(
            select(Tenant.id).where(Tenant.slug == "brand-new")
        ).one()
        key_id = session.scalars(
            select(ApiKey.id).where(ApiKey.tenant_id == tenant_id)
        ).one()
    assert [
        (row.tenant_id, row.action, row.target_id, row.actor_label, row.metadata_json)
        for row in world.rows()
    ] == [
        (tenant_id, "tenant.created", tenant_id, OPERATOR, {}),
        (
            tenant_id,
            "api_key.created",
            key_id,
            OPERATOR,
            {"scopes": ["workflow:read", "workflow:write"], "expires_at": None},
        ),
    ]


def test_drain_and_disable_name_the_key(world: World) -> None:
    """The question of ADR-0006: who asked this worker to stop, and when."""
    worker_id = world.worker(status="ONLINE")
    drained = world.http("POST", f"/workers/{worker_id}/drain", 200)
    disabled = world.http("POST", f"/workers/{worker_id}/disable", 204)
    page = world.http("GET", f"/audit-logs?target_id={worker_id}", 200).json()
    assert [
        (item["action"], item["actor"], item["request_id"], item["details"])
        for item in page["items"]
    ] == [
        (
            action,
            {"type": "api_key", "api_key_id": str(world.key_id)},
            answer.headers["X-Request-ID"],
            {"previous_status": previous},
        )
        for action, answer, previous in (
            ("worker.disabled", disabled, "DRAINING"),
            ("worker.drain_requested", drained, "ONLINE"),
        )
    ]


# -------------------------------------------------------- with the change, or not


def _state(world: World) -> list[tuple[Any, ...]]:
    """Everything an administrative change could have written."""
    with world.factory() as session:
        found: list[tuple[Any, ...]] = [
            (w.id, w.status, w.pool_id, w.region, w.disabled_at)
            for w in session.scalars(select(Worker).order_by(Worker.id))
        ]
        found += [
            (p.id, p.max_concurrency, p.labels)
            for p in session.scalars(select(WorkerPool).order_by(WorkerPool.id))
        ]
        found += [
            (f.id, f.enabled)
            for f in session.scalars(select(WorkflowFamily).order_by(WorkflowFamily.id))
        ]
        found += [
            (
                t.id,
                t.max_concurrent_jobs,
                t.artifact_retention_days,
                t.capture_traces,
            )
            for t in session.scalars(select(Tenant).order_by(Tenant.id))
        ]
        for model in (OutboxEvent, Workflow, ApiKey, AuditLog):
            found += [
                (row,) for row in session.scalars(select(model.id).order_by(model.id))
            ]
        return found


def test_a_failed_audit_insert_undoes_the_change(
    fresh_migrated_engine: Engine, monkeypatch: pytest.MonkeyPatch, lines: Lines
) -> None:
    world = _world(fresh_migrated_engine, monkeypatch)
    worker_id, pool_id = world.worker(status="ONLINE"), world.pool()
    family_id = world.workflow()
    etag = world.http("GET", f"/worker-pools/{pool_id}", 200).headers["ETag"]
    with fresh_migrated_engine.begin() as connection:
        connection.execute(
            text(
                "CREATE FUNCTION refuse_audit() RETURNS trigger LANGUAGE plpgsql "
                "AS $$ BEGIN RAISE EXCEPTION 'refused'; END $$"
            )
        )
        connection.execute(
            text(
                "CREATE TRIGGER refuse_audit BEFORE INSERT ON audit_logs "
                "FOR EACH ROW EXECUTE FUNCTION refuse_audit()"
            )
        )
    before = _state(world)
    worker, workflow = f"/workers/{worker_id}", f"/workflows/{family_id}"
    calls: list[tuple[str, str, dict[str, Any]]] = [
        ("POST", f"{worker}/drain", {}),
        ("POST", f"{worker}/disable", {}),
        ("POST", f"{worker}/enable", {}),
        ("PUT", f"{worker}/pool", {"json": {"pool_id": str(pool_id)}}),
        ("POST", "/worker-pools", {"json": {"name": "p", "max_concurrency": 1}}),
        (
            "PATCH",
            f"/worker-pools/{pool_id}",
            {"json": {"max_concurrency": 9}, "headers": {"If-Match": etag}},
        ),
        ("POST", "/workflows", {"json": {"name": "n", **VERSION}}),
        ("POST", f"{workflow}/versions", {"json": VERSION}),
        ("POST", f"{workflow}/disable", {}),
        (
            "POST",
            "/workers/register",
            {
                "json": {
                    "worker_name": "w",
                    "platform": "linux",
                    "environment": "docker",
                    "max_concurrency": 1,
                }
            },
        ),
    ]
    for method, path, options in calls:
        answer = world.http(method, path, 500, **options)
        assert answer.json()["error"]["code"] == "INTERNAL_ERROR"
        assert _state(world) == before, path
    with pytest.raises(Exception, match="refused"):
        world.cli("set-tenant-limit", "--max-concurrent-jobs", "3")
    assert _state(world) == before
    assert "audit entry" not in lines.text


def test_a_change_that_is_rolled_back_is_not_logged(world: World, lines: Lines) -> None:
    with pytest.raises(RuntimeError, match="after"), world.factory.begin() as session:
        record(
            session,
            SYSTEM,
            tenant_id=world.tenant_id,
            action=Action.TENANT_CREATED,
            target_id=world.tenant_id,
        )
        raise RuntimeError("after")
    assert world.rows() == []
    assert "audit entry" not in lines.text


def test_a_refused_change_leaves_no_row(world: World, lines: Lines) -> None:
    disabled, unknown = world.worker(status="DISABLED"), uuid4()
    pool_id, family_id = world.pool(), world.workflow()
    other_tenant, _, _ = _add_tenant(world.factory, "other")
    with world.factory.begin() as session:
        foreign = Worker(
            tenant_id=other_tenant,
            name="w",
            platform="linux",
            environment="docker",
            max_concurrency=1,
        )
        session.add(foreign)
    world.http("POST", f"/workflows/{family_id}/disable", 204)
    before = _state(world)

    world.http("POST", f"/workers/{disabled}/drain", 404)
    for worker_id in (unknown, foreign.id):
        for verb in ("drain", "disable", "enable"):
            world.http("POST", f"/workers/{worker_id}/{verb}", 404)
        world.http("PUT", f"/workers/{worker_id}/pool", 404, json={"pool_id": None})
    world.http("PUT", f"/workers/{disabled}/pool", 404, json={"pool_id": str(unknown)})
    body = {"name": f"{MARK} pool", "max_concurrency": 1}
    world.http("POST", "/worker-pools", 409, json=body)
    world.http(
        "PATCH",
        f"/worker-pools/{pool_id}",
        412,
        json={"max_concurrency": 9},
        headers={"If-Match": f'"{"0" * 32}"'},
    )
    world.http("POST", "/workflows", 409, json={"name": f"{MARK} flow", **VERSION})
    world.http("POST", f"/workflows/{family_id}/versions", 409, json=VERSION)
    world.http("POST", f"/workflows/{unknown}/disable", 404)
    world.cli("set-tenant-limit", "--unlimited", slug="missing", code=1)
    world.cli("create-pool", "--name", f"{MARK} pool", "--max-concurrency", "1", code=1)

    assert _state(world) == before
    assert lines.text.count("audit entry") == 1  # the workflow, disabled above


def test_an_unchanged_setting_leaves_no_row(world: World) -> None:
    pool_id = world.pool()
    worker_id = world.worker(pool_id=pool_id, region="eu")
    family_id = world.workflow()
    world.http("POST", f"/workflows/{family_id}/disable", 204)
    world.cli("set-tenant-limit", "--max-concurrent-jobs", "3")
    world.cli("set-artifact-retention", "--days", "5")
    world.cli("set-artifact-capture", "--traces", "off")  # as it is from the start
    world.cli("set-artifact-capture", "--traces", "on")
    before = [row.id for row in world.rows()]
    assert len(before) == 4

    world.http("POST", f"/workflows/{family_id}/disable", 204)
    world.http("PUT", f"/workers/{worker_id}/pool", 200, json={"pool_id": str(pool_id)})
    _edit_pool(world, pool_id, {"max_concurrency": 4, "labels": {}})
    worker = ("--worker-id", str(worker_id))
    world.cli("set-worker-pool", *worker, "--pool", f"{MARK} pool")
    world.cli("set-worker-region", *worker, "--region", "eu")
    world.cli("set-tenant-limit", "--max-concurrent-jobs", "3")
    world.cli("set-artifact-retention", "--days", "5", "--apply-to-existing")
    world.cli("set-artifact-capture", "--traces", "on")
    assert [row.id for row in world.rows()] == before


def test_applying_the_same_retention_to_artifacts_is_recorded(world: World) -> None:
    world.cli("set-artifact-retention", "--days", "30")
    runs = [make_run(world.factory, world.tenant_id) for _ in range(3)]
    for run in runs:
        run.record(world.factory, RecordingStore())
    with world.factory.begin() as session:
        session.execute(update(Artifact).values(retention_until=None))
        session.execute(
            update(Artifact)
            .where(Artifact.id == runs[0].artifact_id)
            .values(created_at=Artifact.created_at - timedelta(days=40))
        )
    world.cli("set-artifact-retention", "--days", "30", "--apply-to-existing")
    assert [row.metadata_json for row in world.rows()][1:] == [
        {
            "old_days": 30,
            "new_days": 30,
            "applied_to_existing": True,
            "changed": 3,
            "expired": 1,
        }
    ]


def test_clearing_a_region_is_recorded(world: World) -> None:
    worker_id = world.worker(region=f"{MARK} eu")
    world.cli("set-worker-region", "--worker-id", str(worker_id), "--clear")
    [row] = world.rows()
    assert (row.action, row.metadata_json) == (
        "worker.region_changed",
        {"cleared": True},
    )


def test_a_repeated_drain_is_recorded_again(world: World) -> None:
    worker_id = world.worker(status="ONLINE")
    for _ in range(2):
        world.http("POST", f"/workers/{worker_id}/drain", 200)
    assert [row.metadata_json["previous_status"] for row in world.rows()] == [
        "ONLINE",
        "DRAINING",
    ]


def _wait_for_blocked(engine: Engine, count: int) -> None:
    """Return once ``count`` sessions really wait for a lock."""
    ends = time.monotonic() + 15
    blocked = text(
        "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
        "AND cardinality(pg_blocking_pids(pid)) > 0"
    )
    while time.monotonic() < ends:
        with engine.connect() as connection:
            if connection.execute(blocked).scalar_one() >= count:
                return
        time.sleep(0.02)
    pytest.fail(f"{count} sessions were not blocked in time")


def test_two_disables_at_once_give_two_rows_in_order(world: World) -> None:
    worker_id = world.worker(status="ONLINE")
    answers: list[int] = []

    def disable() -> None:
        answer = world.client.post(
            f"/api/v1/workers/{worker_id}/disable", headers=world.auth
        )
        answers.append(answer.status_code)

    threads = [threading.Thread(target=disable) for _ in range(2)]
    with world.factory() as holder:
        holder.execute(
            select(Worker.id).where(Worker.id == worker_id).with_for_update()
        )
        for count, thread in enumerate(threads, start=1):
            thread.start()
            _wait_for_blocked(world.engine, count)
        released = holder.execute(text("SELECT clock_timestamp()")).scalar_one()
        holder.rollback()
    for thread in threads:
        thread.join(15)
    assert answers == [204, 204]
    rows = world.rows()
    assert [row.metadata_json["previous_status"] for row in rows] == [
        "ONLINE",
        "DISABLED",
    ]
    # The time of the change, not of the start of a transaction that then waited.
    assert all(row.created_at > released for row in rows)


def test_the_time_is_that_of_the_change(world: World) -> None:
    with world.factory.begin() as session:
        started = session.execute(text("SELECT now()")).scalar_one()
        session.execute(text("SELECT pg_sleep(0.2)"))
        record(
            session,
            SYSTEM,
            tenant_id=world.tenant_id,
            action=Action.TENANT_CREATED,
            target_id=world.tenant_id,
        )
    [row] = world.rows()
    assert row.created_at - started >= timedelta(seconds=0.2)


# ------------------------------------------------------------- nothing that was typed


def test_rows_and_logs_hold_no_submitted_text(world: World, lines: Lines) -> None:
    count = 0
    for cases in (HTTP_CASES, CLI_CASES):
        for case in cases.values():
            case(world)
            count += 1
            with world.engine.begin() as connection:  # each case adds the same names
                connection.execute(
                    text("TRUNCATE workflow_families, workers, worker_pools CASCADE")
                )
                connection.execute(
                    text("DELETE FROM api_keys WHERE id <> :id"), {"id": world.key_id}
                )
    with world.engine.connect() as connection:
        stored = "\n".join(
            connection.execute(text("SELECT a::text FROM audit_logs a")).scalars()
        )
    logged = lines.text
    assert stored.count("\n") + 1 == logged.count("audit entry") == count
    secret_hash = hashlib.sha256(world.key.encode()).hexdigest()
    for text_ in (stored, logged):
        for hidden in (MARK, world.key, world.key[:16], secret_hash, "bfw_"):
            assert hidden not in text_
    assert OPERATOR not in logged


def test_the_log_line_names_who_and_what(world: World, lines: Lines) -> None:
    worker_id = world.worker(status="ONLINE")
    answer = world.http("POST", f"/workers/{worker_id}/disable", 204)
    [row] = world.rows()
    [line] = [x for x in lines.all() if x.get("event") == "audit.worker.disabled"]
    assert line["message"] == (
        f"audit entry {row.id}: worker.disabled on worker {worker_id} by api_key "
        '{"previous_status":"ONLINE"}'
    )
    assert {name: line[name] for name in ("tenant_id", "api_key_id", "worker_id")} == {
        "tenant_id": str(world.tenant_id),
        "api_key_id": str(world.key_id),
        "worker_id": str(worker_id),
    }
    assert line["request_id"] == answer.headers["X-Request-ID"] == str(row.request_id)


_RULE = {"kind": "group", "role": "viewer", "read_traces": False}


@pytest.mark.parametrize(
    ("action", "details"),
    [
        (Action.WORKER_DISABLED, {"previous_status": "ONLINE", "reason": MARK}),
        (Action.WORKER_DISABLED, {}),
        (Action.WORKER_DISABLED, {"previous_status": MARK}),
        (Action.WORKER_DISABLED, {"previous_status": None}),
        (Action.WORKER_POOL_CHANGED, {"old_pool_id": MARK, "new_pool_id": None}),
        *(
            (Action.ACCESS_RULE_CREATED, {**_RULE, **wrong})
            for wrong in ({"kind": MARK}, {"role": "owner"}, {"read_traces": MARK})
        ),
        (
            Action.WORKFLOW_RESULT_ACCESS_CHANGED,
            {"version_id": None, "old_access": None, "new_access": MARK},
        ),
        (Action.USER_SIGNED_IN, {"email": MARK}),
        (Action.WORKER_REGION_CHANGED, {"cleared": MARK}),
        (Action.WORKER_REGION_CHANGED, {"cleared": 1}),
        (Action.TENANT_JOB_LIMIT_CHANGED, {"old_limit": True, "new_limit": 1}),
        (Action.TENANT_JOB_LIMIT_CHANGED, {"old_limit": MARK, "new_limit": 1}),
        (Action.POOL_CREATED, {"max_concurrency": {MARK: 1}}),
        (Action.API_KEY_CREATED, {"scopes": [MARK], "expires_at": None}),
        (Action.API_KEY_CREATED, {"scopes": "job:read", "expires_at": None}),
        (Action.API_KEY_CREATED, {"scopes": [], "expires_at": MARK}),
        (Action.API_KEY_CREATED, {"scopes": [], "expires_at": datetime(2026, 1, 1)}),
    ],
)
def test_record_refuses_what_could_be_text(
    world: World, action: Action, details: dict[str, Any]
) -> None:
    with world.factory.begin() as session:
        with pytest.raises(AuditDetailError) as refused:
            record(
                session,
                SYSTEM,
                tenant_id=world.tenant_id,
                action=action,
                target_id=uuid4(),
                **details,
            )
        assert MARK not in str(refused.value)
    assert world.rows() == []


def test_a_key_of_another_tenant_cannot_be_the_actor(world: World) -> None:
    other, _, _ = _add_tenant(world.factory, "other")
    with (
        pytest.raises(IntegrityError, match="fk_audit_logs_actor_api_key"),
        world.factory.begin() as session,
    ):
        record(
            session,
            Actor("api_key", api_key_id=world.key_id),
            tenant_id=other,
            action=Action.TENANT_CREATED,
            target_id=other,
        )


def _no_name() -> str:
    raise OSError("no user name")


@pytest.mark.parametrize(
    ("user", "host", "label"),
    [
        (lambda: "ann", lambda: "pc", "ann@pc"),
        (_no_name, lambda: "", "unknown@unknown"),
        (lambda: "a\x00\x1b[31m\nb\u202e\udcff", lambda: "\t", "a[31mb@unknown"),
        (lambda: "u" * 400, lambda: "h" * 400, f"{'u' * 127}@{'h' * 127}"),
    ],
    ids=["plain", "none", "control characters", "long"],
)
def test_the_cli_label(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    user: Callable[[], str],
    host: Callable[[], str],
    label: str,
) -> None:
    monkeypatch.setattr(getpass, "getuser", user)
    monkeypatch.setattr(socket, "gethostname", host)
    assert cli_actor() == Actor("cli", label=label)
    world.cli("set-tenant-limit", "--max-concurrent-jobs", "3")
    assert [row.actor_label for row in world.rows()] == [label]


# --------------------------------------------------------------------------- reading


@pytest.fixture
def filled(world: World) -> Iterator[tuple[World, list[AuditLog]]]:
    """Six rows a minute apart, newest first; and one of another tenant."""
    other, _, other_key = _add_tenant(world.factory, "other", "audit:read")
    start = datetime(2026, 12, 1, tzinfo=UTC)
    worker_id = uuid4()
    with world.factory.begin() as session:
        for minute in range(6):
            by_key = minute % 2 == 0
            session.add(
                AuditLog(
                    tenant_id=world.tenant_id,
                    created_at=start + timedelta(minutes=minute),
                    actor_type="api_key" if by_key else "cli",
                    actor_api_key_id=world.key_id if by_key else None,
                    actor_label=None if by_key else OPERATOR,
                    action="worker.disabled" if minute < 3 else "tenant.created",
                    target_type="worker" if minute < 3 else "tenant",
                    target_id=worker_id if minute < 2 else uuid4(),
                    metadata_json={},
                )
            )
        session.add(
            AuditLog(
                tenant_id=other,
                created_at=start,
                actor_type="api_key",
                actor_api_key_id=other_key,
                action="worker.disabled",
                target_type="worker",
                target_id=worker_id,
                metadata_json={},
            )
        )
    yield world, [row for row in world.rows() if row.tenant_id == world.tenant_id][::-1]


def _ids(rows: Sequence[AuditLog]) -> list[str]:
    return [str(row.id) for row in rows]


def _read(world: World, **parameters: Any) -> list[str]:
    page = world.http("GET", "/audit-logs", 200, params=parameters).json()
    return [item["id"] for item in page["items"]]


def test_reading_pages_and_filters(filled: tuple[World, list[AuditLog]]) -> None:
    world, rows = filled
    every = _ids(rows)
    assert len(every) == 6
    assert _read(world) == every
    page = world.http("GET", "/audit-logs?limit=2&offset=3", 200).json()
    assert [item["id"] for item in page["items"]] == every[3:5]
    assert (page["limit"], page["offset"]) == (2, 3)
    assert _read(world, offset=2**63 - 1) == []

    assert _read(world, action="worker.disabled") == every[3:]
    assert _read(world, target_type="tenant") == every[:3]
    assert _read(world, target_id=str(rows[-1].target_id)) == every[4:]
    assert _read(world, actor_api_key_id=str(world.key_id)) == every[1::2]
    assert _read(world, action="worker.disabled", limit=1, offset=1) == every[4:5]
    # From is included, to is not; any zone.
    first, last = rows[4].created_at, rows[1].created_at
    zone = timezone(timedelta(hours=5, minutes=30))
    assert _read(
        world,
        created_from=first.astimezone(zone).isoformat(),
        created_to=last.isoformat(),
    ) == every[2:5]  # fmt: skip


def test_rows_of_the_same_time_are_paged_by_id(world: World) -> None:
    ids = [UUID(int=number) for number in (2, 4, 1, 3)]  # no order a scan would give
    with world.factory.begin() as session:
        for entry_id in ids:
            session.add(
                AuditLog(
                    id=entry_id,
                    tenant_id=world.tenant_id,
                    created_at=datetime(2026, 12, 1, tzinfo=UTC),
                    actor_type="system",
                    action="tenant.created",
                    target_type="tenant",
                    target_id=world.tenant_id,
                    metadata_json={},
                )
            )
            session.flush()
    pages = [_read(world, limit=1, offset=offset) for offset in range(4)]
    assert pages == [[str(entry_id)] for entry_id in sorted(ids, reverse=True)]


def test_another_tenants_rows_are_never_shown(
    filled: tuple[World, list[AuditLog]],
) -> None:
    world, rows = filled
    with world.factory() as session:
        foreign = session.scalars(
            select(AuditLog).where(AuditLog.tenant_id != world.tenant_id)
        ).one()
    assert _read(world, target_id=str(foreign.target_id)) == _ids(rows[4:])
    assert _read(world, actor_api_key_id=str(foreign.actor_api_key_id)) == []
    shown = world.cli("list-audit-log", "--target-id", str(foreign.target_id))
    assert len(shown.splitlines()) == 2


def test_http_does_not_name_the_operator(world: World) -> None:
    world.cli("set-tenant-limit", "--max-concurrent-jobs", "3")
    answer = world.http("GET", "/audit-logs", 200)
    [item] = answer.json()["items"]
    [row] = world.rows()
    assert item == {
        "id": str(row.id),
        "created_at": row.created_at.isoformat().replace("+00:00", "Z"),
        "actor": {"type": "cli"},
        "action": "tenant.job_limit_changed",
        "target_type": "tenant",
        "target_id": str(world.tenant_id),
        "request_id": None,
        "details": {"old_limit": None, "new_limit": 3},
    }
    assert "zqoperator" not in answer.text and "zqhost" not in answer.text


@pytest.mark.parametrize(
    "query",
    [
        "limit=0", "limit=1001", "offset=-1", f"offset={2**63}", f"action={MARK}",
        f"target_type={MARK}", f"target_id={MARK}", f"actor_api_key_id={MARK}",
        f"actor_user_id={MARK}", f"created_from={MARK}", "created_to=2026-12-01T00:00:00",
    ],
)  # fmt: skip
def test_a_bad_filter_is_refused_without_an_echo(world: World, query: str) -> None:
    answer = world.http("GET", f"/audit-logs?{query}", 422)
    assert answer.json()["error"]["code"] == "VALIDATION_ERROR"
    assert MARK not in answer.text


def test_reading_needs_its_own_scope(world: World) -> None:
    assert "audit:read" in cli._AVAILABLE_SCOPES
    assert "audit:read" not in cli._BOOTSTRAP_SCOPES
    assert world.client.get(URL).status_code == 401
    others = [scope for scope in cli._AVAILABLE_SCOPES if scope != "audit:read"]
    _, key, _ = _add_tenant(world.factory, "other", *others)
    answer = world.client.get(URL, headers={"Authorization": f"Bearer {key}"})
    assert answer.status_code == 403
    assert answer.json()["error"]["code"] == "INSUFFICIENT_SCOPE"


def test_cli_lists_the_log(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert world.cli("list-audit-log") == "no entries\n"
    worker_id = world.worker(status="ONLINE")
    world.http("POST", f"/workers/{worker_id}/drain", 200)
    monkeypatch.setattr(getpass, "getuser", lambda: "zoë")
    world.cli("set-tenant-limit", "--max-concurrent-jobs", "3")
    with world.factory.begin() as session:
        session.get_one(Tenant, world.tenant_id).status = "suspended"

    newest, oldest = world.cli("list-audit-log").splitlines()
    assert newest.isascii()  # any console can show it
    assert newest.endswith(
        f"  tenant.job_limit_changed  tenant {world.tenant_id}  "
        'by cli zo\\xeb@zqhost  {"new_limit": 3, "old_limit": null}'
    )
    assert oldest.endswith(
        f"  worker.drain_requested  worker {worker_id}  "
        f'by api_key {world.key_id}  {{"previous_status": "ONLINE"}}'
    )
    for arguments, line in (
        (("--limit", "1"), newest),
        (("--action", "worker.drain_requested"), oldest),
        (("--target-id", str(worker_id)), oldest),
        (("--actor-key", str(world.key_id)), oldest),
    ):
        assert world.cli("list-audit-log", *arguments) == f"{line}\n"
    world.cli("list-audit-log", slug="missing", code=1)
    assert "does not exist" in capsys.readouterr().err
    for bad in (("--limit", "0"), ("--limit", "1001"), ("--action", "nothing")):
        with pytest.raises(SystemExit):
            world.cli("list-audit-log", *bad)


# ------------------------------------------------------------------------- migration


def test_the_migration_goes_down_and_up_with_rows(
    fresh_migrated_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fixture has upgraded an empty schema and checked the models for drift."""
    world = _world(fresh_migrated_engine, monkeypatch)
    world.cli("set-tenant-limit", "--max-concurrent-jobs", "3")
    world.http("POST", f"/workers/{world.worker()}/disable", 204)
    config = Config(str(ALEMBIC_INI))
    added = {"actor_api_key_id", "actor_label", "request_id"}
    kept = text("SELECT id, action, metadata FROM audit_logs ORDER BY created_at")
    with fresh_migrated_engine.connect() as connection:
        schema = connection.execute(text("SELECT current_schema()")).scalar_one()
        config.attributes.update(connection=connection, version_table_schema=schema)
        scripts = ScriptDirectory.from_config(config)
        assert len(scripts.get_heads()) == 1
        revision = scripts.get_revision(REVISION)
        assert revision is not None and isinstance(revision.down_revision, str)

        def columns() -> set[str]:
            return {c["name"] for c in inspect(connection).get_columns("audit_logs")}

        rows = connection.execute(kept).all()
        assert len(rows) == 2 and added <= columns()
        command.downgrade(config, revision.down_revision)
        assert not added & columns()
        assert connection.execute(kept).all() == rows
        connection.commit()  # a later revision builds an index outside a transaction
        command.upgrade(config, "head")
        command.check(config)
        assert added <= columns()
        assert connection.execute(kept).all() == rows
        connection.commit()
    assert [row.actor_api_key_id for row in world.rows()] == [None, None]
    items = world.http("GET", "/audit-logs", 200).json()["items"]
    assert [item["actor"] for item in items] == [
        {"type": "api_key", "api_key_id": None},  # which key is lost, not that it was
        {"type": "cli"},
    ]


@pytest.mark.parametrize("label", ["", "x" * 256])
def test_the_label_length_is_checked(world: World, label: str) -> None:
    with (
        pytest.raises(IntegrityError, match="ck_audit_logs_actor_label_length"),
        world.factory.begin() as session,
    ):
        record(
            session,
            Actor("cli", label=label),
            tenant_id=world.tenant_id,
            action=Action.TENANT_CREATED,
            target_id=world.tenant_id,
        )
