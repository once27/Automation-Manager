"""The side-effect demo workflow: approved, one GET, nothing else."""

from __future__ import annotations

import asyncio
import importlib
import sys
from pathlib import Path
from typing import Any

import pytest
from browserfleet_worker.workflows.base import WorkflowExecutionError
from browserfleet_worker.workflows.registry import default_registry
from browserfleet_worker.workflows.side_effect import (
    GOTO_TIMEOUT_MS,
    SideEffectDemoWorkflow,
)

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))  # as the demo's own imports
demo: Any = importlib.import_module("phase6_demo")


class RecordingPage:
    """Records every call; any other use of the page raises."""

    def __init__(self, *, fail: bool = False) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.fail = fail

    async def goto(self, url: str, **kwargs: Any) -> Any:
        self.calls.append(("goto", (url, kwargs)))
        if self.fail:
            raise OSError("connection refused")
        return type("Response", (), {"status": 200})()

    async def title(self) -> str:
        self.calls.append(("title", None))
        return "Side effect page"

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"the workflow used page.{name}")


def test_workflow_is_approved() -> None:
    registry = default_registry()
    assert registry.is_approved("side_effect_demo", "1.0.0")
    assert registry.is_approved("side_effect_demo", "1.1.0")
    assert isinstance(registry.get("side_effect_demo", "1.0.0"), SideEffectDemoWorkflow)


def test_records_the_visit() -> None:
    page = RecordingPage()
    result = asyncio.run(SideEffectDemoWorkflow().run(page, {"url": "http://example.test/x?key=a"}))  # type: ignore[arg-type]
    assert result == {
        "url": "http://example.test/x?key=a",
        "status_code": 200,
        "title": "Side effect page",
    }


@pytest.mark.parametrize(
    "url", ["file:///etc/passwd", "chrome://version", "ftp://x/y", "javascript:1", "", None, 5]
)
def test_refuses_non_http_urls(url: object) -> None:
    page = RecordingPage()
    with pytest.raises(WorkflowExecutionError):
        asyncio.run(SideEffectDemoWorkflow().run(page, {"url": url}))  # type: ignore[arg-type]
    assert page.calls == []


def test_makes_one_get_and_nothing_else() -> None:
    page = RecordingPage()
    asyncio.run(SideEffectDemoWorkflow().run(page, {"url": "https://example.test/", "x": "ignored"}))  # type: ignore[arg-type]
    assert [name for name, _ in page.calls] == ["goto", "title"]


def test_navigation_error_becomes_a_workflow_error() -> None:
    with pytest.raises(WorkflowExecutionError):
        asyncio.run(SideEffectDemoWorkflow().run(RecordingPage(fail=True), {"url": "http://h.test/"}))  # type: ignore[arg-type]


def test_the_navigation_timeout_reaches_goto_and_outlasts_the_demo_hold() -> None:
    page = RecordingPage()
    result = asyncio.run(SideEffectDemoWorkflow().run(page, {"url": "http://h.test/"}))  # type: ignore[arg-type]
    (_, (url, kwargs)) = page.calls[0]
    assert url == "http://h.test/"
    assert kwargs == {"wait_until": "domcontentloaded", "timeout": GOTO_TIMEOUT_MS}
    assert result["status_code"] == 200
    # The demo's page holds its first reply for HOLD_SECONDS; the navigation must wait longer.
    assert kwargs["timeout"] > demo.HOLD_SECONDS * 1000
