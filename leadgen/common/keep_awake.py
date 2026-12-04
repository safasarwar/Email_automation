# 2026-09-10 "prevent power/sleep from silently destroying production
# runs" fix — real incident 2026-09-09: the 08:00 scheduled Location
# Sourcing Cycle was killed mid-execution when Windows put the machine to
# sleep (Sleep Reason: Battery, confirmed via the real System Event Log —
# Event ID 42 at 08:10:58 local, ~2 minutes into the run) and the machine
# later had an unclean shutdown (Event ID 6008/41), losing the in-flight
# run entirely (see leadgen.common.run_lock's own stale-recovery design,
# which correctly self-heals AFTER the fact — this module addresses the
# root cause instead: not sleeping in the first place while a real
# scheduled cycle is actively running).
#
# This is a genuinely minimal, scoped, code-level fix — NOT a change to
# any global Windows power-plan/battery setting. It uses the standard
# Windows API (SetThreadExecutionState) to tell the OS "do not let the
# system's normal idle/battery sleep timer fire while I hold this
# request" for exactly the duration this process is actively working —
# the moment the process releases the request (or exits, since the OS
# automatically clears an ES_CONTINUOUS request when its owning thread/
# process ends), normal sleep behavior resumes exactly as configured by
# the user. It does NOT prevent a genuine hardware-forced critical-
# battery emergency shutdown (Windows always allows that, by design, to
# avoid data loss) — only the ordinary "sleep after N minutes on battery"
# power-plan action that a scheduled unattended task should not be
# silently interrupted by.
#
# No-op on any non-Windows platform (this project's real deployment
# target is Windows/Task Scheduler — see every other script in scripts/)
# and fails SAFE (never raises) if the API call itself is unavailable for
# any reason — a failed keep-awake request must never abort a real
# production run; it only means the OLD risk (today's incident) remains,
# which is exactly the same risk profile as before this fix existed.

from __future__ import annotations

import contextlib
import sys

# Real, documented Windows kernel32 SetThreadExecutionState flags
# (winnt.h) — ES_CONTINUOUS combined with ES_SYSTEM_REQUIRED tells
# Windows "keep the system awake until told otherwise", without also
# forcing the DISPLAY to stay on (ES_DISPLAY_REQUIRED is deliberately
# NOT set — an unattended scheduled task has no need to keep the screen
# lit, only the system itself running).
_ES_CONTINUOUS = 0x80000000
_ES_SYSTEM_REQUIRED = 0x00000001


def _set_execution_state(flags: int) -> bool:
    if sys.platform != "win32":
        return False
    try:
        import ctypes

        result = ctypes.windll.kernel32.SetThreadExecutionState(flags)  # type: ignore[attr-defined]
        return result != 0
    except Exception:
        # Never let a keep-awake failure take down a real production run
        # (CLAUDE.md §7 — but this specific failure mode is genuinely
        # "cannot improve on the pre-fix risk", not a new silent failure
        # of the pipeline's own work, so it is deliberately swallowed
        # rather than recorded as a processing_errors row).
        return False


def prevent_system_sleep() -> bool:
    """Call once, near the start of a real scheduled production run
    (after the run lock is acquired) — requests that Windows not put the
    system to sleep due to its normal idle/battery timers while this
    process is active. Returns True if the request was made successfully
    (informational only — callers should proceed with real work either
    way, per this module's own fail-safe design)."""
    return _set_execution_state(_ES_CONTINUOUS | _ES_SYSTEM_REQUIRED)


def allow_system_sleep() -> None:
    """Call once, in a `finally` block symmetric with prevent_system_
    sleep(), to release the request — restores the system's normal sleep
    behavior exactly as the user configured it. Safe/no-op to call even
    if prevent_system_sleep() was never called or failed."""
    _set_execution_state(_ES_CONTINUOUS)


@contextlib.contextmanager
def keep_system_awake():
    """Context-manager convenience: `with keep_system_awake(): ...`"""
    prevent_system_sleep()
    try:
        yield
    finally:
        allow_system_sleep()
