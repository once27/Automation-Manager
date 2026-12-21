"""The worker container keeps Chromium's sandbox, under a narrow seccomp profile.

Only running Chromium proves the sandbox starts (the CI smoke step does that).
These checks keep the profile narrow and keep every launcher passing it.
"""

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).parents[3]
PROFILE = "workers/docker/seccomp_profile.json"

# moby v28.1.1 profiles/seccomp/default.json, hashed as compact sorted JSON.
MOBY_DEFAULT_SHA256 = "885442dc08f21f8d60f99ea43d59af88b1c529103815fe24bbf9ce998d3a609d"


def test_profile_is_docker_default_plus_user_namespace_calls() -> None:
    profile: dict[str, Any] = json.loads((ROOT / PROFILE).read_text(encoding="utf-8"))
    added: dict[str, Any] = profile["syscalls"].pop(0)

    assert added["names"] == ["clone", "setns", "unshare"]
    assert added["action"] == "SCMP_ACT_ALLOW"
    assert set(added) == {"names", "action", "comment"}
    rest = json.dumps(profile, sort_keys=True, separators=(",", ":"))
    assert hashlib.sha256(rest.encode()).hexdigest() == MOBY_DEFAULT_SHA256


@pytest.mark.parametrize(
    "launcher",
    [
        ".github/workflows/ci.yml",
        "scripts/phase4_demo.py",
        "scripts/phase7_demo.py",
        "workers/docker/check_init.py",
        "workers/docker/smoke.py",
        "workers/docker/viewer/check_viewer.py",
        "workers/docker/viewer/run.py",
    ],
)
def test_launcher_uses_the_profile_without_weakening_the_container(
    launcher: str,
) -> None:
    text = (ROOT / launcher).read_text(encoding="utf-8")

    assert "--security-opt" in text
    assert Path(PROFILE).name in text
    for weakening in ("unconfined", "--privileged", "--cap-add", "--no-sandbox"):
        # smoke.py asserts that Chromium's own command line lacks --no-sandbox.
        if launcher.endswith("smoke.py") and weakening == "--no-sandbox":
            continue
        assert weakening not in text
