"""Tests for leadgen/config.py — central settings loaded from .env.

apify_api_token_1()/apify_api_token_2() (2026-09-22, split into two named
tokens 2026-10-12) are a real production bug fix + a real production need:
- A Windows User-level APIFY_API_TOKEN environment variable, unrelated to
  this project and already set on the machine before this project existed,
  silently shadowed .env's own value (python-dotenv's load_dotenv() does
  not override an already-set variable by default). Every real Apify call
  this project made before this fix ran against the WRONG account. Scoped
  to the Apify token var(s) only — no other credential in this project had
  a conflicting OS-level variable, and this fix must not change the normal
  "process environment can override .env" precedence for anything else
  (tests/test_run_outreach_cycle_script.py relies on that for its
  credentials-file fail-safe check).
- 2026-10-12: the real .env was split from one APIFY_API_TOKEN into
  APIFY_API_TOKEN_1 (primary) and APIFY_API_TOKEN_2 (a second, separate
  Apify account's token) so sourcing can fall back to the second account
  once the first's monthly budget is exhausted — see
  leadgen/sourcing/apify_client.py's select_apify_account(). Both reuse the
  exact same env-file-first precedence logic.
"""

from __future__ import annotations

import pytest

from leadgen import config as leadgen_config


def _write_env(tmp_path, content: str):
    path = tmp_path / ".env"
    path.write_text(content, encoding="utf-8")
    return path


@pytest.mark.parametrize(
    "fn,var_name",
    [
        (leadgen_config.apify_api_token_1, "APIFY_API_TOKEN_1"),
        (leadgen_config.apify_api_token_2, "APIFY_API_TOKEN_2"),
    ],
)
class TestApifyTokenPrecedence:
    """Both token functions share the identical precedence contract -
    parametrized so neither can silently drift from the other."""

    def test_prefers_the_env_file_over_an_existing_os_variable(self, tmp_path, monkeypatch, fn, var_name):
        """The exact real incident: an OS-level variable already set (as if
        by something unrelated to this project) must NOT win over .env."""
        monkeypatch.setenv(var_name, "apify_api_WRONG_ACCOUNT_TOKEN")
        env_path = _write_env(tmp_path, f"{var_name}=apify_api_PROJECT_TOKEN\n")

        assert fn(env_path) == "apify_api_PROJECT_TOKEN"

    def test_falls_back_to_os_environment_when_env_file_has_no_entry(self, tmp_path, monkeypatch, fn, var_name):
        monkeypatch.setenv(var_name, "apify_api_FROM_OS_ONLY")
        env_path = _write_env(tmp_path, "SOME_OTHER_KEY=value\n")

        assert fn(env_path) == "apify_api_FROM_OS_ONLY"

    def test_is_none_when_configured_nowhere(self, tmp_path, monkeypatch, fn, var_name):
        monkeypatch.delenv(var_name, raising=False)
        env_path = _write_env(tmp_path, "SOME_OTHER_KEY=value\n")

        assert fn(env_path) is None

    def test_is_none_when_the_env_file_itself_does_not_exist(self, tmp_path, monkeypatch, fn, var_name):
        monkeypatch.delenv(var_name, raising=False)

        assert fn(tmp_path / "does_not_exist.env") is None


def test_apify_api_token_1_defaults_to_this_projects_real_env_path_when_unspecified(monkeypatch):
    """No path given -> reads THIS project's own .env (repo root), never a
    relative/ambient guess - matches every other real config path in this
    module (see google_sheets_credentials_file, which reads straight from
    os.environ with no path ambiguity at all)."""
    import pathlib

    monkeypatch.delenv("APIFY_API_TOKEN_1", raising=False)
    repo_root = pathlib.Path(__file__).resolve().parents[1]
    real_env = repo_root / ".env"
    expected = None
    if real_env.exists():
        for line in real_env.read_text(encoding="utf-8").splitlines():
            if line.startswith("APIFY_API_TOKEN_1="):
                expected = line.split("=", 1)[1].strip()
    assert leadgen_config.apify_api_token_1() == expected


def test_apify_api_token_2_defaults_to_this_projects_real_env_path_when_unspecified(monkeypatch):
    import pathlib

    monkeypatch.delenv("APIFY_API_TOKEN_2", raising=False)
    repo_root = pathlib.Path(__file__).resolve().parents[1]
    real_env = repo_root / ".env"
    expected = None
    if real_env.exists():
        for line in real_env.read_text(encoding="utf-8").splitlines():
            if line.startswith("APIFY_API_TOKEN_2="):
                expected = line.split("=", 1)[1].strip()
    assert leadgen_config.apify_api_token_2() == expected


def test_the_two_apify_tokens_are_read_independently(tmp_path, monkeypatch):
    """A real .env with both tokens set must return each one's own distinct
    value - never conflate them, never read one when the other was asked
    for."""
    monkeypatch.delenv("APIFY_API_TOKEN_1", raising=False)
    monkeypatch.delenv("APIFY_API_TOKEN_2", raising=False)
    env_path = _write_env(tmp_path, "APIFY_API_TOKEN_1=token_one\nAPIFY_API_TOKEN_2=token_two\n")

    assert leadgen_config.apify_api_token_1(env_path) == "token_one"
    assert leadgen_config.apify_api_token_2(env_path) == "token_two"


def test_apify_api_token_alias_matches_apify_api_token_1(tmp_path, monkeypatch):
    """Backward-compat for older one-off scripts that still ask for 'the'
    Apify token by the pre-split name - must track the PRIMARY account."""
    monkeypatch.delenv("APIFY_API_TOKEN_1", raising=False)
    env_path = _write_env(tmp_path, "APIFY_API_TOKEN_1=primary_token\nAPIFY_API_TOKEN_2=secondary_token\n")

    assert leadgen_config.apify_api_token(env_path) == "primary_token"
    assert leadgen_config.apify_api_token(env_path) == leadgen_config.apify_api_token_1(env_path)


def test_google_sheets_credentials_file_still_uses_plain_process_environment_precedence(monkeypatch):
    """Confirms the fix is NOT a blanket '.env always wins' change - this
    credential (and every other one besides Apify) keeps the normal
    'process environment can override' behavior, since nothing here reads
    it via an .env-authoritative helper."""
    monkeypatch.setenv("GOOGLE_SHEETS_CREDENTIALS_FILE", "/some/overridden/path.json")
    assert leadgen_config.google_sheets_credentials_file() == "/some/overridden/path.json"


def test_google_sheets_credentials_file_is_none_when_unset(monkeypatch):
    monkeypatch.delenv("GOOGLE_SHEETS_CREDENTIALS_FILE", raising=False)
    assert leadgen_config.google_sheets_credentials_file() is None
