"""Browser environment abstraction layer."""

from browserfleet_worker.environments.base import BrowserEnvironment
from browserfleet_worker.environments.docker_linux import DockerLinuxEnvironment

__all__ = ["BrowserEnvironment", "DockerLinuxEnvironment"]
