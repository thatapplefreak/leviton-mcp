"""Settings from the environment, and where this server keeps its files.

Secrets are not here: see ``secret_sources.py``.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from leviton_mcp import errors
from leviton_mcp.errors import HomeError

APP_NAME = "leviton-mcp"

HTTP_HOST = "127.0.0.1"  # never configurable: only the tunnel faces the internet
DEFAULT_HTTP_PORT = 8766  # subaru-mcp uses 8765 on the same machine


def flag(env: Mapping[str, str], name: str) -> bool:
    """Only the literal word "true" turns a flag on."""
    return env.get(name, "").strip().lower() == "true"


def _xdg(env: Mapping[str, str], variable: str, fallback: str) -> Path:
    base = env.get(variable)
    return (Path(base) if base else Path.home() / fallback) / APP_NAME


def int_setting(env: Mapping[str, str], name: str, default: int, minimum: int) -> int:
    raw = env.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        raise HomeError(errors.AUTH_NOT_CONFIGURED, f"{name} must be a whole number.") from None
    return max(value, minimum)


@dataclass(frozen=True)
class Settings:
    config_dir: Path
    state_dir: Path
    base_url: str | None = None  # public https URL of the tunnel, for HTTP mode
    http_port: int = DEFAULT_HTTP_PORT
    github_login: str | None = None
    github_user_id: int | None = None
    allow_grokbot: bool = False
    extra_redirect_uris: tuple[str, ...] = ()

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        env = os.environ if env is None else env
        return cls(
            config_dir=_xdg(env, "XDG_CONFIG_HOME", ".config"),
            state_dir=_xdg(env, "XDG_STATE_HOME", ".local/state"),
            base_url=(env.get("LEVITON_MCP_BASE_URL") or "").strip().rstrip("/") or None,
            http_port=int_setting(env, "LEVITON_MCP_PORT", DEFAULT_HTTP_PORT, 1024),
            github_login=(env.get("LEVITON_MCP_GITHUB_LOGIN") or "").strip() or None,
            github_user_id=int_setting(env, "LEVITON_MCP_GITHUB_USER_ID", 0, 0) or None,
            allow_grokbot=flag(env, "LEVITON_MCP_ALLOW_GROKBOT"),
            extra_redirect_uris=tuple(
                item.strip()
                for item in env.get("LEVITON_MCP_EXTRA_REDIRECT_URIS", "").split(",")
                if item.strip()
            ),
        )

    @property
    def token_path(self) -> Path:
        """The cached sign-in: the whole login response, as the research probe writes it."""
        return self.state_dir / "token.json"

    @property
    def kind_overrides_path(self) -> Path:
        return self.config_dir / "kind-overrides.json"

    @property
    def signing_key_path(self) -> Path:
        return self.state_dir / "oauth_signing_key"

    @property
    def oauth_state_dir(self) -> Path:
        return self.state_dir / "oauth"

    @property
    def history_path(self) -> Path:
        """The recorded changes and monitoring windows."""
        return self.state_dir / "history.jsonl"

    @property
    def monitoring_status_path(self) -> Path:
        return self.state_dir / "monitoring-status.json"

    @property
    def recorder_lock_path(self) -> Path:
        """Held by the one process that records the history."""
        return self.state_dir / "recorder.lock"

    @property
    def command_journal_path(self) -> Path:
        """Command requests any process of this server sent in the last minutes."""
        return self.state_dir / "sent-commands.jsonl"

    @property
    def default_env_file(self) -> Path:
        return self.config_dir / "secrets.env"
