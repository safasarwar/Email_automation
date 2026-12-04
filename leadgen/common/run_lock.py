# Single-instance run lock (2026-09-20 "finish production automation
# wiring" task, item 22: "only one sourcing run at a time, only one
# outreach reuse run at a time, stale locks recover safely, crashed jobs do
# not permanently block future runs"). Deliberately NOT a distributed
# locking system (no Redis, no database advisory lock, no network
# service) — the existing architecture is one local SQLite file on one
# machine, so a plain local lock FILE is the correct, smallest tool, per
# this task's own "do not create a distributed locking system" instruction.
#
# Each of the two scheduled entrypoints (scripts/run_location_sourcing_
# cycle.py, scripts/run_outreach_cycle.py) gets its OWN lock file/name —
# they are separate cycles (CLAUDE.md: "must never be mixed") and must
# never block each other; only two runs of the SAME cycle overlapping is
# prevented.
#
# STALE-LOCK RECOVERY: a lock file records the PID that created it and
# when. On a conflict, this module first checks whether that PID is still
# a running process (Windows: `tasklist /FI "PID eq <pid>"`) — if it is
# NOT, the lock is stale (that process crashed/was killed without cleaning
# up) and is safely reclaimed. If the PID genuinely IS still running, the
# lock is real and acquisition fails. A SECOND, independent safety net (in
# case PID-checking itself is ever wrong, e.g. PID reuse by an unrelated
# process) is a plain age ceiling — a lock older than `max_age_seconds`
# is treated as stale regardless of PID status, so a crashed run can never
# permanently block every future scheduled run.

from __future__ import annotations

import os
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

DEFAULT_MAX_AGE_SECONDS = 6 * 60 * 60  # 6 hours - far longer than any real cycle should ever take


class RunLockHeld(Exception):
    """Raised by acquire()/the context manager when another instance
    genuinely holds the lock (its PID is still running and it is not
    stale by age either)."""

    def __init__(self, lock_path: Path, holder_pid: int | None, age_seconds: float):
        self.lock_path = lock_path
        self.holder_pid = holder_pid
        self.age_seconds = age_seconds
        super().__init__(
            f"lock {lock_path} is held by PID {holder_pid} (age {age_seconds:.0f}s) — refusing to start a second run"
        )


def _pid_is_running(pid: int) -> bool:
    """Windows-first check (this project's real deployment target —
    scripts/run_pipeline.py and friends are already Windows/Task-Scheduler-
    oriented). Falls back to a conservative "assume running" on any error —
    never assume a process is dead just because we failed to check; the
    age-ceiling fallback below still protects against a truly stuck lock."""
    try:
        result = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
            capture_output=True, text=True, timeout=10,
        )
        return str(pid) in result.stdout
    except Exception:
        return True


BOOT_TOLERANCE_SECONDS = 120  # clock/boot-time measurement slack


def _boot_time() -> float | None:
    """Wall-clock time of the last system boot, or None if unknown (then
    this check simply doesn't apply). 2026-11-13: after an unexpected
    reboot Windows reused a crashed run's PID for taskhostw.exe, so the
    PID check called a dead lock live and blocked the next run for up to
    max_age_seconds. No process that held a lock survives a reboot, so a
    lock written before the last boot is always stale."""
    try:
        if os.name == "nt":
            import ctypes

            tick = ctypes.windll.kernel32.GetTickCount64
            tick.restype = ctypes.c_ulonglong
            return time.time() - tick() / 1000.0
        with open("/proc/uptime", encoding="ascii") as f:
            return time.time() - float(f.read().split()[0])
    except (OSError, AttributeError, ValueError):
        return None


@dataclass
class _LockInfo:
    pid: int | None
    acquired_at: float | None


def _read_lock_info(lock_path: Path) -> _LockInfo:
    try:
        content = lock_path.read_text(encoding="utf-8").strip()
        pid_str, _, ts_str = content.partition(":")
        return _LockInfo(pid=int(pid_str) if pid_str else None, acquired_at=float(ts_str) if ts_str else None)
    except (OSError, ValueError):
        return _LockInfo(pid=None, acquired_at=None)


class RunLock:
    """Usage:

        with RunLock(lock_dir / "location_sourcing_cycle.lock"):
            ... the one real cycle body ...

    Raises RunLockHeld immediately (never blocks/waits) if another
    genuinely-live instance holds it — a scheduled task that can't acquire
    the lock should simply exit non-zero and let the NEXT scheduled trigger
    try again, never queue or wait (CLAUDE.md: no invented rotation
    timing)."""

    def __init__(self, lock_path: Path, *, max_age_seconds: int = DEFAULT_MAX_AGE_SECONDS):
        self.lock_path = Path(lock_path)
        self.max_age_seconds = max_age_seconds
        self._acquired = False

    def acquire(self) -> None:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(str(self.lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            info = _read_lock_info(self.lock_path)
            age = (time.time() - info.acquired_at) if info.acquired_at is not None else float("inf")
            boot = _boot_time()
            before_boot = (info.acquired_at is not None and boot is not None
                           and info.acquired_at < boot - BOOT_TOLERANCE_SECONDS)
            stale = (age > self.max_age_seconds or info.pid is None or before_boot
                     or not _pid_is_running(info.pid))
            if not stale:
                raise RunLockHeld(self.lock_path, info.pid, age)
            # Stale - safe to reclaim (crashed job, or an unrecognizable
            # lock file) - overwrite rather than requiring manual cleanup.
            fd = os.open(str(self.lock_path), os.O_CREAT | os.O_WRONLY | os.O_TRUNC)

        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(f"{os.getpid()}:{time.time()}")
        self._acquired = True

    def release(self) -> None:
        if self._acquired:
            try:
                self.lock_path.unlink()
            except FileNotFoundError:
                pass
            self._acquired = False

    def __enter__(self) -> "RunLock":
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()
