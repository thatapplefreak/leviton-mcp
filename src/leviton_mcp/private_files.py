"""Files only this user may read: mode 0600 in a mode 0700 directory.

State (the cached sign-in token, the signing key, OAuth state) lives
in such files outside the repo. Writes are atomic. A file another user could read
is refused rather than trusted, because it may already have leaked.

Messages that reach clients name a file without its directory: the full path holds
the owner's user name. The full path goes to the local log only.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from leviton_mcp import errors
from leviton_mcp.errors import HomeError

_LOGGER = logging.getLogger(__name__)


def file_problem(code: str, what: str, path: Path, problem: str) -> HomeError:
    """An error naming *path* by file name only, with the full path logged locally.

    *problem* follows the name, as in "is readable by others".
    """
    _LOGGER.warning("%s %s %s", what, path, problem)
    return HomeError(code, f"{what} {path.name} {problem}")


def ensure_private_dir(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.chmod(0o700)


def write_private_file(path: Path, content: str) -> None:
    """Atomically write *content* to *path* with mode 0600."""
    ensure_private_dir(path.parent)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(content)
    os.replace(temporary, path)


def read_private_file(path: Path, what: str) -> str | None:
    """The text of *path*, or None if it does not exist.

    Raises ``AUTH_NOT_CONFIGURED`` if anyone but its owner can read it. *what* names
    the file in that message, as in "Token cache".
    """
    if not path.exists():
        return None
    refuse_if_shared(path.stat().st_mode, path, what)
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        raise file_problem(errors.AUTH_NOT_CONFIGURED, what, path, "cannot be read.") from None


def refuse_if_shared(mode: int, path: Path, what: str) -> None:
    """Raise ``AUTH_NOT_CONFIGURED`` if *mode* lets anyone but the owner read *path*."""
    if mode & 0o077:
        raise file_problem(
            errors.AUTH_NOT_CONFIGURED,
            what,
            path,
            f"is readable by others. Make it private: chmod 600 {path.name}",
        )
