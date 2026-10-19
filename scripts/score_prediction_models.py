#!/usr/bin/env python
"""
Score each prediction-ensemble member against actual points (ron_clanker-ptwr).

The synthesis engine writes every member's decision-time predictions
(component prior, ML ensemble, and the blend actually deployed) to
prediction_shadow. After a gameweek completes this script scores them
and records model_scores rows; the engine's blend weight for each
challenger (ML, plbet) is inverse-MSE over recent scored GWs
(agents/synthesis/engine.py _blend_weights), so these rows ARE the
handover mechanism. plbet-member rows are internal only (FIREWALL,
docs/INTERFACE_PLBET.md).

Scoring universe: players any member rated at >= DECISION_XP — the pool
selection decisions are made from. The long tail of fringe players both
members correctly rate near zero would otherwise dominate MSE and make
the members look alike. Actual = the player's total points for the GW
(0 when absent: predicted, produced nothing).

Usage:
  score_prediction_models.py               # every GW with shadow rows and results
  score_prediction_models.py --gameweek 6
  score_prediction_models.py --seed-from-deployed 1-5
      # one-off: copy player_predictions (what was deployed) into
      # prediction_shadow as 'component'/'blend' for GWs that predate
      # shadow mode
"""

import argparse
import sys
from pathlib import Path

project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

from data.database import Database  # noqa: E402

DECISION_XP = 2.0


def _rank(values):
    order = sorted(range(len(values)), key=lambda i: values[i])
    ranks = [0.0] * len(values)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
            j += 1
        for k in range(i, j + 1):
            ranks[order[k]] = (i + j) / 2.0
        i = j + 1
    return ranks


def _spearman(x, y):
    if len(x) < 3:
        return None
    rx, ry = _rank(x), _rank(y)
    mx, my = sum(rx) / len(rx), sum(ry) / len(ry)
    cov = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    vx = sum((a - mx) ** 2 for a in rx)
    vy = sum((b - my) ** 2 for b in ry)
    return cov / (vx * vy) ** 0.5 if vx and vy else None


def score_gameweek(db: Database, gameweek: int) -> list:
    shadow = db.execute_query(
        "SELECT player_id, model, xp FROM prediction_shadow WHERE gameweek = ?",
        (gameweek,))
    if not shadow:
        return []
    actual_rows = db.execute_query(
        "SELECT player_id, SUM(total_points) AS pts "
        "FROM player_gameweek_history WHERE gameweek = ? GROUP BY player_id",
        (gameweek,))
    if not actual_rows:
        return []      # GW not collected yet
    actual = {r['player_id']: r['pts'] or 0 for r in actual_rows}

    by_model = {}
    for r in shadow:
        by_model.setdefault(r['model'], {})[r['player_id']] = r['xp']
    universe = {pid for preds in by_model.values()
                for pid, xp in preds.items() if xp >= DECISION_XP}

    out = []
    for model, preds in sorted(by_model.items()):
        pids = sorted(universe)
        p = [preds.get(pid, 0.0) for pid in pids]
        a = [actual.get(pid, 0) for pid in pids]
        n = len(pids)
        if not n:
            continue
        err = [ai - pi for pi, ai in zip(p, a)]
        out.append({
            'gameweek': gameweek, 'model': model, 'n': n,
            'mse': round(sum(e * e for e in err) / n, 4),
            'mae': round(sum(abs(e) for e in err) / n, 4),
            'bias': round(sum(err) / n, 4),
            'rank_corr': (round(_spearman(p, a), 4)
                          if _spearman(p, a) is not None else None),
        })
    return out


def store(db: Database, rows: list):
    db.execute_update("""
        CREATE TABLE IF NOT EXISTS model_scores (
            gameweek INTEGER NOT NULL,
            model TEXT NOT NULL,
            n INTEGER, mse REAL, mae REAL, bias REAL, rank_corr REAL,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (gameweek, model)
        )""")
    db.execute_many(
        "INSERT OR REPLACE INTO model_scores "
        "(gameweek, model, n, mse, mae, bias, rank_corr) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        [(r['gameweek'], r['model'], r['n'], r['mse'], r['mae'], r['bias'],
          r['rank_corr']) for r in rows])


def seed_from_deployed(db: Database, gw_from: int, gw_to: int):
    """Pre-shadow-mode GWs: player_predictions holds what was deployed
    (the component prior alone before 2026-09-23)."""
    db.execute_update("""
        CREATE TABLE IF NOT EXISTS prediction_shadow (
            gameweek INTEGER NOT NULL,
            player_id INTEGER NOT NULL,
            model TEXT NOT NULL,
            xp REAL NOT NULL,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (gameweek, player_id, model)
        )""")
    rows = db.execute_query(
        "SELECT player_id, gameweek, predicted_points FROM player_predictions "
        "WHERE gameweek BETWEEN ? AND ?", (gw_from, gw_to))
    db.execute_many(
        "INSERT OR IGNORE INTO prediction_shadow (gameweek, player_id, model, xp) "
        "VALUES (?, ?, ?, ?)",
        [(r['gameweek'], r['player_id'], m, r['predicted_points'] or 0.0)
         for r in rows for m in ('component', 'blend')])
    print(f"Seeded {len(rows)} deployed predictions for GW{gw_from}-{gw_to}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--gameweek', type=int)
    ap.add_argument('--seed-from-deployed', metavar='A-B')
    args = ap.parse_args()
    db = Database()

    if args.seed_from_deployed:
        a, b = (int(x) for x in args.seed_from_deployed.split('-'))
        seed_from_deployed(db, a, b)

    try:
        if args.gameweek:
            gws = [args.gameweek]
        else:
            gws = [r['gameweek'] for r in db.execute_query(
                "SELECT DISTINCT gameweek FROM prediction_shadow ORDER BY gameweek")]
    except Exception:
        print("No prediction_shadow table yet — nothing to score.")
        return 0

    print(f"\nMODEL SCORES (universe: any member xP >= {DECISION_XP})")
    print(f"{'GW':<4}{'model':<11}{'n':>5}{'MSE':>9}{'MAE':>8}{'bias':>8}{'rank r':>8}")
    for gw in gws:
        rows = score_gameweek(db, gw)
        if not rows:
            continue
        store(db, rows)
        for r in rows:
            rc = r['rank_corr'] if r['rank_corr'] is not None else float('nan')
            print(f"{gw:<4}{r['model']:<11}{r['n']:>5}{r['mse']:>9.3f}"
                  f"{r['mae']:>8.3f}{r['bias']:>8.3f}{rc:>8.3f}")
    return 0


if __name__ == '__main__':
    sys.exit(main())
