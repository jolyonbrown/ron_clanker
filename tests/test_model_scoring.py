"""Shared scoring inputs (ml/prediction/model_scoring.py) against real
SQL: the blend fit and the post-GW scorer both read a GW through these."""

import sqlite3

import pytest

from ml.prediction.model_scoring import (
    DECISION_XP, DIAGNOSTIC_MEMBERS, decision_universe, load_gameweek)
from scripts.score_prediction_models import score_gameweek


class _SQLiteDB:
    def __init__(self):
        self.conn = sqlite3.connect(':memory:')
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript("""
            CREATE TABLE prediction_shadow (gameweek INTEGER, player_id INTEGER,
                model TEXT, xp REAL);
            CREATE TABLE player_gameweek_history (player_id INTEGER,
                gameweek INTEGER, total_points INTEGER);
        """)

    def execute_query(self, query, params=()):
        return [dict(r) for r in self.conn.execute(query, params)]


@pytest.fixture
def db():
    d = _SQLiteDB()
    d.conn.executemany(
        "INSERT INTO prediction_shadow VALUES (?, ?, ?, ?)",
        [(8, 1, 'component', 5.0), (8, 1, 'ml', 4.0),
         (8, 2, 'component', DECISION_XP), (8, 3, 'component', 1.99),
         (8, 3, 'ml', 1.5), (8, 4, 'ml', 3.0),
         (9, 1, 'component', 9.0)])
    d.conn.executemany(
        "INSERT INTO player_gameweek_history VALUES (?, ?, ?)",
        [(1, 8, 6), (1, 8, 2),          # double gameweek: two fixtures
         (2, 8, None), (3, 8, 1), (1, 9, 15)])
    return d


def test_double_gameweek_points_are_summed(db):
    _, actual = load_gameweek(db, 8)
    assert actual[1] == 8


def test_null_points_count_as_zero_and_missing_rows_are_absent(db):
    _, actual = load_gameweek(db, 8)
    assert actual[2] == 0
    assert 4 not in actual


def test_shadow_is_per_gameweek_and_per_model(db):
    by_model, _ = load_gameweek(db, 8)
    assert by_model == {'component': {1: 5.0, 2: DECISION_XP, 3: 1.99},
                        'ml': {1: 4.0, 3: 1.5, 4: 3.0}}


def test_universe_threshold_is_inclusive_over_any_member(db):
    by_model, _ = load_gameweek(db, 8)
    # 2 sits exactly on the threshold; 4 is rated only by ml; 3 is below
    # it for every member
    assert decision_universe(by_model) == {1, 2, 4}


def test_diagnostic_member_is_scored_but_does_not_widen_the_universe(db):
    before = {r['model']: r for r in score_gameweek(db, 8)}
    db.conn.execute("INSERT INTO prediction_shadow VALUES (8, 5, ?, 9.0)",
                    (DIAGNOSTIC_MEMBERS[0],))
    after = {r['model']: r for r in score_gameweek(db, 8)}
    assert set(after) == set(before) | {DIAGNOSTIC_MEMBERS[0]}
    for model, row in before.items():
        assert after[model] == row
    assert after[DIAGNOSTIC_MEMBERS[0]]['n'] == before['component']['n']
