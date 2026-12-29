"""What scripts/product_demo.py decides before it starts anything: which workers, which
jobs and which environment each program gets. No Docker, database or service."""

import importlib.util
import sys
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType

import pytest

SCRIPTS = Path(__file__).parents[3] / "scripts"


@pytest.fixture(scope="module")
def demo() -> Iterator[ModuleType]:
    before = list(sys.path)
    sys.path.insert(0, str(SCRIPTS))  # the demos import each other
    try:
        spec = importlib.util.spec_from_file_location(
            "product_demo", SCRIPTS / "product_demo.py"
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        yield module
    finally:
        sys.path[:] = before


def test_segments_are_run_in_the_order_of_the_demo_script(demo: ModuleType) -> None:
    assert demo.parse_segments("loss, fleet") == ("fleet", "loss")


@pytest.mark.parametrize("text", ["", "fleet,sessions"])
def test_an_unknown_or_empty_choice_of_segments_is_refused(
    demo: ModuleType, text: str
) -> None:
    with pytest.raises(ValueError, match="segments are"):
        demo.parse_segments(text)


@pytest.mark.parametrize(
    ("segments", "windows", "expected"),
    [
        (
            ("fleet",),
            True,
            ["docker", "docker", "linux_headed", "windows_native"],
        ),
        (("fleet",), False, ["docker", "docker", "linux_headed"]),
        (("viewer",), True, ["linux_headed"]),
        (("evidence",), True, ["docker"]),
        (("loss",), True, ["docker", "docker", "docker"]),
        (("metrics",), True, ["docker"]),
    ],
)
def test_only_the_workers_of_the_chosen_segments_are_started(
    demo: ModuleType,
    segments: tuple[str, ...],
    windows: bool,
    expected: list[str],
) -> None:
    found = demo.needed_workers(segments, windows=windows)
    assert [worker.environment for worker in found] == expected
    assert len({worker.name for worker in found}) == len(found)


def test_a_batch_job_for_windows_reads_its_page_on_this_machine(
    demo: ModuleType,
) -> None:
    jobs = demo.batch_jobs(windows=True)
    assert all(job.on_host == (job.environment == "windows_native") for job in jobs)
    assert any(job.environment == "windows_native" for job in jobs)
    assert any(job.mode == "headed" for job in jobs)
    assert not any(
        job.environment == "windows_native" for job in demo.batch_jobs(windows=False)
    )


def test_the_dashboard_gets_its_key_and_no_other_secret(demo: ModuleType) -> None:
    base = {
        "PATH": "x",
        "BROWSERFLEET_DATABASE_URL": "secret",
        "BROWSERFLEET_ARTIFACT_SECRET_KEY": "secret",
        "BROWSERFLEET_DASHBOARD_AUTH": "oidc",
        "MINIO_ROOT_PASSWORD": "secret",
        "POSTGRES_PASSWORD": "secret",
        "RABBITMQ_DEFAULT_PASS": "secret",
    }
    found = demo.dashboard_env(
        base, key="bf_read", api_url="https://127.0.0.1:1", certificate=Path("c.pem")
    )
    assert found == {
        "PATH": "x",
        "BROWSERFLEET_DASHBOARD_API_KEY": "bf_read",
        "BROWSERFLEET_DASHBOARD_API_URL": "https://127.0.0.1:1",
        "NODE_EXTRA_CA_CERTS": "c.pem",
    }


def test_the_dashboard_key_can_only_read(demo: ModuleType) -> None:
    assert all(scope.endswith(":read") for scope in demo.DASHBOARD_SCOPES)
    assert "trace:read" not in demo.DASHBOARD_SCOPES
