import json
import logging
import time

import pytest

from leviton_mcp import redact as redact_module
from leviton_mcp.redact import install_log_scrubbing, redact, register_secret, scrub

from .cloud import EMAIL, PASSWORD, TOKEN


def test_redacts_the_token_in_an_energy_url():
    text = f"GET https://my.leviton.com/api/Residences/x?id=1&access_token={TOKEN}&timezone=UTC"
    out = redact(text)
    assert TOKEN not in out
    assert "timezone=UTC" in out


def test_redacts_the_login_body():
    out = redact(json.dumps({"email": EMAIL, "password": PASSWORD}))
    assert EMAIL not in out
    assert PASSWORD not in out


def test_redacts_the_authorization_header_and_cookies():
    out = redact(f"Authorization: {TOKEN} Cookie: JSESSIONID=DEADBEEF1234")
    assert TOKEN not in out
    assert "DEADBEEF1234" not in out
    assert "abc.def-123" not in redact("Authorization: Bearer abc.def-123")


def test_registered_secret_is_removed_without_a_key(monkeypatch):
    monkeypatch.setattr(redact_module, "_known_secrets", set())
    register_secret(PASSWORD)
    assert PASSWORD not in redact(f"upstream said: {PASSWORD} is wrong")


def test_short_values_are_not_registered(monkeypatch):
    monkeypatch.setattr(redact_module, "_known_secrets", set())
    register_secret("4821")
    assert redact("Draw: 14821 W") == "Draw: 14821 W"


def test_ordinary_text_is_untouched():
    text = "Heat Pump draws 3000 W; 12.5 kWh today at 0.16 per kWh"
    assert redact(text) == text


def test_log_records_are_scrubbed_including_tracebacks(caplog):
    install_log_scrubbing()
    logger = logging.getLogger("leviton_mcp.test")
    with caplog.at_level(logging.DEBUG, logger="leviton_mcp.test"):
        logger.debug("json_data=%s", {"password": PASSWORD, "email": EMAIL})
        try:
            raise RuntimeError(f"failed: https://host/x?access_token={TOKEN}")
        except RuntimeError:
            logger.exception("call failed")
    rendered = "\n".join(
        f"{record.getMessage()}\n{record.exc_text or ''}" for record in caplog.records
    )
    assert "RuntimeError" in rendered
    for secret in (PASSWORD, EMAIL, TOKEN):
        assert secret not in rendered
    assert all(record.exc_info is None for record in caplog.records)


def test_clean_records_keep_their_arguments_for_formatters_that_read_them(caplog):
    # uvicorn's access formatter unpacks record.args; wiping it breaks every request log.
    install_log_scrubbing()
    logger = logging.getLogger("uvicorn.access.test")
    args = ("127.0.0.1:5555", "POST", "/mcp", "1.1", 401)
    with caplog.at_level(logging.INFO, logger="uvicorn.access.test"):
        logger.info('%s - "%s %s HTTP/%s" %d', *args)
    assert caplog.records[-1].args == args


def test_secrets_in_a_logged_url_are_scrubbed_without_losing_the_arguments(caplog):
    install_log_scrubbing()
    logger = logging.getLogger("uvicorn.access.test")
    path = "/auth/callback?code=gho_abc123&state=xyz789"
    with caplog.at_level(logging.INFO, logger="uvicorn.access.test"):
        logger.info('%s - "%s %s HTTP/%s" %d', "127.0.0.1:5555", "GET", path, "1.1", 302)
    record = caplog.records[-1]
    assert isinstance(record.args, tuple) and len(record.args) == 5 and record.args[4] == 302
    rendered = record.getMessage()
    for secret in ("gho_abc123", "xyz789"):
        assert secret not in rendered
    assert "/auth/callback?code=***" in rendered


def test_a_secret_split_between_template_and_argument_is_still_scrubbed(caplog):
    install_log_scrubbing()
    logger = logging.getLogger("leviton_mcp.test")
    with caplog.at_level(logging.INFO, logger="leviton_mcp.test"):
        logger.info("password=%s attempt=%d", "hunter2", 1)
    assert "hunter2" not in caplog.records[-1].getMessage()


def test_oauth_values_in_urls_are_scrubbed():
    out = redact("GET /token?client_secret=abcdef123456&code_verifier=zzz999&keep=1")
    assert "abcdef123456" not in out and "zzz999" not in out and "keep=1" in out


def test_scrub_masks_registered_secrets_and_drops_identifier_keys_at_any_depth():
    register_secret("a-long-registered-secret")
    value = {
        "note": ["x a-long-registered-secret y"],
        "nested": [{"id": 5, "serial": "S1", "mac": "m", "localIP": "i", "name": "Den Fan"}],
        "geopoint": {"lat": 1, "lng": 2},
        "residenceId": 1,
        "token": "t",
    }
    assert scrub(value) == {"note": ["x *** y"], "nested": [{"name": "Den Fan"}]}


def test_the_consent_transaction_id_in_a_url_is_scrubbed():
    out = redact('"GET /consent?txn_id=Zm9vYmFyMTIzNDU2 HTTP/1.1" 200')
    assert "Zm9vYmFyMTIzNDU2" not in out and "200" in out
    assert "idtok123456" not in redact("GET /cb?id_token=idtok123456&keep=1")


def test_oauth_values_as_key_and_value_are_scrubbed():
    body = json.dumps(
        {
            "access_token": "acc-111111",
            "refresh_token": "ref-222222",
            "id_token": "idt-333333",
            "client_secret": "sec-444444",
            "code_verifier": "ver-555555",
            "api_key": "key-666666",
            "token_type": "bearer",
            "expires_in": 3600,
        }
    )
    out = redact(body)
    for value in ("acc-111111", "ref-222222", "idt-333333", "sec-444444", "ver-555555"):
        assert value not in out
    assert "key-666666" not in out
    assert "3600" in out
    form = redact("client_secret=sec-444444 code_verifier=ver-555555 refresh_token=ref-222222")
    assert "sec-444444" not in form and "ver-555555" not in form and "ref-222222" not in form


def test_the_whole_authorization_value_is_scrubbed_whatever_its_scheme():
    out = redact("Authorization: Basic Y2xpZW50OnNlY3JldA== Host: example.org")
    assert "Y2xpZW50OnNlY3JldA" not in out
    assert "Host: example.org" in out
    assert "Y2xpZW50OnNlY3JldA" not in redact("'authorization': 'Basic Y2xpZW50OnNlY3JldA=='")
    assert "abc.def-123" not in redact("authorization=token abc.def-123")


def test_a_bare_signed_token_is_scrubbed():
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTYifQ.c2lnbmF0dXJlLXBhcnQ"
    out = redact(f"issued {jwt} to the client")
    assert jwt not in out and "eyJ" not in out
    assert out.startswith("issued ") and out.endswith(" to the client")


def test_words_that_only_look_like_sensitive_keys_are_untouched():
    for text in (
        "token ttl=5184000 created=2026-01-01",
        "status code: 404, error code=AUTHORIZATION_REQUIRED",
        "basic checks passed",
        "eyJ is how such a token starts",
    ):
        assert redact(text) == text


def test_a_long_run_of_joined_words_does_not_slow_the_scrubber():
    text = "a-" * 200_000
    started = time.monotonic()
    assert redact(text) == text
    assert time.monotonic() - started < 5


def test_a_long_run_of_token_like_words_does_not_slow_the_scrubber():
    text = "eyJaaaaaaaa-" * 100_000
    started = time.monotonic()
    redact(text)
    assert time.monotonic() - started < 5


def test_a_signed_token_is_scrubbed_wherever_it_follows_a_separator():
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTYifQ.c2lnbmF0dXJlLXBhcnQ"
    for before in (" ", '"', "=", "(", "#fragment="):
        assert jwt not in redact(f"x{before}{jwt}"), before


def test_a_very_long_log_record_is_cut_short(caplog):
    # Whatever a caller sends can end up in a log line. One line must not be able to
    # fill the journal or keep a slow formatter busy.
    install_log_scrubbing()
    logger = logging.getLogger("leviton_mcp.test")
    with caplog.at_level(logging.INFO, logger="leviton_mcp.test"):
        logger.info("Unregistered client_id=%s", "a" * 500_000)
        logger.info("b" * 500_000)
    for record in caplog.records[-2:]:
        message = record.getMessage()
        assert len(message) < 5_000
        assert "more characters not logged" in message


def test_a_long_argument_is_cut_short_without_losing_the_other_arguments(caplog):
    install_log_scrubbing()
    logger = logging.getLogger("uvicorn.access.test")
    with caplog.at_level(logging.INFO, logger="uvicorn.access.test"):
        logger.info(
            '%s - "%s %s HTTP/%s" %d', "127.0.0.1:5555", "GET", "/" + "9" * 100_000, "1.1", 404
        )
    record = caplog.records[-1]
    assert isinstance(record.args, tuple) and len(record.args) == 5 and record.args[4] == 404
    assert len(record.getMessage()) < 5_000


def test_an_ordinary_record_is_not_cut(caplog):
    install_log_scrubbing()
    logger = logging.getLogger("leviton_mcp.test")
    line = "Tool list_devices: ok " + "x" * 1_500
    with caplog.at_level(logging.INFO, logger="leviton_mcp.test"):
        logger.info(line)
    assert caplog.records[-1].getMessage() == line


def test_two_long_arguments_are_cut_short_without_losing_the_arguments(caplog):
    # uvicorn's access formatter unpacks record.args and raises if they are gone.
    from uvicorn.logging import AccessFormatter

    install_log_scrubbing()
    logger = logging.getLogger("uvicorn.access.test")
    with caplog.at_level(logging.INFO, logger="uvicorn.access.test"):
        logger.info('%s - "%s %s HTTP/%s" %d', "1" * 3_000, "GET", "/" + "9" * 3_000, "1.1", 404)
    record = caplog.records[-1]
    assert isinstance(record.args, tuple) and len(record.args) == 5 and record.args[4] == 404
    formatted = AccessFormatter('%(client_addr)s - "%(request_line)s" %(status_code)s').format(
        record
    )
    assert len(formatted) < 5_000 and "404" in formatted


@pytest.mark.parametrize(
    "path", ["/mcp?token=", "/x?password=", "/x?q=Bearer", "/x/authorization:"]
)
def test_an_access_line_whose_path_ends_in_a_key_keeps_its_arguments(path):
    # The template's own ' HTTP/1.1"' reads as that key's value in the whole line.
    from uvicorn.logging import AccessFormatter

    install_log_scrubbing()
    record = logging.getLogger("uvicorn.access").makeRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        0,
        '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:5555", "GET", path, "1.1", 401),
        None,
    )
    assert isinstance(record.args, tuple) and len(record.args) == 5
    formatted = AccessFormatter('%(client_addr)s - "%(request_line)s" %(status_code)s').format(
        record
    )
    assert f"GET {path} HTTP/1.1" in formatted and "401" in formatted


def test_an_access_line_still_has_a_real_value_in_its_path_scrubbed():
    install_log_scrubbing()
    record = logging.getLogger("uvicorn.access").makeRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        0,
        '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:5555", "GET", "/cb?code=abc123def456&state=zyx987wvu654&token=", "1.1", 200),
        None,
    )
    message = record.getMessage()
    assert "abc123def456" not in message and "zyx987wvu654" not in message
    assert isinstance(record.args, tuple) and len(record.args) == 5


def test_a_long_traceback_keeps_its_last_line(caplog):
    install_log_scrubbing()
    logger = logging.getLogger("leviton_mcp.test")
    with caplog.at_level(logging.INFO, logger="leviton_mcp.test"):
        try:
            raise RuntimeError("x" * 60_000 + " the end of the message")
        except RuntimeError:
            logger.exception("call failed")
    text = caplog.records[-1].exc_text
    assert len(text) < 25_000
    assert text.startswith("Traceback") and text.endswith("the end of the message")
    assert "characters not logged" in text


@pytest.mark.parametrize("scheme", ["Bearer", "Basic", "Digest", "token"])
def test_a_credential_in_the_argument_after_its_scheme_is_scrubbed(caplog, scheme):
    install_log_scrubbing()
    logger = logging.getLogger("leviton_mcp.test")
    with caplog.at_level(logging.INFO, logger="leviton_mcp.test"):
        logger.info("%s %s", f"Authorization: {scheme}", "c2VjcmV0LXZhbHVl")
    assert "c2VjcmV0LXZhbHVl" not in caplog.records[-1].getMessage()
