"""SessionScheduler — APScheduler cron jobs for auto-start/stop trading sessions.

Includes a catch-up interval job that runs every 2 minutes during weekday
trading hours.  If the cron trigger misfires (daemon-thread starvation under
uvicorn), the catch-up detects that no session is running and starts one.
"""

from __future__ import annotations

import logging
from datetime import datetime, time
from typing import TYPE_CHECKING, Any

import pytz
from apscheduler.events import EVENT_JOB_MISSED
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

if TYPE_CHECKING:
    from apscheduler.events import JobEvent
    from icc.web.trading_session import TradingSession

logger = logging.getLogger(__name__)

# Session window defaults (ET)
DEFAULT_OPEN_HOUR = 9
DEFAULT_OPEN_MINUTE = 30
DEFAULT_CLOSE_HOUR = 15
DEFAULT_CLOSE_MINUTE = 45

_ET = pytz.timezone("US/Eastern")

# Process-lifetime guards (see _after_hours_guard / _arm_forced_exit)
_WINDOW_START = time(9, 0)        # ET — earliest the process is allowed to idle
_WINDOW_END_PAD_MIN = 20          # minutes after session close before guard exits
_CLOSE_EXIT_GRACE = 90.0          # seconds after session_close before os._exit
_GUARD_EXIT_GRACE = 10.0          # seconds after guard trips before os._exit


def _window_end(close_hour: int, close_minute: int) -> time:
    total = close_hour * 60 + close_minute + _WINDOW_END_PAD_MIN
    return time(min(total // 60, 23), total % 60)

# Misfire grace wide enough to cover the full trading window so a late
# daemon-thread wake-up still executes the job rather than silently dropping it.
_TRADING_WINDOW_GRACE = 19800  # 5.5 hours in seconds


class SessionScheduler:
    """Manages cron-based auto-start and auto-stop of trading sessions.

    Runs three jobs in US/Eastern timezone:
    - session_open:  cron at open time (default 9:30 ET, weekdays)
    - session_close: cron at close time (default 15:00 ET, weekdays)
    - catch_up:      interval every 2 min — if within trading window and no
                     session running, starts one (guards against cron misfire)
    """

    def __init__(
        self,
        session: TradingSession,
        open_hour: int = DEFAULT_OPEN_HOUR,
        open_minute: int = DEFAULT_OPEN_MINUTE,
        close_hour: int = DEFAULT_CLOSE_HOUR,
        close_minute: int = DEFAULT_CLOSE_MINUTE,
        instrument_type: str = "FUTURES",
        option_underlying: str = "MES",
        strategy_name: str = "ICC",
        tickers: list[str] | None = None,
    ) -> None:
        self._session = session
        self._open_hour = open_hour
        self._open_minute = open_minute
        self._close_hour = close_hour
        self._close_minute = close_minute
        self._open_time = time(open_hour, open_minute)
        self._close_time = time(close_hour, close_minute)
        self._instrument_type = instrument_type
        self._option_underlying = option_underlying
        self._strategy_name = strategy_name
        self._tickers = tickers
        self._scheduler = BackgroundScheduler(timezone="US/Eastern")
        self._exit_armed = False

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self) -> None:
        """Start the scheduler with open/close cron jobs + catch-up check."""
        # Listen for misfires so they appear in logs instead of vanishing.
        self._scheduler.add_listener(self._on_misfire, EVENT_JOB_MISSED)

        self._scheduler.add_job(
            self._session_open,
            CronTrigger(
                day_of_week="mon-fri",
                hour=self._open_hour,
                minute=self._open_minute,
                timezone="US/Eastern",
            ),
            id="session_open",
            replace_existing=True,
            misfire_grace_time=_TRADING_WINDOW_GRACE,
            coalesce=True,
        )
        self._scheduler.add_job(
            self._session_close,
            CronTrigger(
                day_of_week="mon-fri",
                hour=self._close_hour,
                minute=self._close_minute,
                timezone="US/Eastern",
            ),
            id="session_close",
            replace_existing=True,
            misfire_grace_time=_TRADING_WINDOW_GRACE,
            coalesce=True,
        )
        # Catch-up: every 2 minutes, start a session if we're inside the
        # trading window and nothing is running.
        self._scheduler.add_job(
            self._catch_up_check,
            IntervalTrigger(minutes=2, timezone="US/Eastern"),
            id="catch_up",
            replace_existing=True,
            misfire_grace_time=120,
            coalesce=True,
        )
        # After-hours guard: every 5 minutes, exit the process if we're outside
        # the trading window (weekends / after close). Prevents the idle-spin
        # that ran all weekend 2026-08-21→23 at 65% CPU.
        self._scheduler.add_job(
            self._after_hours_guard,
            IntervalTrigger(minutes=5, timezone="US/Eastern"),
            id="after_hours_guard",
            replace_existing=True,
            misfire_grace_time=300,
            coalesce=True,
        )
        self._scheduler.start()
        logger.info(
            "SessionScheduler started: open=%02d:%02d, close=%02d:%02d ET "
            "(catch-up every 2 min, after-hours guard every 5 min)",
            self._open_hour,
            self._open_minute,
            self._close_hour,
            self._close_minute,
        )

    def stop(self) -> None:
        """Shut down the scheduler."""
        self._scheduler.shutdown(wait=False)
        logger.info("SessionScheduler stopped")

    # ------------------------------------------------------------------
    # Job callbacks
    # ------------------------------------------------------------------

    def _session_open(self) -> None:
        """Cron callback: start the live trading session."""
        logger.info("Scheduler: opening trading session (strategy=%s, instrument=%s)",
                     self._strategy_name, self._instrument_type)
        try:
            self._session.start_live(
                instrument_type=self._instrument_type,
                option_underlying=self._option_underlying,
                strategy_name=self._strategy_name,
                tickers=self._tickers,
            )
        except RuntimeError as e:
            logger.error("Scheduler: failed to start session: %s", e)

    def _session_close(self) -> None:
        """Cron callback: flatten positions, stop the session, then exit process.

        The forced-exit timer is armed BEFORE flatten_and_stop() so that a hung
        flatten (e.g. dead IB Gateway connection — 2026-08-21 left the process
        alive and spinning all weekend) can never block process exit.
        """
        logger.info("Scheduler: closing trading session")
        self._arm_forced_exit(grace_seconds=_CLOSE_EXIT_GRACE, reason="session close")
        try:
            self._session.flatten_and_stop()
        except Exception as e:
            logger.error("Scheduler: failed to stop session: %s", e)

    def _arm_forced_exit(self, grace_seconds: float, reason: str) -> None:
        """Start a daemon timer that hard-exits the process after *grace_seconds*.

        Lumibot's thread pool doesn't shut down cleanly, so os._exit(0) is the
        only reliable way to end the process. Exit code 0 tells launchd
        (KeepAlive SuccessfulExit=false) NOT to respawn — the next start comes
        from the weekday StartCalendarInterval.
        """
        if self._exit_armed:
            return
        self._exit_armed = True
        import os
        import threading
        import time as _time

        def _delayed_exit() -> None:
            _time.sleep(grace_seconds)
            logger.info("Scheduler: forced process exit (%s, after %.0fs grace)", reason, grace_seconds)
            logging.shutdown()
            os._exit(0)

        threading.Thread(target=_delayed_exit, daemon=True, name="forced-exit").start()
        logger.info("Scheduler: forced exit armed in %.0fs (%s)", grace_seconds, reason)

    def _after_hours_guard(self) -> None:
        """Interval callback: exit the process when we're outside the trading window.

        Covers weekends, holidays, and any day where session_close failed to end
        the process. Never exits while a session is running inside the window.
        """
        now_et = datetime.now(_ET)
        weekend = now_et.weekday() > 4
        t = now_et.time()
        before_window = t < _WINDOW_START
        after_window = t >= _window_end(self._close_hour, self._close_minute)
        if not (weekend or before_window or after_window):
            return
        if self._session.is_running and not after_window:
            # Session legitimately running (e.g. manual start) — leave it alone.
            return
        logger.info(
            "Scheduler: after-hours guard — outside trading window (%s ET, weekend=%s), exiting process",
            now_et.strftime("%a %H:%M"), weekend,
        )
        if self._session.is_running:
            # Arm exit FIRST so a hung flatten can't keep the process alive.
            self._arm_forced_exit(grace_seconds=_CLOSE_EXIT_GRACE, reason="after-hours guard (running session)")
            logger.warning("Scheduler: after-hours guard — session still running past close, stopping")
            try:
                self._session.flatten_and_stop()
            except Exception as e:
                logger.error("Scheduler: after-hours flatten failed: %s", e)
        else:
            self._arm_forced_exit(grace_seconds=_GUARD_EXIT_GRACE, reason="after-hours guard")

    def _catch_up_check(self) -> None:
        """Interval callback: start session if inside trading window and idle."""
        now_et = datetime.now(_ET)
        # Weekdays only (Monday=0 … Friday=4)
        if now_et.weekday() > 4:
            return
        current_time = now_et.time()
        if current_time < self._open_time or current_time >= self._close_time:
            return
        if self._session.is_running:
            return
        logger.warning(
            "Scheduler: catch-up check — no session running at %s ET, starting (strategy=%s, instrument=%s)",
            now_et.strftime("%H:%M:%S"),
            self._strategy_name,
            self._instrument_type,
        )
        try:
            self._session.start_live(
                instrument_type=self._instrument_type,
                option_underlying=self._option_underlying,
                strategy_name=self._strategy_name,
                tickers=self._tickers,
            )
        except RuntimeError as e:
            logger.error("Scheduler: catch-up failed to start session: %s", e)

    # ------------------------------------------------------------------
    # Misfire listener
    # ------------------------------------------------------------------

    def _on_misfire(self, event: JobEvent) -> None:
        """Log when APScheduler silently drops a job due to misfire."""
        logger.warning(
            "Scheduler: job '%s' MISFIRED (scheduled_run_time=%s)",
            event.job_id,
            getattr(event, "scheduled_run_time", "unknown"),
        )

    # ------------------------------------------------------------------
    # Status
    # ------------------------------------------------------------------

    def get_status(self) -> dict[str, Any]:
        """Return scheduler status including next fire times."""
        status: dict[str, Any] = {
            "running": self._scheduler.running,
            "strategy_name": self._strategy_name,
            "instrument_type": self._instrument_type,
            "option_underlying": self._option_underlying,
        }
        for job_id in ("session_open", "session_close", "catch_up"):
            job = self._scheduler.get_job(job_id)
            if job and job.next_run_time:
                status[f"next_{job_id}"] = job.next_run_time.isoformat()
            else:
                status[f"next_{job_id}"] = None
        return status
