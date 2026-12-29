"""A release has one version: every component says the same."""

import json
import re
import tomllib
from pathlib import Path

from browserfleet_api import __version__
from browserfleet_api.main import app
from browserfleet_worker import __version__ as worker_version

ROOT = Path(__file__).resolve().parents[3]
PROJECTS = ["", "apps/api", "workers/agent", "packages/sdk-python"]


def test_every_component_has_the_same_version() -> None:
    projects = [
        tomllib.loads((ROOT / folder / "pyproject.toml").read_text("utf-8"))["project"]
        for folder in PROJECTS
    ]
    lock = tomllib.loads((ROOT / "uv.lock").read_text("utf-8"))
    locked = {package["name"]: package.get("version") for package in lock["package"]}
    dashboard = json.loads((ROOT / "apps/dashboard/package.json").read_text("utf-8"))

    # Tags are vX.Y.Z: Python and npm spell pre-release suffixes differently.
    assert re.fullmatch(r"\d+\.\d+\.\d+", __version__)
    found = {
        f"{project['name']} pyproject.toml": project["version"] for project in projects
    }
    found |= {
        f"{project['name']} in uv.lock": locked[project["name"]] for project in projects
    }
    found |= {
        "dashboard package.json": dashboard["version"],
        "browserfleet_worker": worker_version,
        "the API's OpenAPI document": app.version,
    }
    assert found == dict.fromkeys(found, __version__)
