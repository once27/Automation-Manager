#!/usr/bin/env bash
# Install, update, roll back or remove a BrowserFleet worker on Ubuntu 24.04
# (x86_64), without a container. Run as root from a checkout of the wanted commit:
#
#   sudo env "PATH=$PATH" bash workers/linux/install.sh              install or update
#   sudo bash workers/linux/install.sh --check                       check the current release
#   sudo bash workers/linux/install.sh --rollback                    back to the release before
#   sudo bash workers/linux/install.sh --uninstall                   remove; keeps /etc/browserfleet
#
# A new release is built beside the running one and checked inside a unit with the
# service's hardening. Only then does /opt/browserfleet/current point at it. If it
# then does not stay running, the release before is put back. A service the operator
# has disabled stays disabled: only a first install enables it. If it is stopped it
# is left stopped; if it is running or starting it is restarted and watched.

set -euo pipefail
umask 022
# This runs as root: only uv is taken from the caller's PATH, everything else from
# the system's. "command" is a builtin, so nothing on the caller's PATH runs here.
CALLER_PATH="$PATH"
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
UV="$(PATH="$CALLER_PATH" command -v uv || true)"
case "$UV" in
    "" | /*) ;;
    *) UV="$PWD/$UV" ;;
esac
export DEBIAN_FRONTEND=noninteractive

UV_VERSION=0.13.7
PREFIX=/opt/browserfleet
CONFIG=/etc/browserfleet/worker.json
# The unit names it too.
SECRETS=/etc/browserfleet/secrets
SERVICE=browserfleet-worker.service
UNIT=/etc/systemd/system/$SERVICE
# The operator's own copy of private-networks.conf, if there is one. Only ever read.
PRIVATE_NETWORKS=$UNIT.d/private-networks.conf
CHECK_UNIT=browserfleet-check.service
CHECK_FILE=/run/systemd/system/$CHECK_UNIT
CHECK_DROP_INS=$CHECK_FILE.d
# The service's /tmp, and the one the check unit has in its place.
MOUNT=run-browserfleet-tmp.mount
TMP_FOLDER=/run/browserfleet/tmp
CHECK_MOUNT=run-browserfleet-check.mount
CHECK_TMP_FOLDER=/run/browserfleet/check
PROFILE=/etc/apparmor.d/browserfleet-chromium
SERVICE_USER=browserfleet
# After the worker has said it started, how long it must go on running. A startup
# that fails, however late, is reported by "systemctl restart" itself (Type=notify).
SETTLE_SECONDS=20
SOURCE="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# All that a release holds: what the worker image is built from (.dockerignore),
# and the check and the unit. Never the whole checkout, which can hold .env.
FILES=(
    pyproject.toml
    uv.lock
    apps/api/pyproject.toml
    workers/agent/pyproject.toml
    packages/sdk-python/pyproject.toml
    workers/agent/browserfleet_worker
    workers/linux/check.py
    workers/linux/browserfleet-worker.service
    workers/linux/private-networks.conf
    workers/linux/run-browserfleet-tmp.mount
)
LISTENER=""
PORT_FILE=""
# What a failed check says it left alone.
UNCHANGED="The current release is unchanged."
PROFILE_NOTE=""

fail() {
    echo "ERROR: $*" >&2
    exit 1
}

cleanup() {
    if [ -n "$LISTENER" ]; then
        kill "$LISTENER" 2>/dev/null || true
    fi
    if [ -n "$PORT_FILE" ]; then
        rm -f "$PORT_FILE"
    fi
    if [ -e "$CHECK_FILE" ] || [ -e "$CHECK_DROP_INS" ] ||
        [ -e "${CHECK_FILE%/*}/$CHECK_MOUNT" ]; then
        remove_check_mount
        rm -rf "$CHECK_FILE" "$CHECK_DROP_INS"
        systemctl daemon-reload || true
    fi
}

# Unmount and remove the check unit's /tmp, if it has one.
remove_check_mount() {
    local file="${CHECK_FILE%/*}/$CHECK_MOUNT"
    [ -e "$file" ] || return 0
    systemctl stop "$CHECK_MOUNT" || true
    rm -f "$file"
}

require_platform() {
    [ "$(uname -m)" = x86_64 ] || fail "only x86_64 is supported"
    # shellcheck disable=SC1091
    . /etc/os-release
    [ "${ID:-}-${VERSION_ID:-}" = ubuntu-24.04 ] || fail "only Ubuntu 24.04 is supported"
    [ -x "$UV" ] ||
        fail "uv $UV_VERSION is not on PATH (sudo resets PATH: sudo env \"PATH=\$PATH\" ...)"
    local found
    found="$("$UV" --version | awk '{print $2}')"
    [ "$found" = "$UV_VERSION" ] || fail "uv $UV_VERSION is needed, found $found"
}

# Reads two fields and never prints the file, which holds the credential.
check_config() {
    [ -f "$CONFIG" ] || return 0
    chown root:root "$CONFIG"
    chmod 600 "$CONFIG"
    /usr/bin/python3 -I -c '
import json, sys
try:
    config = json.load(open(sys.argv[1], encoding="utf-8"))
    environment = config["environment"]
    browsers = config["capabilities"]["browsers"]
except Exception:
    sys.exit(
        "ERROR: cannot read \"environment\" and \"capabilities.browsers\" from "
        + sys.argv[1]
    )
if environment != "linux_headed":
    sys.exit("ERROR: \"environment\" in " + sys.argv[1] + " must be linux_headed")
if browsers != ["chromium"]:
    sys.exit(
        "ERROR: \"capabilities.browsers\" in " + sys.argv[1]
        + " must be [\"chromium\"]: only Chromium is installed"
    )
' "$CONFIG"
}

# The folder of the secrets that jobs name (job_secrets.py): root changes it, the
# service reads it through its group. Inside the unit /etc is read-only, and the worker
# leaves the modes on a read-only mount out of its own checks, so they are set here.
# The setgid bit gives a new file the group. A link or a mount is the operator's.
prepare_secrets() {
    # Without the group there is nothing to give it to: only a test gets here so.
    getent group "$SERVICE_USER" >/dev/null 2>&1 || return 0
    if [ -L "$SECRETS" ] || mountpoint -q "$SECRETS"; then
        echo "note: $SECRETS is a link or a mount: its owners and modes are left as they are"
        return 0
    fi
    mkdir -p "$SECRETS"
    chmod a+x "${SECRETS%/*}"
    [ -e "$SECRETS/secrets.json" ] || [ -L "$SECRETS/secrets.json" ] ||
        printf '{"version": 1, "secrets": {}}\n' >"$SECRETS/secrets.json"
    chown "root:$SERVICE_USER" "$SECRETS"
    chmod 2750 "$SECRETS"
    find "$SECRETS" -maxdepth 1 -type f \
        -exec chown "root:$SERVICE_USER" {} + -exec chmod 640 {} +
}

# Run check.py from a release in a one-off unit: the service file's hardening, with
# no credential and no restart. Prints what it wrote; fails if it failed.
run_check() {
    local release=$1 status=0 cursor mount="$1/workers/linux/$MOUNT"
    shift
    sed -e '/^\[Install\]/,$d' \
        -e '/^\(Type\|TimeoutStartSec\|ExecStart\|LoadCredential\|Restart\|RestartSec\|WorkingDirectory\|StartLimit[A-Za-z]*\)=/d' \
        -e "s,$TMP_FOLDER,$CHECK_TMP_FOLDER,g" \
        "$release/workers/linux/browserfleet-worker.service" \
        >"$CHECK_FILE" || return 1
    # A /tmp of its own, made as the service's is: the worker's, which may be running,
    # is not touched.
    if [ -e "$mount" ]; then
        sed "s,$TMP_FOLDER,$CHECK_TMP_FOLDER,g" "$mount" \
            >"${CHECK_FILE%/*}/$CHECK_MOUNT" || return 1
    fi
    cat >>"$CHECK_FILE" <<EOF || return 1
Type=oneshot
WorkingDirectory=$release/workers/agent
Environment=PYTHONPATH=$release/workers/agent
TimeoutStartSec=180
ExecStart=$release/.venv/bin/python $release/workers/linux/check.py $*
EOF
    systemctl daemon-reload || return 1
    # -n 1, so that there is an entry to take the cursor from.
    cursor="$(journalctl -n 1 --show-cursor | sed -n 's/^-- cursor: //p')"
    if [ -z "$cursor" ]; then
        echo "ERROR: cannot read the journal's position" >&2
        return 1
    fi
    systemctl start "$CHECK_UNIT" || status=$?
    journalctl --sync || true
    journalctl -u "$CHECK_UNIT" --after-cursor="$cursor" -o cat --no-pager || true
    systemctl reset-failed "$CHECK_UNIT" 2>/dev/null || true
    remove_check_mount
    rm -f "$CHECK_FILE"
    systemctl daemon-reload || true
    return "$status"
}

# systemd only logs it when the kernel refuses IPAddressDeny, and starts the
# service anyway. So try it: listen on this machine's loopback, and connect from
# inside the unit. It also tries to send to the cloud metadata addresses.
check_blocked() {
    local release=$1 port status=0
    PORT_FILE="$(mktemp)"
    /usr/bin/python3 -I -c '
import socket, sys, time
v4 = socket.socket()
v4.bind(("127.0.0.1", 0))
v4.listen(64)
port = v4.getsockname()[1]
try:
    v6 = socket.socket(socket.AF_INET6)
    v6.bind(("::1", port))
    v6.listen(64)
except OSError:
    pass
with open(sys.argv[1], "w") as file:
    file.write(str(port))
time.sleep(600)
' "$PORT_FILE" 9>&- & # without the lock, or a killed install would keep it
    LISTENER=$!
    for _ in $(seq 50); do
        [ -s "$PORT_FILE" ] && break
        sleep 0.1
    done
    port="$(cat "$PORT_FILE")"
    # Or "blocked" would mean nothing.
    /usr/bin/python3 -I -c '
import socket, sys
socket.create_connection(("127.0.0.1", int(sys.argv[1])), 3).close()
' "$port" || fail "the test listener on 127.0.0.1 cannot be reached"
    run_check "$release" --blocked "$port" || status=$?
    kill "$LISTENER" 2>/dev/null || true
    LISTENER=""
    rm -f "$PORT_FILE"
    PORT_FILE=""
    return "$status"
}

# Print the address lists that the service would have with this release's unit and the
# drop-ins that are there now. systemd is asked about a copy of them all under the check
# unit's name, which is never started: before a first install the service does not exist,
# and later it has the old release's unit.
effective_lists() {
    local release=$1 folders folder drop_in deny allow
    rm -rf "$CHECK_DROP_INS"
    install -d -m 755 "$CHECK_DROP_INS" || return 1
    # Of two drop-ins with one name systemd takes the one in the first of these folders.
    folders="$(systemctl show -p UnitPath --value)" || return 1
    [ -n "$folders" ] || return 1
    for folder in $folders; do
        for drop_in in "$folder/$SERVICE.d"/*.conf; do
            if [ -e "$drop_in" ] && [ ! -d "$drop_in" ] &&
                [ ! -e "$CHECK_DROP_INS/${drop_in##*/}" ]; then
                # Root only, as it may hold a secret. A link to /dev/null gives an empty
                # file: it stands for "none of that name".
                install -m 600 "$drop_in" "$CHECK_DROP_INS/${drop_in##*/}" || return 1
            fi
        done
    done
    install -m 644 "$release/workers/linux/browserfleet-worker.service" "$CHECK_FILE" || return 1
    systemctl daemon-reload || return 1
    deny="$(systemctl show -p IPAddressDeny --value "$CHECK_UNIT")" || return 1
    allow="$(systemctl show -p IPAddressAllow --value "$CHECK_UNIT")" || return 1
    rm -rf "$CHECK_FILE" "$CHECK_DROP_INS"
    # The empty lines clear what the unit itself has.
    printf '[Service]\nIPAddressDeny=\nIPAddressDeny=%s\nIPAddressAllow=\nIPAddressAllow=%s\n' \
        "$deny" "$allow"
}

# See that no drop-in undoes the unit's block or that of private-networks.conf, the
# operator's optional file. If that file is there, also try it: from inside the check
# unit, with the lists that the service would have.
check_private_networks() {
    local release=$1 status=0 effective hint=""
    local file="$CHECK_DROP_INS/private-networks.conf" lists="$CHECK_DROP_INS/zz-lists.conf"
    if [ ! -e "$PRIVATE_NETWORKS" ]; then
        # A release from before this file does not have it.
        if [ -e "$release/workers/linux/private-networks.conf" ]; then
            hint=". To block them, see $release/workers/linux/private-networks.conf"
        fi
        echo "private networks: NOT blocked, so job pages can open addresses there$hint"
    fi
    # The check.py of a release from before this file does not know the options.
    if [ ! -e "$release/workers/linux/private-networks.conf" ]; then
        if [ -e "$PRIVATE_NETWORKS" ]; then
            echo "WARNING: this release is too old to try $PRIVATE_NETWORKS. systemd" \
                "applies the file to it all the same."
        fi
        return 0
    fi
    if ! effective="$(effective_lists "$release")"; then
        echo "FAILED: cannot read the service's address lists from systemd"
        return 1
    fi
    # As a drop-in of the check unit, after the operator's file by its name.
    install -d -m 755 "$CHECK_DROP_INS" || return 1
    printf '%s\n' "$effective" >"$lists" || return 1
    local check=("$release/.venv/bin/python" -B "$release/workers/linux/check.py")
    local denying=() needs=("$file" "$lists")
    if [ -e "$PRIVATE_NETWORKS" ]; then
        install -m 644 "$PRIVATE_NETWORKS" "$file" || return 1
        denying=("$file")
    fi
    PYTHONPATH="$release/workers/agent" "${check[@]}" --lists "$lists" "${denying[@]}" ||
        status=1
    if [ -e "$PRIVATE_NETWORKS" ]; then
        run_check "$release" --private "$file" "$lists" || status=1
        # As root, for worker.json.
        [ ! -f "$CONFIG" ] || needs+=("$CONFIG")
        PYTHONPATH="$release/workers/agent" "${check[@]}" --cut-off "${needs[@]}" || status=1
    fi
    rm -rf "$CHECK_DROP_INS"
    systemctl daemon-reload || true
    return "$status"
}

verify_release() {
    local release=$1
    rm -rf "$CHECK_DROP_INS" # left by a killed run, it would change every check
    # As root: the check unit has no credential, so it cannot read the file.
    if [ -f "$CONFIG" ]; then
        PYTHONPATH="$release/workers/agent" "$release/.venv/bin/python" -B \
            "$release/workers/linux/check.py" --config "$CONFIG" ||
            fail "this release cannot start with $CONFIG. $UNCHANGED"
    fi
    run_check "$release" || fail "the browser or secrets folder check failed. If it says" \
        "\"Chromium sandboxing failed\", the AppArmor profile $PROFILE is not in" \
        "effect: sudo apparmor_parser -r $PROFILE. $UNCHANGED"
    check_blocked "$release" || fail "systemd does not keep this service off the" \
        "machine's own loopback or off cloud metadata addresses (IPAddressDeny is not" \
        "fully enforced here), so job pages could reach them. $UNCHANGED"
    check_private_networks "$release" || fail "a drop-in of $SERVICE" \
        "opens a cloud metadata address or removes a block, or private networks are not" \
        "blocked as $PRIVATE_NETWORKS says: see the lines above. $UNCHANGED"
    if grep -Eq '^nameserver[[:space:]]+(127\.|::1)' /etc/resolv.conf &&
        ! grep -Eq '^nameserver[[:space:]]+127\.0\.0\.53([[:space:]]|$)' /etc/resolv.conf; then
        echo "WARNING: /etc/resolv.conf uses a local resolver other than 127.0.0.53," \
            "which the service cannot reach: add it with IPAddressAllow= in a drop-in."
    fi
}

# Point $PREFIX/<name> at a release, in one step.
point() {
    ln -sfn "$2" "$PREFIX/$1.new"
    mv -T "$PREFIX/$1.new" "$PREFIX/$1"
}

# Also the mount unit of the service's /tmp, or removes it for a release that has none.
install_unit() {
    local file="$1/workers/linux/$MOUNT" installed="${UNIT%/*}/$MOUNT"
    # Stopped, it is mounted afresh with the new settings. That stops the service too,
    # which the caller restarts.
    if [ -e "$installed" ] && ! cmp -s "$file" "$installed"; then
        systemctl stop "$MOUNT" || true
    fi
    if [ -e "$file" ]; then
        install -m 644 "$file" "$installed"
    else
        rm -f "$installed"
    fi
    install -m 644 "$1/workers/linux/browserfleet-worker.service" "$UNIT"
    systemctl daemon-reload
}

# Remove every release but the current one and the one before it.
prune() {
    local keep_current keep_previous folder
    keep_current="$(readlink -f "$PREFIX/current")"
    keep_previous="$(readlink -f "$PREFIX/previous" 2>/dev/null || true)"
    for folder in "$PREFIX"/releases/*; do
        if [ "$folder" != "$keep_current" ] && [ "$folder" != "$keep_previous" ]; then
            rm -rf "$folder"
        fi
    done
}

# A release that has once stayed running holds the file .proven.
proven() { [ -n "$1" ] && [ -e "$PREFIX/$1/.proven" ]; }

property() { systemctl show -p "$1" --value "$SERVICE"; }

# The release the worker runs from now counts too, if it has run long enough: it may
# have been installed while the service was off, and started by hand later.
mark_running_release() {
    local folder since uptime
    [ "$(property ActiveState)" = active ] || return 0
    folder="$(readlink -f "/proc/$(property MainPID)/cwd" 2>/dev/null || true)"
    case "$folder" in
        "$(readlink -f "$PREFIX")"/releases/*/workers/agent) ;;
        *) return 0 ;;
    esac
    since="$(property ActiveEnterTimestampMonotonic)"
    uptime="$(awk '{print int($1)}' /proc/uptime)"
    if [ $((uptime - ${since:-0} / 1000000)) -ge "$SETTLE_SECONDS" ]; then
        touch "${folder%/workers/agent}/.proven"
    fi
}

# True if the service starts and goes on running as the same process.
stays_running() {
    local pid
    systemctl reset-failed "$SERVICE" 2>/dev/null || true
    # Returns once the worker says it has started, after its startup check.
    systemctl restart "$SERVICE" || return 1
    pid="$(property MainPID)"
    for _ in $(seq "$SETTLE_SECONDS"); do
        sleep 1
        [ "$(property ActiveState)" = active ] || return 1
        [ "$(property MainPID)" = "$pid" ] || return 1
    done
}

# Make <releases/name> current and see that it stays running; if it does not, put the
# last good release back. <first> is true on a first install. A service the operator
# has disabled is not enabled, and is not started if it is stopped.
switch_to() {
    local new=$1 first=$2 old previous back="" run=true
    # A mask is a link to /dev/null where the unit goes, and installing would replace it.
    [ "$(readlink "$UNIT" || true)" != /dev/null ] ||
        fail "$SERVICE is masked, so no release was switched to." \
            "To go on: sudo systemctl unmask $SERVICE, then run this again.$PROFILE_NOTE"
    mark_running_release
    old="$(readlink "$PREFIX/current" || true)"
    previous="$(readlink "$PREFIX/previous" || true)"
    if [ "$first" != true ] && ! systemctl is-enabled --quiet "$SERVICE" &&
        ! systemctl is-active --quiet "$SERVICE" &&
        # A crash loop or a startup check: not "active", but systemd goes on with it.
        [ "$(property ActiveState)" != activating ]; then
        run=false
    fi

    # Where to go back to. Not to a release that never stayed up, if the one before
    # it did.
    if [ "$new" != "$old" ]; then
        back="$old"
        if [ -n "$old" ] && ! proven "$old" && proven "$previous" && [ "$previous" != "$new" ]; then
            back="$previous"
        fi
        # "previous" likewise stays on the good one, which prune then keeps.
        if [ -n "$old" ] &&
            { proven "$old" || [ "$previous" = "$new" ] || ! proven "$previous"; }; then
            point previous "$old"
        fi
    elif ! proven "$new" && proven "$previous"; then
        back="$previous" # an earlier run was interrupted
    fi
    point current "$new"
    install_unit "$PREFIX/$new"

    if [ ! -f "$CONFIG" ]; then
        echo "Not started: there is no $CONFIG. Put the provisioned worker.json there" \
            "(root only, mode 600), then: sudo systemctl enable --now $SERVICE"
        return 0
    fi
    if [ "$run" = false ]; then
        echo "The service is not enabled, so it is left stopped and ${new#releases/} has not" \
            "been run. To start it: sudo systemctl enable --now $SERVICE"
        return 0
    fi
    if [ "$first" = true ]; then
        systemctl enable "$SERVICE"
    fi
    if stays_running; then
        touch "$PREFIX/$new/.proven"
        prune
        return 0
    fi

    journalctl -u "$SERVICE" -n 30 --no-pager || true
    local what="release ${new#releases/} did not stay running (see: journalctl -u $SERVICE)"
    if [ -z "$back" ]; then
        if [ "$new" = "$old" ]; then
            fail "$what. It was the current release already, so nothing was switched." \
                "To go back to the one before: install.sh --rollback"
        fi
        fail "$what. There is no earlier release to go back to; systemd tries this one" \
            "again, at most 5 times in 5 minutes."
    fi
    echo "Going back to release ${back#releases/}." >&2
    systemctl stop "$SERVICE" || true # or systemd goes on restarting the failed one
    point current "$back"
    if [ -n "$previous" ] && [ "$previous" != "$back" ]; then
        point previous "$previous"
    else
        rm -f "$PREFIX/previous"
    fi
    install_unit "$PREFIX/$back"
    if stays_running; then
        touch "$PREFIX/$back/.proven"
        fail "$what. Went back: release ${back#releases/} is running again.$PROFILE_NOTE"
    fi
    fail "$what. Went back to release ${back#releases/}, but release ${back#releases/}" \
        "did not stay running either: no worker is running.$PROFILE_NOTE"
}

do_install() {
    require_platform
    check_config
    local first=true
    [ ! -e "$PREFIX/current" ] || first=false
    apt-get update
    # Playwright's own Node needs it, and plain Ubuntu lacks it.
    apt-get install -y --no-install-recommends libatomic1
    if ! id -u "$SERVICE_USER" >/dev/null 2>&1; then
        useradd --system --user-group --no-create-home --home-dir /nonexistent \
            --shell /usr/sbin/nologin "$SERVICE_USER"
    fi
    prepare_secrets

    local staging="$PREFIX/releases/.staging" path version release
    install -d -m 755 "$PREFIX" "$PREFIX/releases"
    rm -rf "$staging"
    install -d -m 755 "$staging"
    for path in "${FILES[@]}"; do
        tar -C "$SOURCE" --exclude=__pycache__ -cf - "$path" |
            tar -C "$staging" --no-same-owner -xf -
    done
    chmod -R u=rwX,go=rX "$staging"
    # Named for what is in it: the same files give the same release.
    version="$(cd "$staging" && find . -type f -print0 | LC_ALL=C sort -z |
        xargs -0 sha256sum | sha256sum | cut -c1-12)"
    release="$PREFIX/releases/$version"
    if [ -e "$release/.complete" ]; then
        rm -rf "$staging"
    else
        rm -rf "$release"
        mv -T "$staging" "$release"
        # Built where it stays: a moved environment does not work.
        UV_PROJECT_ENVIRONMENT="$release/.venv" UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy \
            "$UV" sync --directory "$release" --locked --no-dev \
            --package browserfleet-worker --no-install-project --python /usr/bin/python3
        chmod -R u=rwX,go=rX "$release"
    fi

    export PLAYWRIGHT_BROWSERS_PATH="$PREFIX/browsers"
    "$release/.venv/bin/playwright" install-deps chromium
    "$release/.venv/bin/playwright" install chromium
    # Closed to other users, who could otherwise borrow the AppArmor exception.
    chown -R "root:$SERVICE_USER" "$PREFIX/browsers"
    chmod -R u=rwX,g=rX,o= "$PREFIX/browsers"
    touch "$release/.complete"

    install -m 644 "$SOURCE/workers/linux/apparmor-profile" "$PROFILE"
    apparmor_parser -r "$PROFILE"
    UNCHANGED="The current release is unchanged, but the AppArmor profile $PROFILE"
    UNCHANGED="$UNCHANGED has already been replaced with this checkout's."
    PROFILE_NOTE=" The AppArmor profile stays this checkout's."

    verify_release "$release"

    switch_to "releases/$version" "$first"
    echo "installed: release $version"
}

do_check() {
    [ -e "$PREFIX/current" ] || fail "nothing is installed"
    check_config
    prepare_secrets
    verify_release "$(readlink -f "$PREFIX/current")"
}

do_rollback() {
    local previous release
    [ -e "$PREFIX/previous" ] || fail "there is no earlier release to go back to"
    check_config
    previous="$(readlink "$PREFIX/previous")"
    release="$PREFIX/$previous"
    [ -e "$release/.complete" ] || fail "$release is incomplete"
    prepare_secrets
    verify_release "$release"
    switch_to "$previous" false
    echo "rolled back to $previous"
}

do_uninstall() {
    systemctl disable --now "$SERVICE" 2>/dev/null || true
    systemctl stop "$MOUNT" 2>/dev/null || true
    rm -f "$UNIT" "${UNIT%/*}/$MOUNT"
    systemctl daemon-reload
    systemctl reset-failed "$SERVICE" 2>/dev/null || true
    if [ -f "$PROFILE" ]; then
        apparmor_parser -R "$PROFILE" || true
        rm -f "$PROFILE"
    fi
    rm -rf "$PREFIX"
    # Or a later group with the same number could read the secrets.
    if [ -d "$SECRETS" ] && [ ! -L "$SECRETS" ] && ! mountpoint -q "$SECRETS"; then
        chgrp -R root "$SECRETS"
    fi
    if id -u "$SERVICE_USER" >/dev/null 2>&1; then
        userdel "$SERVICE_USER"
    fi
    echo "removed. Kept: /etc/browserfleet (it holds the credential and the secrets) and any drop-ins" \
        "in $UNIT.d (and in ${UNIT%/*}/$MOUNT.d)"
}

[ "$#" -le 1 ] || fail "one option at most"
[ "$(id -u)" -eq 0 ] || fail "run as root"
exec 9>/run/browserfleet-install.lock
flock -n 9 || fail "another install.sh is running"
trap cleanup EXIT

case "${1:-}" in
    "") do_install ;;
    --check) do_check ;;
    --rollback) do_rollback ;;
    --uninstall) do_uninstall ;;
    *) fail "unknown option: $1" ;;
esac
