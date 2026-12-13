"""Workflow base protocol and error types."""

from __future__ import annotations

from typing import Any, Protocol

from playwright.async_api import Page


class WorkflowError(Exception):
    """Base exception for workflow execution errors."""


class WorkflowNotFoundError(WorkflowError):
    """Workflow identifier or version was not found in the approved registry."""


class WorkflowExecutionError(WorkflowError):
    """Workflow raised an error during browser automation execution."""


class Workflow(Protocol):
    """Protocol for approved, statically-loaded Playwright workflows."""

    async def run(self, page: Page, input_payload: dict[str, Any]) -> dict[str, Any]:
        """Execute the workflow on an active browser page and return structured data."""
        ...
