"""CI only: show that network.py keeps a worker's job pages off private networks.

sudo CI=true python3 workers/docker/check_network.py [image]

It changes the firewall, restarts Docker and rewrites /etc/resolv.conf, so it runs on
a throwaway machine only and refuses without CI=true.

A block of something that cannot be reached proves nothing. So a stand-in for a cloud
is built first: a network namespace that has the metadata addresses, private ones and
one public-like address. Only traffic from the workers' network is sent there. Every
one of them must answer a container WITHOUT the rules, or the check fails. Only then
are the rules installed and the same addresses tried again. Last, each rule is taken
out once, and the check must notice.

The same file runs inside the worker image (sockets, names, hold, pages) and as the
stand-in's server (serve). Standard library only, except for "pages".
"""

import asyncio
import base64
import errno
import hashlib
import json
import os
import socket
import struct
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import network

HERE = Path(__file__).resolve().parent
METADATA = "169.254.169.254"
PUBLIC = "203.0.113.10"  # documentation range: stands for a site on the internet
API = "10.99.0.5"  # stands for the API or storage, on a private address
# One address of each blocked network that a packet can be sent to.
SAMPLES = {
    "10.0.0.0/8": "10.99.0.9",
    "100.64.0.0/10": "100.100.100.200",
    "168.63.129.16/32": "168.63.129.16",
    "169.254.0.0/16": "169.254.170.2",
    "172.16.0.0/12": "172.30.99.9",
    "192.0.0.0/24": "192.0.0.192",
    "192.168.0.0/16": "192.168.199.9",
    "198.18.0.0/15": "198.18.0.9",
}
# Rewritten on the way by the host, to 10.99.0.9 and to PUBLIC. For the two rules
# that look at the address now and at the one asked for.
BECOMES_PRIVATE = "203.0.113.20"
BECOMES_PUBLIC = "10.99.0.20"
NAMES = {"cloud.test": PUBLIC, "metadata.test": METADATA}

CLOUD = "bf-cloud"
HOST_LINK, CLOUD_LINK = "198.51.100.1", "198.51.100.2"
ROUTES = "4242"
# Milliseconds between two "no route" answers to one address, after the first 6.
ICMP_LIMIT = "net.ipv4.icmp_ratelimit"
PORTS = (80, 5432, 8080, 8443)
HOST_PORT = 18080  # a service of the host
PUBLISHED_PORT = 18081  # published by a container on the host

PROBE, NEIGHBOUR, PUBLISHER = "bf-check-probe", "bf-check-neighbour", "bf-check-publish"
PYTHON = "/app/.venv/bin/python"
INSIDE = "/check/check_network.py"


# ---------------------------------------------------------------- the stand-in


class _Site(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:
        address = self.request.getsockname()[0]
        url = urlsplit(self.path)
        if "websocket" in self.headers.get("Upgrade", "").lower():
            key = self.headers["Sec-WebSocket-Key"]
            guid = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
            accept = base64.b64encode(hashlib.sha1((key + guid).encode()).digest())
            self.send_response(101)
            self.send_header("Upgrade", "websocket")
            self.send_header("Connection", "Upgrade")
            self.send_header("Sec-WebSocket-Accept", accept.decode())
            self.end_headers()
            self.close_connection = True
            return
        if url.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", parse_qs(url.query)["to"][0])
            body = b""
        elif url.path == "/image.svg":
            self.send_response(200)
            self.send_header("Content-Type", "image/svg+xml")
            body = b'<svg xmlns="http://www.w3.org/2000/svg" width="9" height="9"/>'
        else:
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            body = f"<title>t</title><p data-item>reached {address}</p>".encode()
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        pass


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    log: Path

    def verify_request(self, request: Any, client_address: Any) -> bool:
        """Every connection, also one that never sends a request."""
        address, port = request.getsockname()[:2]
        with self.log.open("a") as log:
            log.write(f"{address} {port}\n")
        return True


def _answer(query: bytes) -> bytes:
    """A DNS answer for NAMES; "refused" for others, so that a client asks on."""
    labels, at = [], 12
    while query[at]:
        labels.append(query[at + 1 : at + 1 + query[at]].decode())
        at += 1 + query[at]
    question = query[12 : at + 5]
    kind = struct.unpack("!H", query[at + 1 : at + 3])[0]
    address = NAMES.get(".".join(labels).lower())
    records = b""
    if address is not None and kind == 1:
        records = struct.pack("!HHHIH", 0xC00C, 1, 1, 1, 4) + socket.inet_aton(address)
    flags = 0x8180 if address is not None else 0x8185
    count = 1 if records else 0
    return query[:2] + struct.pack("!HHHHH", flags, 1, count, 0, 0) + question + records


def serve(log: str, dns: str, *ports: str) -> None:
    """HTTP on every address of this namespace, and DNS on one address ("-": none)."""
    for port in ports:
        server = _Server(("0.0.0.0", int(port)), _Site)
        server.log = Path(log)
        threading.Thread(target=server.serve_forever, daemon=True).start()
    asked = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    if dns != "-":
        # Not on every address: the answer would come from another one than was asked.
        asked.bind((dns, 53))
    print("ready", flush=True)
    while dns != "-":
        query, client = asked.recvfrom(4096)
        try:
            asked.sendto(_answer(query), client)
        except (IndexError, UnicodeDecodeError, struct.error):
            pass  # not a query
    threading.Event().wait()


# ---------------------------------------------------------------- in a container


def _connect(target: "tuple[str, int]") -> "tuple[str, float]":
    started = time.monotonic()
    try:
        socket.create_connection(tuple(target), 6).close()
        said = "open"
    except TimeoutError:
        said = "no answer"
    except OSError as error:
        said = errno.errorcode.get(error.errno or 0, str(error))
    return said, time.monotonic() - started


def sockets(targets: str) -> None:
    found = json.loads(targets)
    with ThreadPoolExecutor(len(found)) as pool:
        print(json.dumps(list(pool.map(_connect, found))))


def names(also: str = "") -> None:
    """`also`: a file to add, such as the one that says whom this container asks."""
    found = {}
    for name in NAMES:
        try:
            found[name] = socket.gethostbyname(name)
        except OSError as error:
            found[name] = str(error)
    if also:
        found[also] = Path(also).read_text()
    print(json.dumps(found))


def hold(host: str, port: str) -> None:
    """Keep a connection, and use it only when told to."""
    with socket.create_connection((host, int(port)), 6) as connection:
        print("connected", flush=True)
        sys.stdin.readline()
        try:
            connection.settimeout(5)
            connection.sendall(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
            print("answered" if connection.recv(100) else "closed", flush=True)
        except OSError:
            print("cut", flush=True)


_FROM_A_PAGE = """
([kind, url]) => new Promise((done) => {
  setTimeout(() => done("no answer"), 10000);
  if (kind === "fetch") {
    fetch(url).then((r) => r.text()).then(done, () => done("error"));
  } else if (kind === "image") {
    const image = new Image();
    image.onload = () => done("reached");
    image.onerror = () => done("error");
    image.src = url;
  } else {
    const s = new WebSocket(url);
    s.onopen = () => done("reached");
    s.onerror = () => done("error");
  }
})
"""


async def _pages() -> "dict[str, str]":
    # The image runs the worker from this folder; it is not an installed package.
    sys.path.insert(0, "/app/workers/agent")
    from datetime import UTC, datetime
    from uuid import uuid4

    from browserfleet_worker.agent.execution_manager import ExecutionManager
    from browserfleet_worker.environments.docker_linux import DockerLinuxEnvironment
    from browserfleet_worker.protocol import JobDispatchPayload, WorkflowRef
    from playwright.async_api import Error as PlaywrightError

    found: dict[str, str] = {}
    environment = DockerLinuxEnvironment()
    browser = await environment.launch_browser()
    context = await environment.create_context(browser)

    async def opened(url: str) -> str:
        page = await context.new_page()
        try:
            await page.goto(url, timeout=15_000)
            return "reached" if "reached" in await page.content() else "another page"
        except PlaywrightError as error:
            return str(error).partition("\n")[0][:120]
        finally:
            await page.close()

    found["public site"] = await opened(f"http://{PUBLIC}:8080/")
    found["public site by name"] = await opened("http://cloud.test:8080/")
    for address in (METADATA, *SAMPLES.values()):
        found[f"direct {address}"] = await opened(f"http://{address}:8080/")
    found["redirect"] = await opened(
        f"http://{PUBLIC}:8080/redirect?to=http://{METADATA}/"
    )
    found["name"] = await opened("http://metadata.test/")
    # From a page on a private address: Chromium has rules of its own for a public
    # page that asks for a private one, and those are not what is tried here.
    page = await context.new_page()
    await page.goto(f"http://{API}:8443/", timeout=15_000)
    for kind, url in (
        ("fetch", f"http://{METADATA}/"),
        ("image", f"http://{METADATA}/image.svg"),
        ("socket", f"ws://{METADATA}/"),
    ):
        said = str(await page.evaluate(_FROM_A_PAGE, [kind, url]))
        found[kind] = "reached" if "reached" in said else said[:120]
    await environment.close_browser(browser)

    manager = ExecutionManager(environment)
    for name, url in (
        ("job, public site", "http://cloud.test:8080/"),
        ("job, metadata", f"http://{METADATA}/"),
    ):
        result = await manager.execute_job(
            JobDispatchPayload(
                job_id=uuid4(),
                attempt_number=1,
                dispatch_id=uuid4(),
                lease_id=uuid4(),
                lease_expires_at=datetime.now(UTC),
                workflow=WorkflowRef(name="demo_extraction", version="1.0.0"),
                input={"url": url},
                execution={"mode": "headless"},
                artifact_policy={"screenshots": "never"},
            )
        )
        reached = result.success and "reached" in str(result.result)
        found[name] = "reached" if reached else str(result.error_message)[:120]
    await environment.stop()
    return found


PAGE_CONTROLS = {"public site", "public site by name", "job, public site"}


# ---------------------------------------------------------------- on the host


def fail(what: str) -> None:
    raise SystemExit(f"FAILED: {what}")


def ok(what: str) -> None:
    print(f"ok: {what}", flush=True)


def run(*command: str, stdin: "str | None" = None, check: bool = True) -> str:
    done = subprocess.run(
        command, input=stdin, capture_output=True, text=True, timeout=300, check=False
    )
    if check and done.returncode != 0:
        fail(f"{' '.join(command)}:\n{done.stdout}{done.stderr}")
    return done.stdout


def script(*arguments: str) -> "subprocess.CompletedProcess[str]":
    """network.py, as its operator runs it."""
    return subprocess.run(
        [sys.executable, str(HERE / "network.py"), *arguments],
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )


def must(*arguments: str) -> None:
    done = script(*arguments)
    if done.returncode != 0:
        fail(f"network.py {' '.join(arguments)}:\n{done.stdout}{done.stderr}")


def must_not(says: str, *arguments: str) -> None:
    done = script(*arguments)
    if done.returncode == 0 or says not in done.stderr:
        fail(f"network.py {' '.join(arguments)} did not say {says!r}:\n{done.stderr}")


def until(done: "Callable[[], object]", what: str, seconds: float = 30) -> None:
    deadline = time.monotonic() + seconds
    while not done():
        if time.monotonic() > deadline:
            fail(f"{what} did not happen in {seconds} seconds")
        time.sleep(0.3)


class Check:
    def __init__(self, image: str, work: Path) -> None:
        self.image = image
        self.log = work / "connections"
        self.log.touch()
        self.servers: list[subprocess.Popen[str]] = []
        route = run("ip", "-4", "route", "get", "1.1.1.1").split()
        self.host = route[route.index("src") + 1]
        self.gateway = ""
        self.neighbour = ""
        self.icmp_limit = run("sysctl", "-n", ICMP_LIMIT).strip()

    # ---- the stand-in

    def serve(self, *arguments: str, inside: bool = False) -> None:
        enter = ["ip", "netns", "exec", CLOUD] if inside else []
        process = subprocess.Popen(
            [*enter, sys.executable, __file__, "serve", str(self.log), *arguments],
            stdout=subprocess.PIPE,
            text=True,
        )
        self.servers.append(process)
        assert process.stdout is not None
        if process.stdout.readline().strip() != "ready":
            fail(f"the server {arguments} did not start")

    def build_cloud(self) -> None:
        # Many blocked addresses are tried at once, and each must show the answer of a
        # rule. With Linux's limit most would only time out. `limited` keeps it on.
        run("sysctl", "-qw", f"{ICMP_LIMIT}=0")
        near, far = f"{CLOUD}0", f"{CLOUD}1"
        run("ip", "netns", "add", CLOUD)
        run("ip", "link", "add", near, "type", "veth", "peer", "name", far)
        run("ip", "link", "set", far, "netns", CLOUD)
        run("ip", "addr", "add", f"{HOST_LINK}/30", "dev", near)
        run("ip", "link", "set", near, "up")
        inside = ("ip", "-n", CLOUD)
        run(*inside, "addr", "add", f"{CLOUD_LINK}/30", "dev", far)
        run(*inside, "link", "set", far, "up")
        run(*inside, "link", "set", "lo", "up")
        # Its answers come from addresses that this machine would not expect there.
        for name in ("all", near):
            run("sysctl", "-qw", f"net.ipv4.conf.{name}.rp_filter=0")
        # Only for the workers' network, so that the runner keeps its own metadata
        # service and DNS. Other addresses go on to the usual routes.
        run("ip", "rule", "add", "pref", "100", "iif", network.BRIDGE, "lookup", ROUTES)
        for address in (METADATA, PUBLIC, API, *SAMPLES.values()):
            run(*inside, "addr", "add", f"{address}/32", "dev", "lo")
            run(
                *("ip", "route", "add", f"{address}/32", "via", CLOUD_LINK),
                *("dev", near, "table", ROUTES),
            )
        self.serve(METADATA, *map(str, PORTS), inside=True)
        self.serve("-", str(HOST_PORT))
        self.rewrite()

    def rewrite(self) -> None:
        """The host's own rewriting. Again after its firewall has been emptied."""
        private = SAMPLES["10.0.0.0/8"]
        load(
            "table ip bf_check {}\n"
            "delete table ip bf_check\n"
            "table ip bf_check {\n"
            "  chain rewrite {\n"
            "    type nat hook prerouting priority -110; policy accept;\n"
            f'    iifname != "{network.BRIDGE}" accept\n'
            f"    ip daddr {BECOMES_PRIVATE} dnat to {private}\n"
            f"    ip daddr {BECOMES_PUBLIC} dnat to {PUBLIC}\n"
            "  }\n"
            "}\n"
        )

    def close(self) -> None:
        for name in (PROBE, NEIGHBOUR, PUBLISHER):
            run("docker", "rm", "-f", name, check=False)
        for server in self.servers:
            server.kill()
        run("ip", "netns", "del", CLOUD, check=False)
        run("ip", "rule", "del", "pref", "100", check=False)
        run("nft", "delete", "table", "ip", "bf_check", check=False)
        run("sysctl", "-qw", f"{ICMP_LIMIT}={self.icmp_limit}", check=False)

    # ---- containers

    def _start(self, name: str, *arguments: str, options: "tuple[str, ...]") -> None:
        run("docker", "rm", "-f", name, check=False)
        run(
            *("docker", "run", "-d", "--init", "--name", name, *options),
            *("--cpus", "2", "--memory", "2g", "--pids-limit", "512"),
            *("--security-opt", f"seccomp={HERE / 'seccomp_profile.json'}"),
            *("-v", f"{HERE}:/check:ro", "--entrypoint", PYTHON),
            *(self.image, INSIDE, *arguments),
        )

    def start_containers(self) -> None:
        """Again after each restart of Docker, which stops them."""
        workers = ("--network", network.NETWORK)
        serve_here = ("serve", "/tmp/log", "-")
        self._start(PROBE, *serve_here, options=(*workers, "--dns", METADATA))
        self._start(NEIGHBOUR, *serve_here, "9000", options=workers)
        self._start(
            PUBLISHER, *serve_here, "8000", options=("-p", f"{PUBLISHED_PORT}:8000")
        )
        found = json.loads(run("docker", "inspect", NEIGHBOUR, PROBE))
        [one, probe] = [
            c["NetworkSettings"]["Networks"][network.NETWORK] for c in found
        ]
        self.neighbour, self.gateway = one["IPAddress"], probe["Gateway"]
        # From this machine, so that they are there when a container is refused.
        for what, target in (
            ("the neighbour", (self.neighbour, 9000)),
            ("the published port", (self.host, PUBLISHED_PORT)),
        ):
            until(lambda t=target: _connect(t)[0] == "open", f"{what} answering")

    def inside(self, *arguments: str) -> Any:
        return json.loads(run("docker", "exec", PROBE, PYTHON, INSIDE, *arguments))

    # ---- what is tried

    def targets(self) -> "list[tuple[str, int]]":
        return [
            (PUBLIC, 8080),
            (API, 8443),
            (API, 5432),
            (METADATA, 80),
            *((address, 8080) for address in SAMPLES.values()),
            (BECOMES_PRIVATE, 8080),
            (BECOMES_PUBLIC, 8080),
            (self.host, HOST_PORT),
            (self.gateway, HOST_PORT),
            (self.host, PUBLISHED_PORT),
        ]

    def wrong(
        self, may_open: "list[tuple[str, int]]", *, show: bool = False
    ) -> "list[str]":
        """What is open or closed other than expected.

        Closed means the answer of a rule, at once. "No answer", or a slow "no route",
        can also come from an address that is not there.
        """
        targets = self.targets()
        answers = self.inside("sockets", json.dumps(targets))
        found: list[str] = []
        for target, (said, seconds) in zip(targets, answers, strict=True):
            text = f"{target[0]}:{target[1]} {said} ({seconds:.2f} s)"
            if show:
                print(f"    {text}", flush=True)
            closed = said == "EHOSTUNREACH" and seconds < 2
            if not (said == "open" if target in may_open else closed):
                found.append(text)
        return found

    def expect(self, may_open: "list[tuple[str, int]]", when: str) -> None:
        print(f"== {when}", flush=True)
        self.log.write_text("")
        found = self.wrong(may_open, show=True)
        if found:
            fail(f"{when}: not as expected: {found}")
        closed = len(self.targets()) - len(may_open)
        ok(f"{when}: {len(may_open)} open, {closed} closed")

    def limited(self, may_open: "list[tuple[str, int]]") -> None:
        """As on a real machine: an answer may be missing, but nothing opens."""
        if self.icmp_limit == "0":
            fail("this machine has no limit to try")
        when = "with Linux's limit on answers"
        print(f"== {when}", flush=True)
        self.log.write_text("")
        run("sysctl", "-qw", f"{ICMP_LIMIT}={self.icmp_limit}")
        try:
            targets = self.targets()
            answers = self.inside("sockets", json.dumps(targets))
            must("check", "--image", self.image)
        finally:
            run("sysctl", "-qw", f"{ICMP_LIMIT}=0")
        for target, (said, _) in zip(targets, answers, strict=True):
            if (said == "open") != (target in may_open):
                fail(f"{when}: {target[0]}:{target[1]} {said}")
        silent = sum(said == "no answer" for said, _ in answers)
        ok(f"{when}: the same are open, {silent} gave no answer; check passes")
        self.quiet(may_open, when)

    def quiet(self, may_open: "list[tuple[str, int]]", when: str) -> None:
        """No connection arrived but those: the servers' own view."""
        came: set[tuple[str, int]] = set()
        for line in self.log.read_text().splitlines():
            address, port = line.split()
            came.add((address, int(port)))
        if not came:
            fail(f"{when}: the servers recorded nothing at all")
        if came - set(may_open):
            fail(f"{when}: a blocked address was reached: {came - set(may_open)}")
        ok(f"{when}: no connection arrived at a blocked address")

    def expect_names(self, when: str) -> None:
        found = self.inside("names")
        if found != NAMES:
            fail(f"{when}: names: {found}")
        ok(f"{when}: a resolver at {METADATA} answers on port 53")

    def pages(self, *, blocked: bool, when: str) -> None:
        print(f"== {when}: Chromium in the worker image", flush=True)
        found = self.inside("pages")
        for route, said in found.items():
            print(f"    {route}: {said}", flush=True)
        for route, said in found.items():
            if (said == "reached") != (route in PAGE_CONTROLS or not blocked):
                fail(f"{when}: {route}: {said}")
        ok(f"{when}: {len(found)} ways to an address")

    def holder(self, host: str, port: int) -> "subprocess.Popen[str]":
        process = subprocess.Popen(
            ["docker", "exec", "-i", PROBE, PYTHON, INSIDE, "hold", host, str(port)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        assert process.stdout is not None
        if process.stdout.readline().strip() != "connected":
            fail(f"no connection to {host}:{port} to hold")
        return process

    def restart_docker(self) -> None:
        # Or systemd refuses the third restart in a minute.
        run("systemctl", "reset-failed", "docker.service", check=False)
        run("systemctl", "restart", "docker.service")
        self.start_containers()


def use(process: "subprocess.Popen[str]") -> str:
    out, _ = process.communicate("go\n", timeout=30)
    return out.strip()


def load(text: str) -> None:
    run("nft", "-f", "-", stdin=text)


def without(text: str, start: str) -> str:
    """The rules without the lines that start so. There must be one."""
    kept = [line for line in text.splitlines() if not line.strip().startswith(start)]
    if len(kept) == len(text.splitlines()):
        fail(f"there is no rule {start!r} to take out")
    return "\n".join(kept) + "\n"


def without_network(net: str, settings: network.Settings) -> str:
    whole = network.BLOCKED4
    network.BLOCKED4 = tuple(other for other in whole if other != net)
    try:
        return network.rules(settings)
    finally:
        network.BLOCKED4 = whole


def faults(check: Check, may_open: "list[tuple[str, int]]") -> None:
    """Take out one rule at a time: the check must see the hole it leaves."""
    print("== with one rule taken out, the check must fail", flush=True)
    settings = network.parse(network.CONFIG.read_text())
    text = network.rules(settings)

    def opens(address: str, port: int, fault: str) -> None:
        found = check.wrong(may_open)
        if not any(f.startswith(f"{address}:{port} open") for f in found):
            fail(f"{fault}: the check did not notice: {found}")
        ok(f"caught: {fault} opens {address}:{port}")

    for net, address in SAMPLES.items():
        load(without_network(net, settings))
        opens(address, 8080, f"no {net} in the set")

    load(without(text, "ip daddr @blocked4"))
    opens(BECOMES_PRIVATE, 8080, "no rule for the address as it is now")
    load(without(text, "ct original ip daddr @blocked4"))
    opens(BECOMES_PUBLIC, 8080, "no rule for the address that was asked for")

    head, start, tail = text.partition("chain input {")
    load(head + start + without(tail, "reject with"))
    opens(check.host, HOST_PORT, "no rule for the host itself")

    load(without(without(text, "udp dport 53"), "tcp dport 53"))
    found = check.inside("names")
    if found == NAMES:
        fail("no DNS rule: the check did not notice")
    ok(f"caught: without the DNS rule names fail: {found}")

    for fault, broken in (
        ("without its own probe rule", without(text, "ip daddr 192.0.2.1")),
        ("with metadata open", without_network("169.254.0.0/16", settings)),
    ):
        load(broken)
        must_not("not in force", "check", "--image", check.image)
        ok(f"caught: network.py check fails {fault}")
    load(text)


def without_dns(settings: str) -> str:
    """Docker's daemon.json without name servers of its own."""
    kept = json.loads(settings)
    kept.pop("dns", None)
    return json.dumps(kept)


def loopback_resolver(check: Check) -> None:
    """A host whose own resolver listens on its loopback, as with dnsmasq.

    Docker asks the host's resolvers only if it has no servers of its own. Some of
    GitHub's runners give it Azure's, 168.63.129.16, which the stand-in has taken over
    and where it answers no names (actions/runner-images#15583).
    """
    daemon = Path("/etc/docker/daemon.json")
    settings = daemon.read_text() if daemon.exists() else None
    own = json.loads(settings).get("dns") if settings is not None else None
    print(f"note: this runner's Docker has name servers of its own: {own}", flush=True)
    path = Path("/etc/resolv.conf")
    link = os.readlink(path) if path.is_symlink() else None
    before = path.read_bytes()
    check.serve("127.0.0.1")
    path.unlink()
    try:
        # The second one keeps the runner itself working.
        path.write_text("nameserver 127.0.0.1\nnameserver 127.0.0.53\n")
        if settings is not None:
            daemon.write_text(without_dns(settings))
        check.restart_docker()
        found = json.loads(
            run(
                *("docker", "run", "--rm", "--network", network.NETWORK),
                *("-v", f"{HERE}:/check:ro", "--entrypoint", PYTHON),
                *(check.image, INSIDE, "names", "/etc/resolv.conf"),
            )
        )
    finally:
        # Docker reads it at its next start.
        if settings is not None:
            daemon.write_text(settings)
        path.unlink(missing_ok=True)
        if link is not None:
            path.symlink_to(link)
        else:
            path.write_bytes(before)
    # Docker's comments in it name the servers that it asks for the container.
    asks = found.pop("/etc/resolv.conf")
    if found != NAMES:
        fail(f"a resolver on the host's loopback: {found}\n{asks}")
    ok("names resolve with a resolver on the host's loopback")


MADE = (network.UNIT_FILE, network.DROP_IN_FILE, network.INSTALLED)


def _all(check: Check) -> None:
    image = ("--image", check.image)

    must_not("there is no network", "check", *image)
    # The network alone, without the rules.
    run("docker", *network.create_command())
    check.build_cloud()
    check.start_containers()
    everything = check.targets()

    check.expect(everything, "WITHOUT the rules every address answers")
    check.expect_names("without the rules")
    check.pages(blocked=False, when="WITHOUT the rules")
    must_not("not in force", "check", *image)
    ok("network.py check fails without the rules")
    if use(check.holder(METADATA, 80)) != "answered":
        fail("a held connection does not work without the rules")
    held = check.holder(METADATA, 80)

    print("== install", flush=True)
    must("install")
    must("check", *image)
    user = os.environ.get("SUDO_USER")
    if user:
        run(
            *("runuser", "-u", user, "--", sys.executable, str(HERE / "network.py")),
            *("check", *image),
        )
        ok(f"check works for {user}, not root")
    if use(held) == "answered":
        fail("a connection from before the rules still works")
    ok("a connection from before the rules is cut")

    public = [(PUBLIC, 8080)]
    check.expect(public, "with the rules and an empty list")
    check.quiet(public, "with an empty list")

    good = network.DEFAULT_CONFIG + (
        f"allow {API} 8443\n"
        f"allow {check.host} {PUBLISHED_PORT}  # a container's published port\n"
    )
    network.CONFIG.write_text(good)
    run("systemctl", "reload", network.UNIT)
    may_open = [*public, (API, 8443), (check.host, PUBLISHED_PORT)]
    check.expect(may_open, "with the API and a published port on the list")
    check.expect_names("with the rules")
    check.pages(blocked=True, when="WITH the rules")
    check.quiet(may_open, "sockets and pages")

    [[said, _]] = check.inside("sockets", json.dumps([[check.neighbour, 9000]]))
    if said == "open":
        fail("a worker can reach another worker")
    ok(f"another worker in the network: {said}")
    outside = run(
        *("docker", "exec", PUBLISHER, PYTHON, INSIDE),
        *("sockets", json.dumps([[check.host, HOST_PORT]])),
    )
    if json.loads(outside)[0][0] != "open":
        fail(f"a container outside the network is affected: {outside}")
    ok("a container in Docker's default network is not affected")

    print("== a file that cannot be read changes nothing", flush=True)
    network.CONFIG.write_text(good + "allow api.example 443\n")
    reload = subprocess.run(["systemctl", "reload", network.UNIT], check=False)
    if reload.returncode == 0:
        fail("a broken file was loaded")
    must_not("line", "install")
    check.expect(may_open, "with a broken file")
    network.CONFIG.write_text(good)

    print("== install again, and twice at once", flush=True)
    must("install")
    command = [sys.executable, str(HERE / "network.py"), "install"]
    both = [subprocess.Popen(command, stdout=subprocess.DEVNULL) for _ in range(2)]
    if [process.wait(120) for process in both] != [0, 0]:
        fail("two installs at once")
    if network.CONFIG.read_text() != good:
        fail("install changed the operator's list")
    check.expect(may_open, "after more installs")

    faults(check, may_open)
    check.expect(may_open, "with the whole set again")
    check.limited(may_open)

    print("== restarts", flush=True)
    check.restart_docker()
    check.expect(may_open, "after a restart of Docker")
    run("systemctl", "restart", network.UNIT)
    check.expect(may_open, "after a restart of the unit")
    # Ubuntu's file for it starts with "flush ruleset", which also empties Docker's.
    # First a start of a stopped one: our own unit is active and stays so.
    run("systemctl", "stop", "nftables.service")
    for action in ("start", "reload", "restart", "stop"):
        load("table inet bf_marker {}\n")
        run("systemctl", action, "nftables.service")
        if run("nft", "list", "table", "inet", "bf_marker", check=False):
            fail(f"nftables' {action} emptied nothing, so this shows nothing")
        until(
            lambda: run("nft", "list", "table", "inet", network.TABLE, check=False),
            f"the rules coming back after nftables' {action}",
        )
        ok(f"the rules come back after nftables' {action}")
    check.rewrite()
    check.restart_docker()
    check.expect(may_open, "after nftables emptied the firewall")

    print("== the rules are lost", flush=True)
    run("nft", "delete", "table", "inet", network.TABLE)
    must_not("not in force", "check", *image)
    ok("network.py check notices that the rules are gone")
    run("systemctl", "restart", network.UNIT)
    must("check", *image)

    loopback_resolver(check)
    must("check", *image)

    print("== remove", flush=True)
    must_not("nothing was removed", "remove")
    check.expect(may_open, "after a remove that was refused")
    for name in (PROBE, NEIGHBOUR):
        run("docker", "rm", "-f", name)
    must("remove")
    left = [str(p) for p in MADE if p.exists()]
    if left or "browserfleet-workers" in run("docker", "network", "ls"):
        fail(f"left behind: {left or network.NETWORK}")
    if run("nft", "list", "table", "inet", network.TABLE, check=False):
        fail("the table is still there")
    if network.CONFIG.read_text() != good:
        fail("the operator's list was removed")
    must("remove")  # nothing to do is no error
    network.CONFIG.unlink()
    ok("removed, except for the operator's list")


def main(image: str) -> None:
    if os.environ.get("CI") != "true" or not hasattr(os, "geteuid") or os.geteuid():
        raise SystemExit("for CI only, as root: it changes this machine")
    if network.CONFIG.exists() or network.UNIT_FILE.exists():
        fail("something is already installed here")
    work = Path("/tmp/bf-check")
    work.mkdir(exist_ok=True)
    check = Check(image, work)
    try:
        _all(check)
    except BaseException:
        for command in (
            ("nft", "list", "ruleset"),
            ("ip", "rule"),
            ("ip", "route", "show", "table", ROUTES),
            ("docker", "network", "inspect", network.NETWORK),
            ("journalctl", "-u", network.UNIT, "-n", "40", "--no-pager"),
        ):
            print(f"---- {' '.join(command)}\n{run(*command, check=False)}")
        raise
    finally:
        check.close()
    ok("the workers' network passed")


if __name__ == "__main__":
    mode, rest = (sys.argv[1] if len(sys.argv) > 1 else ""), sys.argv[2:]
    if mode == "serve":
        serve(*rest)
    elif mode == "sockets":
        sockets(*rest)
    elif mode == "names":
        names(*rest)
    elif mode == "hold":
        hold(*rest)
    elif mode == "pages":
        print(json.dumps(asyncio.run(_pages())))
    else:
        main(mode or network.IMAGE)
