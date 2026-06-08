"""Tests for RegimeFilter."""

import pytest
from icc.core.regime import RegimeFilter


def make_filter(price, ema, neutral_pct=0.5, refresh_minutes=30):
    """RegimeFilter with stubbed providers."""
    return RegimeFilter(
        symbol="SPY",
        ema_period=20,
        neutral_band_pct=neutral_pct,
        refresh_minutes=refresh_minutes,
        price_provider=lambda s: price,
        ema_provider=lambda s, p: ema,
    )


class TestRegimeClassification:
    def test_price_well_above_ema_is_uptrend(self):
        f = make_filter(price=410.0, ema=400.0)  # +2.5% above
        assert f.current_regime() == "uptrend"

    def test_price_well_below_ema_is_downtrend(self):
        f = make_filter(price=390.0, ema=400.0)  # -2.5% below
        assert f.current_regime() == "downtrend"

    def test_price_within_neutral_band_is_neutral(self):
        f = make_filter(price=401.0, ema=400.0, neutral_pct=0.5)  # +0.25%
        assert f.current_regime() == "neutral"

    def test_price_exactly_at_ema_is_neutral(self):
        f = make_filter(price=400.0, ema=400.0)
        assert f.current_regime() == "neutral"


class TestRegimeAllows:
    def test_uptrend_allows_long_blocks_short(self):
        f = make_filter(price=410.0, ema=400.0)
        assert f.allows("long") is True
        assert f.allows("short") is False

    def test_downtrend_allows_short_blocks_long(self):
        f = make_filter(price=390.0, ema=400.0)
        assert f.allows("short") is True
        assert f.allows("long") is False

    def test_neutral_allows_both(self):
        f = make_filter(price=400.5, ema=400.0)
        assert f.allows("long") is True
        assert f.allows("short") is True


class TestRegimeFallback:
    def test_data_error_falls_back_to_neutral(self):
        def boom(s):
            raise RuntimeError("yfinance down")
        f = RegimeFilter(
            symbol="SPY", ema_period=20,
            price_provider=boom,
            ema_provider=lambda s, p: 400.0,
        )
        assert f.current_regime() == "neutral"
        assert f.allows("long") is True
        assert f.allows("short") is True

    def test_missing_price_falls_back_to_neutral(self):
        f = RegimeFilter(
            symbol="SPY", ema_period=20,
            price_provider=lambda s: None,
            ema_provider=lambda s, p: 400.0,
        )
        assert f.current_regime() == "neutral"

    def test_zero_ema_falls_back_to_neutral(self):
        f = RegimeFilter(
            symbol="SPY", ema_period=20,
            price_provider=lambda s: 400.0,
            ema_provider=lambda s, p: 0.0,
        )
        assert f.current_regime() == "neutral"


class TestRegimeCaching:
    def test_cached_within_refresh_window(self):
        """Subsequent calls within refresh window don't refetch data."""
        call_count = {"price": 0, "ema": 0}

        def counted_price(s):
            call_count["price"] += 1
            return 410.0

        def counted_ema(s, p):
            call_count["ema"] += 1
            return 400.0

        f = RegimeFilter(
            symbol="SPY", ema_period=20,
            refresh_minutes=30,
            price_provider=counted_price,
            ema_provider=counted_ema,
        )
        f.current_regime()
        f.current_regime()
        f.current_regime()
        assert call_count["price"] == 1  # cached after first call
        assert call_count["ema"] == 1


class TestRegimeBlocks:
    """blocks() — inverse of allows() plus optional neutral veto (PR #9)."""

    def test_uptrend_blocks_short_allows_long(self):
        f = make_filter(price=410.0, ema=400.0)  # uptrend
        assert f.blocks("short") is True
        assert f.blocks("long") is False

    def test_downtrend_blocks_long_allows_short(self):
        f = make_filter(price=390.0, ema=400.0)  # downtrend
        assert f.blocks("long") is True
        assert f.blocks("short") is False

    def test_neutral_allowed_by_default(self):
        f = make_filter(price=400.0, ema=400.0)  # neutral
        assert f.blocks("long") is False
        assert f.blocks("short") is False

    def test_neutral_blocked_when_block_neutral_set(self):
        f = make_filter(price=400.0, ema=400.0)  # neutral
        assert f.blocks("long", block_neutral=True) is True
        assert f.blocks("short", block_neutral=True) is True

    def test_block_neutral_does_not_affect_trending_days(self):
        up = make_filter(price=410.0, ema=400.0)
        assert up.blocks("long", block_neutral=True) is False  # aligned long still allowed
        assert up.blocks("short", block_neutral=True) is True
