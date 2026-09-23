#!/usr/bin/env python
"""
Per-category calibration loop for the component prior (ron_clanker-7u6u).

Compares the DECISION-TIME per-category expectations stored in
component_breakdown (written by ComponentColdStart.predict_gameweek on
every prediction pass — a completed GW holds the last pre-deadline
snapshot) against post-GW actuals in player_gameweek_history.

Per category it reports predicted total vs actual total (the ratio is
the multiplicative miscalibration: actual/predicted > 1 means we
under-predict) and, for probability categories, the Brier score.
Results accumulate in component_calibration for trend-watching; the
correction factors themselves stay HUMAN-approved until enough GWs
accrue (the bead keeps that part open).

Universe note: every player with a stored breakdown is scored; players
with no player_gameweek_history row that GW count as zeros (they were
predicted, they produced nothing — that IS the outcome). DGW caveat:
p_start/p_cs/p_dc are per-GW probabilities but actuals sum per fixture,
so double gameweeks will need per-fixture handling (none scheduled yet).

Usage:
  component_calibration.py                 # all completed GWs with breakdowns
  component_calibration.py --gameweek 2    # one GW
"""

import argparse
import json
import sys
from pathlib import Path

project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

from data.database import Database  # noqa: E402

# element_type -> defcon action threshold (GK earns no defcon points)
DC_THRESHOLD = {2: 10, 3: 12, 4: 12}

POSITIONS = {1: 'GK', 2: 'DEF', 3: 'MID', 4: 'FWD'}


def _actuals_for_gw(db: Database, gameweek: int) -> dict:
    """player_id -> aggregated actuals for the GW (zeros if absent).
    defensive_contribution_points holds the raw ACTION COUNT (verified
    GW1 2026-27: Thiaw 15), so threshold hits are computed here."""
    rows = db.execute_query("""
        SELECT h.player_id, p.element_type,
               SUM(h.minutes)        AS minutes,
               SUM(COALESCE(h.starts, h.minutes >= 60) > 0) AS starts,
               SUM(h.goals_scored)   AS goals,
               SUM(h.assists)        AS assists,
               SUM(h.clean_sheets)   AS cs,
               SUM(h.goals_conceded >= 2 AND h.minutes > 0) AS conceded2,
               SUM(h.defensive_contribution_points >=
                   CASE p.element_type WHEN 2 THEN 10 ELSE 12 END
                   AND p.element_type != 1) AS dc_hits,
               SUM(h.bonus)          AS bonus,
               SUM(h.saves / 3)      AS saves_pts,
               SUM(h.yellow_cards)   AS yellows,
               SUM(h.total_points)   AS points
        FROM player_gameweek_history h
        JOIN players p ON p.id = h.player_id
        WHERE h.gameweek = ?
        GROUP BY h.player_id
    """, (gameweek,))
    return {r['player_id']: dict(r) for r in rows}


# (category, breakdown key, actuals key, is_probability)
CATEGORIES = [
    ('starts',   'p_start',     'starts',    True),
    ('goals',    'e_goals',     'goals',     False),
    ('assists',  'e_assists',   'assists',   False),
    ('cs',       'p_cs',        'cs',        True),
    ('conceded2', 'p_2plus',    'conceded2', True),
    ('defcon',   'p_dc',        'dc_hits',   True),
    ('bonus',    'e_bonus',     'bonus',     False),
    ('saves_pts', 'e_saves_pts', 'saves_pts', False),
    ('yellows',  'e_yellows',   'yellows',   False),
    ('xp',       'xp',          'points',    False),
]

# categories where a per-position split is informative
SPLIT_BY_POSITION = {'goals', 'assists', 'cs', 'defcon', 'xp'}


def calibrate_gameweek(db: Database, gameweek: int) -> list:
    """Compute calibration rows for one GW. Returns printable rows."""
    bd_rows = db.execute_query(
        "SELECT b.player_id, b.data, p.element_type "
        "FROM component_breakdown b JOIN players p ON p.id = b.player_id "
        "WHERE b.gameweek = ?", (gameweek,))
    if not bd_rows:
        return []
    actuals = _actuals_for_gw(db, gameweek)
    if not actuals:
        return []

    # accumulate: (category, cohort) -> [n, pred, act, brier_sum, brier_n]
    acc = {}

    def bump(cat, cohort, pred, act, is_prob):
        key = (cat, cohort)
        a = acc.setdefault(key, [0, 0.0, 0.0, 0.0, 0])
        a[0] += 1
        a[1] += pred
        a[2] += act
        if is_prob:
            outcome = 1.0 if act > 0 else 0.0
            a[3] += (pred - outcome) ** 2
            a[4] += 1

    for r in bd_rows:
        d = json.loads(r['data'])
        et = r['element_type']
        act = actuals.get(r['player_id']) or {}
        for cat, pkey, akey, is_prob in CATEGORIES:
            pred = d.get(pkey)
            if pred is None:
                continue
            if cat != 'xp' and d.get('mode') == 'price':
                continue  # price-prior players carry no category detail
            if cat != 'xp':
                # category values are stored pre-availability (xp is
                # post); breakdowns before 2026-09-23 carry no 'avail'
                pred = pred * d.get('avail', 1.0)
            if cat == 'defcon' and et == 1:
                continue
            if cat == 'conceded2' and et not in (1, 2):
                continue  # p_2plus only modeled for GK/DEF
            if cat == 'saves_pts' and et != 1:
                continue
            a_val = float(act.get(akey) or 0)
            bump(cat, 'all', float(pred), a_val, is_prob)
            if cat in SPLIT_BY_POSITION:
                bump(cat, POSITIONS[et], float(pred), a_val, is_prob)

    out = []
    for (cat, cohort), (n, pred, actual, bsum, bn) in sorted(acc.items()):
        ratio = actual / pred if pred > 0 else None
        brier = bsum / bn if bn else None
        out.append({'gameweek': gameweek, 'category': cat, 'cohort': cohort,
                    'n': n, 'predicted': round(pred, 2),
                    'actual': round(actual, 2),
                    'ratio': round(ratio, 3) if ratio is not None else None,
                    'brier': round(brier, 4) if brier is not None else None})
    return out


def store(db: Database, rows: list):
    db.execute_update("""
        CREATE TABLE IF NOT EXISTS component_calibration (
            gameweek INTEGER NOT NULL,
            category TEXT NOT NULL,
            cohort TEXT NOT NULL,
            n INTEGER, predicted REAL, actual REAL, ratio REAL, brier REAL,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (gameweek, category, cohort)
        )""")
    db.execute_many(
        "INSERT OR REPLACE INTO component_calibration "
        "(gameweek, category, cohort, n, predicted, actual, ratio, brier) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [(r['gameweek'], r['category'], r['cohort'], r['n'], r['predicted'],
          r['actual'], r['ratio'], r['brier']) for r in rows])


def report(rows: list):
    gw = rows[0]['gameweek']
    print(f"\nCOMPONENT CALIBRATION — GW{gw}")
    print(f"{'category':<12} {'cohort':<5} {'n':>4} {'pred':>8} "
          f"{'actual':>8} {'ratio':>6} {'brier':>7}")
    for r in rows:
        if r['cohort'] != 'all':
            continue
        print(f"{r['category']:<12} {'all':<5} {r['n']:>4} "
              f"{r['predicted']:>8.2f} {r['actual']:>8.2f} "
              f"{r['ratio'] if r['ratio'] is not None else '—':>6} "
              f"{r['brier'] if r['brier'] is not None else '—':>7}")
    splits = [r for r in rows if r['cohort'] != 'all']
    if splits:
        print("  by position:")
        for r in splits:
            print(f"    {r['category']:<10} {r['cohort']:<4} n={r['n']:<4} "
                  f"pred={r['predicted']:<8.2f} act={r['actual']:<8.2f} "
                  f"ratio={r['ratio']}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--gameweek', type=int,
                    help="one GW (default: all completed GWs with breakdowns)")
    args = ap.parse_args()

    db = Database()
    if args.gameweek:
        gws = [args.gameweek]
    else:
        gws = [r['gameweek'] for r in db.execute_query("""
            SELECT DISTINCT b.gameweek FROM component_breakdown b
            WHERE EXISTS (SELECT 1 FROM player_gameweek_history h
                          WHERE h.gameweek = b.gameweek)
            ORDER BY b.gameweek""")]
    if not gws:
        print("No completed gameweeks with stored breakdowns yet.")
        return 0

    for gw in gws:
        rows = calibrate_gameweek(db, gw)
        if not rows:
            print(f"GW{gw}: no data to calibrate")
            continue
        store(db, rows)
        report(rows)
    return 0


if __name__ == '__main__':
    sys.exit(main())
