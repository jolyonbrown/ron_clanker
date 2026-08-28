"""Early-season handover ramp (ron_clanker-ptwr part 1) and the
calibration harness (ron_clanker-7u6u).

Uses the real archive/DB (repo convention) but fabricated player rows,
so the assertions are deterministic.
"""

import pytest

from data.database import Database
from ml.prediction.component_prior import (
    ComponentColdStart, BLEND_PRIOR_MINUTES, BLEND_PRIOR_GAMES,
    CURRENT_MIN_MINUTES,
)


@pytest.fixture(scope='module')
def model():
    return ComponentColdStart(Database())


def _archive_player(code=999901, minutes=3000, starts=34):
    return {
        'code': code, 'minutes': minutes, 'starts': starts,
        'expected_goals': '5.0', 'expected_goals_per_90': '0.30',
        'expected_assists_per_90': '0.20',
        'defensive_contribution_per_90': '8.0',
        'saves_per_90': '0', 'bonus': 17, 'yellow_cards': 5,
        'penalties_order': None,
        'corners_and_indirect_freekicks_order': None,
        'direct_freekicks_order': None,
    }


def _player_row(code=999901):
    return {'id': 999901, 'code': code, 'web_name': 'Testman',
            'element_type': 3, 'team_id': 1, 'now_cost': 80,
            'status': 'a', 'chance_of_playing_next_round': None,
            'penalties_order': None,
            'corners_and_indirect_freekicks_order': None,
            'direct_freekicks_order': None}


def _current(minutes=270, starts=3, xg=1.8, xa=0.3, dc=45,
             saves=0, bonus=3, yellows=0):
    return {'player_id': 999901, 'apps': starts, 'minutes': minutes,
            'starts': starts, 'start_minutes': minutes, 'xg': xg,
            'xa': xa, 'dc_actions': dc, 'saves': saves,
            'bonus': bonus, 'yellows': yellows}


class TestEffectiveHistory:
    def test_archive_only_matches_legacy_formulas(self, model):
        p = _player_row()
        model.hist[p['code']] = _archive_player()
        eff = model._effective_history(p, None, team_games=0)
        assert eff['_mode'] == 'archive'
        assert eff['_w_current'] == 0.0
        # legacy: mps = min(90, 3000/34); p_start = min(.95, 34/38)
        assert eff['_mps'] == pytest.approx(min(90.0, 3000 / 34))
        assert eff['_p_start'] == pytest.approx(min(0.95, 34 / 38))
        assert eff['_bonus_ps'] == pytest.approx(17 / 34)
        assert float(eff['expected_goals_per_90']) == pytest.approx(0.30)

    def test_nailed_when_fit_heuristic_preserved(self, model):
        p = _player_row()
        # 15 starts at 88 mins/start -> p_start floored at 0.75
        model.hist[p['code']] = _archive_player(minutes=1320, starts=15)
        eff = model._effective_history(p, None, team_games=0)
        assert eff['_p_start'] == pytest.approx(0.75)

    def test_blend_moves_rates_toward_current(self, model):
        p = _player_row()
        model.hist[p['code']] = _archive_player()
        cur = _current(minutes=270, starts=3, xg=1.8)  # 0.6 xG/90
        eff = model._effective_history(p, cur, team_games=3)
        assert eff['_mode'] == 'blended'
        w = 270 / (270 + BLEND_PRIOR_MINUTES)
        assert eff['_w_current'] == pytest.approx(w)
        expected = (1 - w) * 0.30 + w * 0.6
        assert eff['expected_goals_per_90'] == pytest.approx(expected)
        # xG evidence accumulates for the low-volume shrink
        assert eff['expected_goals'] == pytest.approx(5.0 + 1.8)

    def test_start_probability_blends_by_team_games(self, model):
        p = _player_row()
        model.hist[p['code']] = _archive_player(minutes=3000, starts=34)
        cur = _current(minutes=270, starts=3)  # started all 3
        eff = model._effective_history(p, cur, team_games=3)
        w_g = 3 / (3 + BLEND_PRIOR_GAMES)
        a_ps = min(0.95, 34 / 38)
        assert eff['_p_start'] == pytest.approx((1 - w_g) * a_ps + w_g * 1.0)

    def test_benched_regular_start_prob_decays(self, model):
        p = _player_row()
        model.hist[p['code']] = _archive_player()
        cur = _current(minutes=40, starts=0, xg=0.1)  # cameos only
        cur['start_minutes'] = 0
        eff = model._effective_history(p, cur, team_games=2)
        a_ps = min(0.95, 34 / 38)
        assert eff['_p_start'] < a_ps
        # mps falls back to archive when no current starts
        assert eff['_mps'] == pytest.approx(min(90.0, 3000 / 34))

    def test_current_only_for_new_signing(self, model):
        p = _player_row(code=999902)
        model.hist.pop(p['code'], None)
        cur = _current(minutes=180, starts=2)
        eff = model._effective_history(p, cur, team_games=2)
        assert eff['_mode'] == 'current'
        assert eff['_p_start'] == pytest.approx(min(0.95, 2 / 2))
        assert eff['expected_goals_per_90'] == pytest.approx(1.8 / 180 * 90)

    def test_new_signing_under_floor_stays_on_price_prior(self, model):
        p = _player_row(code=999903)
        model.hist.pop(p['code'], None)
        cur = _current(minutes=CURRENT_MIN_MINUTES - 1, starts=1)
        assert model._effective_history(p, cur, team_games=2) is None

    def test_no_evidence_returns_none(self, model):
        p = _player_row(code=999904)
        model.hist.pop(p['code'], None)
        assert model._effective_history(p, None, team_games=2) is None


class TestComponentXpBreakdown:
    def test_breakdown_keys_and_xp_consistency(self, model):
        p = _player_row()
        model.hist[p['code']] = _archive_player()
        eff = model._effective_history(p, None, team_games=0)
        fc = {'opp': 2, 'home': True, 'att_scale': 1.0, 'lam': 1.2,
              'def_scale': 1.0, 'venue': 1.0}
        bd = {}
        xp = model._component_xp(p, eff, fc, breakdown=bd)
        assert xp > 0
        for key in ('p_start', 'p60', 'e_goals', 'e_assists', 'p_cs',
                    'p_dc', 'e_bonus', 'w_current'):
            assert key in bd
        # per-GW expectations are per-start values scaled by p_start
        assert bd['e_goals'] < 0.30 * 1.0  # below the raw per-90 rate

    def test_breakdown_optional(self, model):
        p = _player_row()
        model.hist[p['code']] = _archive_player()
        eff = model._effective_history(p, None, team_games=0)
        fc = {'opp': 2, 'home': True, 'att_scale': 1.0, 'lam': 1.2,
              'def_scale': 1.0, 'venue': 1.0}
        assert model._component_xp(p, eff, fc) > 0


class TestCalibrationAggregation:
    def test_ratio_and_brier(self):
        from scripts.component_calibration import calibrate_gameweek
        # exercised against the live DB's GW1 (data collected 26 Aug)
        db = Database()
        rows = calibrate_gameweek(db, 1)
        if not rows:
            pytest.skip("no GW1 breakdowns in this DB")
        cats = {r['category'] for r in rows}
        assert {'starts', 'goals', 'cs', 'defcon', 'xp'} <= cats
        for r in rows:
            if r['category'] == 'starts' and r['cohort'] == 'all':
                assert 0 < r['ratio'] < 2
                assert 0 <= r['brier'] <= 1
