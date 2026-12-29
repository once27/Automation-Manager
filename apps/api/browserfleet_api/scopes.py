"""Every scope an API key can have, and the roles that stand for some of them."""

from collections.abc import Mapping
from typing import Literal

SCOPES = (
    "workflow:read",
    "workflow:write",
    "job:read",
    "job:write",
    "result:read",
    "trace:read",
    "worker:read",
    "worker:write",
    "worker:provision",
    "pool:write",
    "audit:read",
    "key:read",
    "key:write",
    "session:read",
    "session:use",
    "session:write",
)

Role = Literal["viewer", "operator", "admin"]

# What each role gives a new key. The key stores the scopes, not the role, so a change
# here reaches later keys only. What a role leaves out hands out a secret, decides what
# may run or where, or shows who may do what (ADR-0014).
# ``trace:read`` is in none of them: a trace holds the passwords and cookies of the sites
# a job visited, so it is given to a key by name, and to people with an access rule.
# ``result:read`` counts only for workflow versions that are restricted
# (``result_access.py``), and for jobs with a persistent browser session.
# ``session:use`` runs a job with a saved login; ``session:write`` decides which code may
# (ADR-0020).
_VIEWER = ("workflow:read", "job:read", "worker:read", "session:read")
_OPERATOR = (*_VIEWER, "result:read", "job:write", "worker:write", "session:use")
_ADMIN = (
    *_OPERATOR,
    "workflow:write",
    "worker:provision",
    "pool:write",
    "audit:read",
    "key:read",
    "key:write",
    "session:write",
)
ROLE_SCOPES: Mapping[Role, tuple[str, ...]] = {
    "viewer": _VIEWER,
    "operator": _OPERATOR,
    "admin": _ADMIN,
}


def scopes_of_person(role: str, *, read_traces: bool) -> frozenset[str]:
    """Empty for ``owner``, which the database allows and nothing gives."""
    for name, scopes in ROLE_SCOPES.items():
        if name == role:
            return frozenset((*scopes, "trace:read") if read_traces else scopes)
    return frozenset()
