"""Turn a scanner's report into a job summary, and refuse a report that proves nothing.

``.github/workflows/security.yml`` runs the scanners. Findings never fail the job. A
scanner that did not run, a report that cannot be read, or one that left something
out does: an empty report must mean that everything was looked up.

    scan_report.py pins EXPORT                      (prints ``name==version`` lines)
    scan_report.py python --exit-code N --report R --all EXPORT --production EXPORT
    scan_report.py pnpm --exit-code N --report R --label TEXT
    scan_report.py image --exit-code N --report R --packages CYCLONEDX
                         --worker PYPROJECT --label TEXT

The summary goes to ``$GITHUB_STEP_SUMMARY``, and every finding to the log. Names,
versions and ids come from outside (the lock files of a pull request, public
advisories), so only plain characters of them are printed, and advisory texts are
left out. Standard library only: CI runs it with the system's Python.
"""

import argparse
import json
import os
import re
import sys
import tomllib
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SEVERITIES = ("critical", "high", "medium", "low", "negligible", "unknown")
_SAME_SEVERITY = {"moderate": "medium", "info": "negligible"}
# GitHub drops a summary above 1 MiB. The log has every row.
MAX_ROWS = 100
# One browser can have hundreds of findings, which would push all others out.
MAX_ROWS_PER_PACKAGE = 5
# A package whose worst finding is one of these is in the table whatever its length.
# pip-audit knows no severity, so an unknown one may be critical.
_ALWAYS_SHOWN = ("critical", "high", "unknown")
# The browsers in the image and the name Grype gives each. Grype 0.122.1 knows Chrome
# only by a byte pattern that Playwright's build lacks, and has no rule for the
# headless shell or WebKit. A later version may find more, so the report decides.
_BROWSERS = (
    ("Chromium", "chrome"),
    ("Chromium's headless shell", "chrome-headless-shell"),
    ("Firefox", "firefox"),
    ("WebKit", "webkit"),
)
_EXPORTED = re.compile(r"([A-Za-z0-9][A-Za-z0-9._-]*)==([A-Za-z0-9.!+_-]+)( *;.*)?")
_UNPRINTABLE = re.compile(r"[^A-Za-z0-9 .,_+~:@/<>=()-]")


class ScanFailed(Exception):
    """The scan did not happen, or did not cover what it should."""


@dataclass(frozen=True)
class Finding:
    severity: str
    package: str
    version: str
    advisory: str
    fixed: str
    where: str


def plain(text: object, limit: int = 120) -> str:
    """Text that is neither Markdown, HTML nor a workflow command.

    ``|``, backticks, ``#``, ``[``, ``&``, ``%`` and line breaks become ``?``. The
    result is still put in backticks, where ``<`` and ``_`` mean nothing.
    """
    return _UNPRINTABLE.sub("?", str(text))[:limit]


def severity_of(value: object) -> str:
    name = str(value or "").lower()
    name = _SAME_SEVERITY.get(name, name)
    return name if name in SEVERITIES else "unknown"


def read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError:
        raise ScanFailed("the scanner wrote no report") from None
    except ValueError:
        raise ScanFailed("the scanner's report is not JSON") from None
    if not isinstance(data, dict):
        raise ScanFailed("the scanner's report has an unknown form")
    return data


def read_export(path: Path) -> list[tuple[str, str]]:
    """The packages of a ``uv export``, without their environment markers.

    pip-audit drops a package whose marker is false on the machine it runs on, such
    as pywin32 on Linux, without a word. The Windows worker installs it.
    """
    pins: set[tuple[str, str]] = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        match = _EXPORTED.fullmatch(line.strip())
        if match is None:
            raise ScanFailed("the exported requirements have a line that is no pin")
        pins.add((match[1].lower(), match[2]))
    if not pins:
        raise ScanFailed("no packages were exported")
    return sorted(pins)


def check_exit_code(code: int, findings: list[Finding]) -> None:
    """pip-audit and pnpm exit with 1 both for findings and for their own errors."""
    if code not in (0, 1) or (code == 1 and not findings):
        raise ScanFailed(f"the scanner ended with exit code {code}")


def python_findings(
    report: dict[str, Any],
    everything: list[tuple[str, str]],
    production: list[tuple[str, str]],
) -> tuple[list[Finding], int]:
    findings: list[Finding] = []
    looked_up: set[tuple[str, str]] = set()
    for entry in report["dependencies"]:
        if "skip_reason" in entry:
            raise ScanFailed(f"{plain(entry['name'])} could not be looked up")
        package = (str(entry["name"]).lower(), str(entry["version"]))
        looked_up.add(package)
        for found in entry["vulns"]:
            names = [str(found["id"]), *map(str, found["aliases"])]
            findings.append(
                Finding(
                    "unknown",
                    package[0],
                    package[1],
                    # The CVE number is the one every other source uses too.
                    next((name for name in names if name.startswith("CVE-")), names[0]),
                    ", ".join(map(str, found["fix_versions"])),
                    "production" if package in production else "development",
                )
            )
    missing = set(everything) - looked_up
    if missing:
        names = ", ".join(plain(name) for name, _ in sorted(missing)[:5])
        raise ScanFailed(f"{len(missing)} packages were not looked up: {names}")
    return findings, len(looked_up)


def pnpm_findings(report: dict[str, Any]) -> tuple[list[Finding], int]:
    if "error" in report:
        raise ScanFailed("pnpm audit reported an error instead of a result")
    findings: list[Finding] = []
    for advisory in report["advisories"].values():
        for found in advisory["findings"]:
            findings.append(
                Finding(
                    severity_of(advisory["severity"]),
                    str(advisory["module_name"]),
                    str(found["version"]),
                    str(advisory.get("github_advisory_id") or advisory["id"]),
                    str(advisory.get("patched_versions") or ""),
                    str(found["paths"][0]) if found["paths"] else "",
                )
            )
    # pnpm takes hidden advisories out of the list but not out of the count. Both have
    # one entry for each vulnerable version. It never lists informational ones.
    counted = Counter(
        {
            severity_of(name): int(number)
            for name, number in report["metadata"]["vulnerabilities"].items()
            if name != "info"
        }
    )
    hidden = counted - Counter(finding.severity for finding in findings)
    if hidden:
        raise ScanFailed(
            f"pnpm audit counted findings that its report does not list "
            f"({by_severity(hidden)}). A setting hides them: remove auditConfig "
            "(pnpm-workspace.yaml, package.json) or audit-level (.npmrc). To hide one "
            "on purpose, change this check in scripts/ci/scan_report.py so that the "
            "decision can be reviewed"
        )
    count = int(report["metadata"]["totalDependencies"])
    if count == 0:
        raise ScanFailed("pnpm audit looked at no packages")
    return findings, count


def pnpm_note(report: dict[str, Any]) -> str:
    number = int(report["metadata"]["vulnerabilities"].get("info", 0))
    if not number:
        return ""
    return f"pnpm also counted {number} informational findings, which it never lists."


def by_severity(counts: Counter[str]) -> str:
    return ", ".join(f"{counts[name]} {name}" for name in SEVERITIES if counts[name])


def read_worker_pins(path: Path) -> set[tuple[str, str]]:
    """The worker's own dependencies, each an exact pin in its pyproject.toml."""
    try:
        project = tomllib.loads(path.read_text(encoding="utf-8"))["project"]
    except OSError:
        raise ScanFailed("the worker's pyproject.toml cannot be read") from None
    pins: set[tuple[str, str]] = set()
    for line in project["dependencies"]:
        match = _EXPORTED.fullmatch(line)
        if match is None:
            raise ScanFailed("the worker has a dependency that is no exact pin")
        pins.add((match[1].lower(), match[2]))
    if not pins:
        raise ScanFailed("the worker has no dependencies")
    return pins


def _source_package(artifact: dict[str, Any]) -> str:
    """Ubuntu's source package: one flaw in it hits every package built from it."""
    upstreams = artifact.get("upstreams") or [artifact]
    return str(upstreams[0]["name"])


def image_findings(
    report: dict[str, Any], packages: dict[str, Any], worker: set[tuple[str, str]]
) -> tuple[list[Finding], int]:
    # Without a known distribution Grype matches no system package, and says nothing.
    if not (report.get("distro") or {}).get("name"):
        raise ScanFailed("Grype did not recognize the image's Linux distribution")
    kinds = Counter(
        str(component.get("purl", "")).split("/")[0]
        for component in packages.get("components", [])
    )
    if not kinds["pkg:deb"]:
        raise ScanFailed("Grype found no pkg:deb packages in the image")
    # The base image has Python packages of its own, so any one proves nothing.
    missing = worker - {
        (str(component["name"]).lower(), str(component.get("version")))
        for component in packages.get("components", [])
        if str(component.get("purl", "")).startswith("pkg:pypi/")
    }
    if missing:
        names = ", ".join(f"{plain(n)} {plain(v)}" for n, v in sorted(missing))
        raise ScanFailed(f"Grype did not find the worker's Python packages: {names}")
    # Grype says nothing about a release its database does not have. A supported one
    # always has some flaw without a fix.
    if not any(match["artifact"]["type"] == "deb" for match in report["matches"]):
        distro = f"{report['distro']['name']} {report['distro'].get('version', '')}"
        raise ScanFailed(
            f"Grype has no finding for any of the {kinds['pkg:deb']} system packages: "
            f"its database probably does not have {plain(distro.strip())}"
        )
    findings = [
        Finding(
            severity_of(match["vulnerability"].get("severity")),
            _source_package(match["artifact"]),
            str(match["artifact"]["version"]),
            str(match["vulnerability"]["id"]),
            ", ".join(map(str, match["vulnerability"]["fix"]["versions"] or [])),
            str(match["artifact"]["type"]),
        )
        for match in report["matches"]
    ]
    return findings, sum(count for kind, count in kinds.items() if kind)


def image_note(report: dict[str, Any], packages: dict[str, Any]) -> str:
    purls = [str(c.get("purl", "")) for c in packages.get("components", [])]
    missing = [
        browser
        for browser, name in _BROWSERS
        if not any(purl.startswith(f"pkg:generic/{name}@") for purl in purls)
    ]
    notes = ["Ubuntu packages are listed by source package."]
    if missing:
        notes.append(
            f"**Not covered:** {', '.join(missing)}, which Grype did not recognize. "
            "Compare the version with the current release by hand."
        )
    # Only the kernel's headers are ignored by default; a .grype.yaml can add more.
    ignored = len(report.get("ignoredMatches") or [])
    notes.append(f"Matches that Grype's rules ignored: {ignored}.")
    alerts = Counter(
        str(alert["message"])
        for package in report.get("alertsByPackage") or []
        for alert in package["alerts"]
    )
    for message, number in sorted(alerts.items()):
        notes.append(f"**Grype warns** for {number} packages: `{plain(message)}`.")
    return " ".join(notes)


def link(advisory: str) -> str:
    if re.fullmatch(r"CVE-\d{4}-\d{4,}", advisory):
        return f"[{advisory}](https://www.cve.org/CVERecord?id={advisory})"
    if re.fullmatch(r"(GHSA|PYSEC)-[A-Za-z0-9-]+", advisory):
        return f"[{advisory}](https://osv.dev/vulnerability/{advisory})"
    return f"`{plain(advisory)}`"


def order(finding: Finding) -> tuple[object, ...]:
    # Worst first; then what can be fixed; then by name, so that two runs compare.
    return (
        SEVERITIES.index(finding.severity),
        not finding.fixed,
        finding.package,
        finding.advisory,
        finding.version,
        finding.where,
    )


def table(findings: list[Finding]) -> list[str]:
    """The worst rows of each package, and how many more it has."""
    packages: dict[tuple[str, str], list[Finding]] = {}
    for finding in findings:
        packages.setdefault((finding.package, finding.version), []).append(finding)
    rows = sorted(
        (row for group in packages.values() for row in group[:MAX_ROWS_PER_PACKAGE]),
        key=order,
    )
    kept = {g[0] for g in packages.values() if g[0].severity in _ALWAYS_SHOWN}
    kept.update(rows[:MAX_ROWS])
    lines: list[str] = []
    for finding in (row for row in rows if row in kept):
        name = f"| `{plain(finding.package)}` | `{plain(finding.version)}` |"
        lines.append(
            f"| {finding.severity} {name} {link(finding.advisory)} "
            f"| `{plain(finding.fixed) or '-'}` | `{plain(finding.where) or '-'}` |"
        )
        group = packages[finding.package, finding.version]
        shown = [row for row in group if row in kept]
        if finding == shown[-1] and len(group) > len(shown):
            rest = Counter(row.severity for row in group if row not in kept)
            lines.append(f"| ... {name} {rest.total()} more: {by_severity(rest)} | | |")
    if len(findings) > len(kept):
        lines += ["", f"{len(findings) - len(kept)} more are in the job's log."]
    return lines


def render(title: str, count: int, found: Iterable[Finding], note: str) -> str:
    findings = sorted(set(found), key=order)
    lines = [f"## {title}", "", f"{count} packages looked up. {note}".strip(), ""]
    if not findings:
        return "\n".join([*lines, "No known vulnerabilities.", ""])
    lines += ["| Severity | Findings | With a fix |", "|---|---|---|"]
    for severity in SEVERITIES:
        group = [finding for finding in findings if finding.severity == severity]
        if group:
            fixable = sum(bool(finding.fixed) for finding in group)
            lines.append(f"| {severity} | {len(group)} | {fixable} |")
    lines += [
        "",
        "| Severity | Package | Version | Advisory | Fixed in | Where |",
        "|---|---|---|---|---|---|",
        *table(findings),
    ]
    return "\n".join([*lines, ""])


def write_summary(text: str) -> None:
    target = os.environ.get("GITHUB_STEP_SUMMARY")
    if target:
        with open(target, "a", encoding="utf-8") as file:
            file.write(text + "\n")
    else:
        print(text)


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("pins").add_argument("export", type=Path)
    for name in ("python", "pnpm", "image"):
        command = commands.add_parser(name)
        command.add_argument("--exit-code", type=int, required=True)
        command.add_argument("--report", type=Path, required=True)
        if name == "python":
            command.add_argument("--all", type=Path, required=True)
            command.add_argument("--production", type=Path, required=True)
            command.set_defaults(label="Python packages (uv.lock)")
        else:
            command.add_argument("--label", required=True)
        if name == "image":
            command.add_argument("--packages", type=Path, required=True)
            command.add_argument("--worker", type=Path, required=True)
    return parser.parse_args(argv)


def scan(args: argparse.Namespace) -> tuple[list[Finding], int, str]:
    report = read_json(args.report)
    if args.command == "python":
        findings, count = python_findings(
            report, read_export(args.all), read_export(args.production)
        )
        check_exit_code(args.exit_code, findings)
        return findings, count, "pip-audit gives no severity: open the advisory."
    if args.command == "pnpm":
        findings, count = pnpm_findings(report)
        check_exit_code(args.exit_code, findings)
        return findings, count, pnpm_note(report)
    # Grype is not told to fail on findings, so any other code is an error.
    if args.exit_code != 0:
        raise ScanFailed(f"the scanner ended with exit code {args.exit_code}")
    packages = read_json(args.packages)
    findings, count = image_findings(report, packages, read_worker_pins(args.worker))
    return findings, count, image_note(report, packages)


def main(argv: list[str]) -> int:
    args = parse_args(argv)
    try:
        if args.command == "pins":
            print("\n".join(f"{n}=={v}" for n, v in read_export(args.export)))
            return 0
        try:
            findings, count, note = scan(args)
        except (AttributeError, KeyError, TypeError, ValueError) as error:
            kind = type(error).__name__
            raise ScanFailed(f"the report has an unknown form ({kind})") from None
    except ScanFailed as error:
        print(f"scan failed: {error}", file=sys.stderr)
        if args.command != "pins":
            write_summary(f"## {args.label}\n\n**The scan failed:** {error}.\n")
        return 1
    for finding in sorted(set(findings), key=order):
        row = (finding.severity, finding.package, finding.version)
        rest = (finding.advisory, finding.fixed or "no fix", finding.where)
        print("finding: " + " | ".join(plain(value) for value in (*row, *rest)))
    write_summary(render(args.label, count, findings, note))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
