"""Check that the worker image has the released workflow code (ADR-0016).

    python3 workers/docker/check_checksums.py <image>

The control plane compares each workflow's checksum with the registered one, so the
code in the image must give the list that the tests hold for the repository
(``RELEASED`` in ``workers/agent/tests/test_workflow_checksum.py``).
"""

import ast
import subprocess
import sys
from pathlib import Path

LIST = Path(__file__).parents[1] / "agent" / "tests" / "test_workflow_checksum.py"


def released_lines() -> list[str]:
    """``RELEASED`` as the command prints it. Read, not imported: no packages here."""
    for node in ast.parse(LIST.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Assign) and [
            target.id for target in node.targets if isinstance(target, ast.Name)
        ] == ["RELEASED"]:
            released: dict[tuple[str, str], str] = ast.literal_eval(node.value)
            return [
                f"{name}  {version}  {value}"
                for (name, version), value in sorted(released.items())
            ]
    raise SystemExit(f"no RELEASED in {LIST}")


def main(image: str) -> int:
    expected = released_lines()
    printed = subprocess.run(
        ["docker", "run", "--rm", "--entrypoint", "/app/.venv/bin/python", image,
         "-m", "browserfleet_worker.workflows.checksum"],
        check=True,
        capture_output=True,
        text=True,
        timeout=120,
    ).stdout.splitlines()  # fmt: skip
    if printed == expected:
        print(f"the image has the released code of {len(expected)} workflow versions")
        return 0
    print("released:", *expected, "in the image:", *printed, sep="\n", file=sys.stderr)
    return 1


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    raise SystemExit(main(sys.argv[1]))
