#!/bin/bash
# ICC AutoTrader — managed by launchd (StartCalendarInterval Mon–Fri 06:15 PT)
#
# launchd starts this weekdays at 06:15 PT. Clean exit 0 (session close,
# after-hours guard, weekend check) stays down; a crash (non-zero) respawns
# after 30s via KeepAlive/SuccessfulExit=false.
#
# Cycle: 06:15 start → wait for open → trade → 15:45 ET close → exit 0 → next weekday
#
# User only needs: IB Gateway connected (caffeinate is scoped to this process).
# Mac must be awake at 06:15 — see: sudo pmset repeat wakeorpoweron MTWRF 06:10:00

set -uo pipefail

PROJECT_DIR="$HOME/icc-mes-autotrader"
LOG_DIR="$PROJECT_DIR/logs"
TODAY=$(date +%m%d)
STARTUP_LOG="$LOG_DIR/startup_${TODAY}.log"

mkdir -p "$LOG_DIR"

log() { echo "$(date '+%Y-%m-%d %H:%M:%S') [STARTUP] $*" >> "$STARTUP_LOG"; }

log "=== ICC AutoTrader startup ==="

# 0. Trading-window guard — exit 0 (no respawn) on weekends or outside
#    06:00–13:30 PT. The in-process after-hours guard handles the rest.
DOW=$(date +%u)          # 1=Mon … 7=Sun
HM=$(date +%H%M)
if [ "$DOW" -ge 6 ] || [ "$HM" -lt 0600 ] || [ "$HM" -ge 1330 ]; then
    log "Outside trading window (dow=$DOW time=$HM PT) — not starting"
    exit 0
fi

# 1. Keep the Mac awake ONLY while the trader runs (-w ties caffeinate to
#    this PID, which exec below turns into the trader). Replaces the 24/7
#    com.icc.caffeinate agent.
caffeinate -dims -w $$ &
log "Started caffeinate (PID $!) bound to trader PID $$"

# 2. Kill any stale auto-trader process
pkill -9 -f "icc live" 2>/dev/null || true
sleep 1
rm -f "$PROJECT_DIR/.icc_autotrader.pid"

# 3. Check IB Gateway
if ! pgrep -f JavaApplicationStub > /dev/null 2>&1; then
    log "WARNING: IB Gateway is not running"
fi

# 4. Run auto-trader in FOREGROUND (launchd monitors this process)
cd "$PROJECT_DIR"
source venv/bin/activate
set -a && source .env && set +a

log "Starting auto-trader (foreground) — 5 tickers, ORB, OPTIONS"
exec env PYTHONDONTWRITEBYTECODE=1 icc live --auto \
    --instrument OPTIONS --strategy ORB \
    --tickers SPY,NVDA,TSLA,META,MSFT \
    >> "$LOG_DIR/icc_auto_${TODAY}.log" 2>&1
