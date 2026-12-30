"""HTTP mode and GitHub sign-in, exercised in-process. No socket is opened."""

import base64
import dataclasses
import hashlib
import logging
import re
import stat
import time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest
from fastmcp.server.auth.auth import AccessToken
from fastmcp.server.auth.providers.github import GitHubTokenVerifier
from fastmcp.server.auth.redirect_validation import validate_redirect_uri

from leviton_mcp import errors, http
from leviton_mcp.config import HTTP_HOST, Settings
from leviton_mcp.errors import HomeError
from leviton_mcp.http import OAuthSecrets, load_oauth_secrets, load_or_create_signing_key
from leviton_mcp.leviton import connect
from leviton_mcp.redact import redact
from leviton_mcp.server import build_server, main

from .conftest import no_op

BASE_URL = "https://home.example.ts.net"
ALLOWED_LOGIN = "octo-owner"
ALLOWED_ID = 4242
FAKE_CLIENT_SECRET = "gh-oauth-secret-not-real"


@pytest.fixture
def http_settings(tmp_path) -> Settings:
    return Settings(
        config_dir=tmp_path / "config",
        state_dir=tmp_path / "state",
        base_url=BASE_URL,
        github_login=ALLOWED_LOGIN,
        github_user_id=ALLOWED_ID,
    )


@pytest.fixture
def brand(cloud, http_settings, clock):
    return connect(http_settings, transport=cloud.transport(), clock=clock, env={}, op_reader=no_op)


@pytest.fixture
def app(brand, http_settings):
    return app_for(brand, http_settings)


@asynccontextmanager
async def serving(app, base_url=BASE_URL):
    """A client talking to the ASGI app directly. Opened inside the test's own task,
    because the app's lifespan cannot be entered and left from different tasks."""
    async with app.router.lifespan_context(app):
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, base_url=base_url) as client:
            yield client


# --- the allowlist ---------------------------------------------------------------------


def github_identity(login: str, user_id: int) -> AccessToken:
    return AccessToken(
        token="gho_upstream",
        client_id=str(user_id),
        scopes=["read:user"],
        claims={"sub": str(user_id), "login": login},
    )


@pytest.mark.parametrize(
    ("login", "user_id", "allowed"),
    [
        (ALLOWED_LOGIN, ALLOWED_ID, True),
        (ALLOWED_LOGIN.upper(), ALLOWED_ID, True),  # GitHub logins are case-insensitive
        ("someone-else", 999, False),
        (ALLOWED_LOGIN, 999, False),  # the login was renamed away and claimed by another account
        ("renamed-owner", ALLOWED_ID, False),  # fail closed until the config is updated
        ("", ALLOWED_ID, False),
    ],
)
async def test_only_the_one_github_account_is_accepted(monkeypatch, login, user_id, allowed):
    async def upstream(self, token):
        return github_identity(login, user_id)

    monkeypatch.setattr(GitHubTokenVerifier, "verify_token", upstream)
    verifier = http.AllowlistedGitHubVerifier(login=ALLOWED_LOGIN, user_id=ALLOWED_ID)
    result = await verifier.verify_token("gho_upstream")
    assert (result is not None) is allowed


async def test_a_token_github_rejects_stays_rejected(monkeypatch):
    async def upstream(self, token):
        return None

    monkeypatch.setattr(GitHubTokenVerifier, "verify_token", upstream)
    verifier = http.AllowlistedGitHubVerifier(login=ALLOWED_LOGIN, user_id=ALLOWED_ID)
    assert await verifier.verify_token("garbage") is None


# --- refusing to run unprotected -----------------------------------------------------------


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"base_url": None}, "LEVITON_MCP_BASE_URL is not set"),
        ({"base_url": "http://home.example.ts.net"}, "must look like https://host"),
        # The address clients are given is not the base URL: the server adds /mcp itself.
        ({"base_url": "https://home.example.ts.net/mcp"}, "must not end in /mcp"),
        ({"base_url": "https://home.example.ts.net:8443/mcp"}, "must not end in /mcp"),
        ({"base_url": "https://home.example.ts.net/home/mcp"}, "must not end in /mcp"),
        ({"base_url": "https://home.example.ts.net/home?x=1"}, "must look like https://host"),
        ({"base_url": "https://home.example.ts.net/home#top"}, "must look like https://host"),
        ({"base_url": "https://home.example.ts.net//home"}, "must look like https://host"),
        ({"base_url": "https://home.example.ts.net/a/../b"}, "must look like https://host"),
        ({"base_url": "https://home.example.ts.net/.well-known"}, "must look like https://host"),
        ({"base_url": "https://owner:pw@home.example.ts.net"}, "must look like https://host"),
        ({"base_url": "https://home.example.ts.net:abc"}, "must look like https://host"),
        ({"base_url": "https://home.example.ts.net:99999"}, "must look like https://host"),
        ({"base_url": "https://home.example.ts.net:/home"}, "must look like https://host"),
        ({"base_url": "https://ho me.example.ts.net/home"}, "must look like https://host"),
        ({"base_url": "https://h\u00f4me.example.ts.net"}, "must look like https://host"),
        ({"base_url": "https://[::1"}, "must look like https://host"),
        ({"base_url": "https://[::1]:8443"}, "must look like https://host"),
        ({"base_url": "https://home.example.ts.net/MCP"}, "must not end in /mcp"),
        ({"base_url": "https://home.example.ts.net/home/Mcp"}, "must not end in /mcp"),
        # A prefix that is one of the server's own addresses would take that address
        # away from another server on the same host name.
        ({"base_url": "https://home.example.ts.net/auth"}, "must not use /auth"),
        ({"base_url": "https://home.example.ts.net/Token/home"}, "must not use /token"),
        ({"base_url": "https://home.example.ts.net/consent"}, "must not use /consent"),
        ({"github_login": None}, "LEVITON_MCP_GITHUB_LOGIN"),
        ({"github_user_id": None}, "LEVITON_MCP_GITHUB_USER_ID"),
    ],
)
def test_http_mode_is_refused_when_not_fully_configured(tmp_path, overrides, expected):
    values = {
        "config_dir": tmp_path / "c",
        "state_dir": tmp_path / "s",
        "base_url": BASE_URL,
        "github_login": ALLOWED_LOGIN,
        "github_user_id": ALLOWED_ID,
    } | overrides
    with pytest.raises(HomeError) as raised:
        http.validate_http_settings(Settings(**values))
    assert raised.value.code == errors.AUTH_NOT_CONFIGURED
    assert expected in raised.value.message


def test_run_http_refuses_a_server_without_auth(brand, http_settings):
    with pytest.raises(HomeError) as raised:
        http.run_http(build_server(brand, http_settings), http_settings)
    assert "without auth" in raised.value.message


def test_main_exits_instead_of_serving_http_unprotected(monkeypatch, tmp_path):
    for name in ("LEVITON_MCP_BASE_URL", "LEVITON_MCP_GITHUB_LOGIN", "LEVITON_MCP_GITHUB_USER_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "c"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "s"))
    monkeypatch.setattr(http, "run_http", lambda *a, **k: pytest.fail("must not serve"))
    with pytest.raises(SystemExit) as raised:
        main(["--transport", "http"])
    assert raised.value.code == 2


def test_main_holds_the_network_libraries_loggers_at_warning(monkeypatch, tmp_path):
    """At DEBUG the HTTP libraries log URLs with the token, and the websocket library logs
    every frame, the live connection's sign-in (which holds the token) included."""
    test_main_exits_instead_of_serving_http_unprotected(monkeypatch, tmp_path)
    for name in ("httpx2", "httpcore2", "websockets"):
        assert logging.getLogger(name).level == logging.WARNING, name


def test_main_takes_the_library_off_its_slow_log_handler(monkeypatch, tmp_path):
    """FastMCP's default handler highlights each line with patterns that are quadratic on
    a long run, and an unauthenticated caller chooses what some lines hold."""
    test_main_exits_instead_of_serving_http_unprotected(monkeypatch, tmp_path)
    handlers = logging.getLogger("fastmcp").handlers
    assert handlers
    assert all(type(handler) is logging.StreamHandler for handler in handlers), handlers
    logger = logging.getLogger("fastmcp.test")
    started = time.monotonic()
    logger.info("Unregistered client_id=%s", "7" * 200_000)
    assert time.monotonic() - started < 2


def test_missing_oauth_secrets_are_a_clean_error(http_settings):
    with pytest.raises(HomeError) as raised:
        load_oauth_secrets(http_settings, {}, lambda ref, token=None: pytest.fail("no op"))
    assert "LEVITON_MCP_GITHUB_CLIENT_ID" in raised.value.message


def test_oauth_secrets_resolve_like_the_others_and_are_scrubbed(http_settings):
    env = {
        "LEVITON_MCP_GITHUB_CLIENT_ID": "Ov23liFAKE",
        "LEVITON_MCP_GITHUB_CLIENT_SECRET": "op://example-vault/oauth-app/client secret",
    }
    secrets = load_oauth_secrets(http_settings, env, lambda ref, token=None: FAKE_CLIENT_SECRET)
    assert secrets.client_secret == FAKE_CLIENT_SECRET
    assert repr(secrets) == "OAuthSecrets(***)"
    assert FAKE_CLIENT_SECRET not in redact(f"exchange failed with {FAKE_CLIENT_SECRET}")


def test_the_listen_address_is_loopback_unless_a_container_asks_for_every_interface():
    assert HTTP_HOST == "127.0.0.1"
    ignored = Settings.from_env({"LEVITON_MCP_HOST": "0.0.0.0", "HOST": "0.0.0.0"})  # noqa: S104
    assert ignored.http_host == "127.0.0.1"
    assert ignored.http_port == 8766
    container = Settings.from_env({"LEVITON_MCP_HTTP_HOST": "0.0.0.0"})  # noqa: S104
    assert container.http_host == "0.0.0.0"  # noqa: S104


@pytest.mark.parametrize("value", ["192.0.2.7", "localhost", "::", "127.0.0.1:8766"])
def test_any_other_listen_address_is_refused(value):
    with pytest.raises(HomeError) as raised:
        Settings.from_env({"LEVITON_MCP_HTTP_HOST": value})
    assert raised.value.code == errors.AUTH_NOT_CONFIGURED
    assert "LEVITON_MCP_HTTP_HOST" in raised.value.message


def test_signing_key_is_created_once_private_and_reused(http_settings):
    first = load_or_create_signing_key(http_settings)
    assert len(first) >= 48
    assert stat.S_IMODE(http_settings.signing_key_path.stat().st_mode) == 0o600
    assert load_or_create_signing_key(http_settings) == first
    http_settings.signing_key_path.chmod(0o644)
    with pytest.raises(HomeError):
        load_or_create_signing_key(http_settings)


def test_oauth_state_lives_in_the_private_state_dir(app, http_settings):
    assert stat.S_IMODE(http_settings.oauth_state_dir.stat().st_mode) == 0o700
    assert any(http_settings.oauth_state_dir.rglob("*"))


# --- what an outside caller sees -------------------------------------------------------------


async def test_no_token_gets_401_and_a_pointer_to_the_sign_in_metadata(app, cloud):
    async with serving(app) as web:
        reply = await web.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert reply.status_code == 401
        challenge = reply.headers["www-authenticate"]
        assert challenge.startswith("Bearer")
        assert (
            f'resource_metadata="{BASE_URL}/.well-known/oauth-protected-resource/mcp"' in challenge
        )
        assert cloud.sent == []  # nothing reached the brand


@pytest.mark.parametrize("token", ["nope", "gho_looks_like_github", "a.b.c"])
async def test_a_made_up_token_gets_401(app, cloud, token):
    async with serving(app) as web:
        reply = await web.post("/mcp", json={}, headers={"Authorization": f"Bearer {token}"})
        assert reply.status_code == 401
        assert cloud.sent == []


async def test_get_and_delete_on_the_mcp_endpoint_also_need_a_token(app):
    async with serving(app) as web:
        assert (await web.get("/mcp")).status_code == 401
        assert (await web.delete("/mcp")).status_code == 401


async def test_discovery_documents_match_what_claude_requires(app):
    async with serving(app) as web:
        resource = (await web.get("/.well-known/oauth-protected-resource/mcp")).json()
        assert resource["resource"] == f"{BASE_URL}/mcp"  # must equal the MCP URL exactly
        assert resource["authorization_servers"] == [f"{BASE_URL}/"]

        server = (await web.get("/.well-known/oauth-authorization-server")).json()
        assert server["code_challenge_methods_supported"] == ["S256"]
        assert server["registration_endpoint"] == f"{BASE_URL}/register"
        assert server["token_endpoint"] == f"{BASE_URL}/token"
        assert FAKE_CLIENT_SECRET not in str(server) + str(resource)


def registration(redirect_uri: str) -> dict:
    return {
        "client_name": "Claude",
        "redirect_uris": [redirect_uri],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
    }


# --- the built-in callbacks, one array for every platform -----------------------------------

# One real-looking address for each entry of the default list. A `*` becomes a port or an id.
DEFAULT_CALLBACKS = [
    "https://claude.ai/api/mcp/auth_callback",
    "https://claude.com/api/mcp/auth_callback",
    "http://localhost:3118/callback",
    "http://127.0.0.1:51234/callback",
    "https://grok.com/connectors-oauth-exchange-code/",
    "https://www.cursor.com/agents/mcp/oauth/callback",
    "cursor://anysphere.cursor-mcp/oauth/callback",
    "https://chatgpt.com/connector_platform_oauth_redirect",
    "https://chatgpt.com/connector/oauth/abc123",
    "https://oauth-redirect.googleusercontent.com/r/user_bound_custom-mcp-100000000000000000001-mcp_example_com",
    "https://oauth-redirect.googleusercontent.com/a/user_bound_custom-mcp-0123456789abcdef01234567",
    "https://oauth-redirect-sandbox.googleusercontent.com/r/user_bound_custom-mcp-0123456789abcdef01234567",
    "https://oauth-redirect-sandbox.googleusercontent.com/a/user_bound_custom-mcp-0123456789abcdef01234567",
    "https://oauth-redirect-test.googleusercontent.com/r/user_bound_custom-mcp-0123456789abcdef01234567",
    "https://oauth-redirect-test.googleusercontent.com/a/user_bound_custom-mcp-0123456789abcdef01234567",
    "http://localhost:40123/oauth/callback",
    "https://agent.meta.ai/api/hatch/oauth/callback",
]

NEAR_MISSES = [
    # another host, a look-alike, a suffix, a sub-domain, the sandbox and test relays
    "https://evil.example/api/mcp/auth_callback",
    "https://claude.ai.evil.example/api/mcp/auth_callback",
    "https://evilclaude.ai/api/mcp/auth_callback",
    "https://grok.com.evil.example/connectors-oauth-exchange-code/",
    "https://x.grok.com/connectors-oauth-exchange-code/",
    "https://cursor.com/agents/mcp/oauth/callback",
    "https://www.cursor.com.evil.example/agents/mcp/oauth/callback",
    "https://evil.chatgpt.com/connector/oauth/abc123",
    "https://chatgpt.com.evil.example/connector/oauth/abc123",
    "https://oauth-redirect-staging.googleusercontent.com/r/user_bound_custom-mcp-100000000000000000001-mcp_example_com",
    "https://googleusercontent.com/r/user_bound_custom-mcp-100000000000000000001-mcp_example_com",
    "https://other.googleusercontent.com/r/user_bound_custom-mcp-100000000000000000001-mcp_example_com",
    "https://muse.ai/api/hatch/oauth/callback",
    "https://meta.ai/api/hatch/oauth/callback",
    "https://evil.agent.meta.ai/api/hatch/oauth/callback",
    "https://agent.meta.ai.evil.example/api/hatch/oauth/callback",
    "cursor://evil/oauth/callback",
    "cursor://anysphere.cursor-mcp.evil/oauth/callback",
    "grokbot://mcp/oauth/callback",  # the retired callback stays refused
    # credentials in front of the host, either way round
    "https://evil.example@chatgpt.com/connector/oauth/abc123",
    "https://chatgpt.com@evil.example/connector/oauth/abc123",
    "https://grok.com:pw@evil.example/connectors-oauth-exchange-code/",
    "http://localhost@evil.example/oauth/callback",
    "http://127.0.0.1:3000@evil.example/callback",
    "https://chatgpt.com\\@evil.example/connector/oauth/abc123",
    # the wrong scheme or port
    "http://chatgpt.com/connector_platform_oauth_redirect",
    "http://grok.com/connectors-oauth-exchange-code/",
    "http://agent.meta.ai/api/hatch/oauth/callback",
    "http://oauth-redirect.googleusercontent.com/r/user_bound_custom-mcp-100000000000000000001-mcp_example_com",
    "https://localhost:3000/callback",
    "https://127.0.0.1:3000/oauth/callback",
    "https://chatgpt.com:8443/connector_platform_oauth_redirect",
    "https://agent.meta.ai:8443/api/hatch/oauth/callback",
    # extra or missing path
    "https://claude.ai/api/mcp/auth_callback/x",
    "https://grok.com/connectors-oauth-exchange-code",
    "https://grok.com/connectors-oauth-exchange-code/x",
    "https://chatgpt.com/connector_platform_oauth_redirect/",
    "https://chatgpt.com/connector_platform_oauth_redirect/x",
    "https://chatgpt.com/connector/oauth",
    "https://chatgpt.com/connector/oauthx/abc123",
    "https://chatgpt.com/connector/abc123",
    "https://chatgpt.com/other/oauth/abc123",
    "https://oauth-redirect.googleusercontent.com/r",
    "https://oauth-redirect.googleusercontent.com/rx/user_bound_custom-mcp-100000000000000000001-mcp_example_com",
    "https://oauth-redirect.googleusercontent.com/b/user_bound_custom-mcp-100000000000000000001-mcp_example_com",
    "https://oauth-redirect.googleusercontent.com/user_bound_custom-mcp-100000000000000000001-mcp_example_com",
    # the relay is Google's for every developer's project; only the connector prefix is allowed
    "https://oauth-redirect.googleusercontent.com/r/any-developers-project",
    "https://oauth-redirect.googleusercontent.com/r/",
    "https://oauth-redirect.googleusercontent.com/a/com.example.app",
    "https://oauth-redirect-sandbox.googleusercontent.com/r/any-developers-project",
    "https://oauth-redirect-test.googleusercontent.com/r/any-developers-project",
    "https://oauth-redirect-sandbox.googleusercontent.com/a/com.example.app",
    "https://oauth-redirect-test.googleusercontent.com/a/com.example.app",
    # without the final hyphen
    "https://oauth-redirect.googleusercontent.com/r/user_bound_custom-mcp",
    "https://oauth-redirect.googleusercontent.com/r/user_bound_customXmcp-abc",
    "https://oauth-redirect.googleusercontent.com/r/user_bound_custom-mcp-abc/../../evil",
    # Gemini CLI builds localhost only
    "http://127.0.0.1:40123/oauth/callback",
    # an exact entry takes no query
    "https://claude.ai/api/mcp/auth_callback?x=1",
    "https://grok.com/connectors-oauth-exchange-code/?x=1",
    "https://agent.meta.ai/api/hatch/oauth/callback/x",
    "https://agent.meta.ai/api/hatch/oauth",
    "cursor://anysphere.cursor-mcp/oauth/callback/x",
    "http://localhost:3000/oauth/callback/x",
    "http://localhost:3000/oauth/callbackx",
    "http://localhost:3000/oauth",
    "http://localhost:3000/",
    # climbing out of a prefix, spelled every way
    "https://chatgpt.com/connector/oauth/../../evil",
    "https://chatgpt.com/connector/oauth/%2e%2e/%2e%2e/evil",
    "https://chatgpt.com/connector/oauth/.%2E/evil",
    "https://chatgpt.com/connector/oauth/abc123/%2e%2e%2f%2e%2e%2fevil",
    "https://chatgpt.com/connector/oauth/abc123\\..\\..\\evil",
    "https://oauth-redirect.googleusercontent.com/r/../evil",
    "https://oauth-redirect.googleusercontent.com/r/user_bound_custom-mcp-%2e%2e/%2e%2e/evil",
    "https://oauth-redirect.googleusercontent.com/r/user_bound_custom-mcp-abc\\..\\..\\evil",
    "http://localhost:3000/oauth/../oauth/callback/../../evil",
    # a fragment is never part of a callback
    "https://chatgpt.com/connector/oauth/abc123#frag",
    "https://chatgpt.com/connector_platform_oauth_redirect#frag",
    "http://localhost:3000/oauth/callback#frag",
    # the unsafe schemes
    "javascript:alert(1)",
    "data:text/html,x",
    "file:///etc/passwd",
]


# A dot-segment that resolves to an allowed address is resolved by the sign-in library
# before it checks. What is stored, and what sign-in then returns to, is the resolved
# address: still the allowed one.
REWRITTEN = {
    "http://localhost:3000/x/../callback": "http://localhost:3000/callback",
    "https://claude.ai/api/mcp/../mcp/auth_callback": "https://claude.ai/api/mcp/auth_callback",
    "https://chatgpt.com/connector/oauth/abc123/..": "https://chatgpt.com/connector/oauth/",
    "https://chatgpt.com/connector/oauth/abc123/%2e%2e": "https://chatgpt.com/connector/oauth/",
}


def app_for(brand, settings):
    auth = http.build_auth(settings, OAuthSecrets("Ov23liFAKE", FAKE_CLIENT_SECRET), "k" * 64)
    return http.http_app(build_server(brand, settings, auth), settings)


def test_every_default_callback_has_a_test_address():
    for pattern in http.DEFAULT_REDIRECT_URIS:
        assert any(validate_redirect_uri(address, [pattern]) for address in DEFAULT_CALLBACKS), (
            pattern
        )


def test_no_default_callback_has_a_wildcard_in_its_host_or_scheme():
    for uri in http.DEFAULT_REDIRECT_URIS:
        scheme, _, rest = uri.partition("://")
        host = rest.split("/")[0]
        assert "*" not in scheme, uri
        assert "*" not in host.rsplit(":", 1)[0], uri  # only a port may be a wildcard
        if "*" in host:
            assert host.endswith(":*") and host.split(":")[0] in ("localhost", "127.0.0.1"), uri
        assert scheme != "http" or host.startswith(("localhost:", "127.0.0.1:")), uri


@pytest.mark.parametrize("redirect_uri", DEFAULT_CALLBACKS)
async def test_every_default_callback_can_register(app, redirect_uri):
    async with serving(app) as web:
        assert (await web.post("/register", json=registration(redirect_uri))).status_code == 201


@pytest.mark.parametrize("redirect_uri", NEAR_MISSES)
async def test_a_near_miss_cannot_register(app, redirect_uri):
    async with serving(app) as web:
        reply = await web.post("/register", json=registration(redirect_uri))
    assert reply.status_code == 400, redirect_uri
    assert reply.json()["error"] == "invalid_redirect_uri"


@pytest.mark.parametrize(("spelled", "stored"), REWRITTEN.items())
async def test_a_dot_segment_is_resolved_before_it_is_stored(app, spelled, stored):
    async with serving(app) as web:
        reply = await web.post("/register", json=registration(spelled))
        assert reply.status_code == 201
        assert [str(uri) for uri in reply.json()["redirect_uris"]] == [stored]
        assert validate_redirect_uri(stored, http.DEFAULT_REDIRECT_URIS)


@pytest.mark.parametrize("redirect_uri", NEAR_MISSES)
async def test_a_near_miss_is_refused_when_sign_in_starts_too(app, redirect_uri):
    """The library checks again at /authorize. With an allow-list set it checks the whole
    list, not the client's own registration."""
    async with serving(app) as web:
        client_id = (await web.post("/register", json=registration(DEFAULT_CALLBACKS[0]))).json()[
            "client_id"
        ]
        started = await start_sign_in(web, client_id, redirect_uri)
    assert started.status_code == 400, redirect_uri
    assert "/consent" not in started.headers.get("location", "")


GEMINI_CALLBACKS = [uri for uri in DEFAULT_CALLBACKS if "googleusercontent" in uri]


async def test_geminis_six_callbacks_register_in_one_request(app):
    """The library refuses the whole request for one address that is not on the list."""
    assert len(GEMINI_CALLBACKS) == 6
    async with serving(app) as web:
        body = registration("x") | {"redirect_uris": GEMINI_CALLBACKS}
        reply = await web.post("/register", json=body)
        assert reply.status_code == 201, reply.text
        started = await start_sign_in(web, reply.json()["client_id"], GEMINI_CALLBACKS[0])
        assert started.status_code == 302

        body["redirect_uris"] = [
            *GEMINI_CALLBACKS,
            "https://oauth-redirect.googleusercontent.com/r/any-developers-project",
        ]
        assert (await web.post("/register", json=body)).status_code == 400


async def test_grok_bots_three_callbacks_register_in_one_request(app):
    body = registration("x") | {
        "redirect_uris": [
            "cursor://anysphere.cursor-mcp/oauth/callback",
            "https://www.cursor.com/agents/mcp/oauth/callback",
            "http://localhost:8787/callback",
        ]
    }
    async with serving(app) as web:
        reply = await web.post("/register", json=body)
    assert reply.status_code == 201, reply.text


@pytest.mark.parametrize("redirect_uri", DEFAULT_CALLBACKS)
async def test_sign_in_starts_for_every_default_callback(app, redirect_uri):
    async with serving(app) as web:
        client_id = (await web.post("/register", json=registration(redirect_uri))).json()[
            "client_id"
        ]
        started = await start_sign_in(web, client_id, redirect_uri)
    assert started.status_code == 302, redirect_uri
    assert started.headers["location"].startswith(f"{BASE_URL}/consent?")


async def test_the_old_grok_bot_setting_is_ignored_and_the_server_still_starts(
    brand, http_settings
):
    """Live env files may still set it: it must not stop the server or change the list."""
    env = {"LEVITON_MCP_ALLOW_GROKBOT": "true", "LEVITON_MCP_EXTRA_REDIRECT_URIS": ""}
    parsed = Settings.from_env(env)
    assert not hasattr(parsed, "allow_grokbot")
    settings = dataclasses.replace(http_settings, extra_redirect_uris=parsed.extra_redirect_uris)
    http.validate_http_settings(settings)
    assert http.allowed_redirect_uris(settings) == http.DEFAULT_REDIRECT_URIS
    async with serving(app_for(brand, settings)) as web:
        for uri in DEFAULT_CALLBACKS:
            assert (await web.post("/register", json=registration(uri))).status_code == 201, uri
        assert (await web.post("/mcp", json={})).status_code == 401


async def test_the_built_in_callbacks_do_not_change_who_may_sign_in(app):
    async with serving(app) as web:
        for uri in DEFAULT_CALLBACKS:
            assert (await web.post("/register", json=registration(uri))).status_code == 201
        assert (await web.post("/mcp", json={})).status_code == 401


async def test_an_extra_callback_adds_to_the_defaults(brand, http_settings):
    extra = "https://assistant.example/mcp/oauth/callback"
    settings = dataclasses.replace(http_settings, extra_redirect_uris=(extra,))
    assert http.allowed_redirect_uris(settings) == [*http.DEFAULT_REDIRECT_URIS, extra]
    async with serving(app_for(brand, settings)) as web:
        assert (await web.post("/register", json=registration(extra))).status_code == 201
        for uri in ("https://assistant.example/somewhere/else", *DEFAULT_CALLBACKS):
            expected = 201 if uri in DEFAULT_CALLBACKS else 400
            assert (await web.post("/register", json=registration(uri))).status_code == expected


@pytest.mark.parametrize(
    ("uri", "reason"),
    [
        ("https://*.example/cb", "wildcards"),
        ("https://assistant.example/*", "wildcards"),
        ("http://assistant.example/cb", "plain http"),
        ("javascript:alert(1)", "scheme"),
        ("https://user:pw@assistant.example/cb", "credentials"),
        ("not a url", "not a full URL"),
    ],
)
def test_unsafe_extra_callbacks_stop_the_server_from_starting(http_settings, uri, reason):
    settings = dataclasses.replace(http_settings, extra_redirect_uris=(uri,))
    with pytest.raises(HomeError) as raised:
        http.validate_http_settings(settings)
    assert reason in raised.value.message


def test_extra_callbacks_are_read_from_a_comma_separated_setting():
    settings = Settings.from_env(
        {"LEVITON_MCP_EXTRA_REDIRECT_URIS": " https://a.example/cb , myapp://oauth/cb ,"}
    )
    assert settings.extra_redirect_uris == ("https://a.example/cb", "myapp://oauth/cb")


def test_a_base_url_with_a_port_is_accepted(http_settings):
    settings = dataclasses.replace(http_settings, base_url="https://home.example.ts.net:8443")
    http.validate_http_settings(settings)
    assert http.host_rules(settings)["allowed_hosts"][0] == "home.example.ts.net:8443"


# --- behind a reverse proxy that shares one host name between servers -------------------------

PREFIXED_URL = f"{BASE_URL}/home"


@pytest.fixture
def prefixed_settings(http_settings) -> Settings:
    return dataclasses.replace(http_settings, base_url=PREFIXED_URL)


def test_a_base_url_with_a_path_prefix_is_accepted(prefixed_settings):
    http.validate_http_settings(prefixed_settings)
    rules = http.host_rules(prefixed_settings)
    assert rules["allowed_hosts"][0] == "home.example.ts.net"
    # A browser's Origin header never carries a path.
    assert rules["allowed_origins"] == [BASE_URL]


def test_a_trailing_slash_on_the_base_url_is_dropped():
    settings = Settings.from_env({"LEVITON_MCP_BASE_URL": f"{PREFIXED_URL}/"})
    assert settings.base_url == PREFIXED_URL


async def test_under_a_prefix_every_advertised_address_carries_it(brand, prefixed_settings):
    """The proxy strips the prefix before forwarding, so the app's own routes stay at the
    root, but every address it hands to a client must be the public one."""
    async with serving(app_for(brand, prefixed_settings)) as web:
        reply = await web.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert reply.status_code == 401
        # RFC 9728 puts the well-known part before the path, so this one address is
        # outside the prefix and the proxy must route it here by itself.
        metadata_path = "/.well-known/oauth-protected-resource/home/mcp"
        assert f'resource_metadata="{BASE_URL}{metadata_path}"' in reply.headers["www-authenticate"]

        resource = (await web.get(metadata_path)).json()
        assert resource["resource"] == f"{PREFIXED_URL}/mcp"
        assert resource["authorization_servers"] == [PREFIXED_URL]

        server = (await web.get("/.well-known/oauth-authorization-server")).json()
        assert server["issuer"] == PREFIXED_URL
        assert server["authorization_endpoint"] == f"{PREFIXED_URL}/authorize"
        assert server["token_endpoint"] == f"{PREFIXED_URL}/token"
        assert server["registration_endpoint"] == f"{PREFIXED_URL}/register"


PUBLIC_HOST = {"Host": "home.example.ts.net"}


@pytest.mark.parametrize(
    ("headers", "allowed"),
    [
        (PUBLIC_HOST, True),  # a client that is a server sends no Origin
        (PUBLIC_HOST | {"Origin": BASE_URL}, True),
        (PUBLIC_HOST | {"Origin": PREFIXED_URL}, False),  # not an origin: it has a path
        (PUBLIC_HOST | {"Origin": "https://evil.example"}, False),
        ({"Host": "evil.example"}, False),
    ],
)
async def test_under_a_prefix_the_host_rules_still_hold(brand, prefixed_settings, headers, allowed):
    # As the reverse proxy delivers a request: plain http on loopback, with the public
    # name in Host. Over https the library would also admit any Origin equal to the
    # request's own, and the list of allowed origins would never be consulted.
    async with serving(app_for(brand, prefixed_settings), "http://127.0.0.1:8766") as web:
        reply = await web.post(
            "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers=headers
        )
    if allowed:
        assert reply.status_code == 401  # past the host rules, stopped at sign-in
    else:
        assert reply.status_code in (400, 403, 421), reply.status_code


def test_the_public_host_is_compared_the_way_the_sign_in_library_writes_it(http_settings):
    """The library lower-cases the host and drops port 443 in every address it hands out."""
    settings = dataclasses.replace(http_settings, base_url="https://HOME.Example.ts.net:443/home")
    http.validate_http_settings(settings)
    rules = http.host_rules(settings)
    assert rules["allowed_hosts"][0] == "home.example.ts.net"
    assert rules["allowed_origins"] == [BASE_URL]


@pytest.mark.parametrize(
    "base_url",
    [
        BASE_URL,
        f"{BASE_URL}:8443",
        PREFIXED_URL,
        f"{BASE_URL}/a/b-c_d",
        "https://HOME.Example.ts.net:443/home",
        "https://192.0.2.7",
    ],
)
def test_a_base_url_this_server_accepts_is_one_the_sign_in_library_accepts(http_settings, base_url):
    """Otherwise the server would die with a traceback instead of a clean refusal."""
    settings = dataclasses.replace(http_settings, base_url=base_url)
    http.validate_http_settings(settings)
    http.build_auth(settings, OAuthSecrets("Ov23liFAKE", FAKE_CLIENT_SECRET), "k" * 64)


async def test_under_a_prefix_sign_in_keeps_the_prefix_all_the_way_to_github(
    brand, prefixed_settings
):
    """The browser's steps: each redirect stays under the prefix, and GitHub is told to
    come back to the callback under it."""
    callback = "https://claude.ai/api/mcp/auth_callback"
    challenge = base64.urlsafe_b64encode(hashlib.sha256(b"v" * 64).digest()).rstrip(b"=")
    async with serving(app_for(brand, prefixed_settings)) as web:
        client = (await web.post("/register", json=registration(callback))).json()
        started = await web.get(
            "/authorize",
            params={
                "response_type": "code",
                "client_id": client["client_id"],
                "redirect_uri": callback,
                "code_challenge": challenge.decode(),
                "code_challenge_method": "S256",
                "state": "made-up-state",
            },
        )
        assert started.status_code == 302
        assert started.headers["location"].startswith(f"{PREFIXED_URL}/consent?")

        # The proxy strips the prefix, so the app is asked for /consent.
        query = parse_qs(urlsplit(started.headers["location"]).query)
        page = await web.get("/consent", params=query)
        assert page.status_code == 200
        fields = dict(re.findall(r'name="(txn_id|csrf_token)" value="([^"]*)"', page.text))
        approved = await web.post("/consent", data=fields | {"action": "approve"})
        assert approved.status_code == 302
        github = urlsplit(approved.headers["location"])
        assert github.netloc == "github.com"
        assert parse_qs(github.query)["redirect_uri"] == [f"{PREFIXED_URL}/auth/callback"]


async def test_the_addresses_a_reverse_proxy_must_route_are_the_ones_served(brand, http_settings):
    """Three addresses fall outside the prefix, and the README tells a reverse proxy to
    route each by name. If a library upgrade moved one, nothing else would notice until
    sign-in failed."""
    shared = f"{BASE_URL}/leviton"
    settings = dataclasses.replace(http_settings, base_url=shared)
    # Public address -> the address the proxy forwards it to, as the README gives them.
    routed = {
        "/.well-known/oauth-protected-resource/leviton/mcp": (
            "/.well-known/oauth-protected-resource/leviton/mcp"
        ),
        "/.well-known/oauth-authorization-server/leviton": (
            "/.well-known/oauth-authorization-server"
        ),
        "/.well-known/openid-configuration/leviton": "/.well-known/oauth-authorization-server",
    }
    readme = (Path(__file__).parent.parent / "README.md").read_text(encoding="utf-8")
    # The trailing slash on proxy_pass is what strips the prefix.
    assert re.search(
        r"location /leviton/ \{[^\n]*\n    proxy_pass http://127\.0\.0\.1:8766/;", readme
    )
    for public, forwarded in routed.items():
        assert f"location = {public} {{" in readme, public
        suffix = "" if forwarded == public else forwarded
        assert f"location = {public} {{\n    proxy_pass http://127.0.0.1:8766{suffix};" in readme
    async with serving(app_for(brand, settings)) as web:
        challenge = (await web.post("/mcp", json={})).headers["www-authenticate"]
        announced = re.search(r'resource_metadata="([^"]+)"', challenge).group(1)
        assert urlsplit(announced).path in routed
        for public, forwarded in routed.items():
            reply = await web.get(forwarded)
            assert reply.status_code == 200, public
        # RFC 8414: the well-known part goes in front of the issuer's own path.
        document = routed["/.well-known/oauth-authorization-server/leviton"]
        assert (await web.get(document)).json()["issuer"] == shared


def test_the_sign_in_callback_is_the_base_url_plus_auth_callback(brand, http_settings):
    auth = http.build_auth(http_settings, OAuthSecrets("Ov23liFAKE", FAKE_CLIENT_SECRET), "k" * 64)
    assert str(auth._redirect_path) == "/auth/callback"


@pytest.mark.parametrize(
    "headers",
    [
        {"Host": "evil.example"},
        {"Host": "home.example.ts.net.evil.example"},
        {"Host": "192.0.2.7"},  # FastMCP matches host names only, and always admits loopback
        {"Origin": "https://evil.example"},
        {"Origin": "http://home.example.ts.net"},
    ],
)
async def test_a_request_with_a_foreign_host_or_origin_is_refused(app, cloud, headers):
    async with serving(app) as web:
        reply = await web.post(
            "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers=headers
        )
    assert reply.status_code in (400, 403, 421), reply.status_code
    assert cloud.sent == []


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Host": "127.0.0.1:8766"},
        {"Host": "localhost:8766"},
        {"Origin": "https://home.example.ts.net"},
    ],
)
async def test_the_public_host_loopback_and_own_origin_reach_sign_in(app, headers):
    async with serving(app) as web:
        reply = await web.post(
            "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers=headers
        )
    assert reply.status_code == 401  # past the host rules, stopped at sign-in


# --- sign-in, start to finish, with GitHub stubbed -------------------------------------------

CLAUDE_CALLBACK = "https://claude.ai/api/mcp/auth_callback"
CODE_VERIFIER = "v" * 64


class FakeGitHub:
    """Stands in for GitHub's token endpoint: any code buys the same GitHub token."""

    async def fetch_token(self, url, **params):
        return {"access_token": "gho_upstream", "token_type": "bearer", "scope": "read:user"}

    async def aclose(self):
        pass


def sign_in_app(monkeypatch, brand, settings, *, login=ALLOWED_LOGIN, user_id=ALLOWED_ID):
    """The app, with GitHub saying that `login` is the account that signed in."""
    auth = http.build_auth(settings, OAuthSecrets("Ov23liFAKE", FAKE_CLIENT_SECRET), "k" * 64)
    monkeypatch.setattr(auth, "_create_upstream_oauth_client", FakeGitHub)

    async def upstream(self, token):
        return github_identity(login, user_id) if token == "gho_upstream" else None

    monkeypatch.setattr(GitHubTokenVerifier, "verify_token", upstream)
    return auth, http.http_app(build_server(brand, settings, auth), settings)


async def start_sign_in(web, client_id, callback=CLAUDE_CALLBACK):
    challenge = base64.urlsafe_b64encode(hashlib.sha256(CODE_VERIFIER.encode()).digest())
    return await web.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": callback,
            "code_challenge": challenge.rstrip(b"=").decode(),
            "code_challenge_method": "S256",
            "state": "made-up-state",
        },
    )


async def sign_in(web, client_id):
    """Every step a client and a browser take. Returns the code and the token reply."""
    started = await start_sign_in(web, client_id)
    assert started.status_code == 302, started.text
    query = parse_qs(urlsplit(started.headers["location"]).query)
    page = await web.get("/consent", params=query)
    fields = dict(re.findall(r'name="(txn_id|csrf_token)" value="([^"]*)"', page.text))
    approved = await web.post("/consent", data=fields | {"action": "approve"})
    transaction = parse_qs(urlsplit(approved.headers["location"]).query)["state"][0]
    back = await web.get("/auth/callback", params={"code": "from-github", "state": transaction})
    assert back.status_code == 302, back.text
    code = parse_qs(urlsplit(back.headers["location"]).query)["code"][0]
    return code, await redeem(web, client_id, code)


async def redeem(web, client_id, code):
    return await web.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": CLAUDE_CALLBACK,
            "client_id": client_id,
            "code_verifier": CODE_VERIFIER,
        },
    )


async def registration_lifetime(auth, client_id) -> float | None:
    _, seconds = await auth._client_store.ttl(key=client_id)
    return seconds


async def test_the_allowed_account_signs_in_and_its_token_is_accepted(
    monkeypatch, brand, http_settings
):
    auth, app = sign_in_app(monkeypatch, brand, http_settings)
    async with serving(app) as web:
        client_id = (await web.post("/register", json=registration(CLAUDE_CALLBACK))).json()[
            "client_id"
        ]
        _, reply = await sign_in(web, client_id)
        assert reply.status_code == 200, reply.text
        token = reply.json()["access_token"]
        called = await web.post("/mcp", json={}, headers={"Authorization": f"Bearer {token}"})
        assert called.status_code != 401


async def test_another_github_account_is_given_no_token(monkeypatch, brand, http_settings):
    """The library would issue one and leave the refusal to the first request."""
    auth, app = sign_in_app(monkeypatch, brand, http_settings, login="someone-else", user_id=7)
    issued = []
    issuer = auth.jwt_issuer
    monkeypatch.setattr(issuer, "issue_access_token", lambda **kw: issued.append(kw))
    async with serving(app) as web:
        client_id = (await web.post("/register", json=registration(CLAUDE_CALLBACK))).json()[
            "client_id"
        ]
        code, reply = await sign_in(web, client_id)
        assert reply.status_code == 401, reply.text  # how the library answers invalid_grant
        assert reply.json()["error"] == "invalid_grant"
        assert "access_token" not in reply.text
        # The code is spent, so it cannot be tried again once the account is allowed.
        assert (await redeem(web, client_id, code)).status_code == 401
        assert await auth._code_store.get(key=code) is None
    assert issued == []


async def test_a_registration_nobody_signs_in_with_lasts_a_day(monkeypatch, brand, http_settings):
    auth, app = sign_in_app(monkeypatch, brand, http_settings, login="someone-else", user_id=7)
    async with serving(app) as web:
        client_id = (await web.post("/register", json=registration(CLAUDE_CALLBACK))).json()[
            "client_id"
        ]
        day = http.UNUSED_REGISTRATION_SECONDS
        assert day == 24 * 60 * 60
        assert day - 60 < await registration_lifetime(auth, client_id) <= day
        # A sign-in that is refused does not make it last longer.
        await sign_in(web, client_id)
        assert await registration_lifetime(auth, client_id) <= day


async def test_a_registration_the_owner_signed_in_with_outlasts_its_token(
    monkeypatch, brand, http_settings
):
    auth, app = sign_in_app(monkeypatch, brand, http_settings)
    async with serving(app) as web:
        client_id = (await web.post("/register", json=registration(CLAUDE_CALLBACK))).json()[
            "client_id"
        ]
        _, reply = await sign_in(web, client_id)
        assert reply.json()["expires_in"] <= 366 * 24 * 60 * 60
        kept = await registration_lifetime(auth, client_id)
        assert reply.json()["expires_in"] < kept <= http.SIGNED_IN_REGISTRATION_SECONDS


# --- clients that name themselves by a URL ---------------------------------------------------

CLAUDE_CLIENT_ID = "https://claude.ai/oauth/mcp-oauth-client-metadata"


@pytest.fixture
def fetched(monkeypatch):
    """Every URL the server tried to fetch a client's description from."""
    from fastmcp.server.auth.cimd import CIMDDocument, CIMDFetcher

    urls = []

    async def fetch(self, url):
        urls.append(url)
        return CIMDDocument(client_id=url, client_name="Claude", redirect_uris=[CLAUDE_CALLBACK])

    monkeypatch.setattr(CIMDFetcher, "fetch", fetch)
    return urls


async def test_claude_may_name_itself_by_its_own_url(app, fetched):
    async with serving(app) as web:
        started = await start_sign_in(web, CLAUDE_CLIENT_ID)
    assert started.status_code == 302
    assert started.headers["location"].startswith(f"{BASE_URL}/consent?")
    assert fetched == [CLAUDE_CLIENT_ID]


@pytest.mark.parametrize(
    "client_id",
    [
        "https://evil.example/client.json",
        "https://claude.ai.evil.example/oauth/mcp-oauth-client-metadata",
        "https://claude.ai@evil.example/oauth/mcp-oauth-client-metadata",
        "https://claude.ai:8443/oauth/mcp-oauth-client-metadata",
        "https://muse.ai/client.json",  # not a host any callback names
        "https://chatgpt.com:8443/oauth/client.json",
        "https://oauth-redirect-test.googleusercontent.com/client.json",
        "https://googleusercontent.com/client.json",
        "https://chatgpt.com.evil.example/oauth/client.json",
        "https://www.cursor.com@evil.example/client.json",
        "https://localhost/client.json",
        "https://[::1/client.json",
    ],
)
async def test_a_client_url_on_any_other_host_is_never_fetched(app, fetched, client_id):
    async with serving(app) as web:
        started = await start_sign_in(web, client_id)
        token = await redeem(web, client_id, "made-up-code")
    assert started.status_code == 400
    assert token.status_code in (400, 401)
    assert fetched == []


def test_the_hosts_a_client_url_may_be_on_are_two_plus_the_extra_callbacks(http_settings):
    assert http.client_id_hosts(http_settings) == {"claude.ai", "chatgpt.com"}
    more = dataclasses.replace(
        http_settings,
        extra_redirect_uris=("https://Assistant.Example:8443/cb", "myapp://callback"),
    )
    assert http.client_id_hosts(more) == {"claude.ai", "chatgpt.com", "assistant.example:8443"}


@pytest.mark.parametrize(
    "client_id",
    [
        "https://grok.com/client.json",
        "https://www.cursor.com/agents/mcp/client.json",
        "https://agent.meta.ai/client.json",
        "https://oauth-redirect.googleusercontent.com/client.json",
    ],
)
async def test_a_callback_host_that_does_not_name_clients_by_url_is_never_fetched(
    app, fetched, client_id
):
    async with serving(app) as web:
        started = await start_sign_in(web, client_id)
    assert started.status_code == 400
    assert fetched == []


@pytest.mark.parametrize(
    "client_id",
    [
        "https://chatgpt.com/oauth/client.json",
        "https://claude.ai/oauth/claude-code-client-metadata",
    ],
)
async def test_a_client_url_on_a_listed_host_is_fetched(app, fetched, client_id):
    async with serving(app) as web:
        await start_sign_in(web, client_id)
    assert fetched == [client_id]


# --- an address that ends in a slash ----------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    ["/mcp/", "/authorize/", "/token/", "/register/", "/consent/", "/auth/callback/", "/mcp//"],
)
@pytest.mark.parametrize("method", ["GET", "POST"])
async def test_an_address_ending_in_a_slash_is_not_found(brand, prefixed_settings, path, method):
    """Not a redirect: under a prefix, the redirect names the same path at the root, and a
    client that followed it would hand its token to the other server."""
    async with serving(app_for(brand, prefixed_settings)) as web:
        reply = await web.request(method, path, headers={"Authorization": "Bearer made-up"})
    assert reply.status_code == 404
    assert "location" not in reply.headers


def test_serving_refuses_an_address_ending_in_a_slash_too(monkeypatch, brand, http_settings):
    """`run_http` builds its own app, so it has to be told as well."""
    auth = http.build_auth(http_settings, OAuthSecrets("Ov23liFAKE", FAKE_CLIENT_SECRET), "k" * 64)
    server = build_server(brand, http_settings, auth)
    served = {}
    monkeypatch.setattr(server, "run", lambda **kwargs: served.update(kwargs))
    http.run_http(server, http_settings)
    assert [m.cls for m in served["middleware"]] == [http.RefuseTrailingSlash]
    assert served["host"] == "127.0.0.1"


def test_run_http_listens_on_the_container_address_when_asked(monkeypatch, brand, http_settings):
    settings = dataclasses.replace(http_settings, http_host="0.0.0.0")  # noqa: S104
    auth = http.build_auth(settings, OAuthSecrets("Ov23liFAKE", FAKE_CLIENT_SECRET), "k" * 64)
    server = build_server(brand, settings, auth)
    served = {}
    monkeypatch.setattr(server, "run", lambda **kwargs: served.update(kwargs))
    http.run_http(server, settings)
    assert served["host"] == "0.0.0.0"  # noqa: S104
