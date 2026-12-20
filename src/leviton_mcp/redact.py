"""Scrub credentials and tokens from text, from every log record and from tool results."""

from __future__ import annotations

import logging
import re
import traceback
from typing import Any

# Any key ending in "token" or "secret" counts (access_token, refresh_token, id_token,
# client_secret), plus the names below. The prefix is bounded so that a long run of
# joined words in client-supplied text cannot make the search slow.
_SENSITIVE_KEYS = (
    r"password|passwd|(?:[a-z0-9]{1,32}[_-]){0,4}(?:token|secret)|"
    r"(?:api|private|signing)[_-]?key|"
    r"code_verifier|txn_id|cookie|set-cookie|authorization|email"
)
# key=value, key: value, 'key': 'value', "key": "value"
_KV_RE = re.compile(
    rf"""(?ix)
    (?P<q>["']?)\b(?P<key>{_SENSITIVE_KEYS})(?P=q)
    \s*[=:]\s*
    (?P<value>"[^"]*"|'[^']*'|[^\s,;&}}\])]+)
    """
)
# The whole value of an Authorization header, with its scheme: "Basic <base64>" is a
# client secret, and the key=value rule alone would stop at the scheme word.
_AUTHORIZATION_RE = re.compile(
    r"""(?ix)
    (\bauthorization["']?\s*[=:]\s*["']?)
    (?:(?:basic|bearer|digest|token)\s+)?
    [^\s"',;]+
    """
)
_BEARER_RE = re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]+")
# A signed token on its own, with no key in front of it: three base64url parts, the
# first a JSON object. It must not start inside a run of its own characters: a word
# boundary would let every hyphen in a long run start a new search of the whole run.
_SIGNED_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*"
)
# Values that travel in URLs and so end up in access logs: OAuth values, and the
# brand token that the energy requests carry as ``access_token``.
_QUERY_RE = re.compile(
    r"(?i)([?&](?:code|state|access_token|refresh_token|id_token|client_secret|code_verifier|"
    r"code_challenge|txn|txn_id|token)=)[^&\s\"']+"
)

# Exact secret values learned at runtime (email, password, token). Short values are
# excluded: replacing them globally would mangle ordinary numbers and words.
_MIN_LITERAL_LENGTH = 6
# The most one log record may carry of a single value. A caller can put megabytes into
# a line (an unknown client ID is logged whole), which fills the journal and keeps a
# slow formatter busy.
_MAX_LOGGED_VALUE = 2000
_known_secrets: set[str] = set()


def register_secret(value: str | None) -> None:
    """Remember a secret value so it is removed from all later log output and tool results."""
    if value and len(value) >= _MIN_LITERAL_LENGTH:
        _known_secrets.add(value)


def redact(text: str) -> str:
    """Return *text* with secrets replaced."""
    if not text:
        return text
    out = text
    for secret in sorted(_known_secrets, key=len, reverse=True):
        out = out.replace(secret, "***")
    # Authorization and Bearer first: "Authorization: Bearer <token>" would otherwise
    # lose only "Bearer".
    out = _AUTHORIZATION_RE.sub(r"\1***", out)
    out = _BEARER_RE.sub(r"\1 ***", out)
    out = _SIGNED_TOKEN_RE.sub("***", out)
    out = _QUERY_RE.sub(r"\1***", out)
    out = _KV_RE.sub(lambda m: f"{m.group('key')}=***", out)
    return out


# Dropped from every tool result, at any depth. Results are built from brand-neutral
# fields only; this is the backstop in case a brand identifier ever slips through.
_IDENTIFIER_KEYS = re.compile(
    r"(?i)^(id|userId|email|serial|serialNumber|mac|localIP|residenceId|residentialAccountId|"
    r"geopoint|lat|long|street|postcode|token)$"
)


def scrub(value: Any) -> Any:
    """Drop identifier fields and mask known secrets, at any depth.

    Every tool result passes through this on its way to the client.
    """
    if isinstance(value, dict):
        return {k: scrub(v) for k, v in value.items() if not _IDENTIFIER_KEYS.match(str(k))}
    if isinstance(value, (list, tuple)):
        return [scrub(item) for item in value]
    if isinstance(value, str):
        for secret in sorted(_known_secrets, key=len, reverse=True):
            value = value.replace(secret, "***")
    return value


def _scrub_argument(value: object) -> object:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return redact(value if isinstance(value, str) else str(value))


def _clip(value: object, limit: int = _MAX_LOGGED_VALUE) -> object:
    if isinstance(value, str) and len(value) > limit:
        return f"{value[:limit]}... [{len(value) - limit} more characters not logged]"
    return value


def _clip_values(args: object, limit: int) -> object:
    if isinstance(args, tuple):
        return tuple(_clip(a, limit) for a in args)
    if isinstance(args, dict):
        return {k: _clip(v, limit) for k, v in args.items()}
    return args


def _rendered(record: logging.LogRecord) -> str:
    try:
        return record.getMessage()
    except Exception:  # a malformed log call must not break logging
        message = str(record.msg)
        record.msg, record.args = message, None
        return message


def _clip_record(record: logging.LogRecord) -> None:
    """Cut a very long record short. Runs after scrubbing: cutting first could split a
    token so that what is left of it no longer looks like one."""
    # Each argument first, so a formatter that reads record.args still finds them all
    # (uvicorn's access formatter raises without them).
    original = record.args
    record.args = _clip_values(original, _MAX_LOGGED_VALUE)
    message = _rendered(record)
    if len(message) > 2 * _MAX_LOGGED_VALUE and record.args:
        # Several long arguments: share the room between them before giving them up.
        values = original.values() if isinstance(original, dict) else original
        strings = sum(isinstance(v, str) for v in values) if values else 0
        record.args = _clip_values(original, _MAX_LOGGED_VALUE // max(1, strings))
        message = _rendered(record)
    if len(message) > 2 * _MAX_LOGGED_VALUE:  # a long template, or a long non-string value
        record.msg, record.args = _clip(message), None
    if record.exc_text:
        record.exc_text = _clip_traceback(record.exc_text)


def _clip_traceback(text: str) -> str:
    """A traceback is long by nature, so it gets ten times the room, and it keeps both
    ends: its last line is the exception itself."""
    half = 5 * _MAX_LOGGED_VALUE
    if len(text) <= 2 * half:
        return text
    return f"{text[:half]}\n... [{len(text) - 2 * half} characters not logged] ...\n{text[-half:]}"


def _scrub_record(record: logging.LogRecord) -> None:
    _scrub_secrets(record)
    _clip_record(record)


def _scrub_secrets(record: logging.LogRecord) -> None:
    try:
        message = record.getMessage()
    except Exception:  # a malformed log call must not break logging
        message = str(record.msg)
        record.msg, record.args = message, None
    clean = redact(message)
    if clean != message:
        # Prefer scrubbing each argument and keeping the record's shape: some
        # formatters (uvicorn's access log) read record.args themselves and break
        # if it is gone. Flatten to plain text only when that is not enough, for
        # example "password=%s" where the secret is split between template and argument.
        scrubbed = None
        try:
            if isinstance(record.args, tuple):
                scrubbed = tuple(_scrub_argument(a) for a in record.args)
            elif isinstance(record.args, dict):
                scrubbed = {k: _scrub_argument(v) for k, v in record.args.items()}
            if scrubbed is not None:
                rendered = str(record.msg) % scrubbed
                # uvicorn's access formatter raises without its five arguments. Each
                # of them is whole in itself (a secret in the path cannot continue in
                # the next argument), so there the scrubbed arguments are kept even
                # when the whole line reads differently: a path ending in "?token="
                # makes the template's own ' HTTP/1.1"' look like the value.
                if rendered != clean and record.name != "uvicorn.access":
                    scrubbed = None
        except Exception:
            scrubbed = None
        if scrubbed is not None:
            record.args = scrubbed
        else:
            record.msg, record.args = clean, None
    if record.exc_info:
        # Tracebacks end with the exception message, which may quote responses or
        # URLs. Pre-render it scrubbed so no handler formats the original.
        record.exc_text = redact("".join(traceback.format_exception(*record.exc_info)).rstrip())
        record.exc_info = None
    elif record.exc_text:
        record.exc_text = redact(record.exc_text)


_installed = False


def install_log_scrubbing() -> None:
    """Scrub every log record at creation, whichever logger or handler emits it."""
    global _installed
    if _installed:
        return
    previous = logging.getLogRecordFactory()

    def factory(*args, **kwargs) -> logging.LogRecord:
        record = previous(*args, **kwargs)
        _scrub_record(record)
        return record

    logging.setLogRecordFactory(factory)
    _installed = True
