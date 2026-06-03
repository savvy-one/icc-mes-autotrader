"""Idempotency tests for ICCLumibotStrategy.initialize().

Lumibot's lifecycle (broker probe → watchdog restart → live session) can call
initialize() multiple times in one process. Each previously created a fresh
RiskEngine + Trader set, causing the Jun 3 2026 kill-switch bypass.

We exercise the guard logic by binding the methods onto a bare stub class,
sidestepping Lumibot's broker requirements.
"""

from __future__ import annotations

import logging

import pytest

from icc.broker.lumibot_strategy import ICCLumibotStrategy


class _StubStrategy:
    """Bare stub that mimics the subset of ICCLumibotStrategy state the guard touches."""

    def __init__(self, parameters: dict | None = None):
        self.parameters = parameters or {}
        self._do_init_calls = 0
        self._tickers: list[str] = []

    # Bind the production methods unchanged
    initialize = ICCLumibotStrategy.initialize
    _snapshot_params = ICCLumibotStrategy._snapshot_params
    _handle_reinit_attempt = ICCLumibotStrategy._handle_reinit_attempt

    def _do_initialize(self):
        # Stand-in for the real heavy setup. Records the call so we can assert
        # it ran exactly once, and populates _tickers since the guard's reuse
        # message reads len(self._tickers).
        self._do_init_calls += 1
        self._tickers = list(self.parameters.get("tickers") or [])


class TestInitializeIdempotency:
    def test_second_call_is_a_noop(self):
        s = _StubStrategy({"tickers": ["SPY", "NVDA"], "instrument_type": "OPTIONS"})
        s.initialize()
        s.initialize()
        assert s._do_init_calls == 1

    def test_four_calls_match_jun_3_2026_pattern(self):
        """Jun 3 log showed 4 initialize() calls (probes + watchdog + live).
        With the guard only the first should trigger _do_initialize()."""
        s = _StubStrategy({"tickers": ["SPY", "NVDA", "TSLA", "META", "MSFT"]})
        for _ in range(4):
            s.initialize()
        assert s._do_init_calls == 1
        assert s._tickers == ["SPY", "NVDA", "TSLA", "META", "MSFT"]

    def test_initialized_flag_set_after_first_call(self):
        s = _StubStrategy({"tickers": ["SPY"]})
        assert not getattr(s, "_initialized", False)
        s.initialize()
        assert s._initialized is True

    def test_params_snapshot_captured_after_first_call(self):
        s = _StubStrategy({"tickers": ["SPY"], "instrument_type": "OPTIONS"})
        s.initialize()
        snap = s._init_params_snapshot
        assert snap["tickers"] == ("SPY",)
        assert snap["instrument_type"] == "OPTIONS"

    def test_warn_when_parameters_change_between_calls(self, caplog):
        s = _StubStrategy({"tickers": ["SPY"], "instrument_type": "OPTIONS"})
        s.initialize()
        # Sneak a new tickers list onto parameters and re-init
        s.parameters["tickers"] = ["SPY", "AAPL"]
        with caplog.at_level(logging.WARNING):
            s.initialize()
        assert any(
            "called again with different parameters" in r.message
            for r in caplog.records
        )
        # Guard still prevented re-running setup
        assert s._do_init_calls == 1

    def test_silent_reuse_when_parameters_match(self, caplog):
        s = _StubStrategy({"tickers": ["SPY"], "instrument_type": "OPTIONS"})
        s.initialize()
        with caplog.at_level(logging.WARNING):
            s.initialize()
        # No warning logged when params unchanged
        assert not any(
            "different parameters" in r.message for r in caplog.records
        )


class TestSnapshotParams:
    def test_captures_instrument_type(self):
        s = _StubStrategy({"instrument_type": "OPTIONS"})
        assert s._snapshot_params()["instrument_type"] == "OPTIONS"

    def test_captures_option_underlying(self):
        s = _StubStrategy({"option_underlying": "MES"})
        assert s._snapshot_params()["option_underlying"] == "MES"

    def test_captures_strategy_name(self):
        s = _StubStrategy({"strategy_name": "ORB"})
        assert s._snapshot_params()["strategy_name"] == "ORB"

    def test_tickers_normalized_to_tuple(self):
        """List vs tuple shouldn't trigger a spurious mismatch."""
        s = _StubStrategy({"tickers": ["SPY", "NVDA"]})
        assert s._snapshot_params()["tickers"] == ("SPY", "NVDA")

    def test_missing_tickers_is_empty_tuple_not_none(self):
        s = _StubStrategy({})
        assert s._snapshot_params()["tickers"] == ()

    def test_event_bus_excluded_from_snapshot(self):
        """event_bus identity is unstable across Lumibot lifecycle — must not be compared."""
        s = _StubStrategy({"event_bus": object(), "instrument_type": "OPTIONS"})
        snap = s._snapshot_params()
        assert "event_bus" not in snap
