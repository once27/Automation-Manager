"""The cleanup of `scripts/phase6_demo.py`: every step runs on its own, nothing leaks."""

from __future__ import annotations

import importlib
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Self

import pytest

SCRIPTS = Path(__file__).resolve().parents[3] / "scripts"
sys.path.insert(0, str(SCRIPTS))  # the demo imports `phase4_demo` as a sibling, as it does when run

demo: Any = importlib.import_module("phase6_demo")


class FakeProcess:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.terminated = False

    def terminate(self) -> None:
        self.terminated = True
        if self.fail:
            raise OSError("already gone")

    def wait(self, timeout: float) -> None:
        del timeout


class FakeSite:
    def __init__(self) -> None:
        self.shut_down = False

    def shutdown(self) -> None:
        self.shut_down = True


class FakeConnection:
    def __init__(self, admin: FakeAdmin) -> None:
        self.admin = admin

    def __enter__(self) -> Self:
        if self.admin.fail_connect:
            raise OSError("database down")
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def exec_driver_sql(self, statement: str) -> None:
        self.admin.statements.append(statement)


class FakeAdmin:
    def __init__(self, *, fail_connect: bool = False) -> None:
        self.fail_connect = fail_connect
        self.statements: list[str] = []
        self.disposed = False

    def connect(self) -> FakeConnection:
        return FakeConnection(self)

    def dispose(self) -> None:
        self.disposed = True


def _no_docker(name: str) -> None:
    del name


def _has_docker(name: str) -> str:
    return name


def _free(port: int) -> bool:
    del port
    return True


def _mkdtemp(folder: Path) -> Any:
    def make(prefix: str) -> str:
        del prefix
        return str(folder)

    return make


def _engine(admin: Any) -> Any:
    def create(*args: Any, **kwargs: Any) -> Any:
        del args, kwargs
        return admin

    return create


def _docker_works(command: list[str], **kwargs: Any) -> Any:
    del command, kwargs
    return SimpleNamespace(returncode=0, stderr="")


def _docker_is_missing(command: list[str], **kwargs: Any) -> Any:
    del kwargs
    raise FileNotFoundError(command[0])


def test_every_cleanup_step_runs_when_the_docker_cli_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "demo"
    folder.mkdir()
    (folder / "api.log").write_text("x")
    deleted: list[str] = []

    async def delete_exchanges(prefix: str) -> None:
        deleted.append(prefix)

    monkeypatch.setattr(demo.subprocess, "run", _docker_is_missing)
    monkeypatch.setattr(demo, "_delete_exchanges", delete_exchanges)
    processes = {"api": FakeProcess(fail=True), "scheduler": FakeProcess()}
    site, admin = FakeSite(), FakeAdmin()

    problems = demo._cleanup(
        containers=["c1", "c2"],
        processes=processes,
        site=site,
        prefix="bfdemo6x",
        admin=admin,
        database="bf_demo6_x",
        folder=folder,
    )

    assert all(process.terminated for process in processes.values())
    assert deleted == ["bfdemo6x"]
    assert site.shut_down
    assert admin.statements == ['DROP DATABASE IF EXISTS "bf_demo6_x" WITH (FORCE)']
    assert admin.disposed
    assert not folder.exists()
    # Failures are reported, not hidden: two `docker rm` calls and one process.
    assert len(problems) == 3
    assert any("c1" in problem for problem in problems)
    assert any("api" in problem for problem in problems)


def test_a_failing_drop_does_not_skip_the_folder_or_the_engine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "demo"
    folder.mkdir()
    admin = FakeAdmin(fail_connect=True)
    monkeypatch.setattr(demo.subprocess, "run", _docker_works)

    problems = demo._cleanup(
        containers=[], processes={}, site=None, prefix=None,
        admin=admin, database="bf_demo6_x", folder=folder,
    )  # fmt: skip

    assert admin.disposed
    assert not folder.exists()
    assert len(problems) == 1 and "DROP DATABASE" in problems[0]


def test_nothing_created_means_nothing_to_clean(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(demo.subprocess, "run", _docker_is_missing)
    problems = demo._cleanup(
        containers=[], processes={}, site=None, prefix=None,
        admin=None, database="bf_demo6_x", folder=None,
    )  # fmt: skip
    assert problems == []


def test_a_missing_docker_cli_stops_the_demo_before_anything_is_created(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def must_not_run(*args: object, **kwargs: object) -> None:
        raise AssertionError("created something before the docker check")

    monkeypatch.setattr(demo.shutil, "which", _no_docker)
    monkeypatch.setattr(demo.tempfile, "mkdtemp", must_not_run)
    monkeypatch.setattr(demo, "create_engine", must_not_run)
    monkeypatch.setattr(demo, "_port_is_free", _free)
    with pytest.raises(SystemExit, match="docker"):
        demo.main()


def test_a_failing_create_database_leaks_neither_folder_nor_engine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "bf-demo6-test"
    folder.mkdir()
    admin = FakeAdmin(fail_connect=True)
    monkeypatch.setattr(demo.shutil, "which", _has_docker)
    monkeypatch.setattr(demo, "_port_is_free", _free)
    monkeypatch.setattr(demo.tempfile, "mkdtemp", _mkdtemp(folder))
    monkeypatch.setattr(demo, "create_engine", _engine(admin))
    monkeypatch.setattr(demo.subprocess, "run", _docker_works)

    with pytest.raises(OSError, match="database down"):
        demo.main()

    assert admin.disposed
    assert not folder.exists()


def _rm_result(stderr: str) -> Any:
    def run(command: list[str], **kwargs: Any) -> Any:
        del kwargs
        return subprocess.CompletedProcess(command, 1, "", stderr)

    return run


def test_a_failing_docker_rm_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(demo.subprocess, "run", _rm_result("daemon down"))
    problems = demo._cleanup(
        containers=["c1"], processes={}, site=None, prefix=None,
        admin=None, database="d", folder=None,
    )  # fmt: skip
    assert len(problems) == 1 and "c1" in problems[0]


def test_a_container_that_never_started_is_not_a_problem(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(demo.subprocess, "run", _rm_result("Error: No such container: c1"))
    assert demo._cleanup(
        containers=["c1"], processes={}, site=None, prefix=None,
        admin=None, database="d", folder=None,
    ) == []  # fmt: skip
