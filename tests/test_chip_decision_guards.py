"""Chip play guards in _decide_from_plan: absolute EV floor (noise
guard), premium-over-visible-future, blind-fire hold, forced path.

Written after two 2026-27 incidents: GW2 (TC armed on cold-start flat
EVs — parity with a 6-GW window cleared the old <=1.0 threshold) and
GW3 (WC fired at EV 3.7, a knife edge inside prediction noise).
"""

import pytest

from services.chip_availability import ChipDefinition, ChipStatus
from services.chip_strategy import (
    ChipPlan, ChipStrategyService, CHIP_EV_FLOOR, WILDCARD, TRIPLE_CAPTAIN,
    FREE_HIT,
)


def _status(name=WILDCARD, start=1, stop=19):
    d = ChipDefinition(id=1, name=name, number=1, start_event=start,
                       stop_event=stop, chip_type='transfer')
    return ChipStatus(definition=d, used=False, used_in_gw=None,
                      used_at=None, available_now=True,
                      gws_until_expiry=stop, expires_soon=False)


def _plan(name, ev_by_gw):
    best_gw, best_ev = max(ev_by_gw.items(), key=lambda kv: kv[1])
    return ChipPlan(chip_name=name, chip_display_name=name,
                    best_gw=best_gw, best_gw_ev=best_ev, ev_by_gw=ev_by_gw)


def _decide(name, ev_by_gw, current_gw=3, stop=19, chips_available=1):
    svc = ChipStrategyService(database=None)
    return svc._decide_from_plan(
        chip_name=name, status=_status(name, stop=stop),
        plan=_plan(name, ev_by_gw), current_gw=current_gw,
        chips_available=chips_available)


class TestAbsoluteFloor:
    def test_gw3_knife_edge_scenario_holds(self):
        # The exact GW3 2026-27 shape: small EV, tiny visible future
        d = _decide(WILDCARD, {3: 3.7, 4: 0.9, 5: 0.0, 6: 0.0})
        assert not d.use_chip
        assert 'floor' in d.reason

    def test_clears_floor_and_premium_fires(self):
        # A genuine spike: EV above floor AND >1.3x the visible future
        d = _decide(WILDCARD, {3: 14.0, 4: 9.0, 5: 8.0})
        assert d.use_chip

    def test_above_floor_but_below_premium_holds(self):
        d = _decide(WILDCARD, {3: 9.0, 4: 8.5, 5: 8.0})
        assert not d.use_chip
        assert 'Hold' in d.reason

    def test_forced_team_chip_bypasses_floor(self):
        # 1 chip, 1 GW left, positive EV below the floor -> still plays:
        # a Triple Captain / Bench Boost can only add points
        d = _decide(TRIPLE_CAPTAIN, {19: 3.0}, current_gw=19, stop=19)
        assert d.use_chip
        assert 'FORCED' in d.reason

    def test_expiring_transfer_chip_below_floor_lapses(self):
        # a forced Free Hit/Wildcard on a flat week loses on average
        # (2025-26 replay: forced GW19 FH -8 pts) — let it expire
        for chip in (FREE_HIT, WILDCARD):
            d = _decide(chip, {19: 3.0}, current_gw=19, stop=19)
            assert not d.use_chip
            assert 'not forced' in d.reason

    def test_expiring_transfer_chip_above_floor_plays(self):
        d = _decide(FREE_HIT, {19: 12.0}, current_gw=19, stop=19)
        assert d.use_chip


class TestHalfSeasonInstances:
    def test_first_half_instance_drives_the_decision(self):
        """Both halves define each chip; the first-half instance must
        govern first-half decisions (keyed by name, the second-half one
        used to win and no first-half chip could ever be forced)."""
        from services.chip_availability import ChipDefinition, ChipStatus

        def st(start, stop, now):
            return ChipStatus(
                definition=ChipDefinition(id=start, name='bboost', number=1,
                                          start_event=start, stop_event=stop,
                                          chip_type='team'),
                used=False, used_in_gw=None, used_at=None,
                available_now=now, gws_until_expiry=stop - 19,
                expires_soon=False)

        class Avail:
            def get_available_chips(self, team_id, gw):
                return [st(1, 19, True), st(20, 38, False)]

        svc = ChipStrategyService(database=None, availability_service=Avail())
        seen = {}
        svc.plan_all_chips = lambda **kw: {'bboost': _plan('bboost', {19: 3.0})}

        def capture(chip_name, status, plan, current_gw, chips_available):
            seen['stop'] = status.definition.stop_event
            seen['avail'] = chips_available
            return None
        svc._decide_from_plan = capture
        svc.get_chip_decision(team_id=1, gameweek=19, squad=[])
        assert seen == {'stop': 19, 'avail': 1}


class TestBlindFireGuard:
    def test_no_future_visibility_holds(self):
        d = _decide(TRIPLE_CAPTAIN, {3: 9.0, 4: 0.0, 5: 0.0})
        assert not d.use_chip
        assert 'no future EV visibility' in d.reason

    def test_flat_landscape_holds_despite_parity(self):
        # The GW2 incident shape: now ~= visible future, long window
        d = _decide(TRIPLE_CAPTAIN, {3: 8.4, 4: 8.2, 5: 8.3, 6: 8.1})
        assert not d.use_chip


class TestFloorValues:
    def test_all_chips_have_floors(self):
        assert set(CHIP_EV_FLOOR) == {'wildcard', 'freehit', 'bboost', '3xc'}
        assert all(v > 0 for v in CHIP_EV_FLOOR.values())
