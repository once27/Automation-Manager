"""Shared workers run only registered workflows, never job-supplied source."""

import ast
import hashlib
from pathlib import Path

import pytest

PACKAGE = Path(__file__).parents[1] / "browserfleet_worker"
FORBIDDEN_CALLS = {"eval", "exec", "compile", "__import__"}
FORBIDDEN_MODULES = {"importlib", "subprocess", "runpy", "pickle"}
FORBIDDEN_ATTRIBUTES = {"evaluate", "evaluate_handle", "add_init_script"}
# The one script that the worker runs in a page (ADR-0019, owner's answer Q8). It must
# stand in the call itself, as plain text, and be this very text: another fixed script
# could run what it is given as an argument. Review a changed one before its hash here.
SCRIPT_FILE = "job_secrets.py"
SCRIPT_SHA256 = "fe35e6dc2b064b5cef72f3aa87b7ede64029cd63bb4f344879cd09ec0538ec88"


def _is_fixed_script(call: ast.Call) -> bool:
    script = call.args[0] if call.args else None
    return (
        isinstance(call.func, ast.Attribute)
        and call.func.attr == "evaluate"
        and isinstance(script, ast.Constant)
        and isinstance(script.value, str)
        and hashlib.sha256(script.value.encode()).hexdigest() == SCRIPT_SHA256
    )


def _findings(name: str, source: str) -> list[str]:
    """``name`` is the path inside the package."""
    found: list[str] = []
    scripts = 0
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call):
            target = node.func
            if isinstance(target, ast.Name) and target.id in FORBIDDEN_CALLS:
                found.append(f"{name}: {target.id}()")
            if (
                isinstance(target, ast.Attribute)
                and target.attr in FORBIDDEN_ATTRIBUTES
            ):
                if name == SCRIPT_FILE and _is_fixed_script(node):
                    scripts += 1
                else:
                    found.append(f"{name}: .{target.attr}()")
        names = (
            [alias.name for alias in node.names]
            if isinstance(node, ast.Import)
            else [node.module or ""]
            if isinstance(node, ast.ImportFrom)
            else []
        )
        found += [
            f"{name}: import {module}"
            for module in names
            if module.split(".")[0] in FORBIDDEN_MODULES
        ]
    if scripts > 1:
        found.append(f"{name}: {scripts} scripts")
    return found


def test_worker_package_has_no_way_to_execute_job_data() -> None:
    found: list[str] = []
    for path in PACKAGE.rglob("*.py"):
        name = path.relative_to(PACKAGE).as_posix()
        found += _findings(name, path.read_text(encoding="utf-8"))

    assert found == []


def _the_call() -> str:
    """The allowed call, as it is written in its file."""
    source = (PACKAGE / SCRIPT_FILE).read_text(encoding="utf-8")
    calls = [
        ast.get_source_segment(source, node)
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call) and _is_fixed_script(node)
    ]
    assert len(calls) == 1
    assert calls[0] is not None
    return calls[0]


@pytest.mark.parametrize(
    "source",
    [
        "e.evaluate('x')",
        "e.evaluate('(field, text) => eval(text)', value)",
        "e.evaluate(script)",
        "e.evaluate(f'x{value}')",
        "e.evaluate('x' + value)",
        "e.evaluate('x'.format(value))",
        "e.evaluate(expression='x')",
        "e.evaluate_handle('x')",
        "e.add_init_script('x')",
    ],
)
def test_no_other_script_is_allowed_beside_the_fixed_one(source: str) -> None:
    assert _findings(SCRIPT_FILE, source) != []


def test_the_fixed_script_is_allowed_once_in_one_file_and_unchanged() -> None:
    call = _the_call()
    assert _findings(SCRIPT_FILE, call) == []

    assert _findings("client.py", call) != []
    assert _findings("workflows/job_secrets.py", call) != []
    assert _findings(SCRIPT_FILE, f"({call}, {call})") != []
    changed = call.replace("field.focus();", "eval(value);")
    assert changed != call
    assert _findings(SCRIPT_FILE, changed) != []
    for method in ("evaluate_handle", "add_init_script"):
        other = call.replace(".evaluate(", f".{method}(", 1)
        assert other != call
        assert _findings(SCRIPT_FILE, other) != []
