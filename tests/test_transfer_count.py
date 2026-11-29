"""Pipeline re-runs must not inflate transfer counts (GW12 2026-27: four
runs logged the same two transfers, and the submission summary said
'8 transfer(s)')."""
from unittest.mock import patch

import pytest

from data.database import Database
from services import fpl_submission
from services.fpl_submission import FPLSubmissionClient, SubmissionResult

GW = 12
# 15-man squad: 2 GK, 5 DEF, 5 MID, 3 FWD (ids 1..15); 101/102 come in.
SQUAD = list(range(1, 16))
TYPES = {i: (1 if i <= 2 else 2 if i <= 7 else 3 if i <= 12 else 4)
         for i in SQUAD}
TYPES.update({101: 2, 102: 3})       # DEF in for 3, MID in for 8


@pytest.fixture
def db(tmp_path):
    db = Database(str(tmp_path / 't.db'))
    for pid, et in TYPES.items():
        db.execute_update(
            "INSERT INTO players (id, code, first_name, second_name, web_name,"
            " team_id, element_type, now_cost) VALUES (?,?,?,?,?,?,?,?)",
            (pid, 1000 + pid, 'F', f'P{pid}', f'P{pid}', 1, et, 50))
    return db


def _draft(db, squad):
    for pos, pid in enumerate(squad, 1):
        db.execute_update(
            "INSERT INTO draft_team (player_id, position, purchase_price,"
            " selling_price, is_captain, is_vice_captain, for_gameweek)"
            " VALUES (?,?,?,?,?,?,?)",
            (pid, pos, 50, 50, pos == 1, pos == 2, GW))


def test_log_transfer_is_idempotent_per_pair(db):
    first = db.log_transfer(GW, 3, 101)
    for _ in range(3):                       # three pipeline re-runs
        assert db.log_transfer(GW, 3, 101) == first
        db.log_transfer(GW, 8, 102)
    rows = db.execute_query(
        "SELECT player_out_id, player_in_id FROM transfers WHERE gameweek=?",
        (GW,))
    assert sorted((r['player_out_id'], r['player_in_id']) for r in rows) == \
        [(3, 101), (8, 102)]
    # The same pair in another gameweek is a different transfer.
    db.log_transfer(GW + 1, 3, 101)
    assert len(db.execute_query(
        "SELECT id FROM transfers WHERE gameweek=?", (GW + 1,))) == 1


def test_summary_counts_transfers_actually_posted(db):
    _draft(db, [101 if p == 3 else 102 if p == 8 else p for p in SQUAD])
    # Legacy duplicates already in the table (written before the fix).
    for _ in range(4):
        for out, inn in ((3, 101), (8, 102)):
            db.execute_update(
                "INSERT INTO transfers (gameweek, player_out_id, player_in_id)"
                " VALUES (?,?,?)", (GW, out, inn))

    client = FPLSubmissionClient(dry_run=True)
    my_team = {'picks': [{'element': p, 'selling_price': 50} for p in SQUAD]}
    posted = {}

    def fake_transfers(gw, transfers, chip=None):
        posted['n'] = len(transfers)
        return SubmissionResult(True, 'transfers', gw, 'ok', dry_run=True)

    with patch.object(fpl_submission, 'Database', return_value=db), \
         patch.object(client, 'get_my_team', return_value=my_team), \
         patch.object(client, 'submit_transfers', side_effect=fake_transfers), \
         patch.object(client, 'submit_team', return_value=SubmissionResult(
             True, 'team', GW, 'ok', dry_run=True)), \
         patch.object(client, '_detect_chip_from_draft', return_value=None):
        result = client.submit_gameweek_from_draft(GW)

    assert result.success, result.message
    assert posted['n'] == 2
    assert result.details['transfers'] == 2
    assert '2 transfer(s)' in result.message


def test_summary_counts_zero_when_nothing_to_post(db):
    _draft(db, SQUAD)
    db.log_transfer(GW, 3, 101)              # stale plan row
    client = FPLSubmissionClient(dry_run=True)
    my_team = {'picks': [{'element': p, 'selling_price': 50} for p in SQUAD]}
    with patch.object(fpl_submission, 'Database', return_value=db), \
         patch.object(client, 'get_my_team', return_value=my_team), \
         patch.object(client, 'submit_transfers') as st, \
         patch.object(client, 'submit_team', return_value=SubmissionResult(
             True, 'team', GW, 'ok', dry_run=True)), \
         patch.object(client, '_detect_chip_from_draft', return_value=None):
        result = client.submit_gameweek_from_draft(GW)
    st.assert_not_called()
    assert result.details['transfers'] == 0
    assert '0 transfer(s)' in result.message
