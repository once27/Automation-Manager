"""BrowserFleet worker-agent protocol client."""

from browserfleet_worker.config import WorkerConfig
from browserfleet_worker.protocol import PROTOCOL_VERSION

# The release, the same in every component (apps/api/tests/test_versions.py).
__version__ = "0.9.0"

__all__ = ["PROTOCOL_VERSION", "WorkerConfig", "__version__"]
