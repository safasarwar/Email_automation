"""Real tests for leadgen/common/keep_awake.py (2026-09-10 "prevent power/
sleep from silently destroying production runs" fix - real incident
2026-09-09: the scheduled Location Sourcing Cycle was killed mid-run when
Windows put the machine to sleep on battery)."""

from __future__ import annotations

import sys
from unittest.mock import MagicMock, patch

from leadgen.common import keep_awake


def test_prevent_system_sleep_calls_the_real_windows_api_with_both_flags():
    """ES_CONTINUOUS | ES_SYSTEM_REQUIRED, per the real documented
    winnt.h flag values - never ES_DISPLAY_REQUIRED (an unattended
    scheduled task has no need to keep the screen lit)."""
    fake_kernel32 = MagicMock()
    fake_kernel32.SetThreadExecutionState.return_value = 1  # non-zero == success
    with patch.object(sys, "platform", "win32"), patch("ctypes.windll", MagicMock(kernel32=fake_kernel32), create=True):
        result = keep_awake.prevent_system_sleep()

    assert result is True
    fake_kernel32.SetThreadExecutionState.assert_called_once_with(0x80000000 | 0x00000001)


def test_allow_system_sleep_restores_plain_continuous_only():
    fake_kernel32 = MagicMock()
    fake_kernel32.SetThreadExecutionState.return_value = 1
    with patch.object(sys, "platform", "win32"), patch("ctypes.windll", MagicMock(kernel32=fake_kernel32), create=True):
        keep_awake.allow_system_sleep()

    fake_kernel32.SetThreadExecutionState.assert_called_once_with(0x80000000)


def test_non_windows_platform_is_a_safe_noop():
    with patch.object(sys, "platform", "linux"):
        assert keep_awake.prevent_system_sleep() is False
        keep_awake.allow_system_sleep()  # must not raise


def test_api_failure_never_raises_and_never_blocks_a_real_run():
    """CLAUDE.md §7-adjacent discipline: a keep-awake failure must never
    take down the real production work it wraps - it only means the
    pre-fix sleep risk remains, never a new failure of its own."""
    fake_kernel32 = MagicMock()
    fake_kernel32.SetThreadExecutionState.side_effect = OSError("no such API on this build")
    with patch.object(sys, "platform", "win32"), patch("ctypes.windll", MagicMock(kernel32=fake_kernel32), create=True):
        assert keep_awake.prevent_system_sleep() is False  # never raises
        keep_awake.allow_system_sleep()  # never raises


def test_context_manager_always_releases_even_on_exception():
    fake_kernel32 = MagicMock()
    fake_kernel32.SetThreadExecutionState.return_value = 1
    with patch.object(sys, "platform", "win32"), patch("ctypes.windll", MagicMock(kernel32=fake_kernel32), create=True):
        try:
            with keep_awake.keep_system_awake():
                raise ValueError("simulated real work failure")
        except ValueError:
            pass

    calls = [c.args[0] for c in fake_kernel32.SetThreadExecutionState.call_args_list]
    assert calls == [0x80000000 | 0x00000001, 0x80000000]  # prevent, then release - in order
