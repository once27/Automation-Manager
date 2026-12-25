"""Why a login did not work.

``reason`` is always one of our own fixed words, and it is the whole text of the
exception: nothing the provider or the browser sent may reach a log line this way.
"""


class LoginError(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class LoginFailed(LoginError):
    """This one login is refused. The person may start again."""


class ProviderUnavailable(LoginError):
    """The provider does not answer, answers wrongly, or refuses this client."""


class LoginBusy(LoginError):
    """Too many logins are waiting for the provider."""
