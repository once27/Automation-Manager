import json
import signal
import traceback
from pathlib import Path
from uuid import uuid4

import pytest
from browserfleet_worker import main as main_module
from browserfleet_worker.config import WorkerConfig, load_config
from pydantic import ValidationError


def config_payload() -> dict[str, object]:
    return {
        "endpoint": "wss://control.example/api/v1/workers/connect",
        "credential": "a" * 32,
        "worker_id": str(uuid4()),
        "worker_name": "linux-01",
        "hostname": "linux-01.example",
        "platform": "linux",
        "environment": "docker",
        "worker_version": "0.1.0",
        "capabilities": {
            "browsers": ["chromium"],
            "execution_modes": ["headless"],
            "session_modes": ["ephemeral"],
            "max_concurrency": 1,
        },
        "resources": {"cpu_cores": 2, "memory_mb": 2048},
    }


def test_config_requires_secure_websocket() -> None:
    payload = config_payload()
    payload["endpoint"] = "ws://localhost:8000/api/v1/workers/connect"

    with pytest.raises(ValidationError, match="wss://"):
        WorkerConfig.model_validate(payload)


def test_load_config_validates_json(tmp_path: Path) -> None:
    config_path = tmp_path / "worker.json"
    config_path.write_text("{}", encoding="utf-8")

    with pytest.raises(ValueError, match=r"endpoint \(missing\)"):
        load_config(config_path)


@pytest.mark.parametrize("typed", [None, "typed-by-an-operator"])
def test_typed_worker_version_loads_and_is_ignored_with_one_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, typed: str | None
) -> None:
    payload = config_payload()
    del payload["worker_version"]
    if typed is not None:  # a worker.json from before the worker knew its version
        payload["worker_version"] = typed
    path = tmp_path / "worker.json"
    path.write_text(json.dumps(payload), encoding="utf-8")

    load_config(path)

    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == (0 if typed is None else 1)
    assert all("worker_version" in text for text in warnings)
    assert "typed-by-an-operator" not in caplog.text


def test_docker_worker_cannot_claim_headed() -> None:
    """Only a ``linux_headed`` worker has a display for headed jobs."""
    payload = config_payload()
    payload["credential"] = "SECRET-CREDENTIAL-VALUE-1234"
    payload["capabilities"] = {
        "browsers": ["chromium"],
        "execution_modes": ["headless", "headed"],
        "session_modes": ["ephemeral"],
        "max_concurrency": 1,
    }

    with pytest.raises(ValidationError, match="linux_headed") as raised:
        WorkerConfig.model_validate(payload)

    assert "SECRET-CREDENTIAL-VALUE" not in str(raised.value)  # main() logs this


@pytest.mark.parametrize("modes", [["headed"], ["headless", "headed"], ["headless"]])
def test_linux_headed_worker_may_offer_either_mode_or_both(modes: list[str]) -> None:
    payload = config_payload()
    payload["environment"] = "linux_headed"
    payload["capabilities"] = {
        "browsers": ["chromium"],
        "execution_modes": modes,
        "session_modes": ["ephemeral"],
        "max_concurrency": 1,
    }

    assert WorkerConfig.model_validate(payload).capabilities.execution_modes == modes


MARKER = "MARKER-CREDENTIAL-must-not-be-logged-0123456789"


def _invalid_configs(environment: str) -> dict[str, tuple[object, str]]:
    """Each as the file's content, and the field and error type it must be named by."""
    good = config_payload()
    good["environment"] = environment
    good["credential"] = MARKER
    missing = {key: value for key, value in good.items() if key != "endpoint"}
    capabilities = {
        "browsers": ["chromium"],
        "execution_modes": ["headless"],
        "session_modes": ["ephemeral"],
        "max_concurrency": 1,
    }
    return {
        "missing field": (missing, "endpoint (missing)"),
        "only the credential": ({"credential": MARKER}, "worker_id (missing)"),
        "short credential": (
            {**good, "credential": MARKER[:12]},
            "credential (too_short)",
        ),
        "credential in another field": (
            {**good, "worker_id": MARKER},
            "worker_id (uuid_parsing)",
        ),
        "unknown field": ({**good, "api_key": MARKER}, "api_key (extra_forbidden)"),
        "not an object": ([MARKER], "the file (model_type)"),
        "plain ws": (
            {**good, "endpoint": f"ws://{MARKER}"},
            "endpoint (endpoint_needs_wss)",
        ),
        "blank name": (
            {**good, "worker_name": "  "},
            "worker_name (blank)",
        ),
        "repeated browser": (
            {
                **good,
                "capabilities": {**capabilities, "browsers": [MARKER, MARKER]},
            },
            "capabilities.browsers (empty_or_repeated)",
        ),
    }


@pytest.mark.parametrize("environment", ["docker", "linux_headed"])
@pytest.mark.parametrize("case", list(_invalid_configs("docker")))
def test_a_bad_config_is_logged_without_its_values(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
    environment: str,
    case: str,
) -> None:
    content, named = _invalid_configs(environment)[case]
    path = tmp_path / "worker.json"
    path.write_text(json.dumps(content), encoding="utf-8")
    previous = {n: signal.getsignal(n) for n in (signal.SIGTERM, signal.SIGINT)}
    try:
        code = main_module.main(["--config", str(path)])
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)
    output = caplog.text + "".join(capsys.readouterr())

    assert code == 1
    assert "worker stopped:" in output
    assert named in output
    assert "MARKER" not in output


def test_a_bad_config_error_carries_no_values_in_its_traceback(tmp_path: Path) -> None:
    path = tmp_path / "worker.json"
    path.write_text(json.dumps({"credential": MARKER}), encoding="utf-8")

    with pytest.raises(ValueError) as raised:
        load_config(path)

    assert "MARKER" not in "".join(traceback.format_exception(raised.value))
