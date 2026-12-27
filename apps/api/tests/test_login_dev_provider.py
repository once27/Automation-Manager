"""The login provider for development: the real client accepts it, and it serves only
this machine (Phase 12, slice d3)."""

import base64
import hashlib
import html
import importlib.util
import json
import re
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx2
import pytest
from browserfleet_api.login.config import load_login_settings
from browserfleet_api.login.errors import LoginFailed
from browserfleet_api.login.provider import Identity, LoginStart, ProviderClient
from login_provider_support import encode

ROOT = Path(__file__).parents[3]
SCRIPT = ROOT / "scripts" / "login_dev_provider.py"
DASHBOARD = "http://localhost:3000"
CALLBACK = f"{DASHBOARD}/auth/callback"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("login_dev_provider", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


dev = _load()


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class Running:
    def __init__(self, port: int, secret_file: Path) -> None:
        self.port = port
        self.host = f"127.0.0.1:{port}"
        self.issuer = f"http://{self.host}"
        self.secret_file = secret_file
        self.clock = Clock()
        self.http = httpx2.Client(trust_env=False, timeout=10, base_url=self.issuer)

    def client(self) -> ProviderClient:
        """The API's own client, set up as an operator does it."""
        settings = load_login_settings(
            {
                "BROWSERFLEET_OIDC_ISSUER": self.issuer,
                "BROWSERFLEET_OIDC_CLIENT_ID": dev.CLIENT_ID,
                "BROWSERFLEET_OIDC_CLIENT_SECRET_FILE": str(self.secret_file),
                "BROWSERFLEET_DASHBOARD_URL": DASHBOARD,
            }
        )
        assert settings is not None
        return ProviderClient(settings)

    def choose(self, url: str, person: str) -> dict[str, str]:
        """What the browser does; gives the fields of the callback."""
        page = self.http.get(url)
        assert page.status_code == 200
        found = re.search(r'name="login" value="([^"]+)"', page.text)
        assert found is not None
        answer = self.http.post("/choose", data={"login": found[1], "person": person})
        assert answer.status_code == 303
        address, _, query = answer.headers["Location"].partition("?")
        assert address == CALLBACK
        fields = parse_qs(query)
        assert all(len(values) == 1 for values in fields.values())
        return {name: values[0] for name, values in fields.items()}

    def exchange(self, code: str, verifier: str, **changes: str) -> httpx2.Response:
        """The token request by hand, so that one part of it can be wrong."""
        client_id = changes.get("client_id", dev.CLIENT_ID)
        secret = changes.get("secret", self.secret_file.read_text("ascii"))
        login = base64.b64encode(f"{client_id}:{secret}".encode()).decode()
        return self.http.post(
            "/token",
            headers={"Authorization": f"Basic {login}"},
            data={
                "grant_type": "authorization_code",
                "code": code,
                "code_verifier": verifier,
                "redirect_uri": changes.get("redirect_uri", CALLBACK),
            },
        )


@pytest.fixture
def running(tmp_path: Path) -> Iterator[Running]:
    secret_file = tmp_path / "secret.txt"
    clock = Clock()
    with dev.open_server(DASHBOARD, secret_file, 0, clock) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.02,))
        thread.start()
        try:
            provider = Running(server.server_port, secret_file)
            provider.clock = clock
            with provider.http:
                yield provider
        finally:
            server.shutdown()
            thread.join(10)


def _query(**changes: str | None) -> dict[str, str]:
    """A right request for a login. ``None`` leaves a parameter out."""
    challenge = encode(hashlib.sha256(b"v" * 43).digest())
    query = {
        "response_type": "code",
        "client_id": dev.CLIENT_ID,
        "redirect_uri": CALLBACK,
        "scope": "openid profile email",
        "state": "zqstate",
        "nonce": "zqnonce",
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        **changes,
    }
    return {name: value for name, value in query.items() if value is not None}


def _finish(
    client: ProviderClient, begun: LoginStart, back: dict[str, str]
) -> Identity:
    return client.complete(
        code=back["code"],
        nonce=begun.nonce,
        code_verifier=begun.code_verifier,
        issuer=back.get("iss"),
    )


# ------------------------------------------------------------------ the real client


@pytest.mark.parametrize(
    ("subject", "name", "groups"),
    [
        ("dev-vera", "Vera Viewer", ("dev-viewers",)),
        ("dev-otto", "Otto Operator", ("dev-operators",)),
        ("dev-ada", "Ada Admin", ("dev-admins", "dev-globex")),
        ("dev-nils", "Nils Nobody", ()),
    ],
)
def test_the_real_client_logs_each_person_in(
    running: Running, subject: str, name: str, groups: tuple[str, ...]
) -> None:
    client = running.client()
    begun = client.start()

    back = running.choose(begun.url, subject)
    person = _finish(client, begun, back)

    assert back["state"] == begun.state
    assert back["iss"] == running.issuer
    assert (person.issuer, person.subject) == (running.issuer, subject)
    assert (person.name, person.groups) == (name, groups)
    assert person.email is not None and person.email.endswith("@example.com")
    assert not person.groups_left_out


def test_the_client_wants_the_issuer_that_the_callback_names(running: Running) -> None:
    client = running.client()
    begun = client.start()
    back = running.choose(begun.url, "dev-vera")
    del back["iss"]

    with pytest.raises(LoginFailed) as caught:
        _finish(client, begun, back)

    assert caught.value.reason == "callback_issuer"


def test_a_login_can_be_stopped(running: Running) -> None:
    begun = running.client().start()

    assert running.choose(begun.url, "stop") == {
        "error": "access_denied",
        "state": begun.state,
        "iss": running.issuer,
    }


# ------------------------------------------------------------ what a provider checks


@pytest.mark.parametrize(
    ("changes", "status", "error"),
    [
        ({}, 200, None),
        ({"verifier": "w" * 43}, 400, "invalid_grant"),
        ({"redirect_uri": "http://127.0.0.1:3000/auth/callback"}, 400, "invalid_grant"),
        ({"client_id": "browserfleet"}, 401, "invalid_client"),
        ({"secret": "w" * 43}, 401, "invalid_client"),
        ({"code": "w" * 43}, 400, "invalid_grant"),
    ],
    ids=["right", "verifier", "address", "client", "secret", "code"],
)
def test_a_code_works_once_and_only_with_its_verifier_client_and_address(
    running: Running, changes: dict[str, str], status: int, error: str | None
) -> None:
    begun = running.client().start()
    code = running.choose(begun.url, "dev-vera")["code"]
    values = {"code": code, "verifier": begun.code_verifier, **changes}

    first = running.exchange(**values)

    assert first.status_code == status
    assert first.json().get("error") == error
    if error is None:
        again = running.exchange(**values)
        assert (again.status_code, again.json()) == (400, {"error": "invalid_grant"})


@pytest.mark.parametrize(("seconds", "status"), [(59, 200), (60, 400)])
def test_a_code_is_good_for_a_minute(
    running: Running, seconds: int, status: int
) -> None:
    begun = running.client().start()
    code = running.choose(begun.url, "dev-vera")["code"]

    running.clock.now += seconds

    assert running.exchange(code, begun.code_verifier).status_code == status


@pytest.mark.parametrize(
    "changes",
    [
        {"client_id": "zqother"},
        {"client_id": None},
        {"redirect_uri": "https://fleet.example/auth/callback"},
        {"redirect_uri": f"{CALLBACK}/"},
        {"redirect_uri": f"{CALLBACK}?next=/"},
        {"redirect_uri": "http://127.0.0.1:3000/auth/callback"},
        {"redirect_uri": None},
    ],
)
def test_an_unknown_address_gets_no_redirect(
    running: Running, changes: dict[str, str | None]
) -> None:
    answer = running.http.get("/authorize", params=_query(**changes))

    assert answer.status_code == 400
    assert "Location" not in answer.headers
    assert "<form" not in answer.text


@pytest.mark.parametrize(
    "changes",
    [
        {"response_type": "token"},
        {"scope": "profile"},
        {"state": None},
        {"nonce": None},
        {"code_challenge": None},
        {"code_challenge": "short"},
        {"code_challenge_method": "plain"},
    ],
)
def test_an_incomplete_request_shows_no_people(
    running: Running, changes: dict[str, str | None]
) -> None:
    answer = running.http.get("/authorize", params=_query(**changes))

    assert answer.status_code == 400
    assert "Location" not in answer.headers
    assert "<form" not in answer.text


def test_a_parameter_that_is_there_twice_is_refused(running: Running) -> None:
    twice = urlencode([*_query().items(), ("redirect_uri", "https://fleet.example")])

    assert running.http.get(f"/authorize?{twice}").status_code == 400


def test_the_page_can_be_used_once(running: Running) -> None:
    page = running.http.get("/authorize", params=_query())
    found = re.search(r'name="login" value="([^"]+)"', page.text)
    assert found is not None
    form = {"login": found[1], "person": "dev-vera"}

    statuses = [running.http.post("/choose", data=form).status_code for _ in range(2)]

    assert statuses == [303, 400]


# ------------------------------------------------------------------ only this machine


def test_it_listens_on_this_machine_only(running: Running, tmp_path: Path) -> None:
    with dev.open_server(DASHBOARD, tmp_path / "other.txt", 0) as server:
        assert server.server_address[0] == "127.0.0.1"
        assert server.socket.getsockname()[0] == "127.0.0.1"
    # Nothing on the command line changes that.
    options = set(re.findall(r"--[a-z-]+", dev.make_parser().format_help()))
    assert options == {"--help", "--dashboard-url", "--secret-file", "--port"}


@pytest.mark.parametrize(
    "address",
    [
        "https://localhost:3000",
        "https://fleet.example",
        "http://fleet.example",
        "http://10.0.0.5:3000",
        "http://0.0.0.0:3000",
        "http://localhost.fleet.example",
        "http://localhost@fleet.example",
        "http://localhost:3000@fleet.example",
        "http://localhost:3000/dashboard",
        "http://localhost:3000?next=x",
        "http://localhost:3000\n",
        "http://localhost:99999",
        "localhost:3000",
        "",
    ],
)
def test_it_refuses_a_dashboard_elsewhere(tmp_path: Path, address: str) -> None:
    secret_file = tmp_path / "secret.txt"

    with (
        pytest.raises(dev.CannotStart) as caught,
        dev.open_server(address, secret_file, 0),
    ):
        pytest.fail("it started")

    assert "only a dashboard on this machine" in str(caught.value)
    assert "fleet.example" not in str(caught.value)
    assert not secret_file.exists()


@pytest.mark.parametrize(
    "address",
    ["http://localhost:3000", "http://127.0.0.1:3000/", "http://[::1]:3000"],
)
def test_it_sends_people_back_to_the_address_the_api_uses(
    tmp_path: Path, address: str
) -> None:
    secret_file = tmp_path / "secret.txt"
    secret_file.write_text("secret", "ascii")
    settings = load_login_settings(
        {
            "BROWSERFLEET_OIDC_ISSUER": "http://127.0.0.1:9400",
            "BROWSERFLEET_OIDC_CLIENT_ID": dev.CLIENT_ID,
            "BROWSERFLEET_OIDC_CLIENT_SECRET_FILE": str(secret_file),
            "BROWSERFLEET_DASHBOARD_URL": address,
        }
    )

    assert settings is not None
    assert dev.callback_address(address) == settings.redirect_uri


@pytest.mark.parametrize("path", ["/authorize", "/jwks", "/token", "/choose"])
@pytest.mark.parametrize("host", ["fleet.example", "localhost:{port}", "127.0.0.1"])
def test_another_host_name_is_refused(running: Running, host: str, path: str) -> None:
    method = "POST" if path in ("/token", "/choose") else "GET"

    answer = running.http.request(
        method, path, headers={"Host": host.format(port=running.port)}
    )

    assert answer.status_code == 421


# --------------------------------------------------------------------------- the page


def test_the_page_says_that_anybody_gets_in(running: Running) -> None:
    answer = running.http.get("/authorize", params=_query())

    assert "Development only. This provider lets anybody in as anybody." in answer.text
    for person in ("Vera Viewer", "Otto Operator", "Ada Admin", "Nils Nobody"):
        assert person in answer.text
    assert answer.headers["Cache-Control"] == "no-store"
    assert "frame-ancestors 'none'" in answer.headers["Content-Security-Policy"]


@pytest.mark.parametrize("name", list(_query()))
def test_the_page_repeats_nothing_from_the_address(running: Running, name: str) -> None:
    hostile = "zqhostile<script>alert(1)</script>"

    right = running.http.get("/authorize", params={**_query(), "extra": hostile})
    wrong = running.http.get("/authorize", params=_query(**{name: hostile}))
    unknown = running.http.get(f"/{hostile}")

    assert right.status_code == 200
    assert unknown.status_code == 404
    for answer in (right, wrong, unknown):
        text = html.unescape(answer.text)
        assert "zqhostile" not in text
        assert "<script" not in text


def test_an_unusual_request_is_not_repeated_either(running: Running) -> None:
    answer = running.http.request("ZQHOSTILE", "/zqhostile")

    assert answer.status_code == 501
    assert "zqhostile" not in answer.text.casefold()


# --------------------------------------------------------------- the secret, the port


def test_the_secret_file_is_its_own(tmp_path: Path) -> None:
    secret_file = tmp_path / "secret.txt"
    found: list[str] = []
    for _ in range(2):
        with dev.open_server(DASHBOARD, secret_file, 0):
            found.append(secret_file.read_text("ascii"))
        assert not secret_file.exists()
    assert len(set(found)) == 2
    assert all(len(secret) == 43 for secret in found)

    secret_file.write_text("somebody else's", "ascii")
    with (
        pytest.raises(dev.CannotStart, match="exists already"),
        dev.open_server(DASHBOARD, secret_file, 0),
    ):
        pytest.fail("it started")
    assert secret_file.read_text("ascii") == "somebody else's"


def test_a_port_that_is_taken_is_refused(running: Running, tmp_path: Path) -> None:
    secret_file = tmp_path / "second.txt"

    with (
        pytest.raises(dev.CannotStart, match="cannot be used"),
        dev.open_server(DASHBOARD, secret_file, running.port),
    ):
        pytest.fail("it started")

    assert not secret_file.exists()


def _free_port() -> int:
    with socket.socket() as found:
        found.bind(("127.0.0.1", 0))
        return found.getsockname()[1]


@contextmanager
def _process(folder: Path, output: Path) -> Generator[Running]:
    """The script as somebody starts it, and stopped as somebody stops it."""
    running = Running(_free_port(), folder / "secret.txt")
    arguments = ["--dashboard-url", DASHBOARD, "--port", str(running.port)]
    arguments += ["--secret-file", str(running.secret_file)]
    flags = 0
    if sys.platform == "win32":
        flags = subprocess.CREATE_NEW_PROCESS_GROUP
    with output.open("wb") as log:
        process = subprocess.Popen(
            [sys.executable, str(SCRIPT), *arguments],
            stdout=log,
            stderr=subprocess.STDOUT,
            creationflags=flags,
        )
        try:
            ends = time.monotonic() + 40
            while b"Stop with" not in output.read_bytes():
                if process.poll() is not None or time.monotonic() > ends:
                    pytest.fail(f"it did not start: {output.read_text()}")
                time.sleep(0.05)
            with running.http:
                yield running
            if sys.platform == "win32":
                process.send_signal(signal.CTRL_BREAK_EVENT)
            else:
                process.terminate()
            assert process.wait(20) == 0
        finally:
            process.kill()
            process.wait()


def test_it_prints_no_secret(tmp_path: Path) -> None:
    output = tmp_path / "output.txt"
    verifier = secrets.token_urlsafe(32)
    query = _query(
        state=secrets.token_urlsafe(32),
        nonce=secrets.token_urlsafe(32),
        code_challenge=encode(hashlib.sha256(verifier.encode()).digest()),
    )
    with _process(tmp_path, output) as running:
        secret = running.secret_file.read_text("ascii")
        back = running.choose(
            f"{running.issuer}/authorize?{urlencode(query)}", "dev-ada"
        )
        answer: dict[str, Any] = running.exchange(back["code"], verifier).json()
        running.exchange(back["code"], verifier)  # refused, which prints nothing either
        running.http.get("/authorize", params={**query, "client_id": "zqother"})

    printed = output.read_text("utf-8")
    body = answer["id_token"].split(".")[1]
    claims = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    assert claims["sub"] == "dev-ada"
    for kept in (
        secret,
        verifier,
        query["state"],
        query["nonce"],
        back["code"],
        answer["access_token"],
        answer["id_token"],
        claims["email"],
        "/authorize",
        "zqother",
    ):
        assert kept not in printed
    assert urlsplit(running.issuer).netloc in printed
    assert dev.CLIENT_ID in printed
    assert "lets anybody in as anybody" in printed
    assert not running.secret_file.exists()  # gone with the process


# ------------------------------------------------------------------- nothing leans on it


def test_no_product_code_names_it() -> None:
    names = ["login_dev_provider", dev.CLIENT_ID]
    patterns = [part for name in names for part in ("-e", name)]
    found = subprocess.run(
        ["git", "grep", "--untracked", "-lF", *patterns],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )

    assert set(found.stdout.split()) == {
        "apps/api/tests/test_login_dev_provider.py",
        "pyproject.toml",  # the type check
        "scripts/login_dev_provider.py",
    }
