# ruff: noqa: F811
# pyright: reportPrivateUsage=false, reportUnusedImport=false
"""The Prometheus alert rules (Phase 9 slice 5, ADR-0011).

A rule that is not loaded, or asks for a series that does not exist, never fires and
nobody notices. So the rules are run by Prometheus' own ``promtool``, from the image in
``compose.yaml``, and compared with a real reading of the exporter.
"""

import os
import re
import shutil
import subprocess
from typing import NamedTuple

import pytest
from test_phase9_grafana import (  # noqa: F401  (fixtures)
    _MATCHER,
    _SELECTOR,
    CUMULATIVE,
    ROOT,
    _text,
    exporter_engine,
    known,
    migrated_engine,
)

RULES = "infra/prometheus-rules.yml"
CONFIGS = ("infra/prometheus.yml", "infra/prometheus-tls.yml")
CASES = (
    "apps/api/tests/alert_rules_cases.yml",
    "apps/api/tests/alert_rules_limits_cases.yml",
    "apps/api/tests/alert_rules_cleanup_cases.yml",
)
ALERTS = {
    "BrowserFleetMetricsDown": "critical",
    "BrowserFleetNoApiAlive": "critical",
    "BrowserFleetNoSchedulerAlive": "critical",
    "BrowserFleetMessagesNotPublished": "critical",
    "BrowserFleetSchedulerNotPlacing": "critical",
    "BrowserFleetNoWorkerOnline": "critical",
    "BrowserFleetJobCountersMissing": "warning",
    "BrowserFleetQueueWaitHigh": "warning",
    "BrowserFleetJobWaitingLong": "warning",
    "BrowserFleetFailureRateHigh": "warning",
    "BrowserFleetRunsLost": "warning",
    "BrowserFleetDispatchesExhausted": "warning",
    "BrowserFleetOutboxCleanupStuck": "warning",
}
PROMQL_WORDS = {
    "absent", "and", "ignoring", "increase", "last_over_time", "max_over_time",
    "min_over_time", "offset", "on", "or", "round", "sum", "unless",
}  # fmt: skip
_LABEL_LIST = re.compile(r"\b(?:by|on|ignoring)\s*\(([^)]*)\)")
_RULE = re.compile(
    r"      - alert: (?P<name>\w+)\n"
    r"        expr: \|\n(?P<expr>(?:          .*\n)+)"
    r"(?:        for: \d+[mh]\n)?"
    r"        labels:\n          severity: (?P<severity>\w+)\n"
    r"        annotations:\n"
    r"          summary: (?P<summary>.+)\n"
    r"          description: >-\n(?P<description>(?:            .*\n)+)"
)


class Rule(NamedTuple):
    name: str
    expr: str
    severity: str
    summary: str
    description: str


def _rules() -> list[Rule]:
    """No YAML parser is a dependency; a rule in another form is not found here."""
    text = _text(RULES)
    rules = [Rule(**found.groupdict()) for found in _RULE.finditer(text)]
    assert len(rules) == len(re.findall(r"^\s*(?:- )?alert:", text, re.MULTILINE))
    return rules


def _problems(expr: str, known: dict[str, dict[str, set[str]]]) -> list[str]:
    """What a rule asks for that the exporter does not have."""
    found: list[str] = []
    listed = {
        label.strip()
        for labels in _LABEL_LIST.findall(expr)
        for label in labels.split(",")
    }
    names: set[str] = set()
    for name, matchers, _ in _SELECTOR.findall(expr):
        names.add(name)
        if name not in known:
            found.append(f"no series {name}")
            continue
        for label, operator, value in _MATCHER.findall(matchers):
            if operator not in ("=", "=~"):
                found.append(f"{operator} is not checked by this test")
            values = value.split("|") if operator == "=~" else [value]
            missing = set(values) - known[name].get(label, set())
            found += [f"{name} never has {label}={one}" for one in sorted(missing)]
    if not names:
        found.append("no series at all")
    labels = {label for name in names & known.keys() for label in known[name]}
    found += [f"no label {label}" for label in sorted(listed - labels)]
    # What is left must be PromQL, or it is a series that is spelled wrongly.
    rest = _LABEL_LIST.sub(" ", _SELECTOR.sub(" ", expr))
    words = set(re.findall(r"\b[A-Za-z_]\w*", rest)) - PROMQL_WORDS
    return found + [f"unknown word {word}" for word in sorted(words)]


# ------------------------------------------------- with promtool, in the pinned image


def _promtool(
    *arguments: str, mounts: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    docker = shutil.which("docker")
    ready = docker is not None and (
        subprocess.run(
            [docker, "version"], capture_output=True, check=False, timeout=60
        ).returncode
        == 0
    )
    if docker is None or not ready:
        if os.environ.get("CI"):
            pytest.fail("CI is set but Docker does not answer: the rules are not run")
        pytest.skip("needs Docker, to run promtool")
    image = re.search(r"image: (prom/prometheus:v[\d.]+)\n", _text("compose.yaml"))
    assert image is not None
    # Not --volume, which makes a directory in the place of a file that is missing.
    volumes = [
        f"--mount=type=bind,source={ROOT / source},target={target},readonly"
        for target, source in mounts.items()
    ]
    return subprocess.run(
        [
            docker, "run", "--rm", "--network", "none", *volumes,
            "--entrypoint", "promtool", image[1], *arguments,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=300,  # the first run downloads the image
    )  # fmt: skip


@pytest.mark.parametrize("cases", CASES)
def test_the_alert_rules_fire_when_they_should(cases: str) -> None:
    done = _promtool(
        "test", "rules", f"/{cases}",
        mounts={f"/{path}": path for path in (RULES, cases)},
    )  # fmt: skip
    assert done.returncode == 0, done.stdout + done.stderr
    assert "SUCCESS" in done.stdout


def _rules_mount() -> dict[str, str]:
    """Where the Compose service puts the rule file."""
    service = re.search(
        r"^  prometheus:\n((?:    .*\n|\n)+)", _text("compose.yaml"), re.MULTILINE
    )
    assert service is not None
    found = re.findall(rf"^      - \./{RULES}:(\S+):ro\n", service[1], re.MULTILINE)
    return dict.fromkeys(found, RULES)


def _check(
    config: str, rules_mount: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    secret = "infra/metrics-token.unset"  # it only has to be there
    return _promtool(
        "check", "config", "/etc/prometheus/prometheus.yml",
        mounts={
            "/etc/prometheus/prometheus.yml": config,
            "/etc/prometheus/metrics-token": secret,
            "/etc/prometheus/metrics-cert.pem": secret,
            **rules_mount,
        },
    )  # fmt: skip


@pytest.mark.parametrize("config", CONFIGS)
def test_prometheus_finds_the_rules_where_compose_puts_them(config: str) -> None:
    """With a wrong path Prometheus starts without rules and logs nothing."""
    done = _check(config, _rules_mount())
    assert done.returncode == 0, done.stdout + done.stderr
    assert f"{len(ALERTS)} rules found" in done.stdout
    # The same check without the mount, so that it is known to notice.
    done = _check(config, {})
    assert done.returncode != 0
    assert "does not point to an existing file" in done.stdout + done.stderr


# ------------------------------------------------------------------ without Docker


def test_every_rule_says_how_bad_it_is_and_what_to_do() -> None:
    rules = _rules()
    assert {rule.name: rule.severity for rule in rules} == ALERTS
    for rule in rules:
        assert "Do: " in rule.description, rule.name
        shown = (rule.summary + rule.description).lower()
        # No template: a value of a label or series cannot end up in a message.
        for private in ("{{", "://", "localhost", "docker.internal", "tenant_id"):
            assert private not in shown, rule.name


def test_every_rule_has_a_case_in_which_it_fires() -> None:
    cases = "".join(_text(path) for path in CASES)
    fired = set(re.findall(r"labels: 'ALERTS\{alertname=\"(\w+)\"", cases))
    assert fired == ALERTS.keys()


def test_the_rules_name_only_series_and_labels_that_exist(
    known: dict[str, dict[str, set[str]]],
) -> None:
    problems = {
        rule.name: found for rule in _rules() if (found := _problems(rule.expr, known))
    }
    assert problems == {}


@pytest.mark.parametrize(
    ("expr", "problem"),
    [
        ("browserfleet_queue_dept > 1", "no series browserfleet_queue_dept"),
        ("browserfleetqueue_depth > 1", "unknown word browserfleetqueue_depth"),
        ('browserfleet_queue_depth{state="QUEUED"} > 1', "never has state=QUEUED"),
        ('browserfleet_queued_jobs{reason=~"none|NONE"} > 1', "reason=NONE"),
        ('browserfleet_queued_jobs{reason!="none"} > 1', "!= is not checked"),
        (
            'browserfleet_queue_wait_seconds_bucket{le="200.0"} > 1',
            "never has le=200.0",
        ),
        ("sum by (tenant) (browserfleet_queue_depth) > 1", "no label tenant"),
        ('up{job="other"} == 0', "never has job=other"),
        ("vector(1)", "no series at all"),
    ],
)
def test_a_wrong_rule_is_found(
    known: dict[str, dict[str, set[str]]], expr: str, problem: str
) -> None:
    found = _problems(expr, known)
    assert any(problem in text for text in found), found


def test_the_rules_read_counters_only_as_a_change() -> None:
    """Their raw value starts again at 0 each day; a gauge has no increase."""
    for rule in _rules():
        for match in _SELECTOR.finditer(rule.expr):
            name, _, window = match.groups()
            change = rule.expr[: match.start()].endswith("increase(")
            assert change is name.endswith(CUMULATIVE), (rule.name, name)
            assert window is not None or not change, (rule.name, name)
