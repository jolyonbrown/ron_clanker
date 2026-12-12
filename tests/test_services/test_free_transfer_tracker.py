"""Tests for FreeTransferTracker special events handling."""

import pytest
from unittest.mock import patch, MagicMock

from services.free_transfer_tracker import FreeTransferTracker


class TestSpecialEventsFTTopup:
    """Test FT top-up logic for special events like AFCON."""

    @pytest.fixture
    def mock_special_events(self):
        """AFCON-style FT top-up config."""
        return {
            'season': '2025/26',
            'ft_topups': [
                {
                    'name': 'AFCON 2025/26',
                    'trigger_after_gw': 15,
                    'effective_from_gw': 16,
                    'topup_to': 5,
                    'carry_over': True,
                }
            ]
        }

    @pytest.fixture
    def tracker_with_afcon(self, mock_special_events):
        """Tracker with AFCON config loaded."""
        with patch.object(FreeTransferTracker, '_load_special_events', return_value=mock_special_events):
            return FreeTransferTracker()

    @pytest.fixture
    def tracker_no_events(self):
        """Tracker with no special events."""
        with patch.object(FreeTransferTracker, '_load_special_events', return_value={}):
            return FreeTransferTracker()

    def test_get_ft_topup_before_trigger(self, tracker_with_afcon):
        """Before trigger GW, no top-up applies."""
        assert tracker_with_afcon.get_ft_topup_for_gw(15) is None

    def test_get_ft_topup_at_effective_gw(self, tracker_with_afcon):
        """At effective GW, top-up applies."""
        topup = tracker_with_afcon.get_ft_topup_for_gw(16)
        assert topup is not None
        assert topup['name'] == 'AFCON 2025/26'
        assert topup['topup_to'] == 5

    def test_get_ft_topup_after_effective_gw(self, tracker_with_afcon):
        """After effective GW, top-up still applies (carry over)."""
        topup = tracker_with_afcon.get_ft_topup_for_gw(20)
        assert topup is not None

    def test_calculate_ft_with_topup(self, tracker_with_afcon):
        """FT calculation applies top-up after trigger GW."""
        # History: manager used 1 FT each week through GW15
        history = {
            'current': [
                {'event': i, 'event_transfers': 1}
                for i in range(1, 16)
            ]
        }

        result = tracker_with_afcon._calculate_free_transfers(history, target_gw=16)

        # Should have 5 FTs due to AFCON top-up
        assert result['free_transfers'] == 5
        assert result['special_event'] == 'AFCON 2025/26'
        assert 'top-up' in result['calculation']

    def test_calculate_ft_without_special_events(self, tracker_no_events):
        """Normal FT calculation without special events."""
        history = {
            'current': [
                {'event': i, 'event_transfers': 1}
                for i in range(1, 16)
            ]
        }

        result = tracker_no_events._calculate_free_transfers(history, target_gw=16)

        # Normal calculation: used 1 each week (all available), so 0 banked, +1 = 1 FT
        assert result['free_transfers'] == 1
        assert result['special_event'] is None

    def test_topup_doesnt_reduce_existing_fts(self, tracker_with_afcon):
        """Top-up should not reduce FTs if manager already has more."""
        # Manager banked heavily - already has 5 FTs
        history = {
            'current': [
                {'event': i, 'event_transfers': 0}
                for i in range(1, 16)
            ]
        }

        result = tracker_with_afcon._calculate_free_transfers(history, target_gw=16)

        # Should still have 5 (max), not reduced
        assert result['free_transfers'] == 5

    def test_new_team_no_history(self, tracker_with_afcon):
        """New team with no history gets 1 FT."""
        history = {'current': []}

        result = tracker_with_afcon._calculate_free_transfers(history, target_gw=16)

        assert result['free_transfers'] == 1
        assert result['special_event'] is None


class TestRulesEngineSpecialEvents:
    """Test RulesEngine special events integration."""

    def test_rules_engine_loads_special_events(self):
        """RulesEngine loads special events from config."""
        from rules.rules_engine import RulesEngine

        engine = RulesEngine()
        # Should have special_events attribute
        assert hasattr(engine, 'special_events')

    def test_get_ft_topups(self):
        """RulesEngine exposes FT top-ups."""
        from rules.rules_engine import RulesEngine

        engine = RulesEngine()
        topups = engine.get_ft_topups()

        # Should be a list (may be empty if no config)
        assert isinstance(topups, list)

    def test_get_ft_topup_for_gw(self):
        """RulesEngine can check top-up for specific GW."""
        from rules.rules_engine import RulesEngine

        engine = RulesEngine()
        # GW16 should have AFCON top-up (if config exists)
        topup = engine.get_ft_topup_for_gw(16)

        # Either None or valid top-up dict
        if topup:
            assert 'name' in topup
            assert 'topup_to' in topup


# --- 2026-27 GW14 -4 hit: authoritative count, accrual rules, stale config ---

from datetime import date

from services.free_transfer_tracker import current_season, season_events

# Ron's 2026-27 entry history (event, transfers) through GW15, WC in GW3.
# FPL charged a -4 for 2 transfers at GW14 (so GW14 had 1 FT) and its
# /my-team/ limit for GW16 is 1.
RON_2026 = [(1, 0), (2, 0), (3, 0), (4, 0), (5, 1), (6, 1), (7, 0), (8, 1),
            (9, 1), (10, 2), (11, 1), (12, 2), (13, 2), (14, 2), (15, 1)]


def _ron_history(upto):
    return {'current': [{'event': g, 'event_transfers': t}
                        for g, t in RON_2026 if g <= upto],
            'chips': [{'name': 'wildcard', 'event': 3}]}


@pytest.fixture
def plain_tracker():
    with patch.object(FreeTransferTracker, '_load_special_events', return_value={}):
        return FreeTransferTracker()


class TestAccrualRules:
    def test_ron_2026_record_reproduced(self, plain_tracker):
        calc = plain_tracker._calculate_free_transfers
        assert calc(_ron_history(13), 14)['free_transfers'] == 1
        assert calc(_ron_history(15), 16)['free_transfers'] == 1

    def test_first_gw_accrues_nothing(self, plain_tracker):
        h = {'current': [{'event': 1, 'event_transfers': 0}], 'chips': []}
        assert plain_tracker._calculate_free_transfers(h, 2)['free_transfers'] == 1

    def test_wildcard_week_keeps_bank_without_accrual(self, plain_tracker):
        h = {'current': [{'event': g, 'event_transfers': 0} for g in (1, 2, 3)],
             'chips': [{'name': 'wildcard', 'event': 3}]}
        # GW2 1 FT (banked 1 after), GW3 WC keeps 1, GW4 = 2
        assert plain_tracker._calculate_free_transfers(h, 4)['free_transfers'] == 2
        h['chips'] = []
        assert plain_tracker._calculate_free_transfers(h, 4)['free_transfers'] == 3

    def test_bench_boost_week_accrues_normally(self, plain_tracker):
        h = {'current': [{'event': g, 'event_transfers': 0} for g in (1, 2, 3)],
             'chips': [{'name': 'bboost', 'event': 3}]}
        assert plain_tracker._calculate_free_transfers(h, 4)['free_transfers'] == 3


class TestSeasonGuard:
    def test_current_season_boundaries(self):
        assert current_season(date(2026, 12, 12)) == '2026/27'
        assert current_season(date(2027, 5, 20)) == '2026/27'
        assert current_season(date(2027, 7, 1)) == '2027/28'

    def test_stale_season_topups_ignored(self):
        stale = {'season': '2025/26', 'ft_topups': [{'name': 'AFCON',
                 'trigger_after_gw': 15, 'effective_from_gw': 16, 'topup_to': 5}]}
        assert season_events(stale, date(2026, 12, 12)) == {}
        assert season_events(stale, date(2026, 1, 5)) == stale

    def test_shipped_config_adds_no_fts_this_season(self):
        from rules.rules_engine import load_special_events
        t = FreeTransferTracker()
        if current_season() == '2026/27':
            assert t._special_events.get('ft_topups', []) == []
        assert season_events(load_special_events()) == load_special_events()

    def test_ron_gw16_not_topped_up_by_stale_afcon(self):
        stale = {'season': '2025/26', 'ft_topups': [{'name': 'AFCON 2025/26',
                 'trigger_after_gw': 15, 'effective_from_gw': 16, 'topup_to': 5}]}
        with patch.object(FreeTransferTracker, '_load_special_events',
                          side_effect=lambda: season_events(stale, date(2026, 12, 12))):
            t = FreeTransferTracker()
        assert t._calculate_free_transfers(_ron_history(15), 16)['free_transfers'] == 1


class TestAuthoritativeCount:
    ENTRY = {'last_deadline_bank': 13, 'last_deadline_value': 1014}

    def _run(self, live, **kw):
        with patch.object(FreeTransferTracker, '_load_special_events', return_value={}):
            t = FreeTransferTracker()
        with patch.object(t, '_fetch_team_history', return_value=_ron_history(15)), \
             patch.object(t, '_fetch_team_entry', return_value=self.ENTRY), \
             patch.object(t, '_fetch_fpl_transfers', return_value=live) as f:
            return t.get_available_free_transfers(7179354, 16, **kw), f

    def test_fpl_count_wins(self):
        live = {'limit': 2, 'made': 0, 'free_transfers': 2, 'bank': 0.5, 'value': 101.8}
        r, _ = self._run(live)
        assert r['free_transfers'] == 2 and r['source'] == 'fpl'
        assert r['bank'] == 0.5 and r['team_value'] == 101.8

    def test_falls_back_to_history(self):
        r, _ = self._run(None)
        assert r['free_transfers'] == 1 and r['source'] == 'history'
        assert r['bank'] == 1.3

    def test_override_skips_fpl_call(self):
        r, f = self._run({'limit': 1, 'made': 0, 'free_transfers': 1,
                          'bank': None, 'value': None}, override_ft=3)
        assert r['free_transfers'] == 3 and r['source'] == 'override'
        f.assert_not_called()

    def _fetch(self, transfers, team_id=7179354, client_team=7179354, login=True):
        client = MagicMock(team_id=client_team)
        client.login.return_value = login
        client.get_my_team.return_value = {'transfers': transfers}
        with patch('services.fpl_submission.FPLSubmissionClient', return_value=client), \
             patch.object(FreeTransferTracker, '_load_special_events', return_value={}):
            return FreeTransferTracker()._fetch_fpl_transfers(team_id)

    def test_fetch_parses_my_team(self):
        r = self._fetch({'cost': 4, 'status': 'cost', 'limit': 3, 'made': 1,
                         'bank': 5, 'value': 1018})
        assert r == {'limit': 3, 'made': 1, 'free_transfers': 2,
                     'bank': 0.5, 'value': 101.8}

    def test_fetch_unlimited_or_failed_returns_none(self):
        r = self._fetch({'status': 'unlimited', 'limit': None, 'made': 0,
                         'bank': 5, 'value': 1018})
        assert r['free_transfers'] is None and r['bank'] == 0.5
        assert self._fetch({'status': 'cost', 'limit': 1, 'made': 0}, login=False) is None
        assert self._fetch({'status': 'cost', 'limit': 1, 'made': 0},
                           client_team=999) is None

    def test_fpl_count_survives_history_outage(self):
        # Review P1: same-GW re-run after the only FT is spent, public
        # history endpoint down -> must still report 0, not default to 1.
        with patch.object(FreeTransferTracker, '_load_special_events', return_value={}):
            t = FreeTransferTracker()
        live = {'limit': 1, 'made': 1, 'free_transfers': 0, 'bank': 0.5, 'value': 101.8}
        with patch.object(t, '_fetch_team_history', side_effect=RuntimeError('500')), \
             patch.object(t, '_fetch_fpl_transfers', return_value=live):
            r = t.get_available_free_transfers(7179354, 16)
        assert r['free_transfers'] == 0 and r['source'] == 'fpl'
        assert r['bank'] == 0.5

    def test_total_outage_defaults_to_one(self):
        with patch.object(FreeTransferTracker, '_load_special_events', return_value={}):
            t = FreeTransferTracker()
        with patch.object(t, '_fetch_team_history', side_effect=RuntimeError('500')), \
             patch.object(t, '_fetch_fpl_transfers', return_value=None):
            r = t.get_available_free_transfers(7179354, 16)
        assert r['free_transfers'] == 1 and r['source'] == 'default'

    def test_unlimited_mode_keeps_live_bank_and_history_count(self):
        # Review round 2: WC active, same-GW re-run after WC transfers
        r, _ = self._run({'limit': None, 'made': 6, 'free_transfers': None,
                          'bank': 0.5, 'value': 101.8})
        assert r['free_transfers'] == 1 and r['source'] == 'history'
        assert r['bank'] == 0.5
