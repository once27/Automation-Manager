"""Demo workflow for persistent sessions: log in once, stay logged in (ADR-0020).

It is made for the small website of ``scripts/session_demo_site.py``, whose login asks
for no password, so that no secret is in any job. A page marked
``data-session-demo-account`` is logged in; one with a ``data-session-demo-login``
button is not, and the workflow presses it. On any other page it raises.

With ``execution.session.mode`` "persistent" the second run finds the first run's
login and presses nothing: its result says ``was_logged_in: true``.
"""

from __future__ import annotations

from typing import Any

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page

from browserfleet_worker.workflows.base import (
    WorkflowExecutionError,
    failure_reason,
    require_web_url,
)

_ACCOUNT = "[data-session-demo-account]"
_LOGIN = "[data-session-demo-login]"


class SessionDemoWorkflow:
    """Opens the given page, logs in if it has to, and says whether it had to."""

    keeps_session = True

    async def run(self, page: Page, input_payload: dict[str, Any]) -> dict[str, Any]:
        url = input_payload.get("url")
        if not url or not isinstance(url, str):
            raise WorkflowExecutionError(
                "input_payload must contain a non-empty 'url' string"
            )
        require_web_url(url)
        try:
            response = await page.goto(
                url, wait_until="domcontentloaded", timeout=60_000
            )
            account = page.locator(_ACCOUNT).first
            was_logged_in = await account.count() > 0
            if not was_logged_in:
                button = page.locator(_LOGIN).first
                # Raising keeps the saved state: a result would replace it.
                if await button.count() == 0:
                    raise WorkflowExecutionError(
                        "the website shows neither an account nor a way to log in"
                    )
                await button.click()
                await account.wait_for(state="attached", timeout=30_000)
            return {
                "url": url,
                "status_code": response.status if response else 0,
                "was_logged_in": was_logged_in,
                "account": (await account.inner_text()).strip()[:200],
            }
        except (PlaywrightError, OSError, ValueError) as error:
            reason = failure_reason(error)
            raise WorkflowExecutionError(f"session demo failed: {reason}") from error
