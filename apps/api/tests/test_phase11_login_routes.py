# ruff: noqa: F811
# pyright: reportPrivateUsage=false, reportUnusedImport=false
"""Phase 11 slice 13d: the four login routes, with a fake provider.

``login-contract.json`` is the other half's description of them: the dashboard was built
against it, and its fake API serves the answers in it.
"""

import hashlib
import json
import re
import socket
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import timedelta
from http.server import BaseHTTPRequestHandler
from typing import Any, cast

import httpx2
import pytest
from browserfleet_api.db.models import User, UserSession
from browserfleet_api.db.session import create_session_factory
from browserfleet_api.login.provider import MAX_CALLS, ProviderClient
from browserfleet_api.login.sessions import LoginRuntime
from browserfleet_api.main import app
from database_support import API_ROOT, migrated_engine  # noqa: F401  (fixture)
from log_support import (  # noqa: F401  (fixtures)
    Lines,
    clean_logging,
    lines,
    real_server,
)
from login_provider_support import (
    DISCOVERY,
    EMAIL,
    SUBJECT,
    FakeProvider,
    fake_provider,
    send_json,
    settings_for,
)
from login_session_support import LENGTH, SESSION, ask, set_state, turn_login_on
from sqlalchemy import event, select
from test_phase11_access_rules import STAFF, _in_thread, rule, sessions
from test_phase11_audit import (
    SLUG,
    World,
    _add_tenant,
    world,  # noqa: F401  (fixture)
)

CONTRACT: dict[str, Any] = json.loads(
    (API_ROOT.parent / "dashboard/tests/support/login-contract.json").read_text("utf-8")
)
START = "/api/v1/auth/login/start"
COMPLETE = "/api/v1/auth/login/complete"
SECRETS = ("state", "nonce", "code_verifier")


@dataclass(slots=True)
class Portal:
    """The dashboard and the browser of one person."""

    world: World
    provider: FakeProvider

    def start(self) -> dict[str, str]:
        answer = self.world.client.post(START)
        assert answer.status_code == 200, answer.text
        return answer.json()

    def body(self, **changes: Any) -> dict[str, Any]:
        """What the dashboard sends once the person has signed in at the provider."""
        begun = self.start()
        return {
            "code": self.provider.authorize(begun["authorization_url"]),
            "nonce": begun["nonce"],
            "code_verifier": begun["code_verifier"],
            "iss": None,
            "tenant": None,
            **changes,
        }

    def complete(self, body: dict[str, Any] | None = None) -> Any:
        return self.world.client.post(COMPLETE, json=body or self.body())

    def token(self, **changes: Any) -> str:
        answer = self.complete(self.body(**changes))
        assert answer.status_code == 200, answer.text
        return answer.json()["session_token"]


@pytest.fixture
def portal(world: World, monkeypatch: pytest.MonkeyPatch) -> Iterator[Portal]:
    with fake_provider() as provider:
        provider.claims["groups"] = [STAFF]
        turn_login_on(monkeypatch, provider.issuer)
        yield Portal(world, provider)


def code_of(answer: Any) -> tuple[int, str]:
    return answer.status_code, answer.json()["error"]["code"]


# ------------------------------------------------------------------------ the contract


def differences(
    expected: Any, found: Any, nullable: list[str], path: str = ""
) -> list[str]:
    """As the file's ``about`` says: names, types and the values with a format."""
    if found is None:
        fits = expected is None or path in nullable
        return [] if fits else [f"{path} is null"]
    if type(expected) is not type(found):
        return [f"{path} is {type(found).__name__}, not {type(expected).__name__}"]
    if isinstance(expected, dict):
        wanted, got = cast(dict[str, Any], expected), cast(dict[str, Any], found)
        if wanted.keys() != got.keys():
            return [f"{path} has {sorted(got)}, not {sorted(wanted)}"]
        return [
            problem
            for name in wanted
            for problem in differences(
                wanted[name], got[name], nullable, f"{path}.{name}".lstrip(".")
            )
        ]
    if isinstance(expected, list):
        example = cast(list[Any], expected)[0]
        return [
            problem
            for item in cast(list[Any], found)
            for problem in differences(example, item, nullable, f"{path}[]")
        ]
    name = path.rpartition(".")[2]
    pattern = CONTRACT["formats"].get("tenant" if name == "slug" else name)
    if pattern is not None and not re.fullmatch(pattern, str(found)):
        return [f"{path} does not have its format"]
    return []


def test_the_routes_are_those_of_the_contract() -> None:
    found = {
        (method, path)
        for each in app.routes
        if (path := getattr(each, "path", "")).startswith("/api/v1/auth/")
        for method in getattr(each, "methods", ())
    }
    assert found == {(r["method"], r["path"]) for r in CONTRACT["routes"].values()}


def test_the_answers_match_the_contract(
    portal: Portal, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each success and each error that the file names for each route."""
    world, provider = portal.world, portal.provider
    rule(world, "group", STAFF, "operator")
    rule(world, "group", STAFF, "viewer", _add_tenant(world.factory, "globex")[0])
    seen: set[tuple[str, str]] = set()

    def check(name: str, wanted: str, **request: Any) -> Any:
        route = CONTRACT["routes"][name]
        answer = world.client.request(route["method"], route["path"], **request)
        seen.add((name, wanted))
        assert answer.headers["X-Request-ID"], (name, wanted)
        if wanted == "ok":
            expected = route["ok"]
            assert answer.status_code == expected["status"], answer.text
            body = answer.json() if answer.content else None
            assert differences(expected["body"], body, expected["nullable"]) == []
        else:
            expected = CONTRACT["errors"][wanted]
            assert code_of(answer) == (expected["status"], wanted), name
            error = answer.json()["error"]
            assert error.keys() == {"code", "message", "request_id", "details"}
            assert error["request_id"] == answer.headers["X-Request-ID"]
            assert differences(expected["details"], error["details"], []) == []
            assert re.fullmatch(CONTRACT["formats"]["request_id"], error["request_id"])
        if answer.status_code == 401:
            for header, value in CONTRACT["headers"]["every_401"].items():
                assert answer.headers[header] == value
        if wanted != "VALIDATION_ERROR":
            assert answer.headers["Cache-Control"] == "no-store", (name, wanted)
        return answer

    check("start", "ok")
    used = portal.body(iss=provider.issuer, tenant=SLUG)
    example = CONTRACT["routes"]["complete"]["request"]
    assert differences(example["body"], used, example["nullable"]) == []
    token = check("complete", "ok", json=used).json()["session_token"]
    check("complete", "LOGIN_FAILED", json=used)  # the code was used
    check("complete", "LOGIN_REFUSED", json=portal.body(tenant="not-theirs"))
    check("complete", "VALIDATION_ERROR", json={**used, "nonce": "short"})

    def bearer(secret: str) -> dict[str, Any]:
        return {"headers": {"Authorization": f"Bearer {secret}"}}

    # ``logout`` ends the session, so it comes last.
    for name in ("session", "logout"):
        check(name, "AUTHENTICATION_REQUIRED")
        check(name, "INVALID_API_KEY", **bearer("nothing"))
        check(name, "INVALID_SESSION", **bearer(f"bf_session_{'a' * 43}"))
        check(name, "SESSION_REQUIRED", **bearer(world.key))
        shown = check(name, "ok", **bearer(token))
        if name == "session":
            assert shown.json()["other_tenants"] == [
                {"slug": "globex", "name": shown.json()["other_tenants"][0]["name"]}
            ]

    body = portal.body()
    login = cast(LoginRuntime, app.state.login)
    for _ in range(MAX_CALLS):
        assert login.provider._slots.acquire(blocking=False)
    check("complete", "LOGIN_BUSY", json=body)
    login = turn_login_on(monkeypatch, provider.issuer)  # nothing is kept yet
    for _ in range(MAX_CALLS):
        assert login.provider._slots.acquire(blocking=False)
    check("start", "LOGIN_BUSY")

    provider.answers[DISCOVERY] = lambda request: send_json(request, {}, 503)
    turn_login_on(monkeypatch, provider.issuer)
    check("start", "PROVIDER_UNAVAILABLE")
    check("complete", "PROVIDER_UNAVAILABLE", json=body)

    set_state(monkeypatch, "login", None)
    check("start", "LOGIN_NOT_CONFIGURED")
    check("complete", "LOGIN_NOT_CONFIGURED", json=body)

    assert seen == {
        (name, wanted)
        for name, route in CONTRACT["routes"].items()
        for wanted in ("ok", *route["errors"])
    }


def test_the_body_has_exactly_the_names_of_the_contract(portal: Portal) -> None:
    example = CONTRACT["routes"]["complete"]["request"]
    good, nullable = example["body"], example["nullable"]
    assert code_of(portal.complete(good)) == (400, "LOGIN_FAILED")  # read, then refused
    bad = [{k: v for k, v in good.items() if k != name} for name in good]
    bad += [{**good, name: None} for name in good if name not in nullable]
    bad += [
        {**good, "state": good["nonce"]},
        {**good, "code": ""},
        {**good, "code": "a\x00"},
        {**good, "code": "a" * 4097},
        {**good, "nonce": good["nonce"] + "\n"},
        {**good, "tenant": "No Slug"},
        {**good, "iss": "a" * 2049},
    ]
    for body in bad:
        assert code_of(portal.complete(body)) == (422, "VALIDATION_ERROR"), body
    assert sessions(portal.world) == []


# ---------------------------------------------------------------------- a whole login


def test_a_full_login_gives_a_session(portal: Portal) -> None:
    world = portal.world
    rule(world, "group", STAFF, "operator")
    token = portal.token()
    status, shown = ask(world, token)
    assert status == 200
    assert shown["user"]["subject"] == SUBJECT and shown["user"]["email"] == EMAIL
    assert shown["tenant"]["slug"] == SLUG and shown["role"] == "operator"
    with world.factory() as session:
        [stored] = session.scalars(select(UserSession))
    assert stored.token_hash == hashlib.sha256(token.encode()).hexdigest()
    assert stored.expires_at - stored.last_seen_at == LENGTH == timedelta(hours=8)
    assert shown["user"]["id"] == str(stored.user_id)
    # The request that made it is the one in the audit log.
    [signed_in] = [row for row in world.rows() if row.action == "user.signed_in"]
    assert signed_in.request_id is not None


def test_the_issuer_of_the_callback_is_passed_on(portal: Portal) -> None:
    rule(portal.world, "group", STAFF, "viewer")
    wrong = portal.complete(portal.body(iss="https://another.example"))
    assert code_of(wrong) == (400, "LOGIN_FAILED")
    assert portal.token(iss=portal.provider.issuer)


def test_a_person_may_have_no_email(portal: Portal) -> None:
    rule(portal.world, "group", STAFF, "viewer")
    portal.provider.claims["email"] = None  # the claim is left out
    status, shown = ask(portal.world, portal.token())
    assert status == 200 and shown["user"]["email"] is None
    expected = CONTRACT["routes"]["session"]["ok"]
    # Nobody can switch here, and an empty list has the right form too.
    assert differences(expected["body"], shown, expected["nullable"]) == []


def test_the_login_routes_ignore_a_credential(portal: Portal) -> None:
    """Such as the ended session of the person who logs in again."""
    world = portal.world
    rule(world, "group", STAFF, "viewer")
    for value in ("Bearer nothing", f"Bearer bf_session_{'a' * 43}", "Basic x", ""):
        headers = {"Authorization": value}
        body = portal.body()
        assert world.client.post(START, headers=headers).status_code == 200
        answer = world.client.post(COMPLETE, json=body, headers=headers)
        assert answer.status_code == 200, value


def test_the_groups_the_provider_left_out_end_no_session(portal: Portal) -> None:
    rule(portal.world, "group", STAFF, "viewer")
    token = portal.token()
    portal.provider.claims.update(groups=None, hasgroups=True)
    assert code_of(portal.complete()) == (403, "LOGIN_REFUSED")
    assert ask(portal.world, token)[0] == 200
    # An empty list is an answer: the person is in no group any more.
    portal.provider.claims.update(groups=[], hasgroups=None)
    assert code_of(portal.complete()) == (403, "LOGIN_REFUSED")
    assert ask(portal.world, token) == (401, "INVALID_SESSION")


def test_a_refusal_names_no_tenant(portal: Portal) -> None:
    """One answer for a tenant that is not theirs, one that does not exist, and one
    they are disabled in."""
    world = portal.world
    _add_tenant(world.factory, "not-theirs")

    def refusal(tenant: str | None) -> Any:
        answer = portal.complete(portal.body(tenant=tenant))
        assert answer.status_code == 403
        error = answer.json()["error"]
        del error["request_id"]
        return error

    first = refusal(None)
    assert first["details"] == {"subject": SUBJECT}
    rule(world, "group", STAFF, "viewer")
    portal.token()
    others = [refusal("not-theirs"), refusal("unknown")]
    with world.factory.begin() as session:
        session.scalars(select(User)).one().status = "disabled"
    assert [*others, refusal(SLUG), refusal(None)] == [first] * 4


def test_a_failed_commit_gives_no_token(
    portal: Portal, monkeypatch: pytest.MonkeyPatch
) -> None:
    rule(portal.world, "group", STAFF, "viewer")
    body = portal.body()
    failing = create_session_factory(portal.world.engine)

    def fail(_session: object) -> None:
        raise RuntimeError("the connection is gone")

    event.listen(failing, "before_commit", fail)
    set_state(monkeypatch, "session_factory", failing)
    answer = portal.complete(body)
    assert code_of(answer) == (500, "INTERNAL_ERROR")
    assert "bf_session_" not in answer.text
    assert sessions(portal.world) == []


# ------------------------------------------------------------ a provider in difficulty


def test_a_dead_provider_stops_only_new_logins(
    portal: Portal, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = portal.world
    rule(world, "group", STAFF, "viewer")
    token = portal.token()
    with socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))
        address = f"http://127.0.0.1:{closed.getsockname()[1]}"
        dead = ProviderClient(settings_for(address))
        alive = cast(LoginRuntime, app.state.login)
        set_state(
            monkeypatch,
            "login",
            LoginRuntime(dead, alive.session_length, alive.session_idle),
        )
        answer = world.client.post(START)
    assert code_of(answer) == (503, "PROVIDER_UNAVAILABLE")
    assert ask(world, token)[0] == 200
    assert ask(world, world.key, path="/api/v1/jobs")[0] == 200


def test_a_hanging_provider_does_not_use_up_the_threads(portal: Portal) -> None:
    """A real server, because its routes share one pool of threads."""
    rule(portal.world, "group", STAFF, "viewer")
    bodies = [portal.body() for _ in range(MAX_CALLS + 1)]
    go_on = threading.Event()

    def hang(request: BaseHTTPRequestHandler) -> None:
        go_on.wait(20)
        send_json(request, {"error": "invalid_grant"}, 400)

    portal.provider.answers["/token"] = hang
    with (
        real_server(app) as port,
        httpx2.Client(base_url=f"http://127.0.0.1:{port}", timeout=15) as client,
    ):
        started = [
            _in_thread(lambda body=body: client.post(COMPLETE, json=body).status_code)
            for body in bodies[:-1]
        ]
        try:
            ends = time.monotonic() + 4
            while portal.provider.calls["/token"] < MAX_CALLS:
                assert time.monotonic() < ends, "the calls did not reach the provider"
                time.sleep(0.01)
            assert code_of(client.post(COMPLETE, json=bodies[-1])) == (
                503,
                "LOGIN_BUSY",
            )
            assert client.get("/health").status_code == 200
            jobs = client.get("/api/v1/jobs", headers=portal.world.auth)
            assert jobs.status_code == 200
            assert all(results == [] for _, results in started), "none was waiting"
        finally:
            go_on.set()
            for thread, _ in started:
                thread.join(15)
    assert [results for _, results in started] == [[400]] * MAX_CALLS


# ------------------------------------------------------------------------ what is told


def test_no_log_line_holds_code_token_or_email(portal: Portal, lines: Lines) -> None:
    world = portal.world
    rule(world, "group", STAFF, "viewer")
    begun = portal.start()
    code = portal.provider.authorize(begun["authorization_url"])
    body = {
        "code": code,
        "nonce": begun["nonce"],
        "code_verifier": begun["code_verifier"],
        "iss": None,
        "tenant": None,
    }
    token = portal.complete(body).json()["session_token"]
    id_token = portal.provider.last_id_token
    portal.complete(body)  # LOGIN_FAILED
    user_id = ask(world, token)[1]["user"]["id"]
    refused = portal.complete(portal.body(tenant="not-theirs"))
    assert code_of(refused) == (403, "LOGIN_REFUSED")
    ask(world, token, "DELETE")
    ask(world, token)

    text = lines.text
    hidden = [*(begun[name] for name in SECRETS), code, token, id_token]
    hidden += [id_token.split(".")[1], EMAIL, SUBJECT, STAFF, "zqaccess"]
    assert [secret for secret in hidden if secret in text] == []
    audited = str([row.metadata_json for row in world.rows()])
    assert [secret for secret in hidden if secret in audited] == []

    # It did look at the lines, and they say who by an ID.
    found = lines.all()
    assert "no_access" in {line.get("error_code") for line in found}
    for path in (COMPLETE, SESSION):
        done = [
            x for x in found if x.get("route") == path and x.get("status_code") == 200
        ]
        assert [line["user_id"] for line in done] == [user_id]
