# Central settings, loaded from .env. Fill in as each stage is implemented.
#
# CLAUDE.md §22: only paths/references live here (and in .env) — never a
# credential's actual content. GOOGLE_SHEETS_CREDENTIALS_FILE points at a
# service-account JSON key file under credentials/ (gitignored); this
# module never reads or logs that file's contents itself.

from __future__ import annotations

import os
from pathlib import Path


def google_sheets_credentials_file() -> str | None:
    """Path to the Google service-account JSON key file, from .env. None
    if unset — leadgen/export/google_sheets_gspread.py's GoogleSheetsWriter
    raises a clear SheetWriteError rather than silently proceeding without
    credentials."""
    return os.environ.get("GOOGLE_SHEETS_CREDENTIALS_FILE")


def _apify_token_from_var(var_name: str, env_path: Path | None) -> str | None:
    """Shared precedence logic for both real Apify tokens — ALWAYS from
    this project's own .env file when it defines one, never from a
    pre-existing OS-level environment variable of the same name.

    2026-09-22 real incident: a Windows User-level APIFY_API_TOKEN
    environment variable (unrelated to this project, already set on this
    machine before this project existed) silently shadowed .env's value —
    python-dotenv's load_dotenv() does not override an already-set
    variable by default, so every script's plain `os.environ.get(
    "APIFY_API_TOKEN")` resolved to the OS-level token instead. Every real
    Apify call this project made before this fix ran against the WRONG
    account. Confirmed (scripts/*.py, config/*.yaml, .env) that no OTHER
    credential in this project has a conflicting OS-level variable — this
    fix is deliberately scoped to the Apify token var(s) only, not a
    blanket "'.env' overrides the process environment for everything"
    change, which would itself be wrong: some callers (e.g. tests/
    test_run_outreach_cycle_script.py's credentials-file fail-safe test)
    legitimately rely on being able to override a setting via the process
    environment, the normal/expected dotenv precedence.

    Reads the .env file directly (dotenv_values — parses the file without
    touching os.environ) so this is correct regardless of call order
    relative to load_dotenv()/other environment state. Falls back to
    os.environ.get(var_name) only when .env itself has no entry for it
    (e.g. a machine that configures Apify purely via a real environment
    variable, with no .env at all)."""
    from dotenv import dotenv_values

    path = env_path or (Path(__file__).resolve().parents[1] / ".env")
    from_file = dotenv_values(path).get(var_name)
    return from_file or os.environ.get(var_name)


def apify_api_token_1(env_path: Path | None = None) -> str | None:
    """The primary real Apify API token (APIFY_API_TOKEN_1 in .env — this
    project's real .env was split into two separate named tokens/accounts
    2026-10-12, so a second account can be used once this one's monthly
    budget is exhausted; see leadgen/sourcing/apify_client.py's
    select_apify_account()). Same env-file-first precedence as every other
    Apify token var — see _apify_token_from_var()'s docstring."""
    return _apify_token_from_var("APIFY_API_TOKEN_1", env_path)


def apify_api_token_2(env_path: Path | None = None) -> str | None:
    """The secondary/fallback real Apify API token (APIFY_API_TOKEN_2 in
    .env) — a SEPARATE Apify account with its own separate real monthly
    budget, used only once apify_api_token_1()'s account is confirmed
    exhausted (leadgen/sourcing/apify_client.py select_apify_account()).
    None if not configured — every real caller already handles "Apify not
    configured" gracefully (prepared but not activated, never a crash).
    Same env-file-first precedence as apify_api_token_1()."""
    return _apify_token_from_var("APIFY_API_TOKEN_2", env_path)


def apify_api_token_3(env_path: Path | None = None) -> str | None:
    """A THIRD, genuinely PAID Apify account (APIFY_API_TOKEN_3 in .env,
    2026-10-17 "cost-conscious $19/month paid Apify account" requirement) —
    used only once BOTH apify_api_token_1()'s and apify_api_token_2()'s
    accounts are confirmed exhausted, and only when the richer per-call
    circuit breaker (leadgen/common/apify_paid_budget.py) and this
    account's own explicit paid_usage_authorized flag (config/
    cost_policy.yaml) both allow it (leadgen/sourcing/apify_client.py
    select_apify_account()). None if not configured - every real caller
    already handles "this tier not configured" gracefully, same as
    apify_api_token_2(). Same env-file-first precedence as the other two."""
    return _apify_token_from_var("APIFY_API_TOKEN_3", env_path)


def apify_api_token(env_path: Path | None = None) -> str | None:
    """Backward-compatible alias for apify_api_token_1() — many existing
    one-off/manual/diagnostic scripts (scripts/run_manual_*, scripts/
    run_diagnostic_*, scripts/run_real_apify_*) predate the 2026-10-12
    two-account split and still ask for "the" Apify token by this name.
    They are not part of either real scheduled entrypoint (both of which
    were updated to call leadgen/sourcing/apify_client.py's
    select_apify_account() directly, so they alone can actually fall back
    to the second account) — this alias exists only so those older,
    already-written scripts keep working against the PRIMARY account
    exactly as before, rather than breaking outright now that bare
    APIFY_API_TOKEN no longer exists in .env."""
    return apify_api_token_1(env_path)
