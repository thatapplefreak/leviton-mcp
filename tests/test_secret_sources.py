"""Where the My Leviton login comes from: environment, env file, 1Password references."""

import pytest

from leviton_mcp import errors, secret_sources
from leviton_mcp.config import Settings
from leviton_mcp.errors import HomeError
from leviton_mcp.leviton.session import Credentials, load_credentials
from leviton_mcp.redact import redact

from .cloud import EMAIL, PASSWORD
from .conftest import no_op

FAKE_OP_TOKEN = "ops_" + "x" * 40
VAULT = {
    "op://Automation/Leviton/username": EMAIL,
    "op://Automation/Leviton/password": PASSWORD,
}
REFERENCES = (
    "LEVITON_EMAIL=op://Automation/Leviton/username\n"
    "LEVITON_PASSWORD=op://Automation/Leviton/password\n"
)


def write_env_file(settings: Settings, body: str, mode: int = 0o600):
    settings.config_dir.mkdir(parents=True, exist_ok=True)
    path = settings.default_env_file
    path.write_text(body)
    path.chmod(mode)
    return path


class FakeOp:
    """Stands in for `op read`, recording the token each call was given."""

    def __init__(self, vault=VAULT) -> None:
        self.vault = vault
        self.tokens: list[str | None] = []

    def __call__(self, reference: str, token: str | None = None) -> str:
        self.tokens.append(token)
        if reference not in self.vault:
            raise HomeError(
                errors.AUTH_NOT_CONFIGURED, "The 1Password CLI could not read a secret."
            )
        return self.vault[reference]


def test_credentials_from_environment(settings):
    creds = load_credentials(
        settings, {"LEVITON_EMAIL": EMAIL, "LEVITON_PASSWORD": PASSWORD}, no_op
    )
    assert (creds.email, creds.password) == (EMAIL, PASSWORD)


def test_credentials_never_appear_in_repr():
    creds = Credentials(EMAIL, PASSWORD)
    assert repr(creds) == "Credentials(***)"
    assert PASSWORD not in str(creds)


def test_credentials_are_scrubbed_once_loaded(settings):
    load_credentials(settings, {"LEVITON_EMAIL": EMAIL, "LEVITON_PASSWORD": PASSWORD}, no_op)
    assert EMAIL not in redact(f"login for {EMAIL} with {PASSWORD}")
    assert PASSWORD not in redact(f"login for {EMAIL} with {PASSWORD}")


def test_op_references_are_resolved_with_op_read(settings):
    env = dict(line.split("=", 1) for line in REFERENCES.splitlines())
    assert load_credentials(settings, env, FakeOp()) == Credentials(EMAIL, PASSWORD)


def test_service_account_token_and_references_from_the_env_file(settings):
    write_env_file(settings, f"OP_SERVICE_ACCOUNT_TOKEN={FAKE_OP_TOKEN}\n{REFERENCES}")
    op = FakeOp()
    assert load_credentials(settings, {}, op) == Credentials(EMAIL, PASSWORD)
    assert op.tokens == [FAKE_OP_TOKEN] * 2
    assert FAKE_OP_TOKEN not in redact(f"op failed while using {FAKE_OP_TOKEN}")


def test_service_account_token_in_the_environment_wins(settings):
    write_env_file(settings, f"OP_SERVICE_ACCOUNT_TOKEN=ops_from_the_file_xxxxxxxx\n{REFERENCES}")
    op = FakeOp()
    load_credentials(settings, {"OP_SERVICE_ACCOUNT_TOKEN": FAKE_OP_TOKEN}, op)
    assert set(op.tokens) == {FAKE_OP_TOKEN}


def test_unreadable_reference_names_the_variable_not_the_secret(settings):
    write_env_file(settings, f"OP_SERVICE_ACCOUNT_TOKEN={FAKE_OP_TOKEN}\n{REFERENCES}")
    vault = {key: value for key, value in VAULT.items() if not key.endswith("/password")}
    with pytest.raises(HomeError) as raised:
        load_credentials(settings, {}, FakeOp(vault))
    assert raised.value.code == errors.AUTH_NOT_CONFIGURED
    assert "LEVITON_PASSWORD" in raised.value.message
    assert FAKE_OP_TOKEN not in str(raised.value)


def test_missing_service_account_token_is_pointed_out(settings):
    write_env_file(settings, REFERENCES)
    with pytest.raises(HomeError) as raised:
        load_credentials(settings, {}, FakeOp({}))
    assert "No OP_SERVICE_ACCOUNT_TOKEN is set" in raised.value.message


def test_op_gets_the_token_in_its_environment_not_argv(monkeypatch):
    seen = {}

    def fake_run(argv, **kwargs):
        seen["argv"], seen["env"] = argv, kwargs["env"]
        return type("Done", (), {"returncode": 0, "stdout": "value", "stderr": ""})()

    monkeypatch.setattr(secret_sources.subprocess, "run", fake_run)
    assert secret_sources.op_read("op://Automation/Leviton/password", FAKE_OP_TOKEN) == "value"
    assert seen["argv"] == ["op", "read", "--no-newline", "op://Automation/Leviton/password"]
    assert seen["env"]["OP_SERVICE_ACCOUNT_TOKEN"] == FAKE_OP_TOKEN


def test_env_file_fallback(settings):
    write_env_file(
        settings,
        f'# My Leviton\nLEVITON_EMAIL={EMAIL}\nexport LEVITON_PASSWORD="{PASSWORD}"\nOTHER=x\n',
    )
    assert load_credentials(settings, {}, no_op) == Credentials(EMAIL, PASSWORD)


def test_environment_wins_over_env_file(settings):
    write_env_file(settings, "LEVITON_EMAIL=file@example.com\nLEVITON_PASSWORD=from-the-file\n")
    env = {"LEVITON_EMAIL": EMAIL, "LEVITON_PASSWORD": PASSWORD}
    assert load_credentials(settings, env, no_op).email == EMAIL


def test_an_explicit_env_file_is_used(settings, tmp_path):
    path = tmp_path / "elsewhere.env"
    path.write_text(f"LEVITON_EMAIL={EMAIL}\nLEVITON_PASSWORD={PASSWORD}\n")
    path.chmod(0o600)
    creds = load_credentials(settings, {"LEVITON_MCP_ENV_FILE": str(path)}, no_op)
    assert creds == Credentials(EMAIL, PASSWORD)


@pytest.mark.parametrize("mode", [0o644, 0o640, 0o604])
def test_env_file_readable_by_others_is_refused(settings, mode):
    write_env_file(settings, f"LEVITON_EMAIL={EMAIL}\nLEVITON_PASSWORD={PASSWORD}\n", mode)
    with pytest.raises(HomeError) as raised:
        load_credentials(settings, {}, no_op)
    assert raised.value.code == errors.AUTH_NOT_CONFIGURED
    assert "chmod 600" in raised.value.message
    assert PASSWORD not in str(raised.value)


def test_env_file_inside_a_git_repo_is_refused(settings, tmp_path):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    path = repo / "secrets.env"
    path.write_text(f"LEVITON_EMAIL={EMAIL}\nLEVITON_PASSWORD={PASSWORD}\n")
    path.chmod(0o600)
    with pytest.raises(HomeError) as raised:
        load_credentials(settings, {"LEVITON_MCP_ENV_FILE": str(path)}, no_op)
    assert "git repository" in raised.value.message


def test_missing_credentials_is_a_clean_error(settings):
    with pytest.raises(HomeError) as raised:
        load_credentials(settings, {}, no_op)
    assert raised.value.code == errors.AUTH_NOT_CONFIGURED
    assert "LEVITON_EMAIL" in raised.value.message
