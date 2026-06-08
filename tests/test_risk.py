"""Tests for RiskEngine."""

import time
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from icc.config import RiskConfig
from icc.core.risk import RiskEngine
from icc.db.models import Base, RiskStateRecord


@pytest.fixture
def db_session():
    """In-memory SQLite session for persistence tests."""
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    session = Session()
    yield session
    session.close()


@pytest.fixture
def engine():
    return RiskEngine(RiskConfig(
        account_size=500.0,
        max_trades_per_session=2,
    ))


class TestRiskEngine:
    def test_initial_state(self, engine):
        assert engine.state.daily_pnl == 0.0
        assert engine.state.trade_count == 0
        assert not engine.state.killed

    def test_can_open_trade_initially(self, engine):
        allowed, reason = engine.can_open_trade()
        assert allowed
        assert reason == "OK"

    def test_kill_switch_on_20pct_loss(self, engine):
        engine.update_pnl(-100.0)  # 20% of $500
        assert engine.check_kill_switch()
        assert engine.state.killed

    def test_pre_kill_on_18pct_loss(self, engine):
        engine.update_pnl(-90.0)  # 18% of $500
        assert engine.check_pre_kill()
        allowed, reason = engine.can_open_trade()
        assert not allowed
        assert "Pre-kill" in reason

    def test_max_trades_blocks(self, engine):
        engine.record_trade()
        engine.record_trade()
        allowed, reason = engine.can_open_trade()
        assert not allowed
        assert "Max trades" in reason

    def test_max_open_positions_blocks(self, engine):
        engine.set_open_positions(1)
        allowed, reason = engine.can_open_trade()
        assert not allowed
        assert "Max open positions" in reason

    def test_consecutive_losses_blocks(self, engine):
        engine.update_pnl(-10.0)
        engine.update_pnl(-10.0)
        # Override cooldown by setting last_loss_time far back
        engine.state.last_loss_time = time.time() - 999
        allowed, reason = engine.can_open_trade()
        assert not allowed
        assert "consecutive losses" in reason

    def test_scratch_loss_not_counted(self, engine):
        engine.update_pnl(-5.0)
        engine.update_pnl(-5.0)
        assert engine.state.consecutive_losses == 0

    def test_mixed_scratch_and_real_loss(self, engine):
        # Stay under the $100 daily kill threshold so consecutive-losses gate fires first
        engine.update_pnl(-30.0)
        engine.update_pnl(-3.0)   # scratch — doesn't count
        engine.update_pnl(-30.0)
        engine.state.last_loss_time = time.time() - 999
        allowed, reason = engine.can_open_trade()
        assert not allowed
        assert "consecutive losses" in reason
        assert engine.state.consecutive_losses == 2


class TestRiskEnginePersistence:
    """RiskState must survive process restarts within a trading day."""

    def _cfg(self):
        return RiskConfig(account_size=500.0, max_trades_per_session=10)

    def test_state_persists_across_restart(self, db_session):
        """A second RiskEngine on the same date hydrates from the first's writes."""
        today = "2026-05-18"
        e1 = RiskEngine(self._cfg(), db_session=db_session, today_provider=lambda: today)
        e1.update_pnl(-50.0)
        e1.record_trade()
        e1.update_pnl(-40.0)
        e1.record_trade()

        # Simulate process restart: brand new engine, same DB, same date
        e2 = RiskEngine(self._cfg(), db_session=db_session, today_provider=lambda: today)
        assert e2.state.daily_pnl == pytest.approx(-90.0)
        assert e2.state.trade_count == 2
        assert e2.state.consecutive_losses == 2

    def test_kill_switch_survives_restart(self, db_session):
        """The kill flag must persist — restarting can't bypass it."""
        today = "2026-05-18"
        e1 = RiskEngine(self._cfg(), db_session=db_session, today_provider=lambda: today)
        e1.update_pnl(-100.0)  # 20% of $500 → kill switch
        e1.check_kill_switch()
        assert e1.state.killed

        e2 = RiskEngine(self._cfg(), db_session=db_session, today_provider=lambda: today)
        assert e2.state.killed
        allowed, reason = e2.can_open_trade()
        assert not allowed
        assert "Kill switch" in reason

    def test_different_dates_isolated(self, db_session):
        """Yesterday's state must not bleed into today."""
        e1 = RiskEngine(
            self._cfg(), db_session=db_session, today_provider=lambda: "2026-05-17"
        )
        e1.update_pnl(-80.0)
        e1.record_trade()

        e2 = RiskEngine(
            self._cfg(), db_session=db_session, today_provider=lambda: "2026-05-18"
        )
        assert e2.state.daily_pnl == 0.0
        assert e2.state.trade_count == 0

    def test_reset_session_clears_persisted_state(self, db_session):
        today = "2026-05-18"
        e1 = RiskEngine(self._cfg(), db_session=db_session, today_provider=lambda: today)
        e1.update_pnl(-50.0)
        e1.record_trade()
        e1.reset_session()

        e2 = RiskEngine(self._cfg(), db_session=db_session, today_provider=lambda: today)
        assert e2.state.daily_pnl == 0.0
        assert e2.state.trade_count == 0
        assert not e2.state.killed

    def test_no_db_session_is_backward_compatible(self):
        """Without db_session, RiskEngine behaves as it always has."""
        e = RiskEngine(self._cfg())  # no db_session
        e.update_pnl(-30.0)
        e.record_trade()
        assert e.state.daily_pnl == -30.0
        assert e.state.trade_count == 1


class TestRiskEngineSiblingKill:
    """Multiple RiskEngine instances in the same process must see each others'
    kills via the DB. Jun 3 2026 bug: Lumibot setup flow created 4 separate
    RiskEngine instances. TSLA loss killed one; siblings kept trading."""

    def _cfg(self):
        return RiskConfig(account_size=500.0, max_trades_per_session=10)

    def test_sibling_kill_visible_via_is_killed(self, db_session):
        """A kill set on one engine must be visible to a sibling via is_killed()."""
        today = "2026-06-03"
        e1 = RiskEngine(self._cfg(), db_session=db_session, today_provider=lambda: today)
        e2 = RiskEngine(self._cfg(), db_session=db_session, today_provider=lambda: today)
        # Both start clean
        assert not e1.is_killed()
        assert not e2.is_killed()

        # e1 takes the loss and trips the kill switch
        e1.update_pnl(-150.0)
        assert e1.check_kill_switch() is True
        assert e1.state.killed is True

        # e2's in-memory state was never touched, BUT is_killed() should rehydrate
        # and pick up e1's persisted kill flag.
        assert e2.is_killed() is True

    def test_sibling_kill_blocks_can_open_trade(self, db_session):
        """can_open_trade() on sibling must respect another instance's kill."""
        today = "2026-06-03"
        e1 = RiskEngine(self._cfg(), db_session=db_session, today_provider=lambda: today)
        e2 = RiskEngine(self._cfg(), db_session=db_session, today_provider=lambda: today)

        e1.update_pnl(-150.0)
        e1.check_kill_switch()

        allowed, reason = e2.can_open_trade()
        assert not allowed
        assert "Kill switch" in reason

    def test_sibling_check_kill_switch_fires_independently(self, db_session):
        """A sibling that hasn't had pnl updated locally still trips when DB pnl exceeds cap."""
        today = "2026-06-03"
        e1 = RiskEngine(self._cfg(), db_session=db_session, today_provider=lambda: today)
        e2 = RiskEngine(self._cfg(), db_session=db_session, today_provider=lambda: today)

        # e1 records the loss, but stops short of calling check_kill_switch.
        e1.update_pnl(-150.0)
        assert not e1.state.killed  # only update_pnl ran

        # e2's check_kill_switch rehydrates daily_pnl from DB and trips the switch.
        assert e2.check_kill_switch() is True
        assert e2.state.killed is True

    def test_is_killed_without_db_returns_in_memory_flag(self):
        """Backward compat: no db_session means is_killed() == state.killed."""
        e = RiskEngine(self._cfg())  # no db
        assert e.is_killed() is False
        e.state.killed = True
        assert e.is_killed() is True

    def test_rehydrate_does_not_overwrite_when_db_row_missing(self, db_session):
        """If DB has no row for today, rehydrate is a no-op (no row to read)."""
        today = "2026-06-03"
        e = RiskEngine(self._cfg(), db_session=db_session, today_provider=lambda: today)
        # No persist yet — no row in DB
        e.state.killed = True  # set in-memory (would normally be set by check_kill_switch)
        # is_killed should NOT reset the in-memory flag just because DB has no row
        assert e.is_killed() is True

    def test_cooldown_blocks(self, engine):
        engine.update_pnl(-10.0)
        # Consecutive losses = 1, under max, but cooldown active
        allowed, reason = engine.can_open_trade()
        assert not allowed
        assert "Cooldown" in reason

    def test_reset_session(self, engine):
        engine.update_pnl(-50.0)
        engine.record_trade()
        engine.reset_session()
        assert engine.state.daily_pnl == 0.0
        assert engine.state.trade_count == 0

    def test_commission(self, engine):
        assert engine.compute_commission(2) == 5.0

    def test_slippage_buy(self, engine):
        price = engine.apply_slippage(100.0, "BUY")
        assert price == 100.25  # 1 tick = 0.25

    def test_slippage_sell(self, engine):
        price = engine.apply_slippage(100.0, "SELL")
        assert price == 99.75


class TestPerTradeRiskCap:
    """Hard per-trade veto: one trade can't push the day past the kill cap."""

    def _engine(self):
        # $750 account, 20% kill -> $150 kill cap
        return RiskEngine(RiskConfig(account_size=750.0, daily_loss_kill_pct=0.20))

    def test_remaining_budget_starts_at_kill_cap(self):
        assert self._engine().remaining_kill_budget() == pytest.approx(150.0)

    def test_trade_within_budget_allowed(self):
        allowed, _ = self._engine().can_open_trade(max_loss=100.0)
        assert allowed is True

    def test_trade_exceeding_cap_vetoed(self):
        allowed, reason = self._engine().can_open_trade(max_loss=200.0)
        assert allowed is False
        assert "exceeds remaining kill budget" in reason

    def test_budget_shrinks_after_loss(self):
        e = self._engine()
        # Set pnl directly to isolate the budget math from the post-loss cooldown gate
        e.state.daily_pnl = -100.0        # $50 budget left
        assert e.remaining_kill_budget() == pytest.approx(50.0)
        assert e.can_open_trade(max_loss=100.0)[0] is False   # 100 > 50 -> veto
        assert e.can_open_trade(max_loss=40.0)[0] is True     # 40 <= 50 -> ok

    def test_zero_max_loss_skips_check(self):
        # Backward-compatible: max_loss=0 (futures) never triggers the per-trade veto
        assert self._engine().can_open_trade(max_loss=0.0)[0] is True

    def test_today_nvda_trade_would_be_vetoed(self):
        # Jun 8: NVDA 205P at $2.33 -> $233 worst-case > $150 cap. Now blocked pre-entry.
        allowed, _ = self._engine().can_open_trade(max_loss=2.33 * 100)
        assert allowed is False
