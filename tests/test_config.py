from pathlib import Path

import pytest

from leviton_mcp.config import Settings
from leviton_mcp.server import main


def test_settings_from_env_applies_defaults():
    defaults = Settings.from_env({"XDG_CONFIG_HOME": "/etc/x", "XDG_STATE_HOME": "/var/lib/x"})
    assert defaults.http_port == 8766  # not subaru-mcp's 8765
    assert defaults.http_host == "127.0.0.1"
    assert defaults.base_url is None
    assert defaults.token_path == Path("/var/lib/x/leviton-mcp/token.json")
    assert defaults.kind_overrides_path == Path("/etc/x/leviton-mcp/kind-overrides.json")
    assert defaults.default_env_file == Path("/etc/x/leviton-mcp/secrets.env")


def test_settings_from_env_reads_the_prefixed_names():
    settings = Settings.from_env(
        {
            "LEVITON_MCP_PORT": "9100",
            "LEVITON_MCP_BASE_URL": "https://home.example.ts.net:8443/",
            "LEVITON_MCP_GITHUB_LOGIN": " octo-owner ",
            "LEVITON_MCP_GITHUB_USER_ID": "4242",
        }
    )
    assert settings.http_port == 9100
    assert settings.base_url == "https://home.example.ts.net:8443"
    assert (settings.github_login, settings.github_user_id) == ("octo-owner", 4242)


def test_a_low_port_is_raised_to_the_floor():
    assert Settings.from_env({"LEVITON_MCP_PORT": "80"}).http_port == 1024


def test_main_exits_with_status_2_on_a_bad_setting(monkeypatch, tmp_path):
    monkeypatch.setenv("LEVITON_MCP_PORT", "not-a-number")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "c"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "s"))
    with pytest.raises(SystemExit) as raised:
        main(["--transport", "stdio"])
    assert raised.value.code == 2


@pytest.mark.parametrize("value", ["htpp", "HTTP ", "sse", "streamable-http"])
def test_main_exits_with_status_2_on_an_unknown_transport(monkeypatch, tmp_path, value):
    from leviton_mcp import http

    monkeypatch.setenv("LEVITON_MCP_TRANSPORT", value)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "c"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "s"))
    monkeypatch.setattr(http, "load_auth", lambda *a, **k: pytest.fail("must not try HTTP"))
    with pytest.raises(SystemExit) as raised:
        main([])
    assert raised.value.code == 2
