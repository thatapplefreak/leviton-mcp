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
# first a JSON object.
_SIGNED_TOKEN_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*")
# Values that travel in URLs and so end up in access logs: OAuth values, and the
# brand token that the energy requests carry as ``access_token``.
_QUERY_RE = re.compile(
    r"(?i)([?&](?:code|state|access_token|refresh_token|id_token|client_secret|code_verifier|"
    r"code_challenge|txn|txn_id|token)=)[^&\s\"']+"
)

# Exact secret values learned at runtime (email, password, token). Short values are
# excluded: replacing them globally would mangle ordinary numbers and words.
_MIN_LITERAL_LENGTH = 6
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


def _scrub_record(record: logging.LogRecord) -> None:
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
                if redact(rendered) != rendered:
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
