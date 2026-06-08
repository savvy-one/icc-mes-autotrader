"""RegimeFilter — directional bias gate based on SPY vs N-day EMA.

Skip CALL entries in downtrend, PUT entries in uptrend, allow both in
a neutral band around the EMA. May 2026 data showed the strategy is
hyper-sensitive to whether ORB breakouts align with intraday regime —
losing days happened when CALLs fired into bearish markets.
"""

from __future__ import annotations

import logging
import time
from typing import Literal

logger = logging.getLogger(__name__)

Regime = Literal["uptrend", "downtrend", "neutral"]


class RegimeFilter:
    """Computes market regime from a reference symbol's price vs its EMA.

    Cached for `refresh_minutes` to avoid hammering the data source. Falls
    back to "neutral" (allow both directions) on any data error so a
    transient outage doesn't block all trading.
    """

    def __init__(
        self,
        symbol: str = "SPY",
        ema_period: int = 20,
        neutral_band_pct: float = 0.5,
        refresh_minutes: int = 30,
        price_provider=None,
        ema_provider=None,
    ):
        self._symbol = symbol
        self._ema_period = ema_period
        self._neutral_band = neutral_band_pct / 100.0  # 0.5% → 0.005
        self._refresh_secs = refresh_minutes * 60
        self._price_provider = price_provider or _yf_price
        self._ema_provider = ema_provider or _yf_ema
        self._cached: Regime | None = None
        self._cached_at: float = 0.0
        self._cached_meta: dict | None = None

    def current_regime(self) -> Regime:
        """Returns the current regime, refreshing the cache if stale."""
        now = time.time()
        if self._cached is not None and (now - self._cached_at) < self._refresh_secs:
            return self._cached
        try:
            price = self._price_provider(self._symbol)
            ema = self._ema_provider(self._symbol, self._ema_period)
        except Exception as e:
            logger.warning("RegimeFilter: data fetch failed (%s) — defaulting neutral", e)
            self._cached = "neutral"
            self._cached_at = now
            self._cached_meta = {"error": str(e)}
            return self._cached

        if price is None or ema is None or ema == 0:
            logger.warning("RegimeFilter: missing price/ema — defaulting neutral")
            self._cached = "neutral"
            self._cached_at = now
            return self._cached

        deviation = (price - ema) / ema
        if abs(deviation) <= self._neutral_band:
            regime: Regime = "neutral"
        elif deviation > 0:
            regime = "uptrend"
        else:
            regime = "downtrend"

        self._cached = regime
        self._cached_at = now
        self._cached_meta = {
            "symbol": self._symbol,
            "price": price,
            "ema": ema,
            "deviation_pct": deviation * 100,
        }
        logger.info(
            "RegimeFilter[%s]: %s (price=%.2f ema-%d=%.2f dev=%+.2f%%)",
            self._symbol, regime, price, self._ema_period, ema, deviation * 100,
        )
        return regime

    def allows(self, direction: str) -> bool:
        """True if a trade in the given direction is allowed under current regime.

        direction: "long" (CALL) or "short" (PUT).
        - Uptrend: long allowed, short blocked.
        - Downtrend: short allowed, long blocked.
        - Neutral: both allowed.
        """
        regime = self.current_regime()
        if regime == "neutral":
            return True
        if direction == "long":
            return regime == "uptrend"
        if direction == "short":
            return regime == "downtrend"
        return True

    def blocks(self, direction: str, block_neutral: bool = False) -> bool:
        """True if an entry in `direction` should be vetoed under the current regime.

        Inverse of :meth:`allows`, plus an optional neutral veto: when
        ``block_neutral`` is set, neutral days are blocked entirely. Neutral days
        (Jun 3 & Jun 5 2026) had no directional protection and ate the budget.
        """
        regime = self.current_regime()
        if regime == "neutral":
            return bool(block_neutral)
        if direction == "long":
            return regime != "uptrend"
        if direction == "short":
            return regime != "downtrend"
        return False

    @property
    def last_meta(self) -> dict | None:
        """Most recent classification metadata (price/ema/deviation) for logging."""
        return self._cached_meta


# ---------------------------------------------------------------------------
# Default data providers (yfinance — already a dependency for option_chain.py)
# ---------------------------------------------------------------------------


def _yf_price(symbol: str) -> float | None:
    import yfinance as yf
    info = yf.Ticker(symbol).fast_info
    price = getattr(info, "last_price", None)
    if price is not None:
        return float(price)
    price = getattr(info, "previous_close", None)
    return float(price) if price is not None else None


def _yf_ema(symbol: str, period: int) -> float | None:
    """N-day EMA of close prices. Pulls ~2× the period for warm-up."""
    import yfinance as yf
    hist = yf.Ticker(symbol).history(period=f"{period * 2}d", interval="1d")
    if hist.empty or "Close" not in hist.columns:
        return None
    ema = hist["Close"].ewm(span=period, adjust=False).mean().iloc[-1]
    return float(ema)
