import pytest

from auth.google_auth import DEFAULT_OAUTH_STATE_TTL_SECONDS, oauth_state_ttl_seconds


def test_default_when_unset(monkeypatch):
    monkeypatch.delenv("WORKSPACE_MCP_OAUTH_STATE_TTL_SECONDS", raising=False)
    assert oauth_state_ttl_seconds() == DEFAULT_OAUTH_STATE_TTL_SECONDS == 600


def test_env_override(monkeypatch):
    monkeypatch.setenv("WORKSPACE_MCP_OAUTH_STATE_TTL_SECONDS", " 1800 ")
    assert oauth_state_ttl_seconds() == 1800


@pytest.mark.parametrize("raw", ["abc", "0", "-5", "1.5"])
def test_invalid_falls_back_to_default(monkeypatch, raw):
    monkeypatch.setenv("WORKSPACE_MCP_OAUTH_STATE_TTL_SECONDS", raw)
    assert oauth_state_ttl_seconds() == DEFAULT_OAUTH_STATE_TTL_SECONDS
