"""Light regression coverage for scripts/run_outreach_cycle.py (the
production Windows-Task-Scheduler entrypoint for the automatic outreach
reuse cycle). Loads the module by file path (it's a script, not a package)
without executing its __main__ block, and checks its pure helper plus its
structural properties - it must not import any sourcing/enrichment/
verification provider at all, so a paid provider cannot be silently
invoked from this path even by accident (CLAUDE.md §12B).

Full behavioral coverage of the underlying cycle logic lives in
tests/test_outreach_selection.py - this file only proves the SCRIPT itself
is wired correctly, not the selection/routing logic again.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "run_outreach_cycle.py"


def _load_script_module():
    spec = importlib.util.spec_from_file_location("run_outreach_cycle_script", SCRIPT_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_script_file_exists():
    assert SCRIPT_PATH.exists()


def test_resolve_credentials_path_handles_relative_and_absolute():
    module = _load_script_module()

    assert module._resolve_credentials_path(None) is None
    assert module._resolve_credentials_path("") is None

    relative = module._resolve_credentials_path("credentials/google_service_account.json")
    assert relative == module.REPO_ROOT / "credentials" / "google_service_account.json"

    absolute_input = str((module.REPO_ROOT / "credentials" / "x.json").resolve())
    absolute = module._resolve_credentials_path(absolute_input)
    assert absolute == Path(absolute_input)


def test_script_calls_the_real_batch_orchestrator_not_a_reimplementation():
    """The script must reuse leadgen.pipeline.run_outreach_cycle() itself
    - never a second, script-local copy of the selection/export loop."""
    module = _load_script_module()
    from leadgen.pipeline import run_outreach_cycle as real_run_outreach_cycle

    assert module.run_outreach_cycle is real_run_outreach_cycle


def test_script_never_imports_any_sourcing_or_verification_provider():
    """Structural proof (CLAUDE.md §12B): this entrypoint cannot silently
    call Hunter/Apollo/a real verification API even by accident, because
    it never imports anything capable of doing so - run_outreach_cycle()'s
    own signature already has no such parameter (see
    tests/test_outreach_selection.py's signature-inspection test); this
    checks the SCRIPT's own source for the same property independently."""
    source = SCRIPT_PATH.read_text(encoding="utf-8")
    forbidden_substrings = [
        "hunter", "apollo", "HunterClient", "HunterSourceAdapter",
        "EnrichmentProvider", "VerificationProvider", "enrichment_provider",
        "verification_provider",
    ]
    lowered = source.lower()
    for forbidden in forbidden_substrings:
        assert forbidden.lower() not in lowered, f"unexpected reference to {forbidden!r} in {SCRIPT_PATH.name}"


def test_script_argument_parser_supports_dry_run_live_and_db_override():
    import subprocess

    result = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), "--help"],
        capture_output=True, text=True, cwd=str(REPO_ROOT), timeout=30,
    )
    assert result.returncode == 0
    assert "--dry-run" in result.stdout
    assert "--live" in result.stdout
    assert "--db" in result.stdout


def test_script_refuses_to_run_against_a_nonexistent_credentials_file(tmp_path, monkeypatch):
    """Fail-safe check (requirement 8): a bad/missing credentials path must
    stop the script with a clear FATAL message and a non-zero exit code,
    never a silent partial run."""
    import subprocess

    fake_env = dict(**{"GOOGLE_SHEETS_CREDENTIALS_FILE": str(tmp_path / "does_not_exist.json")})
    scratch_db = tmp_path / "scratch.db"

    result = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), "--dry-run", "--db", str(scratch_db)],
        capture_output=True, text=True, cwd=str(REPO_ROOT), timeout=30,
        env={**__import__("os").environ, **fake_env},
    )

    assert result.returncode == 2
    assert "FATAL" in result.stdout
    assert "credentials" in result.stdout.lower()
    assert not scratch_db.exists()  # refused before ever touching the database
