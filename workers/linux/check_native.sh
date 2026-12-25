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
CREDENTIAL=not-a-real-native-check-credential
# The single addresses that the unit denies.
read -ra METADATA < <(sed -n 's/^IPAddressDeny=localhost link-local //p' \
    "$ROOT/workers/linux/browserfleet-worker.service") || true
LOG="$(mktemp)"
WORK="$(mktemp -d)"

fail() {
    echo "FAILED: $*" >&2
    journalctl -u "$SERVICE" -n 60 --no-pager >&2 || true
    exit 1
}

[ "${CI:-}" = true ] || { echo "for CI only" >&2; exit 1; }
[ "$(id -u)" -eq 0 ] || fail "run as root"
if [ -e "$PREFIX" ] || [ -e "$CONFIG" ]; then fail "something is already installed here"; fi

cleanup() {
    rm -rf "$LOG" "$WORK"
    for address in "${METADATA[@]}"; do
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

# The install must fail, for the reason given, without saying it installed.
refused() { # <source folder> <text it must print>
    if bash "$1/workers/linux/install.sh" >"$LOG" 2>&1; then
        cat "$LOG"
        fail "a release that does not stay running was installed"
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
    "ok: 0.0.0.0 is blocked" "installed: release"; do
    grep -qF "$line" "$LOG" || fail "the installer did not say: $line"
done
for address in 169.254.169.254 "${METADATA[@]}"; do
    grep -qxF "ok: $address is blocked" "$LOG" || fail "$address was not shown to be blocked"
done
FIRST="$(readlink "$PREFIX/current")"
expect enabled "$(systemctl is-enabled "$SERVICE")" enabled
runs_release "$FIRST"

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

smoke_drop_in() { # <mode> <hold seconds>
    cat >"$DROP_IN/smoke.conf" <<EOF
[Service]
# smoke.py does not say that it has started.
Type=exec
ExecStart=
ExecStart=$PREFIX/current/.venv/bin/python $SMOKE $1 $ADDRESS $2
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
systemctl stop "$SERVICE"
expect "stop: ExecMainStatus" "$(property ExecMainStatus)" 0
expect "stop: Result" "$(property Result)" success
systemctl start "$SERVICE"

echo "== update"
changed_source "$WORK/update" __init__.py "# a later release"
bash "$WORK/update/workers/linux/install.sh"
SECOND="$(readlink "$PREFIX/current")"
[ "$SECOND" != "$FIRST" ] || fail "the update did not change the release"
expect previous "$(readlink "$PREFIX/previous")" "$FIRST"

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

echo "== uninstall"
rm -rf "$DROP_IN"
bash "$ROOT/workers/linux/install.sh" --uninstall
[ ! -e "$PREFIX" ] || fail "$PREFIX is still there"
[ ! -e "$PROFILE" ] || fail "the profile is still there"
[ ! -e "/etc/systemd/system/$SERVICE" ] || fail "the unit is still there"
if id browserfleet >/dev/null 2>&1; then fail "the user is still there"; fi
[ -f "$CONFIG" ] || fail "the credential was removed"

echo "ok: the native worker passed"
