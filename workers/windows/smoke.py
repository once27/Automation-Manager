"""Run one job with the real Windows adapter, and prove its sandbox.

    uv run --directory workers/agent python ../windows/smoke.py [headed]

Needs Windows and the pinned Chromium, and ``headed`` a signed-in, unlocked desktop:
it prints the desktop's state and fails without one. It leaves the clipboard alone.

That the sandbox is real is read from the renderer's own token: Chromium runs it at
the untrusted integrity level. A flag on the command line, or its absence, says only
what was asked for.
"""

import asyncio
import ctypes
import sys
import threading
import time
from collections.abc import Callable
from ctypes import wintypes
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4

# The workspace's packages are not installed, so the worker comes from the source.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))

import psutil
from browserfleet_worker.agent.execution_manager import ExecutionManager
from browserfleet_worker.environments.headed_check import check_headed
from browserfleet_worker.environments.windows_desktop import read_desktop
from browserfleet_worker.environments.windows_native import (
    WindowsNativeEnvironment,
    check_browsers,
)
from browserfleet_worker.protocol import (
    ArtifactPolicySpec,
    JobDispatchPayload,
    WorkflowRef,
)

UNTRUSTED = 0x0
# Chromium starts a renderer at this level and lowers it before it opens any content,
# within about 0.1 s here. A browser also starts spare ones beside the page.
_STARTING = 0x1000
_SETTLE_SECONDS = 5


class _KeepsClipboard(WindowsNativeEnvironment):
    """A worker empties it around a headed job; this may run on someone's own PC."""

    async def clear_shared_desktop(self, *, after_job: bool = False) -> None:
        pass


class _Page(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(b"<title>smoke</title><p data-item>one</p>")


class _SidAndAttributes(ctypes.Structure):
    _fields_ = [("sid", ctypes.c_void_p), ("attributes", wintypes.DWORD)]


def integrity_level(pid: int) -> int:
    """The integrity level in a process's token: 0 untrusted, 0x2000 a user's."""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    advapi32.OpenProcessToken.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    ]
    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.GetSidSubAuthorityCount.restype = ctypes.POINTER(ctypes.c_ubyte)
    advapi32.GetSidSubAuthorityCount.argtypes = [ctypes.c_void_p]
    advapi32.GetSidSubAuthority.restype = ctypes.POINTER(wintypes.DWORD)
    advapi32.GetSidSubAuthority.argtypes = [ctypes.c_void_p, wintypes.DWORD]

    query_limited_information, token_query, token_integrity_level = 0x1000, 0x8, 25
    process = kernel32.OpenProcess(query_limited_information, False, pid)
    if not process:
        raise ctypes.WinError(ctypes.get_last_error())
    token = wintypes.HANDLE()
    try:
        if not advapi32.OpenProcessToken(process, token_query, ctypes.byref(token)):
            raise ctypes.WinError(ctypes.get_last_error())
        label = ctypes.create_string_buffer(256)
        needed = wintypes.DWORD()
        if not advapi32.GetTokenInformation(
            token, token_integrity_level, label, len(label), ctypes.byref(needed)
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        sid = _SidAndAttributes.from_buffer(label).sid
        count = advapi32.GetSidSubAuthorityCount(sid)[0]
        return advapi32.GetSidSubAuthority(sid, count - 1)[0]
    finally:
        if token:
            kernel32.CloseHandle(token)
        kernel32.CloseHandle(process)


def renderer_levels() -> list[int]:
    """Of the renderers that this process started, and of no others."""
    return [
        integrity_level(child.pid)
        for child in psutil.Process().children(recursive=True)
        if "--type=renderer" in child.cmdline()
    ]


async def settled_levels(read: Callable[[], list[int]]) -> list[int]:
    """What ``read`` gives once no renderer is still starting. One that stays at that
    level is in the result, and is not sandboxed."""
    end = time.monotonic() + _SETTLE_SECONDS
    while _STARTING in (levels := read()) and time.monotonic() < end:
        await asyncio.sleep(0.05)
    return levels


def browser_programs() -> set[str]:
    """The names of the browser programs that this process started."""
    names = {
        child.name().lower() for child in psutil.Process().children(recursive=True)
    }
    return {name for name in names if name.startswith("chrome")}


async def main(url: str, *, headed: bool) -> None:
    if headed:
        desktop = read_desktop()
        print("desktop:", desktop.name)
        if not desktop.usable:
            raise SystemExit(f"headed jobs cannot run here: {desktop.problem}")
    environment = _KeepsClipboard()
    try:
        await (check_headed if headed else check_browsers)(environment, ["chromium"])
        browser = await environment.launch_browser(headless=not headed)
        context = await environment.create_context(browser)
        page = await context.new_page()
        await page.goto(url)
        levels = await settled_levels(renderer_levels)
        if headed:
            programs = browser_programs()
            agent = await page.evaluate("navigator.userAgent")
            print("browser programs:", sorted(programs))
            if programs != {"chrome.exe"} or "Headless" in agent:
                raise SystemExit(f"this browser is not headed: {agent}")
        await environment.close_browser(browser)
        print("renderer integrity levels:", [hex(level) for level in levels])
        if not levels or set(levels) != {UNTRUSTED}:
            raise SystemExit("Chromium's renderer is not sandboxed")
        dispatch = JobDispatchPayload(
            job_id=uuid4(),
            attempt_number=1,
            dispatch_id=uuid4(),
            lease_id=uuid4(),
            lease_expires_at=datetime.now(UTC),
            workflow=WorkflowRef(name="demo_extraction", version="1.0.0"),
            input={"url": url},
            artifact_policy=ArtifactPolicySpec(screenshots="always"),
        )
        dispatch.execution.mode = "headed" if headed else "headless"
        result = await ExecutionManager(environment).execute_job(dispatch)
    finally:
        await environment.stop()
    print(result.success, result.result, result.error_message)
    if not result.success or result.result["items"] != ["one"]:
        raise SystemExit(1)
    if not (result.screenshot or b"").startswith(b"\x89PNG"):
        raise SystemExit("no screenshot")


if __name__ == "__main__":
    if sys.platform != "win32":
        raise SystemExit("this smoke test needs Windows")
    if sys.argv[1:] not in ([], ["headed"]):
        raise SystemExit("usage: smoke.py [headed]")
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Page)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    asyncio.run(
        main(
            f"http://127.0.0.1:{server.server_port}/", headed=sys.argv[1:] == ["headed"]
        )
    )
