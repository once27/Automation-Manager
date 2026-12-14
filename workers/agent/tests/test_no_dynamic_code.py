"""Shared workers run only registered workflows, never job-supplied source."""

import ast
from pathlib import Path

PACKAGE = Path(__file__).parents[1] / "browserfleet_worker"
FORBIDDEN_CALLS = {"eval", "exec", "compile", "__import__"}
FORBIDDEN_MODULES = {"importlib", "subprocess", "runpy", "pickle"}
FORBIDDEN_ATTRIBUTES = {"evaluate", "evaluate_handle", "add_init_script"}


def test_worker_package_has_no_way_to_execute_job_data() -> None:
    found: list[str] = []
    for path in PACKAGE.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call):
                target = node.func
                if isinstance(target, ast.Name) and target.id in FORBIDDEN_CALLS:
                    found.append(f"{path.name}: {target.id}()")
                if isinstance(target, ast.Attribute) and target.attr in FORBIDDEN_ATTRIBUTES:
                    found.append(f"{path.name}: .{target.attr}()")
            names = (
                [alias.name for alias in node.names]
                if isinstance(node, ast.Import)
                else [node.module or ""]
                if isinstance(node, ast.ImportFrom)
                else []
            )
            found += [
                f"{path.name}: import {name}"
                for name in names
                if name.split(".")[0] in FORBIDDEN_MODULES
            ]

    assert found == []
