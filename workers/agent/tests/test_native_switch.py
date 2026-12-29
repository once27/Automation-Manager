"""How ``workers/linux/install.sh`` switches releases, run with a stand-in systemd.

The script's functions are real; ``systemctl`` and ``journalctl`` are not. A release
says how it behaves in a file of its own. On Ubuntu, under the real systemd,
``workers/linux/check_native.sh`` checks the same.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="needs Linux tools")

SCRIPT = Path(__file__).resolve().parents[2] / "linux" / "install.sh"

# Behaviours: "ok"; "start-fails" (restart fails); "dies" (starts, then stops
# running); "restarts" (starts, then is another process).
STUBS = r"""
PREFIX=$T/opt CONFIG=$T/worker.json UNIT=$T/unit SETTLE_SECONDS=4
sleep() { :; }
journalctl() { :; }
running() { basename "$(cat "$T/running")"; }
systemctl() {
    local verb=$1 behaviour
    case "$verb" in
        is-enabled) [ -e "$T/enabled" ] ;;
        is-active) [ -e "$T/running" ] ;;
        enable) touch "$T/enabled" ;;
        daemon-reload | reset-failed) ;;
        stop)
            [ "$2" != "$MOUNT" ] || echo "stop $2" >>"$T/calls"
            rm -f "$T/running" "$T/activating"
            ;;
        restart)
            rm -f "$T/activating"
            readlink -f "$PREFIX/current" >"$T/running"
            echo "restart $(running) unit=$(cat "$UNIT")" >>"$T/calls"
            echo 0 >"$T/polls"
            [ "$(cat "$PREFIX/current/behaviour")" != start-fails ] ||
                { rm "$T/running"; return 1; }
            ;;
        show)
            behaviour=ok
            [ ! -e "$T/running" ] || behaviour="$(cat "$(cat "$T/running")/behaviour")"
            case "$3" in
                ActiveState)
                    echo $(($(cat "$T/polls" 2>/dev/null || echo 0) + 1)) >"$T/polls"
                    # Crash-looping or in its startup check: "is-active" is false.
                    if [ -e "$T/activating" ]; then echo activating
                    elif [ ! -e "$T/running" ]; then echo inactive
                    elif [ "$behaviour" = dies ] && [ "$(cat "$T/polls")" -ge 3 ]; then
                        echo activating
                    else echo active; fi ;;
                MainPID)
                    if [ "$behaviour" = restarts ]; then
                        echo $(($(cat "$T/polls") >= 2 ? 2 : 1))
                    else cat "$T/pid" 2>/dev/null || echo 1; fi ;;
                ActiveEnterTimestampMonotonic) echo 0 ;;
            esac ;;
        *) echo "unexpected: systemctl $*" >&2; return 9 ;;
    esac
}
"""


class Machine:
    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.prefix = folder / "opt"
        (folder / "worker.json").write_text("{}", encoding="utf-8")

    def release(self, name: str, behaviour: str = "ok", proven: bool = False) -> None:
        release = self.prefix / "releases" / name
        linux = release / "workers" / "linux"
        linux.mkdir(parents=True, exist_ok=True)
        (release / "workers" / "agent").mkdir(exist_ok=True)
        (linux / "browserfleet-worker.service").write_text(f"unit-of-{name}")
        (release / "behaviour").write_text(behaviour)
        (release / ".complete").touch()
        if proven:
            (release / ".proven").touch()

    def link(self, name: str, release: str) -> None:
        (self.prefix / name).symlink_to(f"releases/{release}")

    def on(self) -> None:
        (self.folder / "enabled").touch()

    def target(self, name: str) -> str | None:
        link = self.prefix / name
        return Path(os.readlink(link)).name if link.is_symlink() else None

    def releases(self) -> set[str]:
        return {path.name for path in (self.prefix / "releases").iterdir()}

    def proven(self, name: str) -> bool:
        return (self.prefix / "releases" / name / ".proven").exists()

    def calls(self) -> list[str]:
        path = self.folder / "calls"
        return path.read_text().splitlines() if path.exists() else []

    def run(self, command: str) -> subprocess.CompletedProcess[str]:
        functions = SCRIPT.read_text(encoding="utf-8").split('\n[ "$#" -le 1 ]')[0]
        script = f"{functions}\n{STUBS}\n{command}\n"
        bash = shutil.which("bash")
        assert bash
        path = self.folder / "functions.sh"
        path.write_text(script, encoding="utf-8", newline="\n")
        return subprocess.run(
            [bash, str(path)],
            capture_output=True,
            text=True,
            timeout=60,
            env={**os.environ, "T": str(self.folder)},
            check=False,
        )

    def update(
        self, name: str, first: bool = False
    ) -> subprocess.CompletedProcess[str]:
        return self.run(f"switch_to releases/{name} {str(first).lower()}")

    def rollback(self) -> subprocess.CompletedProcess[str]:
        return self.run("verify_release() { :; }\ncheck_config() { :; }\ndo_rollback")


@pytest.fixture
def machine(tmp_path: Path) -> Machine:
    return Machine(tmp_path)


def _updated_from_a_good_release(machine: Machine, behaviour: str) -> None:
    machine.release("zero", proven=True)
    machine.release("good", proven=True)
    machine.release("new", behaviour)
    machine.link("previous", "zero")
    machine.link("current", "good")
    machine.on()


def test_an_update_that_stays_up_is_kept_and_older_releases_removed(
    machine: Machine,
) -> None:
    _updated_from_a_good_release(machine, "ok")

    result = machine.update("new")

    assert result.returncode == 0, result.stderr
    assert (machine.target("current"), machine.target("previous")) == ("new", "good")
    assert machine.releases() == {"new", "good"}
    assert machine.proven("new")


@pytest.mark.parametrize("behaviour", ["start-fails", "dies", "restarts"])
def test_an_update_that_does_not_stay_up_is_switched_back(
    machine: Machine, behaviour: str
) -> None:
    _updated_from_a_good_release(machine, behaviour)

    result = machine.update("new")

    assert result.returncode == 1
    assert "release new did not stay running" in result.stderr
    assert "release good is running again" in result.stderr
    assert (machine.target("current"), machine.target("previous")) == ("good", "zero")
    assert machine.releases() == {"new", "good", "zero"}
    assert not machine.proven("new")
    assert machine.calls()[-1] == "restart good unit=unit-of-good"


def test_both_releases_failing_is_said_once(machine: Machine) -> None:
    _updated_from_a_good_release(machine, "dies")
    machine.release("good", "start-fails", proven=True)

    result = machine.update("new")

    assert result.returncode == 1
    assert "release good did not stay running either" in result.stderr
    assert [call.split()[1] for call in machine.calls()] == ["new", "good"]


def test_a_first_release_that_does_not_stay_up_has_nothing_to_go_back_to(
    machine: Machine,
) -> None:
    machine.release("new", "dies")

    result = machine.update("new", first=True)

    assert result.returncode == 1
    assert "no earlier release to go back to" in result.stderr
    assert machine.target("current") == "new"
    assert (machine.folder / "enabled").exists()


def test_a_first_install_enables_and_starts(machine: Machine) -> None:
    machine.release("new")

    result = machine.update("new", first=True)

    assert result.returncode == 0, result.stderr
    assert (machine.folder / "enabled").exists()
    assert machine.calls() == ["restart new unit=unit-of-new"]


@pytest.mark.parametrize("command", ["update", "rollback"])
def test_a_disabled_service_stays_disabled_and_stopped(
    machine: Machine, command: str
) -> None:
    machine.release("good", proven=True)
    machine.release("new")
    machine.link("previous", "new" if command == "rollback" else "good")
    machine.link("current", "good")

    result = machine.rollback() if command == "rollback" else machine.update("new")

    assert result.returncode == 0, result.stderr
    assert "left stopped" in result.stdout
    assert machine.calls() == []
    assert not (machine.folder / "enabled").exists()
    assert machine.target("current") == "new"
    assert machine.releases() == {"good", "new"}


def test_a_disabled_but_running_service_is_restarted_and_stays_disabled(
    machine: Machine,
) -> None:
    machine.release("good", proven=True)
    machine.release("new")
    machine.link("current", "good")
    (machine.folder / "running").write_text(str(machine.prefix / "releases/good"))

    result = machine.update("new")

    assert result.returncode == 0, result.stderr
    assert machine.calls() == ["restart new unit=unit-of-new"]
    assert not (machine.folder / "enabled").exists()


@pytest.mark.parametrize("behaviour", ["ok", "dies"])
def test_a_disabled_but_activating_service_is_restarted_and_watched(
    machine: Machine, behaviour: str
) -> None:
    """Started by hand, and in a crash loop or still in its startup check."""
    machine.release("good", proven=True)
    machine.release("new", behaviour)
    machine.link("current", "good")
    (machine.folder / "activating").touch()

    result = machine.update("new")

    assert not (machine.folder / "enabled").exists()
    if behaviour == "ok":
        assert result.returncode == 0, result.stderr
        assert machine.calls() == ["restart new unit=unit-of-new"]
        assert machine.proven("new")
    else:
        assert result.returncode == 1, result.stdout
        assert "release good is running again" in result.stderr
        assert [call.split()[1] for call in machine.calls()] == ["new", "good"]
        assert machine.target("current") == "good"


def test_the_last_release_that_stayed_up_outlives_updates_nobody_started(
    machine: Machine,
) -> None:
    machine.release("good", proven=True)
    machine.release("b")
    machine.release("c", "dies")
    machine.link("current", "good")

    assert machine.update("b").returncode == 0  # disabled: never started
    assert machine.update("c").returncode == 0
    assert machine.target("previous") == "good"
    assert "good" in machine.releases()

    machine.on()
    machine.release("d", "dies")
    result = machine.update("d")

    assert result.returncode == 1
    assert machine.target("current") == "good"
    assert machine.target("previous") is None


def test_a_running_release_counts_as_one_that_stayed_up(machine: Machine) -> None:
    """Installed while disabled, then started by hand: it must be what comes back."""
    machine.release("zero", proven=True)
    machine.release("good")
    machine.release("new", "dies")
    machine.link("previous", "zero")
    machine.link("current", "good")
    machine.on()
    (machine.folder / "running").write_text(str(machine.prefix / "releases/good"))
    worker = subprocess.Popen(
        ["sleep", "60"], cwd=machine.prefix / "releases/good/workers/agent"
    )
    (machine.folder / "pid").write_text(str(worker.pid))
    try:
        result = machine.update("new")
    finally:
        worker.kill()
        worker.wait()

    assert result.returncode == 1
    assert machine.proven("good")
    assert (machine.target("current"), machine.target("previous")) == ("good", "zero")


def test_rerunning_after_an_interrupted_update_goes_back_to_the_good_release(
    machine: Machine,
) -> None:
    machine.release("good", proven=True)
    machine.release("new", "dies")
    machine.link("previous", "good")
    machine.link("current", "new")
    machine.on()

    result = machine.update("new")

    assert result.returncode == 1
    assert machine.target("current") == "good"


def test_a_release_that_has_stayed_up_before_is_not_replaced_on_a_rerun(
    machine: Machine,
) -> None:
    machine.release("zero", proven=True)
    machine.release("good", "dies", proven=True)
    machine.link("previous", "zero")
    machine.link("current", "good")
    machine.on()

    result = machine.update("good")

    assert result.returncode == 1
    assert "nothing was switched" in result.stderr
    assert (machine.target("current"), machine.target("previous")) == ("good", "zero")


def test_a_rollback_that_does_not_stay_up_returns_to_where_it_was(
    machine: Machine,
) -> None:
    machine.release("old", "dies", proven=True)
    machine.release("good", proven=True)
    machine.link("previous", "old")
    machine.link("current", "good")
    machine.on()

    result = machine.rollback()

    assert result.returncode == 1
    assert "rolled back" not in result.stdout
    assert (machine.target("current"), machine.target("previous")) == ("good", "old")


def test_a_masked_service_is_left_masked(machine: Machine) -> None:
    machine.release("good", proven=True)
    machine.release("new")
    machine.link("current", "good")
    (machine.folder / "unit").symlink_to("/dev/null")

    result = machine.update("new")

    assert result.returncode == 1
    assert "masked" in result.stderr
    assert os.readlink(machine.folder / "unit") == "/dev/null"
    assert machine.target("current") == "good"
    assert machine.calls() == []


# What a drop-in does to the address lists, as systemd does it: folders in order, one
# file for each name, sorted by name. The real one is asked in check_native.sh.
LISTS = r"""
UNIT=$T/etc/$SERVICE PRIVATE_NETWORKS=$T/etc/$SERVICE.d/private-networks.conf
CHECK_FILE=$T/run/$CHECK_UNIT CHECK_DROP_INS=$T/run/$CHECK_UNIT.d
systemctl() {
    case "$*" in
        "show -p UnitPath --value") echo "$T/control $T/etc $T/run" ;;
        "show -p IPAddress"*" --value $CHECK_UNIT")
            cat "$CHECK_FILE" "$CHECK_DROP_INS"/*.conf | awk -F= -v key="$3" '
                $1 == key { list = $2 == "" ? "" : list " " $2 }
                END {
                    sub(/localhost/, "127.0.0.0/8 ::1/128", list)
                    sub(/link-local/, "169.254.0.0/16 fe80::/64", list)
                    print list
                }' ;;
        # The service is not installed.
        "show -p LoadState --value $SERVICE") echo not-found ;;
        "show "*" $SERVICE") echo ;;
        daemon-reload) ;;
        *) echo "unexpected: systemctl $*" >&2; return 9 ;;
    esac
}
run_check() {
    echo "run_check ${*:2}" >>"$T/calls"
    cp -r "$CHECK_DROP_INS" "$T/seen"
    return "${RUN_CHECK:-0}"
}
"""


class DropIns:
    """A machine without the service, but with drop-ins of it."""

    def __init__(self, machine: Machine) -> None:
        self.machine = machine
        self.folder = machine.folder
        (self.folder / "run").mkdir()
        (self.folder / "worker.json").unlink()
        release = self.folder / "release"
        (release / ".venv" / "bin").mkdir(parents=True)
        (release / "workers").mkdir()
        shutil.copytree(SCRIPT.parent, release / "workers" / "linux")
        (release / "workers" / "agent").symlink_to(SCRIPT.parents[1] / "agent")
        python = release / ".venv" / "bin" / "python"
        python.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
        python.chmod(0o755)

    def path(self, name: str, where: str = "etc") -> Path:
        folder = self.folder / where / "browserfleet-worker.service.d"
        folder.mkdir(parents=True, exist_ok=True)
        return folder / name

    def add(self, name: str, line: str, where: str = "etc") -> None:
        self.path(name, where).write_text(f"[Service]\n{line}\n")

    def add_private_networks(self) -> None:
        shutil.copy(SCRIPT.with_name("private-networks.conf"), self.path("x"))
        self.path("x").rename(self.path("private-networks.conf"))

    def check(self, run_check: int = 0) -> subprocess.CompletedProcess[str]:
        result = self.machine.run(
            f"{LISTS}\nRUN_CHECK={run_check}\n"
            'if check_private_networks "$T/release"; then echo PASSED; '
            "else echo REFUSED; fi"
        )
        assert result.returncode == 0, result.stderr
        assert "unexpected" not in result.stderr
        assert not list((self.folder / "run").iterdir()), "the check left files"
        return result


@pytest.fixture
def drop_ins(machine: Machine) -> DropIns:
    return DropIns(machine)


def test_private_networks_pass_on_a_first_install(drop_ins: DropIns) -> None:
    drop_ins.add_private_networks()

    assert drop_ins.check().stdout.endswith("PASSED\n")
    [call] = drop_ins.machine.calls()
    assert call.startswith("run_check --private ")


def test_an_older_release_passes_without_a_hint_at_a_file_it_lacks(
    drop_ins: DropIns,
) -> None:
    drop_ins.add("override.conf", "TasksMax=1024")
    hint = "see " + str(drop_ins.folder / "release/workers/linux/private-networks.conf")
    assert hint in drop_ins.check().stdout
    (drop_ins.folder / "release/workers/linux/private-networks.conf").unlink()

    output = drop_ins.check().stdout
    assert "NOT blocked" in output and output.endswith("PASSED\n")
    assert "private-networks.conf" not in output

    drop_ins.add_private_networks()
    output = drop_ins.check().stdout
    assert "too old to try" in output and output.endswith("PASSED\n")
    assert drop_ins.machine.calls() == []


def test_private_networks_are_refused_if_the_trial_in_the_unit_fails(
    drop_ins: DropIns,
) -> None:
    drop_ins.add_private_networks()

    assert drop_ins.check(run_check=1).stdout.endswith("REFUSED\n")


def _values(lines: list[str], key: str) -> list[str]:
    return [line.partition("=")[2] for line in lines if line.startswith(f"{key}=")]


def test_the_trial_uses_what_other_drop_ins_allow(drop_ins: DropIns) -> None:
    drop_ins.add_private_networks()
    drop_ins.add("override.conf", "IPAddressAllow=10.0.0.5")

    assert drop_ins.check().stdout.endswith("PASSED\n")
    lists = (drop_ins.folder / "seen" / "zz-lists.conf").read_text().splitlines()
    assert [line.split() for line in _values(lists, "IPAddressAllow")] == [
        [],
        ["127.0.0.53/32", "10.0.0.5"],
    ]


@pytest.mark.parametrize("private", [True, False])
def test_an_allowed_metadata_range_is_refused_on_a_first_install(
    drop_ins: DropIns, private: bool
) -> None:
    if private:
        drop_ins.add_private_networks()
    drop_ins.add("override.conf", "IPAddressAllow=100.64.0.0/10")

    output = drop_ins.check().stdout

    assert output.endswith("REFUSED\n")
    assert "opens the cloud metadata address 100.100.100.200" in output


def test_a_later_drop_in_that_clears_the_private_networks_is_refused(
    drop_ins: DropIns,
) -> None:
    drop_ins.add_private_networks()
    drop_ins.add("zz.conf", "IPAddressDeny=")

    output = drop_ins.check().stdout

    assert output.endswith("REFUSED\n")
    assert "FAILED: 10.0.0.0/8, which private-networks.conf denies" in output


@pytest.mark.parametrize("private", [True, False])
def test_a_drop_in_that_clears_the_units_own_block_is_refused(
    drop_ins: DropIns, private: bool
) -> None:
    if private:
        drop_ins.add_private_networks()
    drop_ins.add("override.conf", "IPAddressDeny=")

    output = drop_ins.check().stdout

    assert output.endswith("REFUSED\n")
    assert "FAILED: 127.0.0.0/8, which browserfleet-worker.service denies" in output
    assert "FAILED: 10.0.0.0/8" not in output


@pytest.mark.parametrize(
    "line", ["TasksMax=1024", "IPAddressAllow=127.0.0.1", "IPAddressAllow=10.0.0.5"]
)
def test_ordinary_drop_ins_pass_without_the_private_networks_file(
    drop_ins: DropIns, line: str
) -> None:
    drop_ins.add("override.conf", line)

    result = drop_ins.check()

    first, last = result.stdout.splitlines()
    assert first.startswith("private networks: NOT blocked")
    assert last == "PASSED"
    assert drop_ins.machine.calls() == []


def test_of_two_drop_ins_with_one_name_the_first_folder_counts(
    drop_ins: DropIns,
) -> None:
    """/etc/systemd/system.control, which "systemctl set-property" writes, is first."""
    drop_ins.add("override.conf", "IPAddressDeny=")
    drop_ins.path("override.conf", "control").symlink_to("/dev/null")  # masked

    assert drop_ins.check().stdout.endswith("PASSED\n")

    drop_ins.add("50-set.conf", "IPAddressDeny=", "control")
    assert drop_ins.check().stdout.endswith("REFUSED\n")


def test_the_check_only_reads_the_operators_drop_ins(drop_ins: DropIns) -> None:
    drop_ins.add_private_networks()
    drop_ins.add("override.conf", "Environment=PASSWORD=x")
    folder = drop_ins.path("x").parent
    before = {path.name: path.read_bytes() for path in folder.iterdir()}

    drop_ins.check()

    assert {path.name: path.read_bytes() for path in folder.iterdir()} == before
    # Their other settings, such as a password, are not handed on to the trial.
    assert {path.name for path in (drop_ins.folder / "seen").iterdir()} == {
        "private-networks.conf",
        "zz-lists.conf",
    }


def test_a_refused_drop_in_stops_the_install_before_the_switch(
    drop_ins: DropIns,
) -> None:
    drop_ins.add("override.conf", "IPAddressDeny=")

    result = drop_ins.machine.run(
        f'{LISTS}\ncheck_blocked() {{ :; }}\nverify_release "$T/release"\necho SWITCHED'
    )

    assert result.returncode == 1
    assert "SWITCHED" not in result.stdout
    assert "removes a block" in result.stderr


MOUNT_UNIT = "run-browserfleet-tmp.mount"


def _mount_file(machine: Machine, release: str) -> Path:
    return machine.prefix / "releases" / release / "workers" / "linux" / MOUNT_UNIT


def test_an_update_installs_the_releases_mount_unit(machine: Machine) -> None:
    _updated_from_a_good_release(machine, "ok")
    _mount_file(machine, "new").write_text("mount-of-new")

    result = machine.update("new")

    assert result.returncode == 0, result.stderr
    assert (machine.folder / MOUNT_UNIT).read_text() == "mount-of-new"
    assert machine.calls() == ["restart new unit=unit-of-new"]


@pytest.mark.parametrize(
    ("there", "stopped"), [("mount-of-good", False), ("older-mount", True)]
)
def test_the_mount_is_stopped_only_when_its_unit_changes(
    machine: Machine, there: str, stopped: bool
) -> None:
    _updated_from_a_good_release(machine, "ok")
    _mount_file(machine, "new").write_text("mount-of-good")
    (machine.folder / MOUNT_UNIT).write_text(there)

    result = machine.update("new")

    assert result.returncode == 0, result.stderr
    assert (f"stop {MOUNT_UNIT}" in machine.calls()) is stopped


def test_a_rollback_to_a_release_without_a_mount_unit_removes_it(
    machine: Machine,
) -> None:
    machine.release("old", proven=True)
    machine.release("new", proven=True)
    machine.link("previous", "old")
    machine.link("current", "new")
    machine.on()
    _mount_file(machine, "new").write_text("mount-of-new")
    (machine.folder / MOUNT_UNIT).write_text("mount-of-new")

    result = machine.rollback()

    assert result.returncode == 0, result.stderr
    assert not (machine.folder / MOUNT_UNIT).exists()
    assert machine.calls() == [f"stop {MOUNT_UNIT}", "restart old unit=unit-of-old"]


def test_going_back_after_a_failed_update_removes_the_mount_unit(
    machine: Machine,
) -> None:
    _updated_from_a_good_release(machine, "dies")
    _mount_file(machine, "new").write_text("mount-of-new")

    result = machine.update("new")

    assert result.returncode == 1
    assert "release good is running again" in result.stderr
    assert not (machine.folder / MOUNT_UNIT).exists()


# A systemd that keeps what the trial unit and its mount were.
TRIAL = r"""
CHECK_FILE=$T/run/$CHECK_UNIT CHECK_DROP_INS=$T/run/$CHECK_UNIT.d
journalctl() { echo "-- cursor: here"; }
systemctl() {
    case "$1" in
        start) cp -r "$T/run" "$T/seen" ;;
        stop) echo "stop $2" >>"$T/calls" ;;
        daemon-reload | reset-failed) ;;
        *) echo "unexpected: systemctl $*" >&2; return 9 ;;
    esac
}
"""


def test_the_trial_unit_has_a_tmp_of_its_own(machine: Machine) -> None:
    """It may run beside the worker, whose files and displays it must not touch."""
    (machine.folder / "run").mkdir()
    release = machine.prefix / "releases" / "new"
    shutil.copytree(SCRIPT.parent, release / "workers" / "linux")

    result = machine.run(f'{TRIAL}\nrun_check "$PREFIX/releases/new"')

    assert result.returncode == 0, result.stderr
    seen = machine.folder / "seen"
    unit = (seen / "browserfleet-check.service").read_text()
    mount = (seen / "run-browserfleet-check.mount").read_text()
    assert "/run/browserfleet/tmp" not in unit
    assert "BindPaths=/run/browserfleet/check:/tmp " in unit
    assert "RequiresMountsFor=/run/browserfleet/check\n" in unit
    assert "Where=/run/browserfleet/check\n" in mount
    assert machine.calls() == ["stop run-browserfleet-check.mount"]
    assert not list((machine.folder / "run").iterdir()), "the trial left files"
