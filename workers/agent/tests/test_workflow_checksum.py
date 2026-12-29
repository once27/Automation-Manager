"""The checksum of a workflow's code, and the list of what has been released."""

from __future__ import annotations

import ast
import re
import runpy
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from browserfleet_worker.workflows import checksum
from browserfleet_worker.workflows.checksum import registry_checksums, workflow_checksum
from browserfleet_worker.workflows.registry import WorkflowRegistry, default_registry

PACKAGE = Path(__file__).parents[1] / "browserfleet_worker"
NAME = "browserfleet_worker"
# Shared by all workflows and not part of any checksum: a release of the worker may
# change them without making every workflow a new version.
SHARED = {"workflows/base.py", "job_secrets.py"}

# The code of every approved version. **Never change a line: add one.** A version means
# one program, and the control plane compares its checksum with the registered one. If a
# test below fails, a workflow's file has changed: register the new code under a new
# version. An old version that stays approved needs its old code in a file of its own.
# Remove a line only together with its version in ``registry.py``.
RELEASED = {
    ("demo_extraction", "1.0.0"): (
        "sha256:98b823a35df9ca62f07accbdf457e9354e8ae2c5034bb738d6a76b9f493701d8"
    ),
    ("invoice_extraction", "1.0.0"): (
        "sha256:98b823a35df9ca62f07accbdf457e9354e8ae2c5034bb738d6a76b9f493701d8"
    ),
    ("side_effect_demo", "1.0.0"): (
        "sha256:9841510c933ecfdce79c8d8a158fa16182de96bcf0ac3dd9d54ba39fe24424b7"
    ),
    ("session_demo", "1.0.0"): (
        "sha256:17a4bdb0ee378a1ef456695f4b84c1de4e331718e33fc227cb24b05ef2d37de1"
    ),
    ("side_effect_demo", "1.1.0"): (
        "sha256:9841510c933ecfdce79c8d8a158fa16182de96bcf0ac3dd9d54ba39fe24424b7"
    ),
}


def _module(path: Path, monkeypatch: pytest.MonkeyPatch, name: str = "zq_flow") -> Any:
    """What importing the file gives, as far as finding a class's source needs it."""
    module = ModuleType(name)
    module.__file__ = str(path)
    monkeypatch.setitem(sys.modules, name, module)
    return module


def _workflow(
    folder: Path,
    monkeypatch: pytest.MonkeyPatch,
    source: bytes = b"class Flow:\n    pass\n",
    *,
    class_name: str = "Flow",
    source_files: tuple[str, ...] | None = None,
) -> object:
    folder.mkdir(exist_ok=True)
    path = folder / "flow.py"
    path.write_bytes(source)
    _module(path, monkeypatch)
    members: dict[str, Any] = {"__module__": "zq_flow"}
    if source_files is not None:
        members["source_files"] = source_files
    return type(class_name, (), members)()


# ----------------------------------------------------------------- the approved ones


def test_every_approved_workflow_has_a_checksum() -> None:
    registry = default_registry()
    found = registry_checksums(registry)

    assert [
        (name, version) for name in sorted(found) for version in sorted(found[name])
    ] == registry.approved()
    for versions in found.values():
        for value in versions.values():
            assert re.fullmatch(r"sha256:[0-9a-f]{64}", value)


def test_the_code_of_a_released_version_has_not_changed() -> None:
    found = {
        (name, version): value
        for name, versions in registry_checksums(default_registry()).items()
        for version, value in versions.items()
    }
    assert found == RELEASED, "a workflow's code changed: it needs a new version"


def test_the_command_prints_what_to_register(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert checksum.main() == 0

    assert capsys.readouterr().out.splitlines() == [
        f"{name}  {version}  {value}"
        for (name, version), value in sorted(RELEASED.items())
    ]


# ------------------------------------------------------------------ what is in it


def test_line_endings_do_not_change_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    unix = workflow_checksum(
        _workflow(tmp_path / "a", monkeypatch, b"class Flow:\n    x = 1\n")
    )
    windows = workflow_checksum(
        _workflow(tmp_path / "b", monkeypatch, b"class Flow:\r\n    x = 1\r\n")
    )

    assert unix is not None and unix == windows


def test_a_changed_source_or_class_name_changes_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = b"class Flow:\n    x = 1\n"
    values = [
        workflow_checksum(_workflow(tmp_path, monkeypatch, source)),
        workflow_checksum(_workflow(tmp_path, monkeypatch, source + b"# note\n")),
        workflow_checksum(_workflow(tmp_path, monkeypatch, source, class_name="Other")),
    ]

    assert None not in values
    assert len(set(values)) == 3


def test_a_listed_file_is_part_of_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def value() -> str | None:
        return workflow_checksum(
            _workflow(tmp_path, monkeypatch, source_files=("parts.py",))
        )

    alone = workflow_checksum(_workflow(tmp_path, monkeypatch))
    (tmp_path / "parts.py").write_bytes(b"A = 1\n")
    first = value()
    (tmp_path / "parts.py").write_bytes(b"A = 2\n")
    second = value()

    assert None not in (alone, first, second)
    assert len({alone, first, second}) == 3


def test_the_border_between_two_files_is_part_of_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same bytes, cut in another place, are other files."""

    def value(one: bytes, two: bytes) -> str | None:
        flow = _workflow(tmp_path, monkeypatch, source_files=("one.py", "two.py"))
        (tmp_path / "one.py").write_bytes(one)
        (tmp_path / "two.py").write_bytes(two)
        return workflow_checksum(flow)

    first, second = value(b"A\nB\n", b"C\n"), value(b"A\n", b"B\nC\n")

    assert first is not None and second is not None
    assert first != second


def test_what_an_instance_was_created_with_is_not_part_of_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A limit of the checksum (ADR-0016): it covers files and the class name.

    So two versions that differ only in what ``registry.py`` gives the constructor
    have the same checksum.
    """
    one = _workflow(tmp_path, monkeypatch)
    other = type(one)()
    vars(other)["timeout"] = 5

    assert vars(one) != vars(other)
    assert workflow_checksum(one) is not None
    assert workflow_checksum(one) == workflow_checksum(other)


def _instance_state(workflow: object) -> list[str]:
    """The names of what this one instance holds, in ``__dict__`` or in slots."""
    names: set[str] = set(getattr(workflow, "__dict__", ()))
    for cls in type(workflow).__mro__:
        slots: str | tuple[str, ...] = cls.__dict__.get("__slots__", ())
        names.update([slots] if isinstance(slots, str) else slots)
    return sorted(names)


def test_no_approved_workflow_carries_instance_state() -> None:
    """The checksum would not see it (the test above), so none is approved.

    A setting belongs in the workflow's class, which is hashed.
    """
    registry = default_registry()
    for name, version in registry.approved():
        state = _instance_state(registry.get(name, version))
        assert not state, (
            f"{name} {version} carries {state}: make it a class of its own"
        )


def test_instance_state_is_noticed() -> None:
    class Plain:
        timeout = 5  # of the class, and so of its source

    class Set:
        def __init__(self) -> None:
            self.timeout = 5

    class Slotted:
        __slots__ = ("limit",)

    class OneSlot(Slotted):
        __slots__ = "other"  # noqa: PLC0205

    assert _instance_state(Plain()) == []
    assert _instance_state(Set()) == ["timeout"]
    assert _instance_state(OneSlot()) == ["limit", "other"]


# ------------------------------------------------------------- when there is none


def test_a_workflow_without_a_readable_source_has_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    missing_part = _workflow(tmp_path, monkeypatch, source_files=("gone.py",))
    assert workflow_checksum(missing_part) is None

    _module(tmp_path / "gone.py", monkeypatch, "zq_gone")
    no_source: Any = type("Flow", (), {"__module__": "zq_gone"})()
    assert workflow_checksum(no_source) is None

    no_file = type("Flow", (), {"__module__": "builtins"})()
    assert workflow_checksum(no_file) is None

    registry = WorkflowRegistry()
    registry.register("lost", "1.0.0", no_source)
    assert registry_checksums(registry) == {}

    monkeypatch.setattr(checksum, "default_registry", lambda: registry)
    assert checksum.main() == 1
    printed = capsys.readouterr()
    assert printed.out == ""
    assert "lost 1.0.0" in printed.err


# ----------------------------------------- nothing that a workflow uses is left out


def _imported(source: str, folder: tuple[str, ...]) -> set[str]:
    """The files of this package that the source imports, relative to the package.

    ``folder`` is where the source lies in the package: ``("workflows",)``.
    """
    found: set[str] = set()

    def add(module: str) -> bool:
        parts = module.split(".")
        target = PACKAGE.joinpath(*parts[1:])
        if parts[0] != NAME or target == PACKAGE:
            return False
        for file in (target.with_suffix(".py"), target / "__init__.py"):
            if file.is_file():
                found.add(file.relative_to(PACKAGE).as_posix())
                return True
        return False

    package = [NAME, *folder]
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            for alias in node.names:
                add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            base = package[: len(package) - node.level + 1] if node.level else []
            module = ".".join([*base, *([node.module] if node.module else [])])
            # ``from package import module`` names files; other names are in ``module``.
            named = [add(f"{module}.{alias.name}") for alias in node.names]
            if not all(named):
                add(module)
    return found


def test_no_workflow_imports_a_file_that_its_checksum_leaves_out() -> None:
    registry = default_registry()
    for name, version in registry.approved():
        files = checksum.source_files(registry.get(name, version))
        assert files is not None
        hashed = {file.relative_to(PACKAGE).as_posix() for file in files}
        used: set[str] = set()
        for file in files:
            if file.suffix == ".py":
                folder = file.relative_to(PACKAGE).parent.parts
                used |= _imported(file.read_text(encoding="utf-8"), folder)
        left_out = used - hashed - SHARED
        assert not left_out, f"{name} {version}: list {left_out} in source_files"


@pytest.mark.parametrize(
    "source",
    [
        "from browserfleet_worker.workflows.demo import DemoExtractionWorkflow",
        "from browserfleet_worker.workflows import demo",
        "import browserfleet_worker.workflows.demo",
        "from .demo import DemoExtractionWorkflow",
        "from . import demo",
        "from ..workflows import demo",
        "def later():\n    from .demo import DemoExtractionWorkflow",
    ],
)
def test_every_way_to_import_a_file_is_noticed(source: str) -> None:
    assert _imported(source, ("workflows",)) == {"workflows/demo.py"}


def test_other_packages_are_not_files_of_the_worker() -> None:
    source = (
        "import json\nfrom playwright.async_api import Page\nimport browserfleet_api"
    )
    assert _imported(source, ("workflows",)) == set()


def test_the_image_check_expects_what_the_command_prints(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``workers/docker/check_checksums.py`` reads ``RELEASED`` without importing it."""
    script = Path(__file__).parents[2] / "docker" / "check_checksums.py"
    released_lines = runpy.run_path(str(script))["released_lines"]

    assert checksum.main() == 0
    assert released_lines() == capsys.readouterr().out.splitlines()
