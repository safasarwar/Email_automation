"""Real tests for leadgen/common/run_lock.py (2026-09-20 "finish
production automation wiring" task, item 22: single-instance scheduled-run
locking with safe stale-lock recovery)."""

from __future__ import annotations

import os
import time

import pytest

from leadgen.common.run_lock import RunLock, RunLockHeld


def test_acquire_then_release_allows_a_second_acquire(tmp_path):
    lock_path = tmp_path / "cycle.lock"
    lock = RunLock(lock_path)
    lock.acquire()
    lock.release()

    second = RunLock(lock_path)
    second.acquire()  # must not raise - the first lock was released
    second.release()


def test_context_manager_releases_on_normal_exit(tmp_path):
    lock_path = tmp_path / "cycle.lock"
    with RunLock(lock_path):
        assert lock_path.exists()
    assert not lock_path.exists()


def test_context_manager_releases_on_exception(tmp_path):
    lock_path = tmp_path / "cycle.lock"
    with pytest.raises(ValueError):
        with RunLock(lock_path):
            raise ValueError("boom")
    assert not lock_path.exists()  # crash inside the body must not leave a permanent lock


def test_second_concurrent_acquire_by_a_genuinely_live_pid_is_refused(tmp_path):
    """Simulates two overlapping scheduled runs: the SAME real process
    (this test's own PID, guaranteed to be "running") holds the lock, so a
    second acquire must be refused, never silently allowed."""
    lock_path = tmp_path / "cycle.lock"
    lock_path.write_text(f"{os.getpid()}:{time.time()}", encoding="utf-8")

    second = RunLock(lock_path)
    with pytest.raises(RunLockHeld) as exc_info:
        second.acquire()
    assert exc_info.value.holder_pid == os.getpid()


def test_lock_from_a_pid_that_no_longer_exists_is_reclaimed(tmp_path):
    """Crashed-job recovery: a lock file naming a PID that isn't running any
    more is stale and must be safely reclaimed, not treated as a permanent
    block."""
    lock_path = tmp_path / "cycle.lock"
    nonexistent_pid = 999_999_999  # not a real running PID on any real machine
    lock_path.write_text(f"{nonexistent_pid}:{time.time()}", encoding="utf-8")

    lock = RunLock(lock_path)
    lock.acquire()  # must not raise
    assert lock_path.read_text(encoding="utf-8").startswith(f"{os.getpid()}:")
    lock.release()


def test_lock_older_than_max_age_is_reclaimed_even_with_a_live_pid(tmp_path):
    """Second, independent safety net: an OLD lock is reclaimed regardless
    of whether its recorded PID happens to still be running (e.g. PID
    reuse by an unrelated later process) - CLAUDE.md: a crashed job must
    never permanently block every future run."""
    lock_path = tmp_path / "cycle.lock"
    ancient = time.time() - 100_000  # far older than any real cycle takes
    lock_path.write_text(f"{os.getpid()}:{ancient}", encoding="utf-8")

    lock = RunLock(lock_path, max_age_seconds=3600)
    lock.acquire()  # must not raise despite os.getpid() genuinely being alive
    lock.release()


def test_lock_written_before_the_last_boot_is_reclaimed_even_if_its_pid_was_reused(tmp_path, monkeypatch):
    """2026-11-13: after an unexpected reboot Windows reused a crashed run's
    PID (taskhostw.exe). A lock older than the last boot can't belong to a
    live run, whatever the PID check says."""
    import leadgen.common.run_lock as rl

    lock_path = tmp_path / "cycle.lock"
    written = time.time() - 1800  # 30 min old: well under max age
    lock_path.write_text(f"{os.getpid()}:{written}", encoding="utf-8")  # PID "alive"
    monkeypatch.setattr(rl, "_boot_time", lambda: time.time() - 600)  # rebooted 10 min ago
    lock = RunLock(lock_path)
    lock.acquire()  # must not raise
    lock.release()


def test_lock_written_after_the_last_boot_with_a_live_pid_is_still_refused(tmp_path, monkeypatch):
    import leadgen.common.run_lock as rl

    lock_path = tmp_path / "cycle.lock"
    lock_path.write_text(f"{os.getpid()}:{time.time() - 60}", encoding="utf-8")
    monkeypatch.setattr(rl, "_boot_time", lambda: time.time() - 86_400)
    with pytest.raises(RunLockHeld):
        RunLock(lock_path).acquire()
    monkeypatch.setattr(rl, "_boot_time", lambda: None)  # boot time unknown: PID check alone decides
    with pytest.raises(RunLockHeld):
        RunLock(lock_path).acquire()


def test_boot_time_is_in_the_past():
    import leadgen.common.run_lock as rl

    boot = rl._boot_time()
    assert boot is None or boot < time.time()


def test_unreadable_lock_file_content_is_treated_as_stale(tmp_path):
    """Defense in depth: a corrupt/unrecognizable lock file must never
    permanently block future runs either."""
    lock_path = tmp_path / "cycle.lock"
    lock_path.write_text("not-a-valid-lock-file", encoding="utf-8")

    lock = RunLock(lock_path)
    lock.acquire()  # must not raise
    lock.release()


def test_two_different_lock_files_never_block_each_other(tmp_path):
    """Sourcing and outreach-reuse cycles must never share a lock (CLAUDE.md:
    'must never be mixed') - each gets its own lock file/name."""
    sourcing_lock = RunLock(tmp_path / "location_sourcing_cycle.lock")
    outreach_lock = RunLock(tmp_path / "outreach_cycle.lock")

    sourcing_lock.acquire()
    outreach_lock.acquire()  # must not raise - independent locks
    sourcing_lock.release()
    outreach_lock.release()
