"""Shared scoring inputs for the prediction ensemble (ron_clanker-ptwr).

Both scripts/score_prediction_models.py (post-GW model_scores rows) and
the synthesis engine's blend weights read a scored GW the same way:
every member's decision-time predictions from prediction_shadow, actual
points from player_gameweek_history, over the same decision universe.
"""

from typing import Dict, Set, Tuple

# Scoring universe: players any member rated at >= DECISION_XP — the pool
# selection decisions are made from. The long tail of fringe players all
# members correctly rate near zero would otherwise dominate MSE and make
# the members look alike.
DECISION_XP = 2.0

# Members scored for the record but never blended, and kept out of the
# universe so adding one cannot move the others' scores or the blend fit.
DIAGNOSTIC_MEMBERS = ('nofeed',)


def load_gameweek(db, gameweek: int) -> Tuple[Dict[str, Dict[int, float]],
                                              Dict[int, float]]:
    """({model: {player_id: xp}}, {player_id: actual points}).

    Actual = the player's total points for the GW. Players with no history
    row are absent from the dict; callers treat them as 0 (predicted,
    produced nothing).
    """
    by_model: Dict[str, Dict[int, float]] = {}
    for r in db.execute_query(
            "SELECT player_id, model, xp FROM prediction_shadow "
            "WHERE gameweek = ?", (gameweek,)):
        by_model.setdefault(r['model'], {})[r['player_id']] = r['xp']
    actual = {r['player_id']: r['pts'] or 0 for r in db.execute_query(
        "SELECT player_id, SUM(total_points) AS pts "
        "FROM player_gameweek_history WHERE gameweek = ? GROUP BY player_id",
        (gameweek,))}
    return by_model, actual


def decision_universe(by_model: Dict[str, Dict[int, float]]) -> Set[int]:
    return {pid for model, preds in by_model.items()
            if model not in DIAGNOSTIC_MEMBERS
            for pid, xp in preds.items() if xp >= DECISION_XP}
