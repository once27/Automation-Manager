# pyright: reportPrivateUsage=false
"""The optional local trace viewer: Grafana Tempo in Compose (Phase 9 slice 9b, ADR-0015).

Tempo has no login, so what keeps traces private is which port is published and who
shares a network with it. The Docker host's own network can reach it all the same. That a job's trace is found in Grafana was checked by hand.
"""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from browserfleet_api.tracing import ENDPOINT_ENV, load_trace_settings
from test_phase9_grafana import ROOT, _block, _service, _text


def _values(path: str) -> list[str]:
    """The lines that set something, without comments and indentation."""
    lines = [line.split(" #")[0].strip(" -") for line in _text(path).splitlines()]
    return [line for line in lines if line and not line.endswith(":")]


def test_only_the_port_that_receives_spans_is_published() -> None:
    service = _service("tempo")
    # Anything else, such as env_file or network_mode, needs a look at this test.
    assert re.findall(r"^    (\S+?):", service, re.MULTILINE) == [
        "image", "profiles", "restart", "command", "environment", "ports", "networks",
        "read_only", "cap_drop", "security_opt", "mem_limit", "memswap_limit", "cpus",
        "tmpfs", "volumes", "logging",
    ]  # fmt: skip
    assert re.search(r"image: grafana/tempo:\d+\.\d+\.\d+\n", service)
    assert 'profiles: ["traces"]\n' in service
    assert _block("ports", "tempo") == ['- "127.0.0.1:${TEMPO_PORT:-4318}:4318"']
    assert "read_only: true\n" in service
    assert 'cap_drop: ["ALL"]\n' in service
    assert 'security_opt: ["no-new-privileges:true"]\n' in service
    # Without the second, Docker allows as much swap again.
    assert "    mem_limit: 768m\n    memswap_limit: 768m # no swap on top\n" in service
    # In memory only: a volume would keep the traces of all tenants on disk.
    assert _block("volumes", "tempo") == ["- ./infra/tempo.yaml:/etc/tempo.yaml:ro"]
    assert _block("tmpfs", "tempo") == [
        "- /var/tempo:uid=10001,gid=10001,mode=0700,size=192m"
    ]


def test_only_grafana_shares_a_network_with_tempo() -> None:
    compose = _text("compose.yaml")
    assert _block("networks", "tempo") == ["- traces"]
    # Named networks replace the default one, over which Grafana reaches Prometheus.
    assert _block("networks") == ["- default # Prometheus", "- traces"]
    assert len(re.findall(r"^    networks:", compose, re.MULTILINE)) == 2
    assert re.search(r"^networks:\n  traces:\n\n", compose, re.MULTILINE)
    assert "network_mode" not in compose


def test_tempo_keeps_everything_in_memory_and_calls_nobody() -> None:
    assert _values("infra/tempo.yaml") == [
        "http_listen_port: 3200",
        "grpc_listen_address: 127.0.0.1",
        "log_level: warn",
        "endpoint: 0.0.0.0:4318",
        "rate_limit_bytes: 1000000",
        "burst_size_bytes: 4000000",
        "max_live_traces_bytes: 64000000",
        "backend: local",
        "path: /var/tempo/blocks",
        "path: /var/tempo/wal",
        "block_retention: 24h",
        "reporting_enabled: false",
    ]


def test_grafana_reads_tempo_as_a_second_data_source() -> None:
    source = "infra/grafana/provisioning/datasources/browserfleet-traces.yml"
    assert _values(source) == [
        "apiVersion: 1",
        "name: BrowserFleet Tempo",
        "uid: browserfleet-tempo",
        "type: tempo",
        "access: proxy",
        "url: http://tempo:3200",
        "isDefault: false",  # the dashboards' is Prometheus
        "editable: false",
    ]


def test_the_documented_endpoint_is_the_published_port() -> None:
    example = (ROOT / ".env.example").read_text(encoding="utf-8")
    port = re.search(r"^# TEMPO_PORT=(\d+)$", example, re.MULTILINE)
    assert port is not None
    assert f"${{TEMPO_PORT:-{port[1]}}}" in _service("tempo")
    endpoint = f"http://127.0.0.1:{port[1]}/v1/traces"
    assert endpoint in example
    settings = load_trace_settings({ENDPOINT_ENV: endpoint})
    assert settings is not None and settings.plain_http


# ------------------------------------------------------- with Tempo, the pinned image


def _verify(config: Path) -> subprocess.CompletedProcess[str]:
    docker = shutil.which("docker")
    ready = docker is not None and (
        subprocess.run(
            [docker, "version"], capture_output=True, check=False, timeout=60
        ).returncode
        == 0
    )
    if docker is None or not ready:
        if os.environ.get("CI"):
            pytest.fail("CI is set but Docker does not answer: Tempo is not asked")
        pytest.skip("needs Docker, to run Tempo")
    image = re.search(r"image: (grafana/tempo:[\d.]+)\n", _service("tempo"))
    assert image is not None
    return subprocess.run(
        [
            docker, "run", "--rm", "--network", "none",
            f"--mount=type=bind,source={config},target=/etc/tempo.yaml,readonly",
            image[1], "-config.file=/etc/tempo.yaml", "-config.verify=true",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=300,  # the first run downloads the image
    )  # fmt: skip


def test_the_pinned_tempo_accepts_its_configuration(tmp_path: Path) -> None:
    """Settings are renamed between versions, and Tempo then does not start."""
    config = ROOT / "infra" / "tempo.yaml"
    done = _verify(config)
    assert done.returncode == 0, done.stdout + done.stderr
    wrong = tmp_path / "tempo.yaml"
    text = config.read_text(encoding="utf-8")
    wrong.write_text(text.replace("block_retention", "block_retentoin"), "utf-8")
    wrong.chmod(0o644)  # Tempo is another user in its container
    done = _verify(wrong)
    assert done.returncode != 0
    assert "block_retentoin" in done.stdout + done.stderr
