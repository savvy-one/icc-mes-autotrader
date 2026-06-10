"""Configuration for the research agent."""

from __future__ import annotations

from pydantic import BaseModel


class ResearchConfig(BaseModel):
    enabled: bool = True
    min_confidence: float = 0.4
    # Calendar
    calendar_file: str = "data/econ_calendar.json"
    # Sit out entire days that carry a high-impact release (CPI/PPI/FOMC/NFP).
    # Most prints land pre-market (5:30 PT), an hour before the open, so a blackout
    # window can't help — but they set the day's volatility/trend. Skip the whole day.
    skip_high_impact_event_days: bool = True
    # ATR regime
    atr_lookback: int = 100
    atr_extreme_pct: float = 0.90  # above 90th percentile = extreme
    atr_low_pct: float = 0.20      # below 20th percentile = low vol
    # Session phase
    opening_minutes: int = 30
    closing_minutes: int = 30
    # Multipliers
    opening_mult: float = 0.8
    closing_mult: float = 0.7
    low_vol_mult: float = 0.7
    high_vol_mult: float = 0.6
    extreme_vol_mult: float = 0.3
    counter_vwap_mult: float = 0.8
