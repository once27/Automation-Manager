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
        stop) rm -f "$T/running" "$T/activating" ;;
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
