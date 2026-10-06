"""
End-to-end rehearsal of Ron's weekly decision (ron_clanker-xsnz / zdl-5).

Runs RonManager.make_weekly_decision for the next gameweek against a
COPY of the live database, with all network access blocked, and checks
the invariants FPL enforces on a submission. This is the manual
`autonomous_gameweek.py --dry-run` rehearsal as a test: it would have
caught the GW5 2026-27 sixteen-man draft (forced + optional transfer
duplicated) and the GW6 failure on an unreachable Redis.

Slow (minutes: the ensemble predicts every GW of the 8-GW horizon), so
it only runs when asked:

    RON_REHEARSAL=1 venv/bin/pytest tests/test_pipeline_rehearsal.py -v

Run it before merging anything that touches the decision path.
"""

import asyncio
import os
import shutil
import socket
from collections import Counter
from pathlib import Path

import pytest

LIVE_DB = Path(__file__).resolve().parent.parent / 'data' / 'ron_clanker.db'

pytestmark = [
    pytest.mark.slow,
    pytest.mark.integration,
    pytest.mark.skipif(not os.getenv('RON_REHEARSAL'),
                       reason='set RON_REHEARSAL=1 to run the full rehearsal'),
    pytest.mark.skipif(not LIVE_DB.exists(), reason='no live database'),
]


@pytest.fixture
def rehearsal(tmp_path, monkeypatch):
    db_copy = tmp_path / 'ron_clanker.db'
    shutil.copy(LIVE_DB, db_copy)

    # Every Database() constructed with the default path gets the copy
    from data import database as database_mod
    monkeypatch.setattr(database_mod.Database.__init__, '__defaults__',
                        (str(db_copy),))

    # No network: a decision must complete from local state alone
    def blocked(*a, **k):
        raise OSError('network blocked in rehearsal')
    monkeypatch.setattr(socket, 'create_connection', blocked)
    monkeypatch.setattr(socket.socket, 'connect', blocked)

    # Chip availability comes from the FPL API live; offline, no chips.
    # (Chip rules have their own tests in test_chip_decision_guards.py.)
    from services import chip_availability
    monkeypatch.setattr(chip_availability.ChipAvailabilityService,
                        'get_available_chips', lambda self, *a, **k: [])

    # Predict for real: a fresh player_predictions cache would otherwise
    # skip the whole ensemble and the rehearsal would test nothing
    from agents.synthesis import engine as engine_mod
    monkeypatch.setattr(engine_mod.DecisionSynthesisEngine,
                        '_load_cached_predictions', lambda self, gw: None)

    from data.database import Database
    db = Database(str(db_copy))
    nxt = db.execute_query(
        "SELECT id FROM gameweeks WHERE is_next = 1 LIMIT 1")
    if not nxt:
        pytest.skip('no next gameweek in the database')
    return db, nxt[0]['id']


def test_weekly_decision_produces_a_legal_submission(rehearsal):
    db, gameweek = rehearsal
    from agents.manager_agent_v2 import RonManager

    ron = RonManager(database=db)
    result = asyncio.run(
        ron.make_weekly_decision(gameweek, free_transfers=2, bank=0.5))
    assert result is not None

    draft = db.get_draft_team(gameweek)
    ids = [p['player_id'] for p in draft]
    assert len(draft) == 15, f'draft has {len(draft)} players'
    assert len(set(ids)) == 15, 'duplicate player in draft'

    types = {r['id']: (r['element_type'], r['team_id']) for r in db.execute_query(
        f"SELECT id, element_type, team_id FROM players "
        f"WHERE id IN ({','.join('?' * len(ids))})", tuple(ids))}
    assert Counter(types[i][0] for i in ids) == {1: 2, 2: 5, 3: 5, 4: 3}
    assert max(Counter(types[i][1] for i in ids).values()) <= 3

    xi = [p for p in draft if p['position'] <= 11]
    assert sorted(p['position'] for p in draft) == list(range(1, 16))
    xi_types = Counter(types[p['player_id']][0] for p in xi)
    assert xi_types[1] == 1 and 3 <= xi_types[2] <= 5 \
        and 2 <= xi_types[3] <= 5 and 1 <= xi_types[4] <= 3

    captains = [p for p in draft if p['is_captain']]
    vices = [p for p in draft if p['is_vice_captain']]
    assert len(captains) == 1 and len(vices) == 1
    assert captains[0]['player_id'] != vices[0]['player_id']
    assert captains[0]['position'] <= 11
