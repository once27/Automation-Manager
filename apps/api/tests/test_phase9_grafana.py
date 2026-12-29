# ruff: noqa: F811
# pyright: reportPrivateUsage=false, reportUnusedImport=false
"""The Grafana dashboards and Compose service (Phase 9 slice 3b, ADR-0011).

A dashboard that asks for a series or label the exporter does not have shows an empty
panel and no error, so the queries are compared with a real reading. That a query is
valid PromQL and looks right on the page was checked by hand in a real run.
"""

import codecs
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from browserfleet_api.db.session import create_session_factory
from browserfleet_api.metrics.app import MetricsApp
from browserfleet_api.metrics.artifacts import ArtifactBytes
from browserfleet_api.metrics.history import JobHistory
from browserfleet_api.metrics.launches import BrowserLaunches
from browserfleet_api.metrics.main import read_metrics
from scheduling_support import make_tenant, make_worker
from sqlalchemy import Engine
from sqlalchemy.orm import Session
from test_phase6_metrics import (  # noqa: F401  (fixtures)
    TOKEN,
    _call,
    _samples,
    exporter_engine,
    migrated_engine,
)

ROOT = Path(__file__).parents[3]
GRAFANA = ROOT / "infra" / "grafana"
BOARDS = {
    path.name: json.loads(path.read_text(encoding="utf-8"))
    for path in sorted((GRAFANA / "dashboards").glob("*.json"))
}
SOURCE = {"type": "prometheus", "uid": "${datasource}"}

# What Prometheus adds to every series it scrapes.
TARGET_LABELS = ("instance", "job")
PROMQL_WORDS = {
    "sum", "max", "by", "rate", "increase", "histogram_quantile", "round", "or",
    "last_over_time",
}  # fmt: skip
CUMULATIVE = ("_total", "_bucket", "_count", "_sum")

# The only colours of graphs. Every two of them were compared (CIEDE2000, also as seen
# with either kind of red-green colour blindness). The first nine are far apart: above
# 22, and above 10 with colour blindness. No tenth colour that reads on both pages was
# found that keeps this, so the three after them are the best found: at least 18, and 8.
COLOURS = {
    "#1b94ff", "#108492", "#bb3247", "#949494", "#7c41e7", "#979718", "#e064be",
    "#a85c02", "#059e69", "#fc5a78", "#786072", "#60725a",
}  # fmt: skip
PAGES = ("#181b1f", "#ffffff")  # Grafana's panels, dark and light

_SELECTOR = re.compile(r"\b(browserfleet_\w+|up)\b(?:\{([^}]*)\})?(\[[^\]]*\])?")
_MATCHER = re.compile(r'(\w+)\s*(=~|!~|!=|=)\s*"([^"]*)"')
_BY = re.compile(r"\bby\s*\(([^)]*)\)")


def _text(path: str) -> str:
    """A YAML file without its comment lines: what is commented out is not set."""
    lines = (ROOT / path).read_text(encoding="utf-8").splitlines(keepends=True)
    return "".join(line for line in lines if not line.lstrip().startswith("#"))


def _job_name(path: str) -> str:
    names = re.findall(r"job_name: (\S+)\n", _text(path))
    assert len(names) == 1
    return names[0]


def _panels(board: dict[str, Any]) -> list[dict[str, Any]]:
    return [panel for panel in board["panels"] if panel["type"] != "row"]


QUERIES = [
    pytest.param(target, id=f"{name}-{panel['id']}{target['refId']}")
    for name, board in BOARDS.items()
    for panel in _panels(board)
    for target in panel["targets"]
]


def _problems(
    target: dict[str, Any], known: dict[str, dict[str, set[str]]]
) -> list[str]:
    """What a query asks for that the exporter does not have."""
    expr: str = target["expr"]
    found: list[str] = []
    grouped = {
        label.strip() for labels in _BY.findall(expr) for label in labels.split(",")
    }
    names: list[str] = []
    for name, matchers, _ in _SELECTOR.findall(expr):
        names.append(name)
        if name not in known:
            found.append(f"no series {name}")
            continue
        for label, operator, value in _MATCHER.findall(matchers):
            if label not in known[name]:
                found.append(f"{name} has no label {label}")
            elif operator != "=":
                found.append(f"compare {label} with = only, which this test can check")
            elif not value.startswith("$") and value not in known[name][label]:
                found.append(f"{name} never has {label}={value}")
        found += [f"{name} has no label {g}" for g in grouped - known[name].keys()]
    if not names:
        found.append("no series at all")
    # What is left must be PromQL, or it is a series that is spelled wrongly.
    rest = _BY.sub(" ", _SELECTOR.sub(" ", expr))
    words = set(re.findall(r"[A-Za-z_]\w*", rest)) - PROMQL_WORDS
    found += [f"unknown word {word}" for word in sorted(words)]
    legend = set(re.findall(r"\{\{\s*(\w+)\s*\}\}", target["legendFormat"]))
    found += [f"the legend's {label} is lost" for label in legend - grouped]
    return found


@pytest.fixture
def known(
    migrated_engine: Engine, exporter_engine: Engine
) -> dict[str, dict[str, set[str]]]:
    """Every series of a real answer of the exporter, with its labels and values."""
    with Session(migrated_engine) as session, session.begin():
        worker = make_worker(session, make_tenant(session))
        worker.resource_usage = {"cpu": 0.5, "memory": 0.5}
    factory = create_session_factory(exporter_engine)
    history, stored, launches = JobHistory(), ArtifactBytes(), BrowserLaunches()
    app = MetricsApp(
        lambda: read_metrics(factory, history, None, stored, launches),
        token=TOKEN,
        max_age_seconds=0,
    )
    # On a busy machine the day so far can take more than one reading.
    for _ in range(20):
        status, _, body = _call(app)
        assert status == 200
        names = {name for name, _ in _samples(body)}
        if {
            "browserfleet_jobs_submitted_total",
            "browserfleet_artifact_upload_bytes_total",
            "browserfleet_browser_launch_duration_seconds_count",
        } <= names:
            break
    else:
        pytest.fail("the counters were never ready")
    series: dict[str, dict[str, set[str]]] = {
        "up": {"instance": set(), "job": {_job_name("infra/prometheus.yml")}}
    }
    for name, labels in _samples(body):
        found = series.setdefault(name, {label: set() for label in TARGET_LABELS})
        for label, value in labels:
            found.setdefault(label, set()).add(value)
    return series


def test_every_query_names_a_metric_and_labels_that_exist(
    known: dict[str, dict[str, set[str]]],
) -> None:
    assert len(BOARDS) == 2
    problems = {
        parameter.id: found
        for parameter in QUERIES
        if (found := _problems(parameter.values[0], known))  # type: ignore[arg-type]
    }
    assert problems == {}


def test_the_exporter_can_be_chosen_before_it_was_ever_reached(
    known: dict[str, dict[str, set[str]]],
) -> None:
    """Prometheus then has only `up` for it, which every other target has too."""
    assert _job_name("infra/prometheus-tls.yml") == _job_name("infra/prometheus.yml")
    for board in BOARDS.values():
        (exporter,) = (
            item for item in board["templating"]["list"] if item["name"] == "exporter"
        )
        asked = re.fullmatch(r"query_result\((.*)\)", exporter["query"]["query"])
        assert asked is not None
        assert _problems({"expr": asked[1], "legendFormat": ""}, known) == []
        assert asked[1].split(" or ") == [
            "last_over_time(browserfleet_metrics_collect_success[$__range])",
            'last_over_time(up{job="browserfleet"}[$__range])',
        ]
        assert exporter["definition"] == exporter["query"]["query"]
        # Another label's name may end in "instance", and come first.
        for labels in (
            'instance="host.docker.internal:9464",job="browserfleet"',
            'app_kubernetes_io_instance="x", instance="host.docker.internal:9464"',
        ):
            found = re.search(
                exporter["regex"].strip("/"), f"up{{{labels}}} 0 1766419200"
            )
            assert found is not None
            assert found[1] == "host.docker.internal:9464"
    tile = BOARDS["browserfleet-fleet.json"]["panels"][0]
    assert tile["title"] == "Exporter"
    # `max`: another target can have the same instance.
    assert tile["targets"][0]["expr"] == (
        'max(browserfleet_metrics_collect_success{instance="$exporter"} '
        'or up{instance="$exporter"} * 0)'
    )


def _contrast(one: str, other: str) -> float:
    """WCAG 2 contrast ratio."""
    light: list[float] = []
    for colour in (one, other):
        parts = [int(colour[i : i + 2], 16) / 255 for i in (1, 3, 5)]
        r, g, b = (
            c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in parts
        )
        light.append(0.2126 * r + 0.7152 * g + 0.0722 * b + 0.05)
    return max(light) / min(light)


def test_every_line_has_a_colour_of_its_own(
    known: dict[str, dict[str, set[str]]],
) -> None:
    for colour in COLOURS:
        for page in PAGES:
            assert _contrast(colour, page) >= 3, (colour, page)
    colours: dict[str, str] = {}  # of a state or category, on both dashboards
    tiles: dict[str, str] = {}
    for board in BOARDS.values():
        for panel in _panels(board):
            overrides = panel["fieldConfig"]["overrides"]
            if panel["type"] == "stat":
                assert overrides == []
                steps = panel["fieldConfig"]["defaults"]["thresholds"]["steps"]
                tiles[panel["title"].lower()] = steps[0]["color"]
                continue
            lines: set[str] = set()
            for target in panel["targets"]:
                label = re.fullmatch(r"\{\{(\w+)\}\}", target["legendFormat"])
                name = _SELECTOR.findall(target["expr"])[0][0]
                lines |= known[name][label[1]] if label else {target["legendFormat"]}
            assert lines
            shown: dict[str, str] = {}
            for override in overrides:
                assert override["matcher"]["id"] == "byName"
                (colour,) = override["properties"]
                assert colour["id"] == "color"
                assert colour["value"]["mode"] == "fixed"
                shown[override["matcher"]["options"]] = colour["value"]["fixedColor"]
            assert shown.keys() == lines, panel["title"]
            assert len(shown) == len(overrides)
            assert len(set(shown.values())) == len(shown), panel["title"]
            assert set(shown.values()) <= COLOURS
            for line, colour in shown.items():
                assert colours.setdefault(line.lower(), colour) == colour, line
    for ended in ("submitted", "succeeded", "failed", "cancelled"):
        assert tiles[ended] == colours[ended]
    assert colours["lost"] == colours["worker_lost"]


@pytest.mark.parametrize(
    ("expr", "legend", "problem"),
    [
        ("browserfleet_queue_dept", "", "no series browserfleet_queue_dept"),
        ("browserfleetqueue_depth", "", "unknown word browserfleetqueue_depth"),
        ('browserfleet_queue_depth{state="QUEUED"}', "", "no label state"),
        ('browserfleet_queue_depth{status="queued"}', "", "never has status=queued"),
        ('browserfleet_queue_depth{status=~"Q.*"}', "", "with = only"),
        ("sum by (reason) (browserfleet_queue_depth)", "", "no label reason"),
        ("sum(browserfleet_queue_depth)", "{{status}}", "status is lost"),
        ("1 + 1", "", "no series at all"),
    ],
)
def test_a_wrong_query_is_found(
    known: dict[str, dict[str, set[str]]], expr: str, legend: str, problem: str
) -> None:
    found = _problems({"expr": expr, "legendFormat": legend}, known)
    assert any(problem in text for text in found), found


@pytest.mark.parametrize("target", QUERIES)
def test_counters_are_only_read_as_a_change(target: dict[str, Any]) -> None:
    """Their raw value starts again at 0 each day; a gauge has no rate."""
    expr: str = target["expr"]
    for match in _SELECTOR.finditer(expr):
        name, _, window = match.groups()
        before = expr[: match.start()]
        if name.endswith(CUMULATIVE):
            assert before.endswith(("rate(", "increase("))
            assert window in ("[$__rate_interval]", "[$__range]")
        else:
            assert window is None


def _series(name: str, window: str) -> str:
    return f'browserfleet_{name}{{instance="$exporter"}}[{window}]'


def test_the_arithmetic_of_the_queries() -> None:
    """A wrong factor, share or percentile is a valid query with a wrong answer."""
    shares: list[str] = []
    for title, target in [
        (panel["title"], target)
        for board in BOARDS.values()
        for panel in _panels(board)
        for target in panel["targets"]
    ]:
        expr: str = target["expr"]
        if title == "Failure rate":
            shares.append(expr)
            continue
        per_minute = "per minute" in title
        assert (re.match(r"60 \* sum\b", expr) is not None) is per_minute, title
        assert ("60" in expr) is per_minute, title
        assert ("_bucket" in expr) is ("histogram_quantile" in expr), title
        if "histogram_quantile" in expr:
            found = re.fullmatch(
                r"histogram_quantile\(0\.(\d+), sum by \(le(?:, \w+)?\) "
                r"\(rate\(browserfleet_\w+_bucket\{[^}]*\}\[\$__rate_interval\]\)\)\)",
                expr,
            )
            assert found is not None, title
            named = target["legendFormat"] if "{{" not in target["legendFormat"] else ""
            percentile = f"p{int(found[1].ljust(2, '0'))}"
            assert percentile == (named or title.rsplit(" ", 1)[1])
        elif not per_minute:
            assert "rate(" not in expr, title
    share, line = (
        (
            f"sum({change}({_series('jobs_failed_total', window)}))",
            f"sum({change}({_series('jobs_completed_total', window)}))",
        )
        for change, window in (
            ("increase", "$__range"),
            ("rate", "$__rate_interval"),
        )
    )
    # Without "> 0", 0/0 leaves the tile blank instead of saying "No data".
    assert shares == [
        f"{share[0]} / (({share[1]} + {share[0]}) > 0)",
        f"{line[0]} / ({line[1]} + {line[0]})",
    ]


@pytest.mark.parametrize("name", BOARDS)
def test_dashboards_fit_any_grafana_and_hold_nothing_private(name: str) -> None:
    board = BOARDS[name]
    assert board["editable"] is False
    assert board["uid"] == name.removesuffix(".json")
    ids = [panel["id"] for panel in board["panels"]]
    assert len(ids) == len(set(ids))
    variables = {item["name"]: item for item in board["templating"]["list"]}
    assert variables["datasource"]["query"] == "prometheus"
    assert variables["exporter"]["datasource"] == SOURCE
    for panel in _panels(board):
        assert panel["title"]
        assert panel["description"]
        assert panel["datasource"] == SOURCE
        for target in panel["targets"]:
            assert target["datasource"] == SOURCE
            assert 'instance="$exporter"' in target["expr"]
    text = json.dumps(board).lower()
    for private in ("://", "password", "localhost", "docker.internal", "tenant_id"):
        assert private not in text
    assert re.search(r"\d+\.\d+\.\d+\.\d+", text) is None


# ---------------------------------------------------------------- the service


def _service(name: str = "grafana") -> str:
    """The Compose service without comment lines (no YAML parser is a dependency)."""
    found = re.search(
        rf"^  {name}:\n((?:    .*\n|\n)+)", _text("compose.yaml"), re.MULTILINE
    )
    assert found is not None
    return found[1]


def _block(name: str, service: str = "grafana") -> list[str]:
    """The lines under one key of the service, which must be there once."""
    found = re.findall(
        rf"^    {name}:\n((?:      .*\n)+)", _service(service), re.MULTILINE
    )
    assert len(found) == 1, name
    return [line.strip() for line in found[0].splitlines()]


def test_grafana_is_loopback_only_and_has_no_default_password() -> None:
    service = _service()
    # Anything else, such as env_file or network_mode, needs a look at this test.
    assert re.findall(r"^    (\S+?):", service, re.MULTILINE) == [
        "image", "profiles", "restart", "entrypoint", "environment", "ports", "tmpfs",
        "volumes", "networks", "logging",
    ]  # fmt: skip
    assert re.search(r"image: grafana/grafana:\d+\.\d+\.\d+\n", service)
    assert _block("ports") == ['- "127.0.0.1:${GRAFANA_PORT:-3001}:3000"']

    settings = [line.split(": ", 1) for line in _block("environment")]
    assert len({name for name, _ in settings}) == len(settings)
    assert {name: value.strip('"') for name, value in settings} == {
        "GF_SECURITY_ADMIN_USER": "admin",
        "GF_SECURITY_ADMIN_PASSWORD": "$$__file{/etc/grafana/admin-password}",
        "GF_AUTH_ANONYMOUS_ENABLED": "false",
        "GF_USERS_ALLOW_SIGN_UP": "false",
        "GF_PUBLIC_DASHBOARDS_ENABLED": "false",
        "GF_SNAPSHOTS_ENABLED": "false",
        "GF_METRICS_ENABLED": "false",
        "GF_ANALYTICS_REPORTING_ENABLED": "false",
        "GF_ANALYTICS_CHECK_FOR_UPDATES": "false",
        "GF_ANALYTICS_CHECK_FOR_PLUGIN_UPDATES": "false",
        "GF_PLUGINS_PREINSTALL_DISABLED": "true",
        "GF_PLUGINS_PREINSTALL_AUTO_UPDATE": "false",
        "GF_PLUGINS_PLUGIN_ADMIN_ENABLED": "false",
        "GF_NEWS_NEWS_FEED_ENABLED": "false",
        "GF_SECURITY_DISABLE_GRAVATAR": "true",
    }
    # Nothing is kept: a volume would hold old passwords.
    assert _block("tmpfs") == ["- /var/lib/grafana:uid=472,gid=0,mode=0700,size=256m"]


def test_grafana_gets_its_files_read_only() -> None:
    def secret(variable: str, placeholder: str, target: str) -> list[str]:
        return [
            "- type: bind",
            f"source: ${{{variable}:-./infra/{placeholder}}}",
            f"target: {target}",
            "read_only: true",
            "bind:",
            "create_host_path: false",
        ]

    provisioning = "infra/grafana/provisioning"
    assert _block("volumes") == [
        f"- ./{provisioning}/datasources:/etc/grafana/provisioning/datasources:ro",
        f"- ./{provisioning}/dashboards:/etc/grafana/provisioning/dashboards:ro",
        "- ./infra/grafana/dashboards:/etc/grafana/dashboards:ro",
        *secret(
            "BROWSERFLEET_GRAFANA_PASSWORD_FILE",
            "grafana-password.unset",
            "/etc/grafana/admin-password",
        ),
        *secret(
            "BROWSERFLEET_PROMETHEUS_PASSWORD_FILE",
            "prometheus-password-text.unset",
            "/etc/grafana/prometheus-password",
        ),
    ]


def test_the_metrics_profile_does_not_start_grafana() -> None:
    """Without a password file it would keep restarting for users of Prometheus."""
    compose = _text("compose.yaml")
    assert re.findall(r"^    profiles: (.*)$", compose, re.MULTILINE) == [
        '["metrics"]',
        '["grafana"]',
        '["traces"]',
    ]
    assert 'profiles: ["grafana"]' in _service()


def test_grafana_signs_in_to_prometheus_with_the_users_file() -> None:
    interval = re.search(r"scrape_interval: (\w+)", _text("infra/prometheus.yml"))
    assert interval is not None
    source = _text("infra/grafana/provisioning/datasources/browserfleet.yml")
    lines = [line.split(" #")[0].strip(" -") for line in source.splitlines()]
    assert [line for line in lines if not line.endswith(":")] == [
        "apiVersion: 1",
        "name: BrowserFleet Prometheus",
        "uid: browserfleet-prometheus",
        "type: prometheus",
        "access: proxy",
        "url: http://prometheus:9090",
        "isDefault: true",
        "editable: false",
        "basicAuth: true",
        "basicAuthUser: admin",
        "basicAuthPassword: $__file{/etc/grafana/prometheus-password}",
        f"timeInterval: {interval[1]}",
    ]


def test_an_edited_dashboard_file_is_read_again() -> None:
    """Up to 10 seconds Grafana waits for file events, which Docker Desktop loses."""
    provider = _text("infra/grafana/provisioning/dashboards/browserfleet.yml")
    interval = re.search(r"updateIntervalSeconds: (\d+)\n", provider)
    assert interval is not None
    assert int(interval[1]) > 10
    assert "allowUiUpdates: false\n" in provider


def _sh() -> str:
    found = shutil.which("sh")
    if found is None:
        git = Path(r"C:\Program Files\Git\usr\bin\sh.exe")
        if not git.exists():
            pytest.skip("no POSIX shell on this machine")
        found = str(git)
    return found


def _start(
    tmp_path: Path, admin: bytes | None, prometheus: bytes = b"text\n"
) -> subprocess.CompletedProcess[str]:
    """Runs the Compose entrypoint itself, with other paths and no Grafana."""
    if admin is not None:
        (tmp_path / "admin-password").write_bytes(admin)
    (tmp_path / "prometheus-password").write_bytes(prometheus)
    script = re.search(r"      - \|\n((?:        .*\n)+)", _service())
    assert script is not None
    command = script[1].replace("$$", "$")
    for old, new in (
        ("/etc/grafana/", "./"),
        ("exec /run.sh", "echo started"),
    ):
        assert old in command
        command = command.replace(old, new)
    shell = _sh()
    # Git's shell is not on PowerShell's path, and nor are the tools beside it.
    tools = os.pathsep.join([str(Path(shell).parent), os.environ["PATH"]])
    done = subprocess.run(
        [shell, "-c", command],
        cwd=tmp_path,
        env={**os.environ, "PATH": tools},
        capture_output=True,
        text=True,
        check=False,
    )
    assert "s3cret" not in done.stdout + done.stderr
    assert (done.stdout == "started\n") is (done.returncode == 0)
    assert ("Grafana not started" in done.stderr) is (done.returncode != 0)
    return done


@pytest.mark.parametrize(
    ("content", "starts"),
    [
        (b"s3cret+/=\r\n", True),
        (b"s3cret", True),
        (b"", False),
        (b"\r\n", False),
        (b"two words\n", False),
        (b"two\nlines\n", False),
        (None, False),  # no such file
        ("grafana-password.unset", False),  # what is mounted without the variable
        ("prometheus-password-text.unset", False),
    ],
)
def test_grafana_does_not_start_without_a_password(
    tmp_path: Path, content: bytes | str | None, starts: bool
) -> None:
    if isinstance(content, str):
        assert f":-./infra/{content}}}" in _service()
        content = (ROOT / "infra" / content).read_bytes()
    done = _start(tmp_path, content)
    assert (done.returncode == 0) is starts
    assert ("holding one password" in done.stderr) is not starts
    assert "Panels will show an error" not in done.stderr


@pytest.mark.parametrize(
    "content",
    [
        codecs.BOM_UTF16_LE + "s3cret\r\n".encode("utf-16-le"),  # PowerShell 5.1 ">"
        codecs.BOM_UTF16_BE + "s3cret\r\n".encode("utf-16-be"),
        "s3cret\r\n".encode("utf-16-le"),
        codecs.BOM_UTF8 + b"s3cret\r\n",  # its Set-Content -Encoding utf8
    ],
    ids=["utf-16-le", "utf-16-be", "utf-16-no-mark", "utf-8-mark"],
)
def test_a_password_file_in_another_encoding_is_named_in_the_log(
    tmp_path: Path, content: bytes
) -> None:
    """Grafana would take the extra bytes as part of the password."""
    done = _start(tmp_path, content)
    assert done.returncode != 0
    assert "BROWSERFLEET_GRAFANA_PASSWORD_FILE is not plain text" in done.stderr
    # A wrong Prometheus password leaves Grafana usable; its panels show the error.
    done = _start(tmp_path, b"s3cret\n", content)
    assert done.returncode == 0
    assert "BROWSERFLEET_PROMETHEUS_PASSWORD_FILE is not plain text" in done.stderr
