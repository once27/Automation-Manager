"""Enable ``python -m browserfleet_worker``."""

from browserfleet_worker.debug_switches import remove_debug_switches

remove_debug_switches()  # before Playwright is imported, which reads one of them

from browserfleet_worker.main import main

if __name__ == "__main__":
    raise SystemExit(main(own_process=True))
