"""Tests for the 0DTE-specific tighter premium_stop_pct.

Jun 3 and Jun 5 both lost ~50% of premium in a single polling cycle on
TSLA 0DTE contracts. 20% stop catches nothing in that scenario; 10%
catches enough of the in-between cases to matter.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from unittest.mock import MagicMock

import pytest

from icc.config import OptionsConfig, load_config
from icc.constants import OrderSide
from icc.core.trader import Trader
from icc.market.candle import Candle
from icc.oms.position_tracker import PositionTracker
from icc.oms.manager import OrderManager


@dataclass(frozen=True)
class _StubContract:
    """Minimal OptionContract stand-in for the stop-check path."""
    expiration: date
    underlying: str = "TSLA"
    option_type: str = "PUT"
    strike: float = 412.5
    premium: float = 1.75
    multiplier: float = 100.0
    delta: float = 0.0

    @property
    def symbol(self) -> str:
        return f"{self.underlying}{self.expiration.strftime('%y%m%d')}{self.option_type[0]}{self.strike:.0f}"


def _make_trader(options_overrides: dict | None = None) -> Trader:
    """Trader instance configured for ORB OPTIONS, suitable for the exit-check path."""
    cfg = load_config("backtest")
    cfg.options.instrument_type = "OPTIONS"
    cfg.strategy_name = "ORB"
    if options_overrides:
        for k, v in options_overrides.items():
            setattr(cfg.options, k, v)
    oms = OrderManager(broker=MagicMock())
    return Trader(config=cfg, order_manager=oms)


def _candle(ts: datetime, close: float = 0.0) -> Candle:
    return Candle(
        timestamp=ts, open=close, high=close, low=close, close=close, volume=1
    )


def _open_long_option(trader: Trader, contract: _StubContract, entry_premium: float):
    """Simulate the post-entry state the exit-check expects."""
    trader.positions.open_position(
        side=OrderSide.BUY,
        entry_price=entry_premium,
        stop_price=entry_premium * 0.5,  # not consulted by premium_stop
        target_price=entry_premium * 2.0,
        multiplier=contract.multiplier,
        entry_premium=entry_premium,
    )
    trader._active_contract = contract
    # Stub the live premium feed so _get_current_premium returns the candle close.
    trader._premium_feed = None


class TestConfigDefaults:
    def test_0dte_stop_default_is_tighter_than_regular(self):
        cfg = OptionsConfig()
        assert cfg.premium_stop_pct_0dte == 0.10
        assert cfg.premium_stop_pct == 0.20
        assert cfg.premium_stop_pct_0dte < cfg.premium_stop_pct


class TestPremiumStop0DTEThreshold:
    """When the contract expires today (0DTE), the 10% threshold should fire."""

    TODAY = date(2026, 6, 8)
    TS = datetime(2026, 6, 8, 10, 30)

    def test_zero_dte_exits_at_10_percent_drop(self):
        trader = _make_trader()
        contract = _StubContract(expiration=self.TODAY)
        _open_long_option(trader, contract, entry_premium=1.75)
        # 11% drop: 1.75 → 1.5575. Above the 20% non-0DTE threshold but
        # below the 10% 0DTE threshold → should exit.
        post_drop = 1.75 * (1 - 0.11)
        trader._check_option_exit(_candle(self.TS, close=post_drop))
        assert trader.positions.is_flat

    def test_zero_dte_does_not_exit_at_9_percent_drop(self):
        trader = _make_trader()
        contract = _StubContract(expiration=self.TODAY)
        _open_long_option(trader, contract, entry_premium=1.75)
        # 9% drop — under the 10% threshold, should stay in.
        post_drop = 1.75 * (1 - 0.09)
        trader._check_option_exit(_candle(self.TS, close=post_drop))
        assert not trader.positions.is_flat

    def test_non_zero_dte_uses_old_20_percent_threshold(self):
        """An 11% drop on a non-0DTE contract should NOT trigger a stop."""
        trader = _make_trader()
        contract = _StubContract(expiration=date(2026, 6, 15))  # 7 days out
        _open_long_option(trader, contract, entry_premium=1.75)
        post_drop = 1.75 * (1 - 0.11)
        trader._check_option_exit(_candle(self.TS, close=post_drop))
        assert not trader.positions.is_flat

    def test_non_zero_dte_exits_at_21_percent_drop(self):
        """The 20% threshold still applies to non-0DTE."""
        trader = _make_trader()
        contract = _StubContract(expiration=date(2026, 6, 15))
        _open_long_option(trader, contract, entry_premium=1.75)
        post_drop = 1.75 * (1 - 0.21)
        trader._check_option_exit(_candle(self.TS, close=post_drop))
        assert trader.positions.is_flat

    def test_threshold_uses_candle_date_not_calendar(self):
        """0DTE detection compares to the candle's date, so backtests of past
        days correctly classify their contracts."""
        trader = _make_trader()
        # Candle dated for the contract's expiration → 0DTE for this candle.
        contract = _StubContract(expiration=date(2026, 5, 18))
        _open_long_option(trader, contract, entry_premium=1.75)
        old_ts = datetime(2026, 5, 18, 10, 30)
        trader._check_option_exit(_candle(old_ts, close=1.75 * (1 - 0.11)))
        assert trader.positions.is_flat


class TestJun3Jun5Counterfactual:
    """Confirm the historical losses would have exited earlier on tighter stops."""

    def test_jun3_tsla_would_have_exited_in_first_candle_past_threshold(self):
        """Jun 3 TSLA 428C entered $2.76. A 10% drop is $2.484. The actual
        exit was $1.32 (-52%). Any polled price ≤ $2.484 would have triggered
        the new 0DTE stop instead of waiting for the gap."""
        trader = _make_trader()
        contract = _StubContract(
            expiration=date(2026, 6, 3),
            underlying="TSLA",
            option_type="CALL",
            strike=428.0,
        )
        _open_long_option(trader, contract, entry_premium=2.76)
        # Hypothetical interim candle at -12% (above the actual -52% gap)
        trader._check_option_exit(
            _candle(datetime(2026, 6, 3, 6, 59), close=2.76 * (1 - 0.12))
        )
        assert trader.positions.is_flat

    def test_jun5_tsla_would_have_exited_earlier(self):
        """Jun 5 TSLA 412.5P entered $1.75, exited at $0.85 (-51%). The same
        interim-candle check at -12% would have exited at -$21 instead of -$93."""
        trader = _make_trader()
        contract = _StubContract(
            expiration=date(2026, 6, 5),
            underlying="TSLA",
            option_type="PUT",
            strike=412.5,
        )
        _open_long_option(trader, contract, entry_premium=1.75)
        trader._check_option_exit(
            _candle(datetime(2026, 6, 5, 6, 55), close=1.75 * (1 - 0.12))
        )
        assert trader.positions.is_flat
