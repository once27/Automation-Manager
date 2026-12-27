# ruff: noqa: F811
# pyright: reportPrivateUsage=false, reportUnusedImport=false
"""Phase 12 slice P3: a tenant can read the limits its operator has set.

The scope and the other tenant are also in ``test_phase11_tenant_isolation.py``, and
what each role may do in ``test_phase11_people_routes.py``.
"""

from dataclasses import replace
from datetime import timedelta
from typing import Any

import pytest
from browserfleet_api.artifacts.kinds import ArtifactKind
from browserfleet_api.artifacts.retention import (
    RETENTION_DAYS_ENV,
    TRACE_RETENTION_DAYS_ENV,
    new_artifact_expiry,
)
from database_support import migrated_engine  # noqa: F401  (fixture)
from login_session_support import add_person, turn_login_on
from retention_support import set_policy
from sqlalchemy import func, select
from test_phase11_audit import World, _add_tenant, world  # noqa: F401  (fixture)


@pytest.fixture(autouse=True)
def no_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(RETENTION_DAYS_ENV, raising=False)
    monkeypatch.delenv(TRACE_RETENTION_DAYS_ENV, raising=False)


def _settings(world: World) -> dict[str, Any]:
    return world.http("GET", "/tenant/settings", 200).json()


def _real_days(world: World, kind: ArtifactKind | None) -> int | None:
    """What an artifact gets that is recorded now."""
    with world.factory() as session:
        expiry = new_artifact_expiry(session, world.tenant_id, kind)
        if expiry is None:
            return None
        left = session.scalar(select(expiry - func.now()))
        assert isinstance(left, timedelta)
        return left.days


def test_a_new_tenant_has_no_limit_and_no_traces(world: World) -> None:
    """All of the answer: the tenant's other columns are not in it."""
    assert _settings(world) == {
        "max_concurrent_jobs": None,
        "artifact_retention": {"days": None, "source": "default"},
        "traces": {"allowed": False, "max_days": 7},
    }


@pytest.mark.parametrize(
    ("tenant_days", "default", "trace_limit", "days", "source", "trace_days"),
    [
        (None, None, None, None, "default", 7),
        (None, "30", None, 30, "default", 7),
        (None, "3", None, 3, "default", 3),
        (30, "90", None, 30, "tenant", 7),
        (30, None, "60", 30, "tenant", 30),
        (5, None, None, 5, "tenant", 5),
        (0, "30", None, None, "forever", 7),
        (0, None, "60", None, "forever", 60),
    ],
)
def test_the_retention_shown_is_the_one_that_counts(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    tenant_days: int | None,
    default: str | None,
    trace_limit: str | None,
    days: int | None,
    source: str,
    trace_days: int,
) -> None:
    for name, value in (
        (RETENTION_DAYS_ENV, default),
        (TRACE_RETENTION_DAYS_ENV, trace_limit),
    ):
        if value is not None:
            monkeypatch.setenv(name, value)
    set_policy(world.factory, world.tenant_id, tenant_days)

    shown = _settings(world)

    assert shown["artifact_retention"] == {"days": days, "source": source}
    assert shown["traces"]["max_days"] == trace_days
    assert _real_days(world, None) == days
    assert _real_days(world, ArtifactKind.TRACE) == trace_days


def test_a_change_by_the_operator_shows_at_the_next_request(world: World) -> None:
    world.cli("set-tenant-limit", "--max-concurrent-jobs", "10")
    world.cli("set-artifact-retention", "--days", "30")
    world.cli("set-artifact-capture", "--traces", "on")
    assert _settings(world) == {
        "max_concurrent_jobs": 10,
        "artifact_retention": {"days": 30, "source": "tenant"},
        "traces": {"allowed": True, "max_days": 7},
    }
    world.cli("set-tenant-limit", "--unlimited")
    world.cli("set-artifact-retention", "--keep-forever")
    world.cli("set-artifact-capture", "--traces", "off")
    assert _settings(world) == {
        "max_concurrent_jobs": None,
        "artifact_retention": {"days": None, "source": "forever"},
        "traces": {"allowed": False, "max_days": 7},
    }


def test_every_role_reads_the_settings_of_its_own_tenant(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    turn_login_on(monkeypatch)
    other_id, other_key, _ = _add_tenant(world.factory, "other", "worker:read")
    world.cli("set-tenant-limit", "--max-concurrent-jobs", "10")
    world.cli("set-tenant-limit", "--max-concurrent-jobs", "3", slug="other")
    set_policy(world.factory, other_id, 5)
    before = len(world.rows())
    for tenant_id, key, limit, retention in (
        (world.tenant_id, world.key, 10, {"days": None, "source": "default"}),
        (other_id, other_key, 3, {"days": 5, "source": "tenant"}),
    ):
        people = [
            add_person(world.factory, tenant_id, role)[0]
            for role in ("viewer", "operator", "admin")
        ]
        for credential in (key, *people):
            shown = _settings(replace(world, key=credential))
            assert shown["max_concurrent_jobs"] == limit
            assert shown["artifact_retention"] == retention
    assert len(world.rows()) == before  # reading leaves no audit entry


def test_the_settings_need_a_credential(world: World) -> None:
    assert world.client.get("/api/v1/tenant/settings").status_code == 401
