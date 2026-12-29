#!/usr/bin/env bash
# CI only: install the native worker on a throwaway Ubuntu 24.04 machine, check it
# and remove it. It replaces /etc/browserfleet/worker.json, unloads the AppArmor
# profile and kills the worker, so it refuses to run on a machine with an install.
#
#   sudo env "PATH=$PATH" CI=true bash workers/linux/check_native.sh

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
PREFIX=/opt/browserfleet
CONFIG=/etc/browserfleet/worker.json
SERVICE=browserfleet-worker.service
PROFILE=/etc/apparmor.d/browserfleet-chromium
DROP_IN=/etc/systemd/system/$SERVICE.d
SMOKE=/usr/local/lib/browserfleet-check/smoke.py
REACH=/usr/local/lib/browserfleet-check/reach.py
DISK=/usr/local/lib/browserfleet-check/disk.py
# The service's /tmp: a mount of its own on the host.
MOUNT=run-browserfleet-tmp.mount
TMP_FOLDER=/run/browserfleet/tmp
MOUNT_UNIT=/etc/systemd/system/$MOUNT
SECRETS=/etc/browserfleet/secrets
CREDENTIAL=not-a-real-native-check-credential
# The single addresses that the unit denies.
read -ra METADATA < <(sed -n 's/^IPAddressDeny=localhost link-local //p' \
    "$ROOT/workers/linux/browserfleet-worker.service") || true
LOG="$(mktemp)"
WORK="$(mktemp -d)"
# Private addresses that this machine is given for the check. private-networks.conf
# is to block the first pair; the second is on its allow list.
REFUSED4=10.255.77.1 REFUSED6=fd00:bf::1
ALLOWED4=10.255.77.2 ALLOWED6=fd00:bf::2
PRIVATE=("$REFUSED4" "$REFUSED6" "$ALLOWED4" "$ALLOWED6")
LISTENER=""

fail() {
    echo "FAILED: $*" >&2
    journalctl -u "$SERVICE" -n 60 --no-pager >&2 || true
    exit 1
}

[ "${CI:-}" = true ] || { echo "for CI only" >&2; exit 1; }
[ "$(id -u)" -eq 0 ] || fail "run as root"
if [ -e "$PREFIX" ] || [ -e "$CONFIG" ]; then fail "something is already installed here"; fi

cleanup() {
    if [ -n "$LISTENER" ]; then kill "$LISTENER" 2>/dev/null || true; fi
    rm -rf "$LOG" "$WORK"
    for address in "${METADATA[@]}" "${PRIVATE[@]}"; do
        ip address del "$address" dev lo 2>/dev/null || true
    done
}
trap cleanup EXIT

property() { systemctl show -p "$1" --value "$SERVICE"; }
expect() { [ "$2" = "$3" ] || fail "$1 is '$2', not '$3'"; }
# -n 1, so that there is an entry to take the cursor from.
cursor() {
    local position
    position="$(journalctl -n 1 --show-cursor | sed -n 's/^-- cursor: //p')"
    [ -n "$position" ] || { echo "FAILED: cannot read the journal's position" >&2; return 1; }
    echo "$position"
}
since() { journalctl --sync; journalctl -u "$SERVICE" --after-cursor="$1" -o cat --no-pager; }

# wait_for <seconds> <what> <command...>
wait_for() {
    local seconds=$1 what=$2
    shift 2
    for _ in $(seq $((seconds * 5))); do
        "$@" && return 0
        sleep 0.2
    done
    fail "$what did not happen in $seconds seconds"
}
# Through a file: under pipefail, grep -q at the end of a pipe stops reading early,
# journalctl then fails, and a line that is there reads as missing.
logged() {
    since "$1" >"$WORK/journal" || fail "cannot read the journal"
    grep -q -- "$2" "$WORK/journal"
}
state_is() { [ "$(property ActiveState)" = "$1" ]; }
no_processes() { ! pgrep -u browserfleet >/dev/null; }
not_mounted() { ! mountpoint -q "$1"; }
# The trial unit's /tmp is gone once the install is over.
no_check_mount() {
    [ ! -e /run/systemd/system/run-browserfleet-check.mount ] ||
        fail "the check's mount unit is still there"
    not_mounted /run/browserfleet/check || fail "the check's /tmp is still mounted"
}
# A command as the running worker sees the files.
inside() { nsenter -t "$(property MainPID)" -m -- "$@"; }

echo "== the restriction is on"
expect restriction "$(sysctl -n kernel.apparmor_restrict_unprivileged_userns)" 1

# Job pages and the test page cannot use 127.0.0.1, so use the machine's own address.
ADDRESS="$(ip -4 route get 1.1.1.1 | sed -n 's/.* src \([0-9.]*\).*/\1/p')"
[ -n "$ADDRESS" ] || fail "no network address found"

install -d -m 755 /etc/browserfleet
(
    umask 077
    cat >"$CONFIG" <<EOF
{
  "endpoint": "wss://$ADDRESS:1/api/v1/workers/connect",
  "credential": "$CREDENTIAL",
  "worker_id": "00000000-0000-0000-0000-000000000000",
  "worker_name": "native-check",
  "platform": "linux",
  "environment": "linux_headed",
  "worker_version": "0.1.0",
  "capabilities": {
    "browsers": ["chromium"],
    "execution_modes": ["headless", "headed"],
    "session_modes": ["ephemeral"],
    "max_concurrency": 1
  },
  "resources": {"cpu_cores": 2, "memory_mb": 2048}
}
EOF
)

# A secret made as an operator might, open to root alone: the installer must let the
# service read it, and no one else.
install -d -m 700 "$SECRETS"
printf '%s\n' '{"version": 1, "secrets": {"check": {"file": "check", "workflows": ["demo_extraction"], "origins": ["https://example.com"]}}}' >"$SECRETS/secrets.json"
printf 'not-a-real-secret' >"$SECRETS/check"
chmod 600 "$SECRETS/secrets.json" "$SECRETS/check"

# A copy of the checkout with one change, so that it is another release.
changed_source() { # <folder> <module of the worker package> <line to add to it>
    mkdir -p "$1"
    tar -C "$ROOT" --exclude=.git --exclude=.venv --exclude=node_modules -cf - . |
        tar -C "$1" -xf -
    printf '\n%s\n' "$3" >>"$1/workers/agent/browserfleet_worker/$2"
}

# Both pass every check before the switch, and then do not stay running: one fails its
# startup check, long after "systemctl restart" would have seemed fine; the other has
# started and dies a little later.
SLOW_CHECK='
async def check_headed(environment: BrowserEnvironment, browsers: list[str]) -> None:
    await asyncio.sleep(40)
    raise RuntimeError("broken on purpose")'
DIES_LATER='
async def _broken(self: WorkerClient) -> None:
    await asyncio.sleep(8)
    raise RuntimeError("broken on purpose")
WorkerClient.run = _broken'
changed_source "$WORK/slow" environments/headed_check.py "$SLOW_CHECK"
changed_source "$WORK/dies" client.py "$DIES_LATER"

# The install must fail, for the reason given, without saying it installed. $LOG has
# what it said.
refused() { # <source folder> <text it must print>
    if bash "$1/workers/linux/install.sh" >"$LOG" 2>&1; then
        cat "$LOG"
        fail "it was installed"
    fi
    grep -qF -- "$2" "$LOG" || { cat "$LOG"; fail "the installer did not say: $2"; }
    if grep -q "^installed:" "$LOG"; then fail "it says installed"; fi
}
runs_release() { # <releases/name>
    state_is active || fail "no worker is running"
    expect "running release" "$(readlink "/proc/$(property MainPID)/cwd")" \
        "$PREFIX/$1/workers/agent"
    cmp -s "$PREFIX/$1/workers/linux/browserfleet-worker.service" \
        "/etc/systemd/system/$SERVICE" || fail "the unit file is not that release's"
}

echo "== the metadata addresses can be sent to without the unit's block"
[ "${#METADATA[@]}" -gt 0 ] || fail "the unit denies no single address"
# This machine's own for now, or the installer's check would find no route to them.
sysctl -q -w net.ipv6.conf.lo.disable_ipv6=0
for address in "${METADATA[@]}"; do
    ip address add "$address" dev lo
    /usr/bin/python3 -I -c '
import socket, sys
family = socket.AF_INET6 if ":" in sys.argv[1] else socket.AF_INET
socket.socket(family, socket.SOCK_DGRAM).sendto(b"", (sys.argv[1], 9))
' "$address" || fail "$address cannot be sent to, so its block would prove nothing"
done

echo "== a first release that does not stay running has nothing to go back to"
refused "$WORK/dies" "no earlier release to go back to"

echo "== install"
bash "$ROOT/workers/linux/install.sh" 2>&1 | tee "$LOG"
for line in "ok: worker.json loads" "ok: headless Chromium" "ok: headed Chromium" "ok: 127.0.0.1 is blocked" \
    "ok: 0.0.0.0 is blocked" "ok: the secrets folder loads (1 secrets)" "installed: release"; do
    grep -qF "$line" "$LOG" || fail "the installer did not say: $line"
done
if grep -q "cannot read it" "$LOG"; then fail "the service cannot read a secret"; fi
for address in 169.254.169.254 "${METADATA[@]}"; do
    grep -qxF "ok: $address is blocked" "$LOG" || fail "$address was not shown to be blocked"
done
FIRST="$(readlink "$PREFIX/current")"
expect enabled "$(systemctl is-enabled "$SERVICE")" enabled
runs_release "$FIRST"
cmp -s "$PREFIX/$FIRST/workers/linux/$MOUNT" "$MOUNT_UNIT" ||
    fail "the mount unit is not that release's"
no_check_mount

echo "== without the AppArmor profile both browsers fail"
apparmor_parser -R "$PROFILE"
if bash "$ROOT/workers/linux/install.sh" --check >"$LOG" 2>&1; then
    cat "$LOG"
    fail "the check passed without the profile"
fi
cat "$LOG"
for mode in headless headed; do
    grep -q "^FAILED: $mode:.*sandboxing failed" "$LOG" ||
        fail "$mode did not fail for its sandbox"
done

echo "== the service then exits 1, and is given up after 5 tries"
systemctl reset-failed "$SERVICE" 2>/dev/null || true
from="$(cursor)"
systemctl restart "$SERVICE" || true
# systemd says this when it gives up; between tries the state can look failed too.
wait_for 150 "systemd giving up" logged "$from" "Start request repeated too quickly"
wait_for 10 "the service staying failed" state_is failed
expect "starts" "$(since "$from" | grep -c 'worker stopped:')" 5
expect ExecMainStatus "$(property ExecMainStatus)" 1
if logged "$from" reconnecting; then fail "the worker went on to connect"; fi
apparmor_parser -r "$PROFILE"
bash "$ROOT/workers/linux/install.sh" --check

echo "== a job inside the service, with its renderer sandboxed"
install -D -m 644 "$ROOT/workers/docker/smoke.py" "$SMOKE"
install -d -m 755 "$DROP_IN"

smoke_drop_in() { # <mode> <hold seconds> [<address>]
    cat >"$DROP_IN/smoke.conf" <<EOF
[Service]
# smoke.py does not say that it has started.
Type=exec
ExecStart=
ExecStart=$PREFIX/current/.venv/bin/python $SMOKE $1 ${3:-$ADDRESS} $2
Environment=PYTHONPATH=$PREFIX/current/workers/agent
Restart=no
EOF
    systemctl daemon-reload
    systemctl reset-failed "$SERVICE" 2>/dev/null || true
}

filters() { awk '/^Seccomp_filters:/ {print $2}' "/proc/$1/status"; }

inspect_renderers() {
    local main group pid command namespace found=0
    main="$(property MainPID)"
    group="$(property ControlGroup)"
    while read -r pid; do
        command="$(tr '\0' ' ' <"/proc/$pid/cmdline" 2>/dev/null || true)"
        case "$command" in
            *--type=renderer*) ;;
            *) continue ;;
        esac
        found=1
        for namespace in user pid net; do
            [ "$(readlink "/proc/$pid/ns/$namespace")" != "$(readlink "/proc/$main/ns/$namespace")" ] ||
                fail "the renderer shares the worker's $namespace namespace"
        done
        # The unit's own filter covers every process, so Chromium's is one more.
        [ "$(filters "$pid")" -gt "$(filters "$main")" ] ||
            fail "the renderer has no seccomp filter of Chromium's own"
        [[ "$command" != *--no-sandbox* ]] || fail "the renderer runs without the sandbox"
    done <"/sys/fs/cgroup$group/cgroup.procs"
    [ "$found" = 1 ] || fail "no renderer was found"
}

for mode in headless headed; do
    smoke_drop_in "$mode" 20
    from="$(cursor)"
    systemctl restart "$SERVICE"
    wait_for 60 "$mode: the page being open" logged "$from" holding
    inspect_renderers
    wait_for 120 "$mode: the job ending" state_is inactive
    expect "$mode: Result" "$(property Result)" success
    since "$from"
    echo "ok: $mode job ran in the service, renderer sandboxed"
done
# By its name it comes after reach.conf, and would keep try_private from running.
rm -f "$DROP_IN/smoke.conf"
systemctl daemon-reload

echo "== /tmp has a fixed size, and the same worker goes on once it was full"
# Beside smoke.py, which it takes the test page from.
cat >"$DISK" <<'EOF'
import asyncio
import errno
import sys
import threading
from datetime import UTC, datetime
from http.server import ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4

from browserfleet_worker.agent.execution_manager import ExecutionManager
from browserfleet_worker.environments.docker_linux import DockerLinuxEnvironment
from browserfleet_worker.protocol import JobDispatchPayload, WorkflowRef
from smoke import _Page

FILLER = Path("/tmp/filler")
MB = 1024 * 1024


def fill(path: Path) -> int:
    """Write until the file system is full, and say how many MB that took."""
    written = 0
    block = bytes(MB)
    with path.open("wb", buffering=0) as file:
        while written < 1024 * MB:
            try:
                written += file.write(block)
            except OSError as error:
                if error.errno != errno.ENOSPC:
                    raise
                return written // MB
    raise SystemExit("1 GB was written: /tmp has no limit")


async def main(url: str) -> None:
    environment = DockerLinuxEnvironment()
    manager = ExecutionManager(environment)

    async def job() -> bool:
        outcome = await manager.execute_job(
            JobDispatchPayload(
                job_id=uuid4(),
                attempt_number=1,
                dispatch_id=uuid4(),
                lease_id=uuid4(),
                lease_expires_at=datetime.now(UTC),
                workflow=WorkflowRef(name="demo_extraction", version="1.0.0"),
                input={"url": url},
                execution={"mode": "headless", "timeout_seconds": 60},
                artifact_policy={"screenshots": "always"},
            )
        )
        passed = outcome.success and bool(outcome.screenshot)
        print(f"job passed: {passed} ({outcome.error_code}: {outcome.error_message})")
        sys.stdout.flush()
        return passed

    if not await job():
        raise SystemExit("a job failed with an empty /tmp")
    size = fill(FILLER)
    print(f"/tmp was full after {size} MB", flush=True)
    # Less than 512 only by what the worker and the first job left there.
    if not 400 <= size <= 512:
        raise SystemExit("that is not the fixed size")
    try:
        Path("/var/tmp/more").write_bytes(bytes(MB))
    except OSError as error:
        if error.errno != errno.ENOSPC:
            raise
    else:
        raise SystemExit("/var/tmp is not on the same file system")
    Path("/var/tmp/more").unlink(missing_ok=True)
    # A job need not fail: one that writes nothing there was seen to pass (CI,
    # 2026-12-29). Either way the worker must go on.
    await job()
    FILLER.unlink()
    if not await job():
        raise SystemExit("no job ran after /tmp had room again")
    await environment.stop()
    print("ok: /tmp stopped at its size, and the worker went on", flush=True)


server = ThreadingHTTPServer((sys.argv[1], 0), _Page)
threading.Thread(target=server.serve_forever, daemon=True).start()
asyncio.run(main(f"http://{sys.argv[1]}:{server.server_address[1]}/"))
EOF
cat >"$DROP_IN/disk.conf" <<EOF
[Service]
Type=oneshot
TimeoutStartSec=400
ExecStart=
ExecStart=$PREFIX/current/.venv/bin/python $DISK $ADDRESS
Environment=PYTHONPATH=$PREFIX/current/workers/agent
Restart=no
EOF
systemctl daemon-reload
systemctl reset-failed "$SERVICE" 2>/dev/null || true
from="$(cursor)"
status=0
systemctl restart "$SERVICE" || status=$?
since "$from"
expect "exit status of the job with a full /tmp" "$status" 0
logged "$from" "ok: /tmp stopped at its size" || fail "the disk test did not finish"
rm -f "$DROP_IN/disk.conf"
systemctl daemon-reload
wait_for 20 "the stopped service's /tmp being unmounted" not_mounted "$TMP_FOLDER"

echo "== private networks are open without the optional file"
for address in "${PRIVATE[@]}"; do
    ip address add "$address" dev lo
done
# Until then an IPv6 address cannot be listened on.
ipv6_ready() { [ -z "$(ip -6 address show dev lo tentative)" ]; }
wait_for 10 "the IPv6 addresses being ready" ipv6_ready
# The kernel accepts the connections, so nothing has to answer.
/usr/bin/python3 -I -c '
import socket, sys, time
listeners = []
port = 0
for address in sys.argv[2:]:
    listener = socket.socket(socket.AF_INET6 if ":" in address else socket.AF_INET)
    listener.bind((address, port))
    listener.listen(64)
    port = listener.getsockname()[1]
    listeners.append(listener)
with open(sys.argv[1], "w") as file:
    file.write(str(port))
time.sleep(3600)
' "$WORK/port" "${PRIVATE[@]}" &
LISTENER=$!
wait_for 10 "the test listener starting" test -s "$WORK/port"
PORT="$(cat "$WORK/port")"
cat >"$REACH" <<'EOF'
import socket
import sys

for host in sys.argv[2:]:
    try:
        socket.create_connection((host, int(sys.argv[1])), 3).close()
    except (PermissionError, TimeoutError):
        print("blocked", host, flush=True)
    except OSError as error:
        print("error", host, error, flush=True)
    else:
        print("reached", host, flush=True)
EOF

# Connect from the service itself, with its drop-ins. What it says is in $WORK/reach.
try_private() {
    local from
    cat >"$DROP_IN/reach.conf" <<EOF
[Service]
Type=oneshot
ExecStart=
ExecStart=/usr/bin/python3 -I $REACH $PORT ${PRIVATE[*]}
Restart=no
EOF
    systemctl daemon-reload
    systemctl reset-failed "$SERVICE" 2>/dev/null || true
    from="$(cursor)"
    systemctl restart "$SERVICE" || fail "the connection test did not run"
    since "$from" >"$WORK/reach"
    cat "$WORK/reach"
    rm -f "$DROP_IN/reach.conf"
    systemctl daemon-reload
}
said() { # <reached or blocked> <address...>
    local word=$1 address
    shift
    for address in "$@"; do
        grep -qxF "$word $address" "$WORK/reach" || fail "$address was not $word"
    done
}
reached() { said reached "$@"; }
blocked() { said blocked "$@"; }
check_says() { # <exit status> <text it must print...>
    local expected=$1 status=0 text
    shift
    bash "$ROOT/workers/linux/install.sh" --check >"$LOG" 2>&1 || status=$?
    cat "$LOG"
    for text in "$@"; do
        grep -qF -- "$text" "$LOG" || fail "--check did not say: $text"
    done
    expect "exit status of --check" "$status" "$expected"
}
try_private
reached "$REFUSED4" "$REFUSED6" "$ALLOWED4" "$ALLOWED6"
check_says 0 "private networks: NOT blocked"

echo "== a drop-in that clears the unit's own block is found without that file too"
printf '[Service]\nIPAddressDeny=\n' >"$DROP_IN/override.conf"
check_says 1 "FAILED: 127.0.0.0/8, which browserfleet-worker.service denies, is not" \
    "FAILED: 169.254.0.0/16, which browserfleet-worker.service denies, is not"
rm -f "$DROP_IN/override.conf"
systemctl daemon-reload

echo "== the optional file blocks them, except for its allow list"
{
    cat "$ROOT/workers/linux/private-networks.conf"
    # This machine's own address may be private too, and the later steps use it.
    printf 'IPAddressAllow=%s\n' "$ALLOWED4" "$ALLOWED6" "$ADDRESS"
} >"$WORK/private-networks.conf"
install -m 644 "$WORK/private-networks.conf" "$DROP_IN/private-networks.conf"
private_file_kept() {
    cmp "$WORK/private-networks.conf" "$DROP_IN/private-networks.conf" ||
        fail "the operator's private-networks.conf was changed"
}
private_file_in_effect() {
    private_file_kept
    [[ " $(property IPAddressDeny) " == *" 10.0.0.0/8 "* ]] ||
        fail "the service does not use private-networks.conf"
}
try_private
blocked "$REFUSED4" "$REFUSED6"
reached "$ALLOWED4" "$ALLOWED6"
# Outside the service they still answer, so it was the file that blocked them.
/usr/bin/python3 -I "$REACH" "$PORT" "$REFUSED4" "$REFUSED6" >"$WORK/reach"
reached "$REFUSED4" "$REFUSED6"
check_says 0 "ok: private network 10.0.0.0/8 " "ok: private network 172.16.0.0/12 " \
    "ok: private network 192.168.0.0/16 " "ok: private network 100.64.0.0/10 " \
    "ok: 100.100.100.200 is blocked"

echo "== the same for a page in Chromium"
smoke_drop_in headless 0 "$ALLOWED4"
from="$(cursor)"
systemctl restart "$SERVICE"
wait_for 120 "the job on the allowed address ending" state_is inactive
expect "allowed page: Result" "$(property Result)" success
logged "$from" '"GET / ' || fail "the allowed page was not asked for"
smoke_drop_in headless 0 "$REFUSED4"
from="$(cursor)"
systemctl restart "$SERVICE"
wait_for 120 "the job on the refused address failing" state_is failed
logged "$from" "Page.goto" || fail "it did not fail at opening the page"
if logged "$from" '"GET / '; then fail "the refused page was reached"; fi
rm -f "$DROP_IN/smoke.conf"

echo "== an allowed network that holds a metadata address is found, in any drop-in"
printf '[Service]\nIPAddressAllow=100.64.0.0/10\n' >"$DROP_IN/override.conf"
check_says 1 "WARNING: private network 100.64.0.0/10 is NOT blocked" \
    "FAILED: IPAddressAllow= opens the cloud metadata address 100.100.100.200" \
    "FAILED: 100.100.100.200 was not blocked" "opens a cloud metadata"
rm -f "$DROP_IN/override.conf"
systemctl daemon-reload

echo "== a killed worker leaves no browser or display"
smoke_drop_in headed 120
from="$(cursor)"
systemctl restart "$SERVICE"
wait_for 60 "the page being open" logged "$from" holding
pgrep -u browserfleet Xvfb >/dev/null || fail "no display was running"
kill -9 "$(property MainPID)"
wait_for 20 "every process of the service ending" no_processes

echo "== the real worker: limits, credential, stop, restart"
rm -f "$DROP_IN/smoke.conf"
systemctl daemon-reload
systemctl reset-failed "$SERVICE" 2>/dev/null || true
from="$(cursor)"
systemctl restart "$SERVICE"
wait_for 60 "the worker trying to connect" logged "$from" reconnecting
logged "$from" "headed browsers can be opened" || fail "no startup check"

# What the worker itself sees, not what the unit file says.
mountpoint -q "$TMP_FOLDER" || fail "$TMP_FOLDER is not mounted"
expect "the worker's /tmp" "$(inside stat -f -c %T /tmp)" tmpfs
expect "size of /tmp" "$(inside df --output=size -BM /tmp | tail -n 1 | tr -d ' ')" 512M
expect "/var/tmp" "$(inside stat -c %d:%i /var/tmp)" "$(inside stat -c %d:%i /tmp)"
expect "/tmp on the host" "$(stat -c %d:%i "$TMP_FOLDER")" "$(inside stat -c %d:%i /tmp)"
# Made by ExecStartPre, in an earlier process than the worker.
expect "the display folder" "$(inside stat -c %a /tmp/.X11-unix)" 1777
expect "/run/browserfleet" "$(stat -c '%U %a' /run/browserfleet)" "root 700"
if runuser -u nobody -- ls "$TMP_FOLDER" >/dev/null 2>&1; then
    fail "another user can read the worker's /tmp"
fi

# The secrets folder, as the worker's own user in the worker's own view of the files.
as_worker() { inside setpriv --reuid=browserfleet --regid=browserfleet --clear-groups "$@"; }
tr '\0' '\n' <"/proc/$(property MainPID)/environ" >"$WORK/environ"
grep -qxF "BROWSERFLEET_SECRETS_DIR=$SECRETS" "$WORK/environ" ||
    fail "the worker was not given the secrets folder"
expect "secrets folder" "$(stat -c '%U %G %a' "$SECRETS")" "root browserfleet 2750"
expect "secret file" "$(stat -c '%U %G %a' "$SECRETS/check")" "root browserfleet 640"
expect "the secret, as the worker" "$(as_worker cat "$SECRETS/check")" not-a-real-secret
if as_worker test -w "$SECRETS/check" || inside test -w "$SECRETS"; then
    fail "the service can change its secrets"
fi
if runuser -u nobody -- cat "$SECRETS/check" >/dev/null 2>&1; then
    fail "another user can read a secret"
fi
# Replaced as the guide says, while the worker runs: the new file takes the folder's group.
(umask 027 && printf 'another-made-up-value' >"$SECRETS/.new")
mv "$SECRETS/.new" "$SECRETS/check"
expect "the replaced secret" "$(as_worker cat "$SECRETS/check")" another-made-up-value

expect TasksMax "$(property TasksMax)" 512
expect MemoryMax "$(property MemoryMax)" 2147483648
expect MemorySwapMax "$(property MemorySwapMax)" 0
expect CPUQuotaPerSecUSec "$(property CPUQuotaPerSecUSec)" 2s
expect OOMPolicy "$(property OOMPolicy)" continue
group="/sys/fs/cgroup$(property ControlGroup)"
expect pids.max "$(cat "$group/pids.max")" 512
expect memory.max "$(cat "$group/memory.max")" 2147483648
expect cpu.max "$(cat "$group/cpu.max")" "200000 100000"

expect "credential file" "$(stat -c '%U %a' "$CONFIG")" "root 600"
for user in nobody browserfleet; do
    if runuser -u "$user" -- cat "$CONFIG" >/dev/null 2>&1; then
        fail "$user can read $CONFIG"
    fi
done
if runuser -u nobody -- cat "/run/credentials/$SERVICE/worker.json" >/dev/null 2>&1; then
    fail "nobody can read the service's credential"
fi
if runuser -u nobody -- ls "$PREFIX/browsers" >/dev/null 2>&1; then
    fail "nobody can use the browser folder"
fi
if runuser -u browserfleet -- test -w "$PREFIX/current/workers/agent"; then
    fail "the worker can change its own code"
fi
journalctl --sync
journalctl -u "$SERVICE" --no-pager >"$WORK/journal" || fail "cannot read the journal"
if grep -qF "$CREDENTIAL" "$WORK/journal"; then
    fail "the credential is in the journal"
fi

before="$(property MainPID)"
from="$(cursor)"
install -o browserfleet -m 600 /dev/null "$TMP_FOLDER/left-by-a-killed-worker"
kill -9 "$before"
# One systemctl call, so that the state and the process id come from the same moment.
# Two calls could read "active" just before systemd noticed the kill and then read
# MainPID 0, which is not the old id: the check then looked for the log lines of
# process 0 for 60 seconds, though the new worker's lines were in the journal. The
# id must also be a real one. `after` is set here, from that same reading.
after=0
restarted() {
    local snapshot state pid
    snapshot="$(systemctl show -p ActiveState -p MainPID "$SERVICE")" || return 1
    state="$(sed -n 's/^ActiveState=//p' <<<"$snapshot")"
    pid="$(sed -n 's/^MainPID=//p' <<<"$snapshot")"
    [ "$state" = active ] && [ -n "$pid" ] && [ "$pid" != 0 ] && [ "$pid" != "$before" ] ||
        return 1
    after="$pid"
}
# systemd waits RestartSec (10 s), and the start may then take TimeoutStartSec (120 s).
wait_for 140 "the restart after a kill" restarted

# "active" comes before the worker handles SIGTERM; its own log line comes after. By
# process id, since the killed one may have logged the same after the cursor.
connecting() {
    journalctl --sync
    journalctl _SYSTEMD_UNIT="$SERVICE" _PID="$after" --after-cursor="$from" -o cat \
        --no-pager >"$WORK/journal" || fail "cannot read the journal"
    grep -q reconnecting "$WORK/journal"
}
echo "waiting for the log lines of process $after" >&2
wait_for 60 "the restarted worker trying to connect" connecting
[ ! -e "$TMP_FOLDER/left-by-a-killed-worker" ] ||
    fail "a killed worker's file is still in /tmp after the restart"
touch "$TMP_FOLDER/left-by-a-stopped-worker"
systemctl stop "$SERVICE"
expect "stop: ExecMainStatus" "$(property ExecMainStatus)" 0
expect "stop: Result" "$(property Result)" success
wait_for 20 "the stopped service's /tmp being unmounted" not_mounted "$TMP_FOLDER"
[ ! -e "$TMP_FOLDER/left-by-a-stopped-worker" ] || fail "/tmp was not emptied by the stop"
systemctl start "$SERVICE"

echo "== update"
changed_source "$WORK/update" __init__.py "# a later release"
bash "$WORK/update/workers/linux/install.sh"
private_file_in_effect
SECOND="$(readlink "$PREFIX/current")"
[ "$SECOND" != "$FIRST" ] || fail "the update did not change the release"
expect previous "$(readlink "$PREFIX/previous")" "$FIRST"

echo "== a drop-in that clears the lists is refused, and the running worker left alone"
pid="$(property MainPID)"
# By its name it comes after private-networks.conf.
printf '[Service]\nIPAddressDeny=\n' >"$DROP_IN/zz.conf"
refused "$ROOT" "FAILED: 10.0.0.0/8, which private-networks.conf denies, is not"
cat "$LOG"
grep -qF "FAILED: private network 10.0.0.0/8 " "$LOG" ||
    fail "the check unit did not have the service's cleared list"
rm -f "$DROP_IN/zz.conf"
systemctl daemon-reload
private_file_in_effect
expect current "$(readlink "$PREFIX/current")" "$SECOND"
expect "the running worker" "$(property MainPID)" "$pid"
runs_release "$SECOND"

echo "== a release that fails its check is not switched to"
# A module that only running the worker imports, not opening a browser.
changed_source "$WORK/broken" client.py 'raise ImportError("broken on purpose")'
if bash "$WORK/broken/workers/linux/install.sh" >"$LOG" 2>&1; then
    cat "$LOG"
    fail "a broken release was installed"
fi
grep -q "broken on purpose" "$LOG" || { cat "$LOG"; fail "it failed for another reason"; }
if grep -q "^installed:" "$LOG"; then fail "it says installed"; fi
expect current "$(readlink "$PREFIX/current")" "$SECOND"
state_is active || fail "the running worker was disturbed"

for broken in slow dies; do
    echo "== a release that does not stay running is switched back ($broken)"
    refused "$WORK/$broken" "is running again"
    expect current "$(readlink "$PREFIX/current")" "$SECOND"
    expect previous "$(readlink "$PREFIX/previous")" "$FIRST"
    runs_release "$SECOND"
done

echo "== rollback"
bash "$ROOT/workers/linux/install.sh" --rollback
private_file_in_effect
expect current "$(readlink "$PREFIX/current")" "$FIRST"
runs_release "$FIRST"

echo "== a disabled service stays disabled and stopped through update and rollback"
systemctl disable --now "$SERVICE"
left_alone() { # <install.sh arguments...>
    bash "$@" >"$LOG" 2>&1 || { cat "$LOG"; fail "it failed"; }
    grep -q "left stopped" "$LOG" || { cat "$LOG"; fail "it did not say it left it stopped"; }
    expect enabled "$(systemctl is-enabled "$SERVICE" || true)" disabled
    expect ActiveState "$(property ActiveState)" inactive
}
left_alone "$WORK/update/workers/linux/install.sh"
expect current "$(readlink "$PREFIX/current")" "$SECOND"
left_alone "$ROOT/workers/linux/install.sh" --rollback
expect current "$(readlink "$PREFIX/current")" "$FIRST"
systemctl enable --now "$SERVICE"
runs_release "$FIRST"

echo "== a release from before the fixed /tmp leaves no mount unit, either way round"
changed_source "$WORK/plain" __init__.py "# from before the fixed /tmp"
rm "$WORK/plain/workers/linux/$MOUNT"
sed -i '/^    workers\/linux\/run-browserfleet-tmp\.mount$/d' \
    "$WORK/plain/workers/linux/install.sh"
sed -i -e '/^RequiresMountsFor=/d' -e '/^BindPaths=/d' \
    "$WORK/plain/workers/linux/browserfleet-worker.service"
no_mount_unit() {
    state_is active || fail "no worker is running"
    [ ! -e "$MOUNT_UNIT" ] || fail "the mount unit is still there"
    not_mounted "$TMP_FOLDER" || fail "$TMP_FOLDER is still mounted"
}
with_mount_unit() {
    runs_release "$FIRST"
    [ -e "$MOUNT_UNIT" ] || fail "the mount unit is not back"
    mountpoint -q "$TMP_FOLDER" || fail "$TMP_FOLDER is not mounted"
}
bash "$WORK/plain/workers/linux/install.sh"
no_mount_unit
bash "$ROOT/workers/linux/install.sh" --rollback
with_mount_unit
bash "$ROOT/workers/linux/install.sh" --rollback
no_mount_unit
no_check_mount
bash "$ROOT/workers/linux/install.sh" --rollback
with_mount_unit

uninstalled() {
    bash "$ROOT/workers/linux/install.sh" --uninstall
    [ ! -e "$PREFIX" ] || fail "$PREFIX is still there"
    [ ! -e "$PROFILE" ] || fail "the profile is still there"
    [ ! -e "/etc/systemd/system/$SERVICE" ] || fail "the unit is still there"
    [ ! -e "$MOUNT_UNIT" ] || fail "the mount unit is still there"
    not_mounted "$TMP_FOLDER" || fail "$TMP_FOLDER is still mounted"
    no_check_mount
    if id browserfleet >/dev/null 2>&1; then fail "the user is still there"; fi
    [ -f "$CONFIG" ] || fail "the credential was removed"
    expect "the kept secret" "$(stat -c '%G' "$SECRETS/check")" root
}
echo "== uninstall"
# Only so that the next install need not download them again.
cp -a "$PREFIX/browsers" "$WORK/browsers"
uninstalled
private_file_kept

echo "== installed again, with a drop-in left that opens a metadata address: refused"
install -d -m 755 "$PREFIX"
mv "$WORK/browsers" "$PREFIX/browsers"
printf '[Service]\nIPAddressAllow=100.64.0.0/10\n' >"$DROP_IN/override.conf"
refused "$ROOT" "FAILED: IPAddressAllow= opens the cloud metadata address 100.100.100.200"
cat "$LOG"
[ ! -e "$PREFIX/current" ] || fail "the refused release is the current one"
[ ! -e "/etc/systemd/system/$SERVICE" ] || fail "the refused release's unit is installed"
[ ! -e "$MOUNT_UNIT" ] || fail "the refused release's mount unit is installed"
no_check_mount
state_is inactive || fail "the service was started"
no_processes || fail "a process of the worker is running"
private_file_kept
uninstalled
rm -rf "$DROP_IN"

echo "ok: the native worker passed"
