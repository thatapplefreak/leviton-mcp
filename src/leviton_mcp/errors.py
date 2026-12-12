"""Error codes returned to MCP clients as ``[CODE] message``.

Messages are fixed strings written in this package. Text from library exceptions
and from the brand's answers is never forwarded: it can carry request URLs (with
the token in them), raw responses and identifiers of the home.
"""

from __future__ import annotations

AUTH_NOT_CONFIGURED = "AUTH_NOT_CONFIGURED"
AUTH_FAILURE = "AUTH_FAILURE"
TWO_FACTOR_REQUIRED = "TWO_FACTOR_REQUIRED"
ACCOUNT_LOCKED = "ACCOUNT_LOCKED"
RATE_LIMITED = "RATE_LIMITED"
SERVICE_UNAVAILABLE = "SERVICE_UNAVAILABLE"
TIMEOUT = "TIMEOUT"
UNSUPPORTED = "UNSUPPORTED"
NO_DATA = "NO_DATA"
UNKNOWN_ROOM = "UNKNOWN_ROOM"
UNKNOWN_DEVICE = "UNKNOWN_DEVICE"
NO_MATCHING_DEVICES = "NO_MATCHING_DEVICES"
COMMAND_LIMIT = "COMMAND_LIMIT"
UNKNOWN_PANEL = "UNKNOWN_PANEL"
UNKNOWN_CIRCUIT = "UNKNOWN_CIRCUIT"
AMBIGUOUS_NAME = "AMBIGUOUS_NAME"
NOT_METERED = "NOT_METERED"
CONFIG_INVALID = "CONFIG_INVALID"
INVALID_ARGUMENT = "INVALID_ARGUMENT"
INTERNAL = "INTERNAL"


class HomeError(Exception):
    """A failure that is safe to show to an MCP client."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"[{code}] {message}")


def translate(exc: BaseException) -> HomeError:
    """Map any exception to a ``HomeError`` with a fixed, secret-free message."""
    if isinstance(exc, HomeError):
        return exc
    if isinstance(exc, TimeoutError):
        return HomeError(TIMEOUT, "The service did not answer in time.")
    return HomeError(INTERNAL, "Unexpected internal error. See the server log.")
