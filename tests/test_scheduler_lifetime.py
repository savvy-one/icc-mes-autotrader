"""Process-lifetime guards in SessionScheduler (2026-08-22 weekend-spin fix)."""
from datetime import datetime, time
from unittest.mock import MagicMock, patch

import pytest

from icc.core import scheduler as sched_mod
from icc.core.scheduler import SessionScheduler, _ET


def _scheduler(is_running: bool = False, close=(15, 45)) -> SessionScheduler:
    session = MagicMock()
    session.is_running = is_running
    s = SessionScheduler(session, close_hour=close[0], close_minute=close[1])
    return s


def _at(dt_str: str):
    """Patch datetime.now() inside the scheduler module to a fixed ET time."""
    fixed = _ET.localize(datetime.strptime(dt_str, "%Y-%m-%d %H:%M"))
    fake = MagicMock(wraps=datetime)
    fake.now = lambda tz=None: fixed if tz is not None else fixed.replace(tzinfo=None)
    return patch.object(sched_mod, "datetime", fake)


def test_session_close_arms_exit_before_flatten():
    s = _scheduler(is_running=True)
    order = []
    s._session.flatten_and_stop.side_effect = lambda: order.append("flatten")
    with patch.object(s, "_arm_forced_exit", side_effect=lambda **kw: order.append("arm")):
        s._session_close()
    assert order == ["arm", "flatten"], "exit timer must be armed before a possibly-hanging flatten"


def test_session_close_arms_exit_even_if_flatten_raises():
    s = _scheduler(is_running=True)
    s._session.flatten_and_stop.side_effect = RuntimeError("IB dead")
    with patch.object(s, "_arm_forced_exit") as arm:
        s._session_close()
    arm.assert_called_once()


def test_arm_forced_exit_is_idempotent():
    s = _scheduler()
    with patch.object(sched_mod.threading if hasattr(sched_mod, "threading") else __import__("threading"), "Thread") as T:
        s._arm_forced_exit(grace_seconds=1, reason="a")
        s._arm_forced_exit(grace_seconds=1, reason="b")
    assert T.call_count == 1
    assert s._exit_armed is True


@pytest.mark.parametrize("when", ["2026-08-22 14:00", "2026-08-23 09:45"])  # Sat, Sun
def test_guard_exits_on_weekend(when):
    s = _scheduler(is_running=False)
    with _at(when), patch.object(s, "_arm_forced_exit") as arm:
        s._after_hours_guard()
    arm.assert_called_once()


def test_guard_exits_after_close_on_weekday():
    s = _scheduler(is_running=False)
    with _at("2026-08-21 16:30"), patch.object(s, "_arm_forced_exit") as arm:  # Fri 16:30 ET
        s._after_hours_guard()
    arm.assert_called_once()


def test_guard_stays_quiet_inside_window():
    s = _scheduler(is_running=False)
    with _at("2026-08-21 09:20"), patch.object(s, "_arm_forced_exit") as arm:  # pre-open idle
        s._after_hours_guard()
    arm.assert_not_called()
    with _at("2026-08-21 12:00"), patch.object(s, "_arm_forced_exit") as arm:
        s._after_hours_guard()
    arm.assert_not_called()
    with _at("2026-08-21 15:55"), patch.object(s, "_arm_forced_exit") as arm:  # inside 20-min pad
        s._after_hours_guard()
    arm.assert_not_called()


def test_guard_leaves_manual_early_session_alone():
    s = _scheduler(is_running=True)
    with _at("2026-08-21 08:30"), patch.object(s, "_arm_forced_exit") as arm:  # before window, running
        s._after_hours_guard()
    arm.assert_not_called()
    s._session.flatten_and_stop.assert_not_called()


def test_guard_flattens_running_session_past_close_arming_exit_first():
    s = _scheduler(is_running=True)
    order = []
    s._session.flatten_and_stop.side_effect = lambda: order.append("flatten")
    with _at("2026-08-21 16:30"), patch.object(s, "_arm_forced_exit", side_effect=lambda **kw: order.append("arm")):
        s._after_hours_guard()
    assert order == ["arm", "flatten"]


def test_window_end_pads_close():
    assert sched_mod._window_end(15, 45) == time(16, 5)
    assert sched_mod._window_end(15, 0) == time(15, 20)
