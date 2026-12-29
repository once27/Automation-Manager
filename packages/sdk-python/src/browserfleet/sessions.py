"""Persistent sessions: saved logins that later jobs start with.

No answer of the API holds the saved state, a key or a link to either. A job uses
a session through ``execution["session"]``; see ``jobs.create``.
"""

from collections.abc import Sequence
from typing import Any
from uuid import UUID

from browserfleet.jobs import page_params, resource_id
from browserfleet.models import BrowserSession, Page, SessionLease
from browserfleet.transport import Retry, Transport, encode_body, parse_body


def _names(value: Sequence[str], what: str) -> list[str]:
    # A string is a sequence of its characters, which no type checker objects to.
    if isinstance(value, str):
        raise TypeError(f"{what} must be a list of strings, not one string")
    return list(value)


class Sessions:
    """``client.sessions``."""

    def __init__(self, transport: Transport) -> None:
        self._transport = transport

    def create(
        self,
        name: str,
        *,
        workflows: Sequence[str],
        origins: Sequence[str],
        worker_pool: str | None = None,
        regions: Sequence[str] | None = None,
        idle_timeout_seconds: int | None = None,
        max_lifetime_seconds: int | None = None,
    ) -> BrowserSession:
        """Make a Chromium session with no saved state yet. Needs ``session:write``.

        ``workflows`` names the registered workflows that may act with the saved
        login, and ``origins`` the websites whose cookies and storage are kept,
        each as a browser writes it, such as ``https://portal.example.com``.
        Neither can be changed later: make a new session for that. A name stays
        taken after its session is revoked or has expired.

        Without the timeouts the server's apply: 7 days without use, and 30 days
        in all.

        It is not repeated after an unclear outcome: a second one would answer
        with ``SESSION_NAME_TAKEN``.
        """
        body: dict[str, Any] = {
            "name": name,
            "workflows": _names(workflows, "workflows"),
            "origins": _names(origins, "origins"),
        }
        if worker_pool is not None:
            body["worker_pool"] = worker_pool
        if regions is not None:
            body["regions"] = _names(regions, "regions")
        if idle_timeout_seconds is not None:
            body["idle_timeout_seconds"] = idle_timeout_seconds
        if max_lifetime_seconds is not None:
            body["max_lifetime_seconds"] = max_lifetime_seconds
        response = self._transport.request(
            "POST", "api/v1/sessions", content=encode_body(body), retry=Retry.NOT_SENT
        )
        return parse_body(response, BrowserSession)

    def get(self, session_id: UUID | str) -> BrowserSession:
        path = f"api/v1/sessions/{resource_id(session_id)}"
        return parse_body(self._transport.request("GET", path), BrowserSession)

    def list(
        self, *, limit: int | None = None, offset: int | None = None
    ) -> Page[BrowserSession]:
        """Sessions oldest first, also revoked and expired ones."""
        response = self._transport.request(
            "GET", "api/v1/sessions", params=page_params(limit, offset)
        )
        return parse_body(response, Page[BrowserSession])

    def history(
        self,
        session_id: UUID | str,
        *,
        limit: int | None = None,
        offset: int | None = None,
    ) -> Page[SessionLease]:
        """The runs that had the session, newest first. Those of deleted jobs are
        gone."""
        response = self._transport.request(
            "GET",
            f"api/v1/sessions/{resource_id(session_id)}/history",
            params=page_params(limit, offset),
        )
        return parse_body(response, Page[SessionLease])

    def reset(self, session_id: UUID | str) -> BrowserSession:
        """Throw the saved state away, so that the next run starts without one.

        This also ends ``needs_reset``. A run that has the session goes on, and
        what it saves is refused. A revoked or expired session raises
        ``ConflictError`` (``SESSION_UNAVAILABLE``).

        It is not repeated after an unclear outcome, so that a state saved in
        between is not thrown away: if the error says ``outcome_unknown``, read
        the session before calling this again.
        """
        response = self._transport.request(
            "POST",
            f"api/v1/sessions/{resource_id(session_id)}/reset",
            retry=Retry.NOT_APPLIED,
        )
        return parse_body(response, BrowserSession)

    def revoke(self, session_id: UUID | str) -> BrowserSession:
        """End the session for good: its saved state is destroyed, a run that has
        it is asked to stop and waiting jobs fail. Safe to repeat.

        It does not log out at the website. Do that there too.
        """
        response = self._transport.request(
            "POST", f"api/v1/sessions/{resource_id(session_id)}/revoke"
        )
        return parse_body(response, BrowserSession)
