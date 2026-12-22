"""The security scan's summary, and which scanner reports it refuses."""

import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).parents[3]
SCRIPT = ROOT / "scripts" / "ci" / "scan_report.py"
WORKFLOW = ROOT / ".github" / "workflows" / "security.yml"
EXPORT = "jinja2==2.10\npywin32==312 ; sys_platform == 'win32'\n"
PRODUCTION = "jinja2==2.10\n"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("scan_report", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # A dataclass looks its module up while it is being made.
    sys.modules["scan_report"] = module
    spec.loader.exec_module(module)
    return module


scan_report = _load()


def _vulnerability() -> dict[str, Any]:
    return {
        "id": "PYSEC-2019-217",
        "aliases": ["GHSA-462w-v97r-4m45", "CVE-2019-10906"],
        "fix_versions": ["2.10.1"],
        "description": "<img src=x>",
    }


def _python(vulns: list[Any] | None = None) -> dict[str, Any]:
    return {
        "dependencies": [
            {"name": "jinja2", "version": "2.10", "vulns": vulns or []},
            {"name": "pywin32", "version": "312", "vulns": []},
        ],
        "fixes": [],
    }


def _pnpm(severity: str | None = None, name: str = "minimatch") -> dict[str, Any]:
    advisory = {
        "severity": severity,
        "module_name": name,
        "id": 1,
        "github_advisory_id": "GHSA-3924-r96c-gp9w",
        "patched_versions": ">=11.0.10",
        "findings": [{"version": "11.0.9", "paths": ["dashboard>eslint>minimatch"]}],
    }
    return {
        "advisories": {"1": advisory} if severity else {},
        "metadata": {
            "vulnerabilities": {"moderate": int(severity is not None)},
            "totalDependencies": 340,
        },
    }


def _match(severity: str, name: str, source: str, fixed: list[str]) -> dict[str, Any]:
    return {
        "vulnerability": {
            "id": "CVE-2026-136270",
            "severity": severity,
            "fix": {"versions": fixed},
        },
        "artifact": {
            "name": name,
            "version": "2.39",
            "type": "deb",
            "upstreams": [{"name": source}],
        },
    }


def _image(*matches: dict[str, Any]) -> dict[str, Any]:
    return {"distro": {"name": "ubuntu"}, "matches": list(matches)}


PACKAGES = {
    "components": [
        {"purl": "pkg:deb/ubuntu/libc6@2.39"},
        {"purl": "pkg:pypi/playwright@1.65.1"},
        {"type": "file"},
    ]
}


class Run:
    """The script as the workflow starts it, with the files a scanner left."""

    def __init__(self, folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.folder = folder
        self.summary = folder / "summary.md"
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(self.summary))
        self._write("all.txt", EXPORT)
        self._write("production.txt", PRODUCTION)
        self._write("packages.json", json.dumps(PACKAGES))

    def _write(self, name: str, text: str) -> Path:
        path = self.folder / name
        path.write_text(text, encoding="utf-8")
        return path

    def __call__(
        self, command: str, report: object, code: int = 0
    ) -> subprocess.CompletedProcess[str]:
        path = self.folder / "report.json"
        if report is not None:
            text = report if isinstance(report, str) else json.dumps(report)
            path = self._write("report.json", text)
        args = [command, "--exit-code", str(code), "--report", str(path)]
        if command == "python":
            args += ["--all", str(self.folder / "all.txt")]
            args += ["--production", str(self.folder / "production.txt")]
        else:
            args += ["--label", "The label"]
        if command == "image":
            args += ["--packages", str(self.folder / "packages.json")]
        return subprocess.run(
            [sys.executable, "-I", str(SCRIPT), *args],
            check=False,
            capture_output=True,
            text=True,
        )


@pytest.fixture
def run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Run:
    return Run(tmp_path, monkeypatch)


def test_findings_are_listed_and_do_not_fail_the_job(run: Run) -> None:
    done = run("python", _python([_vulnerability()]), code=1)
    assert done.returncode == 0, done.stderr
    row = "| unknown | `jinja2` | `2.10` | [CVE-2019-10906]"
    summary = run.summary.read_text(encoding="utf-8")
    assert row in summary and "| `2.10.1` | `production` |" in summary
    assert "2 packages looked up" in summary
    assert "finding: unknown | jinja2 | 2.10 | CVE-2019-10906" in done.stdout

    done = run("pnpm", _pnpm("moderate"), code=1)
    assert done.returncode == 0, done.stderr
    assert "| medium | `minimatch` |" in run.summary.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("command", "report"),
    [("python", _python()), ("pnpm", _pnpm()), ("image", _image())],
)
def test_a_complete_scan_without_findings_says_so(
    run: Run, command: str, report: dict[str, Any]
) -> None:
    done = run(command, report)
    assert done.returncode == 0, done.stderr
    assert "No known vulnerabilities." in run.summary.read_text(encoding="utf-8")


def _skipped() -> dict[str, Any]:
    report = _python()
    report["dependencies"][1] = {"name": "pywin32", "skip_reason": "not on PyPI"}
    return report


def _short() -> dict[str, Any]:
    report = _python()
    del report["dependencies"][1]
    return report


def _uncounted() -> dict[str, Any]:
    report = _pnpm()
    report["metadata"]["totalDependencies"] = 0
    return report


def _unlisted() -> dict[str, Any]:
    return {**_pnpm("high"), "advisories": {}}


@pytest.mark.parametrize(
    ("command", "report", "code", "reason"),
    [
        ("python", None, 1, "wrote no report"),
        ("python", "", 1, "not JSON"),
        ("python", "[]", 0, "unknown form"),
        ("python", {}, 0, "unknown form"),
        ("python", {"dependencies": None}, 0, "unknown form"),
        ("python", _python(), 1, "exit code 1"),
        ("python", _python([_vulnerability()]), 2, "exit code 2"),
        ("python", _skipped(), 0, "pywin32 could not be looked up"),
        ("python", _short(), 0, "1 packages were not looked up: pywin32"),
        ("pnpm", None, 1, "wrote no report"),
        ("pnpm", {"error": {"code": "ECONNREFUSED"}}, 1, "reported an error"),
        ("pnpm", _pnpm(), 1, "exit code 1"),
        ("pnpm", _uncounted(), 0, "looked at no packages"),
        ("pnpm", _unlisted(), 1, "does not list"),
        ("image", "", 1, "not JSON"),
        ("image", _image(), 1, "exit code 1"),
        ("image", {"distro": None, "matches": []}, 0, "distribution"),
        ("image", {"distro": {"name": "ubuntu"}}, 0, "unknown form"),
    ],
)
def test_a_scan_that_proves_nothing_fails(
    run: Run, command: str, report: object, code: int, reason: str
) -> None:
    done = run(command, report, code)
    assert done.returncode == 1
    assert reason in done.stderr
    summary = run.summary.read_text(encoding="utf-8")
    assert "**The scan failed:**" in summary
    assert "No known vulnerabilities" not in summary


@pytest.mark.parametrize("kind", ["pkg:deb", "pkg:pypi"])
def test_an_image_whose_packages_were_not_found_fails(run: Run, kind: str) -> None:
    left = [c for c in PACKAGES["components"] if kind not in c.get("purl", "")]
    (run.folder / "packages.json").write_text(json.dumps({"components": left}))
    done = run("image", _image())
    assert done.returncode == 1
    assert f"no {kind} packages" in done.stderr


def test_untrusted_text_cannot_leave_its_table_cell(run: Run) -> None:
    name = "x` | <img src=x> [a](http://e)\n::error::boo ##[error] @someone ![i](u)"
    done = run("pnpm", _pnpm("critical", name=name), code=1)
    assert done.returncode == 0, done.stderr
    lines = run.summary.read_text(encoding="utf-8").splitlines()
    (row,) = [line for line in lines if "GHSA-3924-r96c-gp9w" in line]
    assert row.count("|") == 7
    # Only the script's own backticks, so all of the name is code: no tag, no mention.
    assert row.split("|")[2].count("`") == 2
    assert row.split("|")[2].strip().startswith("`") and "@someone" in row.split("|")[2]
    log = done.stdout.splitlines()
    assert len(log) == 1 and log[0].startswith("finding: ")
    assert "##[" not in log[0]


def test_an_advisory_id_is_linked_only_when_it_looks_like_one() -> None:
    assert scan_report.link("CVE-2026-136270").startswith("[CVE-2026-136270](https://")
    assert scan_report.link("CVE-2026-1](http://e)") == "`CVE-2026-1?(http://e)`"
    assert scan_report.link("GHSA-a\n") == "`GHSA-a?`"


def test_one_flaw_in_a_source_package_is_one_row_and_the_worst_comes_first(
    run: Run,
) -> None:
    report = _image(
        _match("Low", "bash", "bash", []),
        _match("High", "libc6", "glibc", []),
        _match("High", "libc-bin", "glibc", []),
        _match("High", "zlib1g", "zlib", ["1.4"]),
        _match("Odd", "tar", "tar", []),
    )
    done = run("image", report)
    assert done.returncode == 0, done.stderr
    packages = [line.split(" | ")[1] for line in done.stdout.splitlines()]
    assert packages == ["zlib", "glibc", "bash", "tar"]
    summary = run.summary.read_text(encoding="utf-8")
    assert "| high | 2 | 1 |" in summary and "| unknown | 1 | 0 |" in summary
    assert "**Not covered:** the browsers" in summary


def test_a_long_list_is_cut_in_the_summary_and_whole_in_the_log(run: Run) -> None:
    matches = [_match("Medium", f"p{n}", f"p{n}", []) for n in range(130)]
    done = run("image", _image(*matches))
    assert len(done.stdout.splitlines()) == 130
    summary = run.summary.read_text(encoding="utf-8")
    assert summary.count("CVE-2026-136270](") == 100
    assert "30 more are in the job's log." in summary


def test_packages_of_other_systems_are_looked_up_too(tmp_path: Path) -> None:
    path = tmp_path / "all.txt"
    path.write_text(EXPORT)
    command = [sys.executable, "-I", str(SCRIPT), "pins", str(path)]
    done = subprocess.run(command, capture_output=True, text=True, check=True)
    assert done.stdout.splitlines() == ["jinja2==2.10", "pywin32==312"]

    for text in ("", "-e ./apps/api\n", "jinja2>=2\n"):
        path.write_text(text)
        assert subprocess.run(command, check=False, capture_output=True).returncode == 1


def test_the_workflow_is_pinned_read_only_and_cannot_hide_a_failure() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    uses = re.findall(r"uses: (\S+)(.*)", text)
    assert uses
    for action, comment in uses:
        assert re.fullmatch(r"[\w-]+/[\w-]+@[0-9a-f]{40}", action), action
        assert re.fullmatch(r" # v\d+\.\d+\.\d+", comment), action
    assert text.count("persist-credentials: false") == text.count("actions/checkout@")
    assert re.findall(r"^ *permissions:\n((?: +.*\n)+)", text, re.MULTILINE) == [
        "  contents: read\n"
    ]
    assert not re.search(
        r"secrets\.|continue-on-error|pull_request_target|upload",
        text.split("\non:")[1],
    )
    # A scanner may exit with 1; its code goes to the script, which decides.
    assert text.count("|| code=$?") == text.count('--exit-code "$code"') == 4
    assert "|| true" not in text
