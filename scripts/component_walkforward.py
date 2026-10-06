#!/usr/bin/env python
"""
Walk-forward backtest of the component prior on 2025-26 (ron_clanker-mxuh).

Replays last season GW by GW exactly as the cold-start stack would have
seen it: "archive" per-90 rates come from 2024-25 (historical_gameweek_data
in the season archive), the early-season ramp blends in accumulating
2025-26 observations (causally windowed — GW N sees only GWs < N), and
each GW's per-category expectations are scored against actuals with the
same calibration harness the live loop uses (scripts/component_calibration).

Deliberate divergences from the live 2026-27 stack, all documented in the
report header:
  - team priors are FLAT league-average (no per-club 2024-25 GF/GA — the
    archive has no 2024-25 team mapping); the ramp differentiates teams
    from GW2 via observed results, so CS/concede calibration is only
    meaningful from ~GW3;
  - defcon archive rates are ZERO (the stat did not exist in 2024-25), so
    defcon predictions are blend-only and undershoot until ~GW3 — the
    POISSON MACHINERY calibration is what generalises, read it mid-season;
  - no plbet blend, no team-news bump, availability neutralised (statuses
    in the archive are end-of-season, not causal);
  - set-piece orders neutralised (same causality problem).

Runs on a disposable COPY of the archive DB; the live DB is never touched.
"""

import json
import shutil
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path

project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

from data.database import Database                              # noqa: E402
from ml.prediction.component_prior import ComponentColdStart    # noqa: E402
from scripts.component_calibration import calibrate_gameweek    # noqa: E402

ARCHIVE_DIR = project_root / 'data' / 'archives' / '2025-26_20260526_084029'
SCRATCH = Path('/tmp/claude-1000/-home-jolyon-ron-clanker/'
               '0cf1ec5b-630c-4b47-835c-3ac8328cdc0d/scratchpad')
PREV_SEASON = '2024-25'


def build_working_copy() -> Path:
    """Copy the archive DB, patch fixture scores from the season-end API
    snapshot, neutralise availability and set-piece orders."""
    SCRATCH.mkdir(parents=True, exist_ok=True)
    work = SCRATCH / 'walkforward_2025_26.db'
    shutil.copy(ARCHIVE_DIR / 'ron_clanker_2025-26.db', work)

    fixtures = json.loads((ARCHIVE_DIR / 'fpl_api_snapshots'
                           / 'fixtures_all.json').read_text())
    conn = sqlite3.connect(work)
    n_scored = 0
    for f in fixtures:
        if f.get('finished') and f.get('team_h_score') is not None:
            conn.execute(
                "UPDATE fixtures SET team_h_score=?, team_a_score=?, "
                "finished=1 WHERE id=?",
                (f['team_h_score'], f['team_a_score'], f['id']))
            n_scored += 1
    conn.execute("UPDATE players SET status='a', "
                 "chance_of_playing_next_round=NULL, penalties_order=NULL, "
                 "corners_and_indirect_freekicks_order=NULL, "
                 "direct_freekicks_order=NULL")
    conn.commit()
    conn.close()
    print(f"Working copy ready ({n_scored} fixture scores patched)")
    return work


def prev_season_rates(db: Database) -> dict:
    """2024-25 per-player rates keyed by player_code, shaped like the
    bootstrap elements ComponentColdStart.hist expects. starts is the
    >=60-minute proxy (no lineup data for 2024-25)."""
    rows = db.execute_query("""
        SELECT player_code,
               COUNT(*)                      AS apps,
               SUM(minutes)                  AS minutes,
               SUM(minutes >= 60)            AS starts,
               SUM(expected_goals)           AS xg,
               SUM(expected_assists)         AS xa,
               SUM(saves)                    AS saves,
               SUM(bonus)                    AS bonus,
               SUM(yellow_cards)             AS yellows
        FROM historical_gameweek_data
        WHERE season_id = ? AND minutes > 0
        GROUP BY player_code
    """, (PREV_SEASON,))
    hist = {}
    for r in rows:
        m = r['minutes'] or 0
        per90 = (lambda tot: (tot or 0) / m * 90.0 if m else 0.0)
        hist[r['player_code']] = {
            'code': r['player_code'],
            'minutes': m,
            'starts': r['starts'] or 0,
            'expected_goals': float(r['xg'] or 0),
            'expected_goals_per_90': per90(r['xg']),
            'expected_assists_per_90': per90(r['xa']),
            'defensive_contribution_per_90': 0.0,   # stat born 2025-26
            'saves_per_90': per90(r['saves']),
            'bonus': r['bonus'] or 0,
            'yellow_cards': r['yellows'] or 0,
            'penalties_order': None,
            'corners_and_indirect_freekicks_order': None,
            'direct_freekicks_order': None,
        }
    return hist


class WalkForwardPrior(ComponentColdStart):
    """ComponentColdStart wired to the archive copy: 2024-25 synthesized
    rates, flat team priors, no plbet, no news bump."""

    def __init__(self, db: Database, hist: dict, league_att: float,
                 corrections: dict = None):
        # deliberately no super().__init__ — no bootstrap snapshots exist
        # for 2024-25; every field the parent sets is set here.
        self.db = db
        self.hist = hist
        self.corrections = corrections or self._load_corrections()
        # replaying a finished season: every deadline is in the past
        self.enforce_deadline_guard = False
        self.config = {'manager_changes': {},
                       'promoted': {'att': 1.05, 'def': 1.75},
                       'promoted_teams': {}}
        self.league_att = league_att
        self.league_def = league_att   # league scores what it concedes
        teams = db.execute_query("SELECT code FROM teams")
        self.team_rates = {t['code']: {'gf': league_att, 'ga': league_att}
                           for t in teams}

    def _load_plbet_fixtures(self, teams):
        return {}

    def _defence_news_multiplier(self):
        return {}


def gw_flags(db: Database) -> dict:
    """gameweek -> '' | 'DGW' | 'blank' (any team doubling / missing)."""
    flags = {}
    for r in db.execute_query("""
            SELECT event, COUNT(*) n_fix, COUNT(DISTINCT team_h) nh
            FROM fixtures WHERE event IS NOT NULL GROUP BY event"""):
        n = r['n_fix']
        flags[r['event']] = 'DGW' if n > 10 else ('blank' if n < 10 else '')
    return flags


def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument('--baseline', action='store_true',
                    help="run with all correction factors at 1.0")
    args = ap.parse_args()

    work = build_working_copy()
    db = Database(str(work))

    hist = prev_season_rates(db)
    total_goals = db.execute_query(
        "SELECT SUM(goals_scored) + SUM(own_goals) AS g "
        "FROM historical_gameweek_data WHERE season_id = ?",
        (PREV_SEASON,))[0]['g']
    league_att = total_goals / 760.0
    print(f"2024-25 rates: {len(hist)} players, league {league_att:.2f} "
          f"goals/team-match")

    corrections = ({k: 1.0 for k in
                    ('cs', 'defcon', 'bonus', 'yellows', 'goals',
                     'assists', 'conceded2', 'saves')}
                   if args.baseline else None)
    prior = WalkForwardPrior(db, hist, league_att, corrections=corrections)
    print(f"corrections: {'BASELINE (all 1.0)' if args.baseline else prior.corrections}")
    flags = gw_flags(db)

    per_gw = defaultdict(dict)      # gw -> {category: row}
    pooled = defaultdict(lambda: defaultdict(lambda: [0.0, 0.0]))
    # phase -> category -> [pred, actual]

    def phase_of(gw):
        return 'early(1-5)' if gw <= 5 else (
            'mid(6-19)' if gw <= 19 else 'late(20-38)')

    for gw in range(1, 39):
        preds = prior.predict_gameweek(gw)
        if not preds:
            print(f"GW{gw}: no fixtures, skipped")
            continue
        rows = calibrate_gameweek(db, gw)
        for r in rows:
            if r['cohort'] != 'all':
                continue
            per_gw[gw][r['category']] = r
            if not flags.get(gw):   # pooled phases exclude DGW/blank GWs
                p = pooled[phase_of(gw)][r['category']]
                p[0] += r['predicted']
                p[1] += r['actual']
        xp = per_gw[gw].get('xp', {})
        st = per_gw[gw].get('starts', {})
        dc = per_gw[gw].get('defcon', {})
        print(f"GW{gw:<3}{flags.get(gw, ''):<6} "
              f"xp {xp.get('ratio', '—')}  starts {st.get('ratio', '—')}  "
              f"defcon {dc.get('ratio', '—')}")

    print("\n" + "=" * 64)
    print("POOLED RATIOS (actual/predicted; DGW & blank GWs excluded)")
    print("=" * 64)
    cats = sorted({c for ph in pooled.values() for c in ph})
    header = f"{'category':<12}" + "".join(
        f"{ph:>14}" for ph in ('early(1-5)', 'mid(6-19)', 'late(20-38)'))
    print(header)
    summary = {}
    for cat in cats:
        line = f"{cat:<12}"
        for ph in ('early(1-5)', 'mid(6-19)', 'late(20-38)'):
            p = pooled[ph].get(cat)
            if p and p[0] > 0:
                ratio = p[1] / p[0]
                line += f"{ratio:>14.3f}"
                summary.setdefault(cat, {})[ph] = round(ratio, 3)
            else:
                line += f"{'—':>14}"
        print(line)

    out = SCRATCH / 'walkforward_2025_26_results.json'
    out.write_text(json.dumps({
        'pooled': summary,
        'per_gw': {str(g): {c: {k: v for k, v in r.items()
                                if k in ('n', 'predicted', 'actual',
                                         'ratio', 'brier')}
                            for c, r in cats_r.items()}
                   for g, cats_r in per_gw.items()},
        'flags': flags,
    }, indent=2))
    print(f"\nDetailed results: {out}")
    return 0


if __name__ == '__main__':
    sys.exit(main())
