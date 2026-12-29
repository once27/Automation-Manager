"""Which optional CI jobs a pull request runs, and how ``ci.yml`` wires them."""

import importlib.util
import re
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).parents[3]
SCRIPT = ROOT / "scripts" / "ci" / "changed_paths.py"
CI = ROOT / ".github" / "workflows" / "ci.yml"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("changed_paths", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


changed_paths = _load()


@pytest.mark.parametrize(
    ("files", "workers", "dashboard", "deploy"),
    [
        (["README.md", "docs/a.md"], False, False, False),
        (["apps/api/browserfleet_api/jobs/service.py"], False, False, True),
        (["apps/api/browserfleet_api/jobs/categories.py"], False, True, True),
        (["apps/api/tests/test_phase2_api.py"], False, False, False),
        (["apps/api/migrations/versions/x.py"], False, False, True),
        (["apps/api/alembic.ini"], False, False, True),
        (["apps/api/browserfleet_api/workers/protocol.py"], True, False, True),
        (["workers/agent/browserfleet_worker/client.py"], True, False, False),
        (["workers/docker/Dockerfile"], True, False, False),
        (["workers/docker/network.py"], True, False, True),
        (["workers/docker/run.py"], True, False, True),
        (["workers/linux/check_native.sh"], True, False, False),
        (["uv.lock"], True, False, True),
        (["pyproject.toml"], True, False, True),
        (["apps/api/pyproject.toml"], True, False, True),
        (["packages/sdk-python/pyproject.toml"], True, False, True),
        (["deploy/compose.yaml"], False, False, True),
        (["deploy/docker/server.Dockerfile"], False, False, True),
        (["infra/prometheus-rules.yml"], False, False, True),
        (["apps/dashboard/app/page.tsx"], False, True, True),
        (["apps/dashboard/tests/theme.test.mjs"], False, True, False),
        (["package.json"], False, True, True),
        (["pnpm-lock.yaml"], False, True, True),
        (["pnpm-workspace.yaml"], False, True, True),
        ([".github/workflows/ci.yml"], True, True, True),
        (["scripts/ci/changed_paths.py"], True, True, True),
        (["scripts/load/run.py"], False, False, False),
        (["scripts/phase4_demo.py"], True, False, False),
        (["scripts/phase6_demo.py"], True, False, False),
        (["scripts/phase7_demo.py"], True, False, False),
        ([".python-version"], True, False, False),
        ([".dockerignore"], True, False, False),
        ([".gitattributes"], True, True, True),
        ([".node-version"], False, True, False),
        (["workers/windows/smoke.py"], True, False, False),
        (["workers/agent/tests/test_windows_native.py"], True, False, False),
        (["README.md", "workers/agent/x.py", "apps/dashboard/y.ts"], True, True, True),
        # Names that only look like the paths.
        (["docs/workers/notes.md", "myworkers/x.py", "xuv.lock"], False, False, False),
        (["docs/deploy/notes.md", "mydeploy/x.sh"], False, False, False),
        (["workers/dir with space/a b.py"], True, False, False),
    ],
)
def test_paths_choose_the_jobs(
    files: list[str], workers: bool, dashboard: bool, deploy: bool
) -> None:
    assert changed_paths.decide(files) == {
        "workers": workers,
        "dashboard": dashboard,
        "deploy": deploy,
    }


def test_no_file_names_or_a_push_run_everything() -> None:
    everything = {"workers": True, "dashboard": True, "deploy": True}
    assert changed_paths.decide([]) == everything
    assert changed_paths.decide(["README.md"], everything=True) == everything


def _run(stdin: str, *args: str) -> list[str]:
    done = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), *args],
        input=stdin,
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.splitlines()


def test_the_script_reads_nul_separated_names_and_prints_output_lines() -> None:
    assert _run("README.md\0apps/dashboard/x.ts\0") == [
        "workers=false",
        "dashboard=true",
        "deploy=true",
    ]
    # `git diff --name-only -z` does not quote odd names, so a tab is no escape.
    assert _run("workers/a\tb.py\0")[0] == "workers=true"
    assert _run("README.md\0", "--all") == [
        "workers=true",
        "dashboard=true",
        "deploy=true",
    ]


def test_the_diff_lists_both_names_of_a_moved_file(tmp_path: Path) -> None:
    """``git diff --name-only`` alone shows only the new name of a rename."""
    step = CI.read_text(encoding="utf-8")
    assert "git diff --name-only --no-renames -z HEAD^1 HEAD" in step

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=True,
        ).stdout

    git("init", "-q")
    (tmp_path / "workers" / "docker").mkdir(parents=True)
    (tmp_path / "workers" / "docker" / "Dockerfile").write_text("FROM x\n" * 20)
    git("add", ".")
    git("commit", "-q", "-m", "one")
    (tmp_path / "docs").mkdir()
    git("mv", "workers/docker/Dockerfile", "docs/Dockerfile.txt")
    git("commit", "-q", "-m", "two")

    out = git("diff", "--name-only", "--no-renames", "-z", "HEAD^1", "HEAD")
    names = [name for name in out.split("\0") if name]
    assert sorted(names) == ["docs/Dockerfile.txt", "workers/docker/Dockerfile"]
    assert changed_paths.decide(names)["workers"] is True


def _job(name: str) -> str:
    text = CI.read_text(encoding="utf-8")
    match = re.search(
        rf"^  {re.escape(name)}:\n(.*?)(?=^  \S|\Z)", text, re.DOTALL | re.MULTILINE
    )
    assert match is not None, name
    return match.group(1)


@pytest.mark.parametrize(
    ("job", "output"),
    [
        ("worker-image", "workers"),
        ("worker-isolation", "workers"),
        ("native-worker", "workers"),
        ("windows-worker", "workers"),
        ("windows-firewall", "workers"),
        ("windows-native-worker", "workers"),
        ("dashboard", "dashboard"),
        ("server-deploy", "deploy"),
    ],
)
def test_optional_jobs_wait_for_the_decision(job: str, output: str) -> None:
    body = _job(job)
    assert "needs: changes" in body
    assert f"if: needs.changes.outputs.{output} == 'true'" in body


def test_the_python_job_always_runs_and_the_summary_judges_the_rest() -> None:
    assert "needs:" not in _job("python").split("steps:")[0]
    assert "if:" not in _job("python").split("steps:")[0]
    summary = _job("ci-ok")
    assert "if: always()" in summary
    # Every other job: one that is left out can fail while the summary is green.
    jobs = CI.read_text(encoding="utf-8").split("\njobs:\n")[1]
    names = re.findall(r"^  ([\w-]+):$", jobs, re.MULTILINE)
    needed = re.findall(r"^      - ([\w-]+)$", summary.split("steps:")[0], re.MULTILINE)
    assert "windows-native-worker" in names
    assert sorted(needed) == sorted(set(names) - {"ci-ok"})
    # Never filter the whole workflow by path: a skipped required check waits forever.
    assert not re.search(
        r"^\s+paths(-ignore)?:", CI.read_text(encoding="utf-8"), re.MULTILINE
    )
