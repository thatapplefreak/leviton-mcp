"""Streamable HTTP with GitHub sign-in, for the Claude apps and other agent platforms.

The server listens on loopback by default; a tunnel (Tailscale Funnel) carries public
HTTPS to it. Inside a container it may listen on every interface, and the published
port or the proxy stays on host loopback. Nothing here starts or configures the tunnel.

Access model: this server is an OAuth proxy in front of one GitHub OAuth app.
An MCP client is sent to GitHub to sign in, and gets a token from this server
only if the GitHub account is the single allowed one. GitHub is asked again on
every request, with a passed answer remembered for five minutes: a token stops
working within five minutes of this app losing its access to the account.
"""

from __future__ import annotations

import logging
import re
import secrets
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import fastmcp
from fastmcp import FastMCP
from fastmcp.server.auth import OAuthProxy
from fastmcp.server.auth.auth import AccessToken
from fastmcp.server.auth.cimd import CIMDClientManager
from fastmcp.server.auth.providers.github import GitHubTokenVerifier
from mcp.server.auth.provider import AuthorizationCode, TokenError
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.middleware import Middleware
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from leviton_mcp import errors
from leviton_mcp.config import Settings
from leviton_mcp.errors import HomeError
from leviton_mcp.private_files import (
    ensure_private_dir,
    file_problem,
    read_private_file,
    write_private_file,
)
from leviton_mcp.redact import register_secret
from leviton_mcp.secret_sources import op_read, resolve_secrets

_LOGGER = logging.getLogger(__name__)

MCP_PATH = "/mcp"
GITHUB_AUTHORIZE = "https://github.com/login/oauth/authorize"
GITHUB_TOKEN = "https://github.com/login/oauth/access_token"  # noqa: S105 (a URL)
ENV_GITHUB_CLIENT_ID = "LEVITON_MCP_GITHUB_CLIENT_ID"
ENV_GITHUB_CLIENT_SECRET = "LEVITON_MCP_GITHUB_CLIENT_SECRET"  # noqa: S105 (variable name)
OAUTH_KEYS = (ENV_GITHUB_CLIENT_ID, ENV_GITHUB_CLIENT_SECRET)
# Sign-in only needs to learn who the user is.
GITHUB_SCOPES = ["read:user"]

# Where a signed-in client may be sent back to. Anything else is refused, so a
# crafted sign-in link cannot deliver a token to someone else's server. Every entry
# is on by default; LEVITON_MCP_EXTRA_REDIRECT_URIS adds to the list and nothing removes
# from it. Scheme and host are always exact. A `*` stands for a port on loopback, or for
# the id that a platform puts in the path of one connector's callback; the sign-in
# library lets it cross `/` too, so keep each one after a fixed prefix.
# Dates are when the source was read. Only Claude and Grok Bot have been run against
# this server. The rest come from documentation or operator reports and are untested.
DEFAULT_REDIRECT_URIS = [
    # Claude: claude.com/docs/connectors/building/authentication (2026-12-20).
    "https://claude.ai/api/mcp/auth_callback",  # web, desktop, mobile, Cowork
    "https://claude.com/api/mcp/auth_callback",  # announced future home; no longer on that page
    "http://localhost:*/callback",  # Claude Code, loopback on any port
    "http://127.0.0.1:*/callback",  # (also covers the Grok Build desktop app, port 8787)
    # Grok custom connectors on grok.com. xAI publishes nothing; this is the address
    # operators saw Grok send (github.com/dinglebear-ai/unraid issue 390, and two
    # other servers' reports, read 2026-12-20). Exact, with the final slash.
    "https://grok.com/connectors-oauth-exchange-code/",
    # Grok Bot and Cursor: docs.grok.com/build/agents-window/mcp (2026-12-20) gives the
    # first for the web. Cursor forum threads from September and October 2026 report
    # Grok Bot registering these two and http://localhost:8787/callback (covered by
    # the Claude loopback entry) in one request: forum.cursor.com/t/171877 and
    # forum.cursor.com/t/171867 (read 2026-12-20). The second is the older desktop
    # callback.
    "https://www.cursor.com/agents/mcp/oauth/callback",
    "cursor://anysphere.cursor-mcp/oauth/callback",
    # ChatGPT: developers.openai.com/apps-sdk/build/auth (2026-12-20). The first is the
    # shared callback; the second is one for a single connector, which ends in an id
    # that ChatGPT assigns. OpenAI does not describe the id.
    "https://chatgpt.com/connector_platform_oauth_redirect",
    "https://chatgpt.com/connector/oauth/*",
    # Gemini app. It registers all six of these in one request, and a request with any
    # address that is not on this list is refused, so none can be left out. The hosts and
    # paths are in Google's guide (developers.google.com/connected-apps/mcp/oauth); the
    # prefix is from operator reports only (github.com/BerriAI/litellm issue 46640 and
    # github.com/maximhq/bifrost issue 10624 list the six, read 2026-12-20).
    # Keep the prefix: this is Google's relay for every developer's project, and it hands
    # the code to whoever owns the id. A Google Cloud project ID cannot contain an
    # underscore (docs.cloud.google.com/resource-manager/docs/creating-managing-projects),
    # so no project's id can start with this.
    "https://oauth-redirect.googleusercontent.com/r/user_bound_custom-mcp-*",
    "https://oauth-redirect.googleusercontent.com/a/user_bound_custom-mcp-*",
    "https://oauth-redirect-sandbox.googleusercontent.com/r/user_bound_custom-mcp-*",
    "https://oauth-redirect-sandbox.googleusercontent.com/a/user_bound_custom-mcp-*",
    "https://oauth-redirect-test.googleusercontent.com/r/user_bound_custom-mcp-*",
    "https://oauth-redirect-test.googleusercontent.com/a/user_bound_custom-mcp-*",
    # Gemini CLI: geminicli.com/docs/tools/mcp-server and its source (2026-12-20); the
    # source builds localhost only.
    "http://localhost:*/oauth/callback",
    # Muse (Meta). Meta publishes no address. This is the one that at least five
    # servers' issue threads report Muse sends (read 2026-12-20). Not muse.ai: that
    # name belongs to another company and only two reports use it.
    "https://agent.meta.ai/api/hatch/oauth/callback",
]


@dataclass(frozen=True)
class OAuthSecrets:
    """The GitHub OAuth app this server signs users in with."""

    client_id: str = field(repr=False)
    client_secret: str = field(repr=False)

    def __repr__(self) -> str:
        return "OAuthSecrets(***)"


def load_oauth_secrets(
    settings: Settings,
    env: Mapping[str, str] | None = None,
    op_reader: Callable[[str, str | None], str] = op_read,
) -> OAuthSecrets:
    resolved = resolve_secrets(settings, OAUTH_KEYS, OAUTH_KEYS, env, op_reader)
    register_secret(resolved[ENV_GITHUB_CLIENT_SECRET])
    return OAuthSecrets(resolved[ENV_GITHUB_CLIENT_ID], resolved[ENV_GITHUB_CLIENT_SECRET])


def load_or_create_signing_key(settings: Settings) -> str:
    """Key that signs the tokens this server issues and encrypts its OAuth state.

    It only matters on this machine, so it is generated here on first use rather
    than kept in 1Password. Deleting it signs every client out.
    """
    path = settings.signing_key_path
    text = read_private_file(path, "Signing key file")
    if text is not None:
        key = text.strip()
        if len(key) < 32:
            raise file_problem(errors.AUTH_NOT_CONFIGURED, "Signing key file", path, "is corrupt.")
    else:
        key = secrets.token_urlsafe(48)
        write_private_file(path, key + "\n")
    register_secret(key)
    return key


def _extra_redirect_problem(uri: str) -> str | None:
    """Why an operator-supplied callback is unacceptable, or None if it is fine."""
    parts = urlsplit(uri)
    if "*" in uri:
        return "wildcards are not allowed"
    if not parts.scheme or not (parts.netloc or parts.path):
        return "it is not a full URL"
    if parts.scheme in ("javascript", "data", "file", "vbscript"):
        return "that scheme can never be a callback"
    if parts.scheme == "http" and parts.hostname not in ("localhost", "127.0.0.1"):
        return "plain http is only allowed for localhost"
    if parts.username or parts.password:
        return "it must not contain credentials"
    return None


def allowed_redirect_uris(settings: Settings) -> list[str]:
    allowed = list(DEFAULT_REDIRECT_URIS)
    allowed += [uri for uri in settings.extra_redirect_uris if uri not in allowed]
    return allowed


class AllowlistedGitHubVerifier(GitHubTokenVerifier):
    """Accept a GitHub token only from one account, matched by ID and login.

    The numeric ID is what identifies the account; a login can be renamed and
    later claimed by someone else. Requiring both fails closed if either changes.
    """

    def __init__(self, *, login: str, user_id: int, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._login = login.casefold()
        self._user_id = str(user_id)

    async def verify_token(self, token: str) -> AccessToken | None:
        verified = await super().verify_token(token)
        if verified is None:
            return None
        claims = verified.claims or {}
        login = str(claims.get("login") or "").casefold()
        if str(claims.get("sub")) != self._user_id or login != self._login:
            _LOGGER.warning("Refused a GitHub sign-in from an account that is not allowed")
            return None
        return verified


# Registering a client needs no sign-in, so a registration nobody signs in with is
# dropped after a day: otherwise anyone could add to the state directory for good.
UNUSED_REGISTRATION_SECONDS = 24 * 60 * 60
# Once a client has signed in, its registration outlives its token (a year), so the
# client can sign in again when the token runs out. Each sign-in restarts this.
SIGNED_IN_REGISTRATION_SECONDS = 400 * 24 * 60 * 60


# Hosts whose vendors document naming their client by a URL. This is deliberately not
# derived from the callback list: a host there only receives a browser, but a host here
# is one that a stranger can make this server fetch from.
CLIENT_ID_HOSTS = frozenset({"claude.ai", "chatgpt.com"})


def client_id_hosts(settings: Settings) -> frozenset[str]:
    """Hosts a URL client ID may be on: the two above, and the https hosts of the
    operator's extra callbacks."""
    hosts = set(CLIENT_ID_HOSTS)
    for uri in settings.extra_redirect_uris:
        parts = urlsplit(uri)
        if parts.scheme == "https" and parts.netloc and "@" not in parts.netloc:
            hosts.add(parts.netloc.lower())
    return frozenset(hosts)


class KnownHostClientIds(CIMDClientManager):
    """URL client IDs, accepted only from a short list of hosts.

    A client may name itself by a URL, which the server then fetches before anyone has
    signed in. Left open, anyone could make this machine call an address they chose,
    which tells them where it lives. Claude names itself this way, from its own host.
    """

    def __init__(self, hosts: frozenset[str], **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._hosts = hosts

    def is_cimd_client_id(self, client_id: str) -> bool:
        if not super().is_cimd_client_id(client_id):
            return False
        try:
            netloc = urlsplit(client_id).netloc
        except ValueError:
            return False
        return netloc.lower() in self._hosts

    async def get_client(self, client_id_url: str) -> Any:
        if not self.is_cimd_client_id(client_id_url):
            return None
        return await super().get_client(client_id_url)


class HomeOAuthProxy(OAuthProxy):
    """The sign-in library's proxy, with three things tightened for a server that one
    person uses and anyone on the internet can reach."""

    def __init__(self, *, client_id_hosts: frozenset[str], **kwargs: Any) -> None:
        super().__init__(client_registration_ttl_seconds=UNUSED_REGISTRATION_SECONDS, **kwargs)
        library = self._cimd_manager
        if library is None:  # the library stopped building one: do not serve half-protected
            raise HomeError(errors.AUTH_NOT_CONFIGURED, "URL client IDs could not be limited.")
        self._cimd_manager = KnownHostClientIds(
            client_id_hosts,
            default_scope=library.default_scope,
            valid_scopes=library.valid_scopes,
            allowed_redirect_uri_patterns=library.allowed_redirect_uri_patterns,
        )

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        """Issue a token only to the allowed account.

        The library issues one to whoever completes a GitHub sign-in and leaves the
        refusal to the first request. Checking here means a stranger's sign-in leaves
        no token behind, and their registration is dropped after a day.
        """
        code = await self._code_store.get(key=authorization_code.code)
        if code is not None:
            upstream = code.idp_tokens.get("access_token")
            if not upstream or await self._token_validator.verify_token(upstream) is None:
                await self._code_store.delete(key=authorization_code.code)
                raise TokenError(
                    "invalid_grant", "GitHub did not confirm an account this server allows."
                )
        return await super().exchange_authorization_code(client, authorization_code)

    async def _renew_client_registration(self, client: OAuthClientInformationFull) -> None:
        if client.client_id is None:
            return
        stored = await self._client_store.get(key=client.client_id)
        if stored is None or stored.cimd_document is not None:
            return
        await self._client_store.put(
            key=client.client_id, value=stored, ttl=SIGNED_IN_REGISTRATION_SECONDS
        )


class RefuseTrailingSlash:
    """Answer 404 for an address that ends in a slash.

    The web framework would answer with a redirect to the address without the slash,
    written without the prefix a reverse proxy stripped. A client that followed it
    would send its next request, token included, to whatever is served at the root.
    """

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"].endswith("/") and scope["path"] != "/":
            await PlainTextResponse("Not Found", status_code=404)(scope, receive, send)
            return
        await self._app(scope, receive, send)


# A path on the base URL is a prefix a reverse proxy strips before forwarding, so that
# several servers can share one host name on port 443: plain segments only.
_PREFIX = re.compile(r"(/[A-Za-z0-9][A-Za-z0-9_-]*)+")
# Plain DNS names only. The sign-in library rewrites anything else (upper case, a name
# outside ASCII), and the rewritten name would never match the host a request names.
_LABEL = r"[a-z0-9]([a-z0-9-]*[a-z0-9])?"
_HOST = re.compile(rf"{_LABEL}(\.{_LABEL})*")
# The server's own addresses. As a prefix, one of them would take the same address away
# from another server sharing the host name.
_OWN_ROUTES = frozenset({"mcp", "authorize", "token", "register", "revoke", "consent", "auth"})


def _public_parts(base_url: str | None) -> tuple[str, str] | None:
    """The public host and the path prefix, or None for an address this server refuses.

    The host is lower case and carries its port unless that is 443, which is how the
    sign-in library writes it into every address it hands to a client.
    """
    if not base_url or "?" in base_url or "#" in base_url:
        return None
    try:
        parts = urlsplit(base_url)
        port = parts.port
    except ValueError:  # a port that is not a number, an unclosed bracket
        return None
    host = parts.hostname or ""
    if (
        parts.scheme != "https"
        or not _HOST.fullmatch(host)
        or parts.username is not None
        or parts.password is not None
        or parts.netloc.endswith(":")
        or (parts.path and not _PREFIX.fullmatch(parts.path))
    ):
        return None
    return (host if port in (None, 443) else f"{host}:{port}"), parts.path


def public_host(settings: Settings) -> str:
    parts = _public_parts(settings.base_url)
    return parts[0] if parts else ""


def public_origin(settings: Settings) -> str:
    """Scheme and host of the public address: what a browser sends as ``Origin``."""
    return f"https://{public_host(settings)}"


def base_url_problem(base_url: str | None) -> str | None:
    """Why the public address is unacceptable, or None if it is fine."""
    if not base_url:
        return "LEVITON_MCP_BASE_URL is not set (the public https URL)"
    parts = _public_parts(base_url)
    if parts is None:
        return (
            "LEVITON_MCP_BASE_URL must look like https://host, https://host:port or "
            "https://host/prefix"
        )
    segments = parts[1].lower().split("/")[1:]
    if segments and segments[-1] == MCP_PATH.strip("/"):
        return (
            f"LEVITON_MCP_BASE_URL must not end in {MCP_PATH}: it is the address clients "
            f"use without its final {MCP_PATH}"
        )
    if segments and segments[0] in _OWN_ROUTES:
        return (
            f"LEVITON_MCP_BASE_URL must not use /{segments[0]} as its prefix: that is one "
            "of the server's own addresses"
        )
    return None


def validate_http_settings(settings: Settings) -> None:
    """Refuse to serve HTTP unless everything that protects it is configured."""
    problems = []
    if problem := base_url_problem(settings.base_url):
        problems.append(problem)
    if not settings.github_login:
        problems.append("LEVITON_MCP_GITHUB_LOGIN is not set")
    if not settings.github_user_id:
        problems.append("LEVITON_MCP_GITHUB_USER_ID is not set (the account's numeric ID)")
    for uri in settings.extra_redirect_uris:
        if reason := _extra_redirect_problem(uri):
            problems.append(f"LEVITON_MCP_EXTRA_REDIRECT_URIS entry {uri!r} is refused: {reason}")
    if problems:
        raise HomeError(
            errors.AUTH_NOT_CONFIGURED,
            "HTTP mode is refused because it would not be protected: " + "; ".join(problems) + ".",
        )


def build_auth(settings: Settings, oauth: OAuthSecrets, signing_key: str) -> OAuthProxy:
    validate_http_settings(settings)
    # Keep the proxy's encrypted state (client registrations, upstream tokens)
    # under this app's private state directory instead of FastMCP's default.
    ensure_private_dir(settings.oauth_state_dir)
    fastmcp.settings.home = settings.oauth_state_dir

    return HomeOAuthProxy(
        client_id_hosts=client_id_hosts(settings),
        upstream_authorization_endpoint=GITHUB_AUTHORIZE,
        upstream_token_endpoint=GITHUB_TOKEN,
        upstream_client_id=oauth.client_id,
        upstream_client_secret=oauth.client_secret,
        token_verifier=AllowlistedGitHubVerifier(
            login=settings.github_login or "",
            user_id=settings.github_user_id or 0,
            required_scopes=GITHUB_SCOPES,
            cache_ttl_seconds=300,  # otherwise every MCP request costs two GitHub API calls
        ),
        base_url=settings.base_url,
        issuer_url=settings.base_url,
        allowed_client_redirect_uris=allowed_redirect_uris(settings),
        jwt_signing_key=signing_key,
        require_authorization_consent=True,
    )


def load_auth(settings: Settings) -> OAuthProxy:
    """Read the OAuth secrets and build the provider. Raises if anything is missing."""
    validate_http_settings(settings)
    return build_auth(settings, load_oauth_secrets(settings), load_or_create_signing_key(settings))


def host_rules(settings: Settings) -> dict[str, Any]:
    """Only answer requests addressed to the public name or to loopback itself."""
    return {
        "host_origin_protection": True,
        "allowed_hosts": [
            public_host(settings),
            f"127.0.0.1:{settings.http_port}",
            f"localhost:{settings.http_port}",
        ],
        "allowed_origins": [public_origin(settings)],
    }


def _middleware() -> list[Middleware]:
    return [Middleware(RefuseTrailingSlash)]


def http_app(server: FastMCP, settings: Settings) -> Any:
    """The ASGI app, as served. Used by tests to exercise it without a socket."""
    return server.http_app(path=MCP_PATH, middleware=_middleware(), **host_rules(settings))


def run_http(server: FastMCP, settings: Settings) -> None:
    if server.auth is None:
        # Belt and braces: main() never gets here without auth, and must not.
        raise HomeError(errors.AUTH_NOT_CONFIGURED, "Refusing to serve HTTP without auth.")
    _LOGGER.info(
        "Serving MCP on http://%s:%d%s for %s",
        settings.http_host,
        settings.http_port,
        MCP_PATH,
        settings.base_url,
    )
    _LOGGER.info(
        "Sign-in may return to %d built-in callbacks (Claude, Grok, Grok Bot and Cursor, "
        "ChatGPT, Gemini, Muse)%s",
        len(DEFAULT_REDIRECT_URIS),
        f", plus {len(settings.extra_redirect_uris)} extra" if settings.extra_redirect_uris else "",
    )
    server.run(
        transport="http",
        host=settings.http_host,
        port=settings.http_port,
        path=MCP_PATH,
        show_banner=False,
        middleware=_middleware(),
        **host_rules(settings),
    )
