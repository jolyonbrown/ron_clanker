#!/usr/bin/env bash
# Build data/backtest/ron_clanker_<season>_backtest.db: a copy of the
# season's latest archive DB plus season_team_history (which the archive
# predates). backtest/data.py prefers this file. Re-run after a rollover.
set -euo pipefail
cd "$(dirname "$0")/.."
SEASON="${1:-2025-26}"
SRC=$(ls data/archives/${SEASON}_*/ron_clanker_${SEASON}.db | sort | tail -1)
mkdir -p data/backtest
DST="data/backtest/ron_clanker_${SEASON}_backtest.db"
cp "$SRC" "$DST"
venv/bin/python scripts/build_season_team_history.py --db "$DST"
echo "built $DST from $SRC"
