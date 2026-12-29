"""Workflow base protocol and error types."""

from __future__ import annotations

import re
from collections.abc import Collection
from typing import TYPE_CHECKING, Any, Protocol, cast
from urllib.parse import urlsplit

from playwright.async_api import Page

if TYPE_CHECKING:  # that module imports this one
    from browserfleet_worker.job_secrets import JobSecrets

# The name of a secret: the workflow's own, and the one in the worker's folder.
SECRET_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,99}")


class WorkflowError(Exception):
    """Base exception for workflow execution errors."""


class WorkflowNotFoundError(WorkflowError):
    """Workflow identifier or version was not found in the approved registry."""


class WorkflowExecutionError(WorkflowError):
    """Workflow raised an error during browser automation execution."""


# What tells apart browser errors that carry no net:: code. Looked for in the first
# line; the text around it is never kept.
_CATEGORIES = (
    ("Download is starting", "the address started a download"),
    ("Cannot navigate to invalid URL", "invalid URL"),
    ("Unknown engine", "unknown selector engine"),
    ("while parsing", "invalid selector"),
)


def require_web_url(url: str) -> None:
    """Refuse all but http and https: file:, chrome: and similar would read the
    worker's own machine."""
    try:
        scheme = urlsplit(url.strip()).scheme.lower()
    except ValueError:
        # Its message quotes the address, password and all.
        scheme = ""
    if scheme not in ("http", "https"):
        raise WorkflowExecutionError("'url' must be an http or https address")


def failure_reason(error: BaseException) -> str:
    """A browser or workflow error, named without its text.

    Playwright quotes the address and selectors it was given, which are job input,
    and an error message is stored and shown where the input is not. So only the
    method that failed, and a code or category from a fixed set, are taken from it.
    """
    text = str(error).partition("\n")[0]
    method = re.match(r"[A-Z]\w*\.\w+: ", text)
    prefix = method[0] if method else ""
    text = text[len(prefix) :]
    code = re.match(r"net::ERR_[A-Z0-9_]+", text)
    if code:
        return prefix + code[0]
    for sign, category in _CATEGORIES:
        if sign in text:
            return prefix + category
    return prefix + type(error).__name__


class Workflow(Protocol):
    """Protocol for approved, statically-loaded Playwright workflows.

    A workflow runs with a persistent session only if its class says
    ``keeps_session = True``. The browser state is saved when such a run returns, so
    it **must raise if the website shows that it is logged out**: a result would
    replace the good saved state with a logged-out one.
    """

    async def run(self, page: Page, input_payload: dict[str, Any]) -> dict[str, Any]:
        """Execute the workflow on an active browser page and return structured data."""
        ...


class SecretWorkflow(Protocol):
    """An approved workflow that types secrets (ADR-0019).

    ``secret_names`` are its own names for them. A job has to name a secret of the
    worker for exactly these, and the workflow runs with ``run_with_secrets``:
    ``await secrets.fill(locator, name)`` types one, only on a website listed for it.
    It must not put a value anywhere else, and must not keep ``secrets``.
    """

    secret_names: frozenset[str]

    async def run_with_secrets(
        self, page: Page, input_payload: dict[str, Any], secrets: JobSecrets
    ) -> dict[str, Any]:
        """As ``Workflow.run``. The result must be plain JSON data."""
        ...


def declared_secrets(workflow: object) -> frozenset[str]:
    """The names a workflow declares, or none. Raises TypeError or ValueError for a
    declaration that no job could satisfy."""
    declared: object = getattr(workflow, "secret_names", None)
    if declared is None:
        return frozenset()
    if isinstance(declared, str) or not isinstance(declared, Collection):
        raise TypeError("secret_names must be a set of names")
    names = list(cast(Collection[object], declared))
    found = frozenset(
        name for name in names if isinstance(name, str) and SECRET_NAME.fullmatch(name)
    )
    if len(found) != len(set(names)):
        raise ValueError(
            "each of secret_names must be 1 to 100 of a-z, 0-9, '.', '_' and '-', "
            "and start with a letter or digit"
        )
    if found and not callable(getattr(workflow, "run_with_secrets", None)):
        raise ValueError("a workflow with secret_names needs run_with_secrets")
    return found
