"""check_viewer.py's control: the viewer's VNC server without its view-only flags.

Runs in the viewer image in place of viewer.py, to show that what the check sends
does reach a job whose display takes it. The shipped program has no such option.
"""

import os
import subprocess
import sys
import time

sys.path.insert(0, "/app")
import viewer


def main() -> None:
    [entry] = [e for e in viewer.read_entries(viewer.FOLDER) if e.job_id == sys.argv[1]]
    socket_path, password = viewer.RUN / "vnc.sock", viewer.RUN / "passwd"
    viewer.write_vnc_password(viewer.read_password(viewer.PASSWORD_FILE), password)
    command = viewer.server_command(entry.display, "control", socket_path, password)
    command = [part for part in command if not part.startswith("-Accept")]
    web = ["websockify", "--web", viewer.WEB, "--unix-target", str(socket_path)]
    subprocess.Popen([*web, f"0.0.0.0:{viewer.PORT}"])
    subprocess.Popen(
        command,
        env={
            **os.environ,
            "DISPLAY": f":{entry.display}",
            "XAUTHORITY": str(entry.folder / "cookie"),
        },
    )
    while True:
        time.sleep(60)


if __name__ == "__main__":
    main()
