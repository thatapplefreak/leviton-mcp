"""HTTP mode and GitHub sign-in, exercised in-process. No socket is opened."""

import dataclasses
import logging
import stat
from contextlib import asynccontextmanager

import httpx2
import pytest
from fastmcp.server.auth.auth import AccessToken
from fastmcp.server.auth.providers.github import GitHubTokenVerifier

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
async def serving(app):
    """A client talking to the ASGI app directly. Opened inside the test's own task,
    because the app's lifespan cannot be entered and left from different tasks."""
    async with app.router.lifespan_context(app):
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, base_url=BASE_URL) as client:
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
        ({"base_url": "https://home.example.ts.net/mcp"}, "must look like https://host"),
        ({"base_url": "https://home.example.ts.net:8443/mcp"}, "must look like https://host"),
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


def test_missing_oauth_secrets_are_a_clean_error(http_settings):
    with pytest.raises(HomeError) as raised:
        load_oauth_secrets(http_settings, {}, lambda ref, token=None: pytest.fail("no op"))
    assert "LEVITON_MCP_GITHUB_CLIENT_ID" in raised.value.message


def test_oauth_secrets_resolve_like_the_others_and_are_scrubbed(http_settings):
    env = {
        "LEVITON_MCP_GITHUB_CLIENT_ID": "Ov23liFAKE",
        "LEVITON_MCP_GITHUB_CLIENT_SECRET": "op://automation/leviton-mcp/client secret",
    }
    secrets = load_oauth_secrets(http_settings, env, lambda ref, token=None: FAKE_CLIENT_SECRET)
    assert secrets.client_secret == FAKE_CLIENT_SECRET
    assert repr(secrets) == "OAuthSecrets(***)"
    assert FAKE_CLIENT_SECRET not in redact(f"exchange failed with {FAKE_CLIENT_SECRET}")


def test_the_listen_address_is_loopback_and_not_configurable():
    assert HTTP_HOST == "127.0.0.1"
    settings = Settings.from_env({"LEVITON_MCP_HOST": "0.0.0.0", "HOST": "0.0.0.0"})  # noqa: S104
    assert not hasattr(settings, "host") and not hasattr(settings, "http_host")
    assert settings.http_port == 8766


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


@pytest.mark.parametrize(
    "redirect_uri",
    [
        "https://claude.ai/api/mcp/auth_callback",
        "https://claude.com/api/mcp/auth_callback",
        "http://localhost:3118/callback",
        "http://127.0.0.1:51234/callback",
    ],
)
async def test_claude_clients_can_register(app, redirect_uri):
    async with serving(app) as web:
        assert (await web.post("/register", json=registration(redirect_uri))).status_code == 201


@pytest.mark.parametrize(
    "redirect_uri",
    [
        "https://evil.example/cb",
        "https://claude.ai.evil.example/api/mcp/auth_callback",
        "http://localhost@evil.example/callback",
        "http://localhost.evil.example/callback",
        "https://claude.ai/some/other/path",
    ],
)
async def test_a_client_that_would_send_tokens_elsewhere_cannot_register(app, redirect_uri):
    async with serving(app) as web:
        reply = await web.post("/register", json=registration(redirect_uri))
        assert reply.status_code == 400
        assert reply.json()["error"] == "invalid_redirect_uri"


# --- other clients ------------------------------------------------------------------------

GROKBOT_CALLBACKS = [
    "https://www.cursor.com/agents/mcp/oauth/callback",
    "cursor://anysphere.cursor-mcp/oauth/callback",
]


def app_for(brand, settings):
    auth = http.build_auth(settings, OAuthSecrets("Ov23liFAKE", FAKE_CLIENT_SECRET), "k" * 64)
    return http.http_app(build_server(brand, settings, auth), settings)


@pytest.mark.parametrize("redirect_uri", GROKBOT_CALLBACKS)
async def test_grokbot_cannot_register_by_default(app, redirect_uri):
    async with serving(app) as web:
        reply = await web.post("/register", json=registration(redirect_uri))
    assert reply.status_code == 400


async def test_grokbot_can_register_once_enabled_and_claude_still_can(brand, http_settings):
    enabled = dataclasses.replace(http_settings, allow_grokbot=True)
    async with serving(app_for(brand, enabled)) as web:
        for uri in [*GROKBOT_CALLBACKS, "https://claude.ai/api/mcp/auth_callback"]:
            assert (await web.post("/register", json=registration(uri))).status_code == 201, uri
        for uri in (
            "https://www.cursor.com/agents/mcp/oauth/callback/x",
            "https://cursor.com.evil.example/agents/mcp/oauth/callback",
            "cursor://evil/oauth/callback",
            "grokbot://mcp/oauth/callback",  # the retired callback stays refused
        ):
            assert (await web.post("/register", json=registration(uri))).status_code == 400, uri
        # Enabling a client changes where sign-in may return, not who may sign in.
        assert (await web.post("/mcp", json={})).status_code == 401


def test_grokbot_flag_needs_the_literal_word_true():
    assert Settings.from_env({}).allow_grokbot is False
    assert Settings.from_env({"LEVITON_MCP_ALLOW_GROKBOT": "yes"}).allow_grokbot is False
    assert Settings.from_env({"LEVITON_MCP_ALLOW_GROKBOT": "true"}).allow_grokbot is True


async def test_an_extra_callback_can_be_added_by_configuration(brand, http_settings):
    extra = "https://assistant.example/mcp/oauth/callback"
    settings = dataclasses.replace(http_settings, extra_redirect_uris=(extra,))
    async with serving(app_for(brand, settings)) as web:
        assert (await web.post("/register", json=registration(extra))).status_code == 201
        other = "https://assistant.example/somewhere/else"
        assert (await web.post("/register", json=registration(other))).status_code == 400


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
