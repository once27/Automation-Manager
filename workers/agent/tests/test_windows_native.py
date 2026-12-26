# pyright: reportPrivateUsage=false
"""A worker installed directly on Windows: Chromium, always sandboxed. Its headed
jobs are in test_windows_headed.py.

Tests that need a real Windows host, and its Chromium, are skipped elsewhere. On
Windows with ``CI=true`` a missing Chromium is a failure.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import subprocess
import sys
import textwrap
import urllib.request
from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager, contextmanager, suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from typing import Any, cast

import psutil
import pytest
from browserfleet_worker import main as main_module
from browserfleet_worker.agent.execution_manager import ExecutionManager
from browserfleet_worker.config import WorkerConfig
from browserfleet_worker.environments import (
    headed_check,
    windows_desktop,
    windows_native,
)
from browserfleet_worker.environments.base import (
    BrowserEnvironment,
    DisplayUnavailable,
)
from browserfleet_worker.environments.docker_linux import DockerLinuxEnvironment
from browserfleet_worker.environments.windows_native import (
    BrowserCheckError,
    WindowsNativeEnvironment,
    check_browsers,
)
from browserfleet_worker.protocol import (
    MessageEnvelope,
    MessageType,
    decode_message,
    encode_message,
    make_envelope,
)
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import async_playwright
from proxy_cases import BYPASSES, PROXIES
from pydantic import ValidationError
from server_replies import reply_to
from test_client import registered
from test_config import config_payload
from test_execution import FakeEnvironment, dispatch_payload_for
from websockets.exceptions import ConnectionClosed

# The signal a console sends for Ctrl+Break; elsewhere the one docker stop sends.
if sys.platform == "win32":
    BREAK = signal.SIGBREAK
    SEND_BREAK = signal.CTRL_BREAK_EVENT
else:
    BREAK = SEND_BREAK = signal.SIGTERM


_PROXY_URL = "BROWSERFLEET_BROWSER_PROXY_URL"
_PROXY_BYPASS = "BROWSERFLEET_BROWSER_PROXY_BYPASS"


@pytest.fixture(autouse=True)
def _no_browser_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(_PROXY_URL, raising=False)
    monkeypatch.delenv(_PROXY_BYPASS, raising=False)


def _unavailable(what: str) -> None:
    if os.environ.get("CI") == "true":
        pytest.fail(f"{what}: CI must run these tests, not skip them")
    pytest.skip(what)


@pytest.fixture
def windows_chromium() -> None:
    if sys.platform != "win32":
        pytest.skip("needs Windows")

    async def installed() -> bool:
        async with async_playwright() as playwright:
            return Path(playwright.chromium.executable_path).exists()

    if not asyncio.run(installed()):
        _unavailable("Chromium is not installed (`pnpm run browsers:install`)")


def _payload(
    *,
    platform: str = "windows",
    environment: str = "windows_native",
    modes: list[str] | None = None,
    browsers: list[str] | None = None,
) -> dict[str, object]:
    payload = config_payload()
    payload["platform"] = platform
    payload["environment"] = environment
    payload["capabilities"] = {
        "browsers": browsers or ["chromium"],
        "execution_modes": modes or ["headless"],
        "session_modes": ["ephemeral"],
        "max_concurrency": 1,
    }
    return payload


def _config(**changes: Any) -> WorkerConfig:
    return WorkerConfig.model_validate(_payload(**changes))


# ------------------------------------------------------------------ configuration


@pytest.mark.parametrize(
    ("platform", "environment"),
    [
        ("linux", "windows_native"),
        ("windows", "docker"),
        ("windows", "linux_headed"),
    ],
)
def test_config_refuses_a_mismatched_platform_and_environment(
    platform: str, environment: str
) -> None:
    with pytest.raises(ValidationError, match="cannot run on platform"):
        _config(platform=platform, environment=environment)


@pytest.mark.parametrize("browsers", [["firefox"], ["chromium", "webkit"]])
def test_config_refuses_other_browsers_for_windows_native(browsers: list[str]) -> None:
    with pytest.raises(ValidationError, match="chromium"):
        _config(browsers=browsers)


def test_config_accepts_a_windows_native_worker() -> None:
    assert _config().environment == "windows_native"


# -------------------------------------------------------------------- the adapter


class _Launches:
    """Stands in for Playwright: records what a browser was launched with."""

    def __init__(self) -> None:
        self.options: list[dict[str, Any]] = []
        self.chromium = self

    async def launch(self, **options: Any) -> object:
        self.options.append(options)
        return object()


@pytest.mark.parametrize("variable", [None, "0", "1"])
def test_windows_environment_always_uses_the_sandbox(
    variable: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    if variable is None:
        monkeypatch.delenv("BROWSERFLEET_CHROMIUM_SANDBOX", raising=False)
    else:
        monkeypatch.setenv("BROWSERFLEET_CHROMIUM_SANDBOX", variable)
    environment = WindowsNativeEnvironment()
    launches = _Launches()
    environment._playwright = launches  # type: ignore[assignment]

    asyncio.run(environment.launch_browser())

    [options] = launches.options
    assert options["chromium_sandbox"] is True
    assert "--no-sandbox" not in options["args"]
    assert "--disable-setuid-sandbox" not in options["args"]


@pytest.mark.parametrize("headless", [True, False])
def test_windows_environment_records_traces_where_it_is_told(
    headless: bool, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Elsewhere nothing would measure the recording, or remove it."""
    monkeypatch.setattr(windows_desktop, "read_desktop", lambda: windows_desktop.USABLE)
    environment = WindowsNativeEnvironment()
    launches = _Launches()

    async def started() -> None:
        environment._playwright = cast(Any, launches)

    monkeypatch.setattr(environment, "start", started)

    asyncio.run(environment.launch_browser(headless=headless, traces_dir=tmp_path))

    [options] = launches.options
    assert options["traces_dir"] == tmp_path
    assert options["headless"] is headless
    assert options["chromium_sandbox"] is True


@pytest.mark.parametrize("offers_headed", [False, True])
def test_windows_environment_refuses_a_headed_launch(
    offers_headed: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a locked desktop, or for a worker that does not offer it, even unlocked."""
    desktop = windows_desktop.LOCKED if offers_headed else windows_desktop.USABLE
    monkeypatch.setattr(windows_desktop, "read_desktop", lambda: desktop)
    environment = WindowsNativeEnvironment()
    environment.supports_headed = offers_headed

    with pytest.raises(
        DisplayUnavailable, match="locked" if offers_headed else "windows_native"
    ):
        asyncio.run(environment.launch_browser(headless=False))

    # Not even the driver: there is no quiet headless run instead.
    assert environment._playwright is None
    assert environment._starting is None


def test_windows_environment_refuses_another_browser() -> None:
    environment = WindowsNativeEnvironment()

    with pytest.raises(ValueError, match="chromium"):
        asyncio.run(environment.launch_browser("firefox"))

    assert environment._starting is None


@pytest.mark.parametrize(
    "argument",
    [
        "--no-sandbox",
        "--no-sandbox=1",
        "-no-sandbox",
        "--No-Sandbox",
        "--disable-setuid-sandbox",
        "--disable-gpu-sandbox",
        "--single-process",
        "--single-process ",
    ],
)
def test_windows_environment_refuses_to_launch_without_the_sandbox(
    argument: str,
) -> None:
    environment = WindowsNativeEnvironment()
    launches = _Launches()
    environment._playwright = launches  # type: ignore[assignment]

    with pytest.raises(ValueError, match="sandbox"):
        asyncio.run(environment.launch_browser(extra_args=["--mute-audio", argument]))

    assert launches.options == []


def test_windows_environment_passes_a_harmless_argument_on() -> None:
    environment = WindowsNativeEnvironment()
    launches = _Launches()
    environment._playwright = launches  # type: ignore[assignment]

    asyncio.run(environment.launch_browser(extra_args=["--mute-audio"]))

    [options] = launches.options
    assert "--mute-audio" in options["args"]


def test_a_headed_dispatch_fails_without_a_browser() -> None:
    environment = WindowsNativeEnvironment()
    environment.supports_headed = False  # as for a worker that offers headless only
    dispatch = dispatch_payload_for()
    dispatch.execution.mode = "headed"

    result = asyncio.run(ExecutionManager(environment).execute_job(dispatch))

    assert result.error_code == "DISPLAY_UNAVAILABLE"
    assert environment._playwright is None


# ------------------------------------------------------------- the browser proxy


def _launched_with() -> dict[str, Any]:
    environment = WindowsNativeEnvironment()
    launches = _Launches()
    environment._playwright = launches  # type: ignore[assignment]
    asyncio.run(environment.launch_browser())
    [options] = launches.options
    return options


@pytest.mark.parametrize("value", [None, ""])
def test_without_the_setting_no_proxy_reaches_the_launch(
    value: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    # What a hand-run worker may have for its own connection says nothing here.
    for name in ("HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(name, "http://other.invalid:3128")
    if value is not None:
        monkeypatch.setenv(_PROXY_URL, value)
        monkeypatch.setenv(_PROXY_BYPASS, "corp.example")

    options = _launched_with()

    assert "proxy" not in options
    # Or Chromium would follow Windows' own settings, automatic detection included,
    # and a proxy fetches pages that the firewall rules cannot see.
    assert "--proxy-server=direct://" in options["args"]


def test_with_a_proxy_chromium_is_not_told_to_connect_directly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(_PROXY_URL, "http://proxy.corp.example:3128")

    assert not [a for a in _launched_with()["args"] if a.startswith("--proxy")]


def test_without_a_proxy_real_chromium_does_not_look_for_one(
    windows_chromium: None, tmp_path: Path
) -> None:
    """Its own network log says where its proxy setting came from. The control is the
    same browser without the adapter's switch."""

    class Plain(WindowsNativeEnvironment):
        async def _launch(
            self,
            browser_name: str,
            headless: bool,
            extra_args: list[str] | None = None,
            **options: Any,
        ) -> Any:
            return await DockerLinuxEnvironment._launch(
                self, browser_name, headless, extra_args, **options
            )

    async def settings(environment: WindowsNativeEnvironment, name: str) -> str:
        log = tmp_path / name
        try:
            browser = await environment.launch_browser(
                extra_args=[f"--log-net-log={log}"]
            )
            page = await (await environment.create_context(browser)).new_page()
            await page.goto(f"http://127.0.0.1:{port}/")
            await environment.close_browser(browser)
        finally:
            await environment.stop()
        return log.read_text(encoding="utf-8")

    with _serving(_Page) as port:
        direct = asyncio.run(settings(WindowsNativeEnvironment(), "direct.json"))
        plain = asyncio.run(settings(Plain(), "plain.json"))

    assert '"from_system":true' in plain
    assert '"from_system":true' not in direct
    assert '"auto_detect":true' not in direct


@pytest.mark.parametrize(
    ("value", "server"),
    [
        ("http://proxy.corp.example:3128", "http://proxy.corp.example:3128"),
        ("http://10.0.0.5:8080/", "http://10.0.0.5:8080"),
        ("HTTP://[fd00::5]:8080", "http://[fd00::5]:8080"),
    ],
)
def test_the_configured_proxy_reaches_the_browser_launch(
    value: str, server: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(_PROXY_URL, value)

    options = _launched_with()

    # Without a loopback name Playwright adds "<-loopback>", which sends loopback
    # and link-local requests to the proxy.
    assert options["proxy"] == {"server": server, "bypass": "localhost"}
    assert options["chromium_sandbox"] is True


def test_a_bypassed_domain_covers_its_subdomains_as_no_proxy_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(_PROXY_URL, "http://proxy.corp.example:3128")
    monkeypatch.setenv(
        _PROXY_BYPASS,
        " corp.example, .lab.test ,,intranet,10.1.2.3,10.0.0.0/8,*.a.test,"
        "b.test:8443,.c.test:81,10.1.2.4:9000,[fd00::7]:8443,fd00::7,localhost",
    )

    assert _launched_with()["proxy"]["bypass"].split(",") == [
        "localhost",
        "corp.example",
        ".corp.example",
        "lab.test",
        ".lab.test",
        "intranet",
        ".intranet",
        "10.1.2.3",
        "10.0.0.0/8",
        "*.a.test",
        "b.test:8443",
        ".b.test:8443",
        "c.test:81",
        ".c.test:81",
        "10.1.2.4:9000",
        "[fd00::7]:8443",
        "fd00::7",
        ".localhost",
    ]


_SECRET = "s3cret-MARKER"


@pytest.mark.parametrize(
    "value",
    [
        f"http://user:{_SECRET}@proxy:3128",
        f"http://{_SECRET}@proxy:3128",
        f"user:{_SECRET}@proxy:3128",
        f"http://user:pa/{_SECRET}@proxy:3128",
        f"http://user:{_SECRET}",  # the "@host" left off: read as a port
        f"https://{_SECRET}:3128",
        f"socks5://{_SECRET}:1080",
        f"{_SECRET}:3128",
        f"http://{_SECRET}",
        f"http://{_SECRET}:0",
        f"http://{_SECRET}:65536",
        f"http://{_SECRET}:3128/path",
        f"http://{_SECRET}:3128?q",
        f"http://{_SECRET}:3128#f",
        f"http://{_SECRET} :3128",
        f"http://[{_SECRET}:3128",
    ],
)
def test_a_proxy_setting_that_cannot_be_used_is_refused_without_quoting_it(
    value: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(_PROXY_URL, value)

    with pytest.raises(ValueError, match=_PROXY_URL) as refused:
        WindowsNativeEnvironment()

    assert _SECRET not in str(refused.value)
    assert refused.value.__cause__ is None
    assert refused.value.__context__ is None


@pytest.mark.parametrize(
    "entry",
    [
        "<-loopback>",
        "<local>",
        f"a.test;<-loopback>{_SECRET}",
        f"a.test {_SECRET}",
        f"user@{_SECRET}",
    ],
)
def test_a_bypass_entry_cannot_bring_back_proxied_loopback(
    entry: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(_PROXY_URL, "http://proxy.corp.example:3128")
    monkeypatch.setenv(_PROXY_BYPASS, f"corp.example,{entry}")

    with pytest.raises(ValueError, match=_PROXY_BYPASS) as refused:
        WindowsNativeEnvironment()

    assert _SECRET not in str(refused.value)


@pytest.mark.parametrize(("value", "accepted"), [(v, w) for v, _, w in PROXIES])
def test_the_proxies_that_a_worker_accepts(
    value: str, accepted: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The same cases as the installer's (test_windows_installer.py).
    monkeypatch.setenv(_PROXY_URL, value)

    if accepted:
        WindowsNativeEnvironment()
        return
    with pytest.raises(ValueError, match=_PROXY_URL) as refused:
        WindowsNativeEnvironment()
    assert _SECRET not in str(refused.value)
    assert refused.value.__context__ is None


@pytest.mark.parametrize(("value", "accepted"), [(v, w) for v, _, w in BYPASSES])
def test_the_bypass_lists_that_a_worker_accepts(
    value: str, accepted: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(_PROXY_URL, "http://proxy.corp.example:3128")
    monkeypatch.setenv(_PROXY_BYPASS, value)

    if accepted:
        WindowsNativeEnvironment()
        return
    with pytest.raises(ValueError, match=_PROXY_BYPASS) as refused:
        WindowsNativeEnvironment()
    assert _SECRET not in str(refused.value)


def test_a_bad_proxy_setting_stops_the_worker_without_logging_it(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv(_PROXY_URL, f"http://user:{_SECRET}@proxy:3128")

    with caplog.at_level(logging.DEBUG):
        code, recorder = _command(monkeypatch)

    assert code == 1
    assert recorder.built == []
    assert f"worker stopped: {_PROXY_URL}" in caplog.text
    assert _SECRET not in caplog.text


def test_the_browser_settings_are_not_proxy_variables_to_the_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """urllib, and so the worker's own connection, takes any ``*_PROXY`` variable
    for a proxy in the environment, and then ignores the system's."""
    for name in list(os.environ):
        if name.lower().endswith("_proxy"):
            monkeypatch.delenv(name)
    monkeypatch.setenv(_PROXY_URL, "http://proxy.corp.example:3128")
    monkeypatch.setenv(_PROXY_BYPASS, "corp.example")

    assert urllib.request.getproxies_environment() == {}


class _FailsToLaunch(WindowsNativeEnvironment):
    """Has Playwright start a program that rejects Chromium's arguments, so that the
    launch fails for real, with the whole command line in the error."""

    async def _launch(
        self,
        browser_name: str,
        headless: bool,
        extra_args: list[str] | None = None,
        **options: Any,
    ) -> Any:
        return await super()._launch(
            browser_name,
            headless,
            extra_args,
            executable_path=sys.executable,
            **options,
        )


def test_a_failed_launch_does_not_tell_the_tenant_the_proxy(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # Playwright lowercases the host and drops the default port.
    monkeypatch.setenv(_PROXY_URL, "http://Egress.Corp.Example:80")
    monkeypatch.setenv(_PROXY_BYPASS, "Hidden-Intranet.example,10.20.0.0/16")

    async def run() -> Any:
        manager = ExecutionManager(environment=_FailsToLaunch())
        try:
            return await manager.execute_job(dispatch_payload_for())
        finally:
            await manager.close()

    result = asyncio.run(run())

    assert result.error_code == "EXECUTION_ERROR"
    message = result.error_message or ""
    assert "BrowserType.launch: " in message
    assert "--proxy-server=[redacted]" in message
    assert "--proxy-bypass-list=[redacted]" in message
    for private in ("egress.corp.example", "hidden-intranet.example", "10.20.0.0"):
        assert private not in message.lower()
        assert private in caplog.text.lower()  # the operator's own log keeps it


class _DiesAfterLaunch(FakeEnvironment, WindowsNativeEnvironment):
    """A browser that dies once launched: Playwright then adds its logs, the command
    line and Chromium's own lines, to whatever call fails."""

    text = (
        "Browser.new_context: Target page, context or browser has been closed\n"
        "Browser logs:\n<launching> chrome.exe --headless "
        "--proxy-server=http://proxy:3128 "
        "--proxy-bypass-list=localhost;intra:8080;*.intra:8080 --no-sandbox-here\n"
        "[pid=1][err] cannot resolve PROXY while asking intra and www.intra\n"
        "[pid=1][err] proxying through a proxy-like intranet"
    )

    def __init__(self) -> None:
        WindowsNativeEnvironment.__init__(self)
        FakeEnvironment.__init__(self)

    async def create_context(self, browser: Any, options: Any = None) -> Any:
        raise PlaywrightError(self.text)


def _message_of(environment: BrowserEnvironment) -> str:
    result = asyncio.run(
        ExecutionManager(environment=environment).execute_job(dispatch_payload_for())
    )
    return result.error_message or ""


def test_a_browser_that_dies_after_launch_does_not_tell_the_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(_PROXY_URL, "http://proxy:3128")
    monkeypatch.setenv(_PROXY_BYPASS, ".intra:8080")

    message = _message_of(_DiesAfterLaunch())

    assert "--proxy-server=[redacted] " in message
    assert "--proxy-bypass-list=[redacted] --no-sandbox-here" in message
    assert "cannot resolve [redacted] while asking [redacted] and" in message
    assert "www.intra" not in message
    # A short name is not cut out of other words.
    assert "proxying through a proxy-like intranet" in message
    assert "localhost" not in message


@pytest.mark.parametrize(
    ("proxy", "bypass", "text", "expected"),
    [
        # As written, and as Chromium prints it.
        ("[FD00:0:0::5]", "", "to fd00:0:0::5 or [fd00::5]:80", "to X or [X]:80"),
        ("[fd00:0:0::5]", "", "to fd00::55", "to fd00::55"),  # another address
        ("[::FFFF:10.0.0.5]", "", "at [::ffff:a00:5]:8080", "at [X]:8080"),
        ("[::ffff:0A00:5]", "", "at ::ffff:a00:5", "at X"),
        ("proxy", "FD00:0:0::7", "asking [fd00::7]", "asking [X]"),
        ("proxy", "[FD00:0:0::7]:8443", "asking [fd00::7]:8443", "asking [X]:8443"),
        ("proxy", "http://[FD00:0:0::7]", "asking [fd00::7]", "asking [X]"),
        ("proxy", "FD00:0:0::/48", "rule fd00::/48", "rule X"),
        # Accepted, though no address: redacted as written.
        ("[fd00:::5]", "fd00:*", "to fd00:::5", "to X"),
    ],
)
def test_an_ipv6_address_is_redacted_however_it_is_written(
    proxy: str, bypass: str, text: str, expected: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(_PROXY_URL, f"http://{proxy}:8080")
    monkeypatch.setenv(_PROXY_BYPASS, bypass)

    message = WindowsNativeEnvironment().public_error(PlaywrightError(text))

    assert message == expected.replace("X", "[redacted]")


def test_localhost_in_the_list_is_no_name_to_hide(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The installer always gives it, so that a machine-wide list does not count.
    monkeypatch.setenv(_PROXY_URL, "http://proxy:3128")
    monkeypatch.setenv(_PROXY_BYPASS, "localhost")

    message = WindowsNativeEnvironment().public_error(
        PlaywrightError("no answer from http://localhost:8000/ through proxy")
    )

    assert message == "no answer from http://localhost:8000/ through [redacted]"


def test_without_a_proxy_a_launch_error_is_reported_whole() -> None:
    environment = _DiesAfterLaunch()

    assert _message_of(environment) == (
        f"unexpected browser execution error: {environment.text}"
    )


class _RecordingProxy(BaseHTTPRequestHandler):
    """Answers every page itself, and records which hosts were asked of it."""

    seen: list[str]

    def do_GET(self) -> None:
        self.seen.append(self.path)
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", "22")
        self.end_headers()
        self.wfile.write(b"<title>proxied</title>")

    def do_CONNECT(self) -> None:
        self.seen.append(f"CONNECT {self.path}")
        self.send_error(502)

    def log_message(self, format: str, *args: Any) -> None:
        pass


@contextmanager
def _serving(
    handler: type[BaseHTTPRequestHandler],
) -> Generator[int]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.daemon_threads = True
    Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield server.server_port
    finally:
        server.shutdown()
        server.server_close()


def test_chromium_proxies_job_pages_but_not_loopback_or_link_local(
    windows_chromium: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[str] = []
    proxy = type("Proxy", (_RecordingProxy,), {"seen": seen})

    async def visit(urls: list[str]) -> dict[str, str]:
        environment = WindowsNativeEnvironment()
        results: dict[str, str] = {}
        try:
            browser = await environment.launch_browser()
            page = await (await environment.create_context(browser)).new_page()
            for url in urls:
                try:
                    await page.goto(url, timeout=5000)
                    results[url] = await page.title()
                except PlaywrightError as error:
                    results[url] = f"failed: {error}"
            await environment.close_browser(browser)
        finally:
            await environment.stop()
        return results

    with _serving(proxy) as proxy_port, _serving(_Page) as page_port:
        monkeypatch.setenv(_PROXY_URL, f"http://127.0.0.1:{proxy_port}")
        monkeypatch.setenv(_PROXY_BYPASS, "skipped.invalid,skipped-port.invalid:8443")
        proxied = "http://job-page.invalid/"
        local = [f"http://127.0.0.1:{page_port}/", f"http://localhost:{page_port}/"]
        skipped = [
            "http://skipped.invalid/",
            "http://sub.skipped.invalid/",
            "http://skipped-port.invalid:8443/",
            "http://sub.skipped-port.invalid:8443/",
        ]
        link_local = ["http://169.254.77.77/", "http://[fe80::77]/"]
        secure = "https://secure-page.invalid/"

        results = asyncio.run(visit([proxied, *local, *skipped, *link_local, secure]))

    assert results[proxied] == "proxied"
    assert proxied in seen
    assert "CONNECT secure-page.invalid:443" in seen
    assert [results[url] for url in local] == ["windows", "windows"]
    for url in [*skipped, *link_local]:
        assert results[url].startswith("failed:"), url
    for host in (
        "127.0.0.1:" + str(page_port),
        "localhost",
        "skipped",
        "169.254.",
        "fe80",
    ):
        assert [request for request in seen if host in request] == [], host


# -------------------------------------------------------------- the startup check


class _Probe(FakeEnvironment):
    """Records what the check did, and fails or waits as told."""

    def __init__(
        self, fail: BaseException | None = None, on_launch: Any = None
    ) -> None:
        super().__init__()
        self.fail = fail
        self.on_launch = on_launch
        self.calls: list[tuple[str, Any]] = []

    async def launch_browser(
        self,
        browser_name: str = "chromium",
        headless: bool = True,
        extra_args: list[str] | None = None,
        traces_dir: Path | None = None,
    ) -> Any:
        self.calls.append(("launch", (browser_name, headless)))
        if self.on_launch is not None:
            await self.on_launch()
        if self.fail is not None:
            raise self.fail
        return self.browser

    async def create_context(self, browser: Any, options: Any = None) -> Any:
        self.calls.append(("context", None))
        return self.context

    async def close_browser(self, browser: Any) -> None:
        self.calls.append(("close", None))

    async def stop(self) -> None:
        self.calls.append(("stop", None))


def test_the_check_opens_a_page_in_every_advertised_browser() -> None:
    environment = _Probe()

    asyncio.run(check_browsers(environment, ["chromium"]))

    assert environment.calls == [
        ("launch", ("chromium", True)),
        ("context", None),
        ("close", None),
    ]


def test_the_check_names_the_browser_and_why_it_failed() -> None:
    environment = _Probe(fail=PlaywrightError("Executable doesn't exist"))

    with pytest.raises(BrowserCheckError, match="chromium.*Executable doesn't exist"):
        asyncio.run(check_browsers(environment, ["chromium"]))


async def _never() -> None:
    await asyncio.Event().wait()


class _Stuck(_Probe):
    """A browser, or a driver, that stops answering after the launch."""

    def __init__(self, *, page: bool, kill: bool) -> None:
        super().__init__()
        self.hang_page = page
        self.hang_kill = kill

    async def create_context(self, browser: Any, options: Any = None) -> Any:
        if self.hang_page:
            await _never()
        return await super().create_context(browser, options)

    async def close_browser(self, browser: Any) -> None:
        self.calls.append(("close", None))
        await _never()

    async def kill_browser(self, browser: Any) -> None:
        self.calls.append(("kill", None))
        if self.hang_kill:
            await _never()


@pytest.mark.parametrize("kill_hangs", [False, True])
@pytest.mark.parametrize("page_hangs", [False, True])
def test_the_check_ends_when_the_browser_will_not_close(
    page_hangs: bool,
    kill_hangs: bool,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(windows_native, "_CHECK_SECONDS", 0.2)
    monkeypatch.setattr(headed_check, "_CLOSE_SECONDS", 0.2)
    environment = _Stuck(page=page_hangs, kill=kill_hangs)

    async def run() -> str:
        check = asyncio.ensure_future(check_browsers(environment, ["chromium"]))
        # Not wait_for: its cancel would be a second one, which ends a hung close.
        done, _ = await asyncio.wait({check}, timeout=5)
        if not done:
            check.cancel()
            await asyncio.wait({check})
            return "hung"
        error = check.exception()
        return "passed" if error is None else type(error).__name__

    # A page that opened is a passed check, as for a headed worker.
    assert asyncio.run(run()) == ("BrowserCheckError" if page_hangs else "passed")
    assert ("kill", None) in environment.calls
    assert ("could not kill" in caplog.text) == kill_hangs


class _Recorder:
    """Stands in for WorkerClient: records that it was built and run."""

    def __init__(self) -> None:
        self.built: list[dict[str, Any]] = []
        self.ran = False

    def __call__(self, config: WorkerConfig, **options: Any) -> _Recorder:
        self.built.append(options)
        return self

    def request_shutdown(self) -> None:
        pass

    async def run(self) -> None:
        self.ran = True


def _command(
    monkeypatch: pytest.MonkeyPatch,
    environment: BrowserEnvironment | None = None,
    *,
    on_windows: bool = True,
) -> tuple[int, _Recorder]:
    """Run the command for a windows_native worker, with these stand-ins."""
    recorder = _Recorder()
    config = _config()

    def load_config(path: Path) -> WorkerConfig:
        return config

    monkeypatch.setattr(main_module, "load_config", load_config)
    monkeypatch.setattr(main_module, "WorkerClient", recorder)
    monkeypatch.setattr(main_module, "_on_windows", lambda: on_windows)
    if environment is not None:
        monkeypatch.setattr(
            main_module, "WindowsNativeEnvironment", lambda: environment
        )
    numbers = [signal.SIGTERM, signal.SIGINT, BREAK]
    previous = {n: signal.getsignal(n) for n in numbers}

    # So that a missing handler fails the test instead of ending pytest.
    def unhandled(number: int, frame: Any) -> None:
        raise AssertionError(f"signal {number} was not handled by the worker")

    for number in numbers:
        signal.signal(number, unhandled)
    try:
        code = main_module.main(["--config", "worker.json"])
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)
    return code, recorder


def test_main_runs_a_windows_native_worker_in_the_windows_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    checked: list[Any] = []

    async def check(environment: Any, browsers: list[str]) -> None:
        checked.append((environment, browsers))

    monkeypatch.setattr(main_module, "check_browsers", check)

    code, recorder = _command(monkeypatch)

    assert code == 0 and recorder.ran
    [options] = recorder.built
    environment = options["execution_manager"]._environment
    assert isinstance(environment, WindowsNativeEnvironment)
    assert checked == [(environment, ["chromium"])]


def test_windows_native_refuses_to_start_off_windows(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    environment = _Probe()

    with caplog.at_level(logging.ERROR):
        code, recorder = _command(monkeypatch, environment, on_windows=False)

    assert code == 1
    assert recorder.built == [] and environment.calls == []
    assert "Windows" in caplog.text


def test_startup_check_failure_never_connects(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    environment = _Probe(fail=PlaywrightError("Executable doesn't exist"))

    with caplog.at_level(logging.ERROR):
        code, recorder = _command(monkeypatch, environment)

    assert code == 1
    assert recorder.built == []
    assert ("stop", None) in environment.calls  # the driver is not left running
    assert "Executable doesn't exist" in caplog.text


def test_a_driver_that_exits_during_start_stops_the_worker_with_a_reason(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # What Playwright raises then: not one of its own errors, a plain Exception.
    environment = _Probe(
        fail=Exception("Connection closed while reading from the driver")
    )

    with caplog.at_level(logging.ERROR):
        code, recorder = _command(monkeypatch, environment)

    assert code == 1
    assert recorder.built == []
    assert ("stop", None) in environment.calls
    assert "worker stopped: chromium cannot be used on this host" in caplog.text
    assert "Connection closed while reading from the driver" in caplog.text


@pytest.mark.parametrize("signum", [signal.SIGINT, BREAK])
def test_stop_during_the_windows_startup_check(
    signum: signal.Signals, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def stopped_while_launching() -> None:
        asyncio.get_running_loop().call_later(0.05, signal.raise_signal, signum)
        await asyncio.sleep(5)

    environment = _Probe(on_launch=stopped_while_launching)

    code, recorder = _command(monkeypatch, environment)

    assert code == 0
    assert recorder.built == []
    assert ("stop", None) in environment.calls


def test_a_browser_that_dies_with_the_stop_is_not_a_failed_check(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Ctrl+Break reaches the driver and the browser too, which can fail the launch
    before the cancel lands."""

    async def stopped() -> None:
        signal.raise_signal(BREAK)

    environment = _Probe(
        fail=PlaywrightError("browser has been closed"), on_launch=stopped
    )

    with caplog.at_level(logging.WARNING):
        code, recorder = _command(monkeypatch, environment)

    assert code == 0
    assert recorder.built == []
    # Not silently: the same error could have been a real one.
    [warning] = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert "browser has been closed" in warning.getMessage()


# ---------------------------------------------------- the real browser, on Windows


class _Page(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(b"<title>windows</title><p data-item>one</p>")

    def log_message(self, format: str, *args: Any) -> None:
        pass


def test_headless_job_runs_in_the_windows_environment(windows_chromium: None) -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Page)
    Thread(target=server.serve_forever, daemon=True).start()
    dispatch = dispatch_payload_for(
        url=f"http://127.0.0.1:{server.server_port}/", timeout_seconds=60
    )
    dispatch.artifact_policy.screenshots = "always"

    async def run() -> Any:
        environment = WindowsNativeEnvironment()
        try:
            await check_browsers(environment, ["chromium"])
            return await ExecutionManager(environment).execute_job(dispatch)
        finally:
            await environment.stop()

    try:
        result = asyncio.run(run())
    finally:
        server.shutdown()
        server.server_close()

    assert result.success, result.error_message
    assert result.result["items"] == ["one"]
    assert (result.screenshot or b"").startswith(b"\x89PNG")


# The command itself in a child process, with the real client and the real
# Chromium, and a workflow that says when it runs and then never ends.
_WORKER = """
import asyncio, sys
from browserfleet_worker import main as main_module
from browserfleet_worker.agent.execution_manager import ExecutionManager
from browserfleet_worker.config import WorkerConfig
from browserfleet_worker.workflows.registry import WorkflowRegistry

class Blocks:
    async def run(self, page, input_payload):
        await page.goto("data:text/html,<p>running</p>")
        print("running", flush=True)
        await asyncio.Event().wait()

registry = WorkflowRegistry()
registry.register("demo_extraction", "1.0.0", Blocks())
config = WorkerConfig.model_validate_json(sys.argv[1]).model_copy(
    update={"endpoint": sys.argv[2]}  # plain ws:, to the test's own server
)
main_module.load_config = lambda path: config
main_module.ExecutionManager = lambda environment: ExecutionManager(
    environment, registry
)
sys.exit(main_module.main(["--config", "worker.json"]))
"""


@asynccontextmanager
async def _running_worker() -> AsyncGenerator[
    tuple[asyncio.subprocess.Process, list[MessageEnvelope]]
]:
    """A worker process with one job in its workflow, and what its server got."""
    from websockets.asyncio.server import ServerConnection, serve

    config = _config()
    received: list[MessageEnvelope] = []

    async def server(connection: ServerConnection) -> None:
        # A worker that is killed, or gone before its acknowledgement, resets this.
        with suppress(ConnectionClosed):
            async for message in connection:
                assert isinstance(message, str)
                received.append(decode_message(message))
                if received[-1].message_type is MessageType.WORKER_REGISTER:
                    await connection.send(registered(config.worker_id))
                    await connection.send(
                        encode_message(
                            make_envelope(
                                message_type=MessageType.JOB_DISPATCH,
                                worker_id=config.worker_id,
                                payload=dispatch_payload_for(timeout_seconds=60),
                            )
                        )
                    )
                elif (answer := reply_to(message)) is not None:
                    await connection.send(answer)

    async with serve(server, "127.0.0.1", 0) as listening:
        port = next(iter(listening.sockets)).getsockname()[1]
        flags = 0
        if sys.platform == "win32":  # so that Ctrl+Break reaches it and no other
            flags = subprocess.CREATE_NEW_PROCESS_GROUP
        worker = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            textwrap.dedent(_WORKER),
            config.model_dump_json(exclude={"credential"})[:-1]
            + f',"credential":"{"a" * 32}"}}',
            f"ws://127.0.0.1:{port}",
            env={
                **os.environ,
                "PYTHONPATH": str(Path(__file__).parents[1]),
                "NO_PROXY": "127.0.0.1",
            },
            stdout=asyncio.subprocess.PIPE,
            creationflags=flags,
        )
        try:
            assert worker.stdout is not None
            async with asyncio.timeout(60):
                assert (await worker.stdout.readline()).strip() == b"running"
            yield worker, received
        finally:
            if worker.returncode is None:
                worker.kill()
                await worker.wait()


def _left(processes: list[psutil.Process]) -> list[str]:
    # Long, because a busy machine can take many seconds to end a killed process.
    _, alive = psutil.wait_procs(processes, timeout=60)
    return [f"{process.pid} {process.name()}" for process in alive]


def test_ctrl_break_fails_the_running_job_and_exits_0(windows_chromium: None) -> None:
    async def run() -> SimpleNamespace:
        async with _running_worker() as (worker, received):
            started = psutil.Process(worker.pid).children(recursive=True)
            worker.send_signal(SEND_BREAK)
            async with asyncio.timeout(20):
                code = await worker.wait()
        return SimpleNamespace(code=code, received=received, started=started)

    done = asyncio.run(run())

    assert done.code == 0
    failed = [m for m in done.received if m.message_type is MessageType.JOB_FAILED]
    assert [m.payload["error_code"] for m in failed] == ["WORKER_SHUTDOWN"]
    assert len(done.started) > 2  # the driver and the browser's processes
    assert _left(done.started) == []


def test_a_killed_worker_leaves_no_browser(windows_chromium: None) -> None:
    async def run() -> list[psutil.Process]:
        async with _running_worker() as (worker, _):
            started = psutil.Process(worker.pid).children(recursive=True)
            worker.kill()
            await worker.wait()
        return started

    started = asyncio.run(run())

    assert len(started) > 2
    assert _left(started) == []
