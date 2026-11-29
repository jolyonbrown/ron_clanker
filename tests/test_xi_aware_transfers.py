"""XI-aware transfer evaluation: a swap is worth what it adds to the
squad's best XI (plus captain share and a little bench cover) over the
horizon, not raw xP in minus xP out."""
import pytest

from agents.transfer_optimizer import TransferOptimizer
from data.database import Database

GW = 13
H = 2                        # horizon: GW13-14
# Squad ids 1..15: 2 GK, 5 DEF, 5 MID, 3 FWD. Clubs spread so the
# max-3 rule only bites where a test arranges it.
SQUAD_TYPES = {i: (1 if i <= 2 else 2 if i <= 7 else 3 if i <= 12 else 4)
               for i in range(1, 16)}


class _Opt(TransferOptimizer):
    """Predictions from a dict instead of the synthesis engine; no
    availability lookups."""

    def __init__(self, db, preds, unavailable=None):
        super().__init__(db)
        self.verbose = False
        self._preds = preds
        self._unavailable = unavailable or []

    def _get_multi_gw_predictions(self, start_gw, horizon):
        return {pid: {gw: xp for gw in range(start_gw, start_gw + horizon)}
                for pid, xp in self._preds.items()}

    def identify_unavailable_players(self, current_team):
        return self._unavailable


def _db(tmp_path, players, name='xi'):
    """players: {id: (element_type, club, price_tenths)}"""
    db = Database(str(tmp_path / f'{name}.db'))
    for pid, (et, club, price) in players.items():
        db.execute_update(
            "INSERT INTO players (id, code, first_name, second_name, web_name,"
            " team_id, element_type, now_cost, status) VALUES (?,?,?,?,?,?,?,?,?)",
            (pid, 1000 + pid, 'F', f'P{pid}', f'P{pid}', club, et, price, 'a'))
    return db


def _squad_players(price=50):
    return {pid: (et, pid, price) for pid, et in SQUAD_TYPES.items()}


def _team(players):
    return [{'player_id': pid, 'web_name': f'P{pid}', 'element_type': et,
             'now_cost': price, 'selling_price': price}
            for pid, (et, club, price) in players.items() if pid <= 15]


# Baseline xP: starters 1, 3-7 (DEF), 8-11 (MID), 13 (FWD) = 4.0;
# bench GK 2, MID 12 and FWDs 14-15 = 1.0. Best XI is 1-5-4-1.
BASE = {pid: 4.0 for pid in range(1, 16)}
BASE.update({2: 1.0, 12: 1.0, 14: 1.0, 15: 1.0})


def _run(tmp_path, extra, preds, ft=1, bank=0.0, unavailable=None,
         name='xi'):
    players = _squad_players()
    players.update(extra)
    db = _db(tmp_path, players, name)
    opt = _Opt(db, {**BASE, **preds}, unavailable)
    return opt.optimize_transfers(
        current_team=_team(players), ml_predictions={}, current_gw=GW,
        free_transfers=ft, bank=bank, horizon=H)


def _pairs(result):
    return [(t.player_out_id, t.player_in_id)
            for t in result['recommended_transfers']]


def test_xi_value_formation_captain_and_bench():
    squad = ([(1, 5.0), (1, 9.0)] + [(2, x) for x in (1, 2, 3, 4, 5)]
             + [(3, x) for x in (6, 7, 8, 9, 10)] + [(4, x) for x in (1, 2, 3)])
    # XI: GK 9; DEF 5,4,3 (minimum 3); MID 10,9 (minimum 2); FWD 3;
    # best 4 remaining outfielders 8,7,6,2 (DEF). Bench outfield: 2,1,1.
    xi = 9 + 5 + 4 + 3 + 10 + 9 + 3 + 8 + 7 + 6 + 2
    v = TransferOptimizer._xi_value(squad, 0.0)
    assert v == pytest.approx(xi + 10)               # captain = MID 10
    assert TransferOptimizer._xi_value(squad, 0.5) == pytest.approx(
        xi + 10 + 0.5 * (2 + 1 + 1))


def test_bench_upgrade_is_worth_bench_weight_not_raw_xp(tmp_path):
    # FWD 101 at 3.5 for bench FWD 15 (1.0): raw +5 over the horizon,
    # but he still can't beat the starters, so only bench cover counts.
    r = _run(tmp_path, {101: (4, 101, 50)}, {101: 3.5}, ft=1)
    assert _pairs(r) == []
    assert r['top_3_transfers'][0].total_gain == pytest.approx(
        TransferOptimizer.XI_BENCH_WEIGHT * 2.5 * H)


def test_starter_upgrade_is_made(tmp_path):
    # MID 101 at 7.0 replaces a 4.0 starter MID: +3/GW plus he becomes
    # captain (+3 more) = +6/GW, +12 over the horizon.
    r = _run(tmp_path, {101: (3, 101, 50)}, {101: 7.0}, ft=1)
    assert _pairs(r)[0][1] == 101
    assert r['optional_transfers'][0].total_gain >= TransferOptimizer.XI_FT_GAIN
    assert r['recommendation'] == 'MAKE'


def test_sells_bench_mid_to_fund_nothing_else_needed(tmp_path):
    # With the swap free to come from anywhere, the best sale for a MID
    # upgrade is the bench MID (12), whose loss costs only bench cover.
    r = _run(tmp_path, {101: (3, 101, 50)}, {101: 7.0}, ft=1)
    assert _pairs(r) == [(12, 101)]


def test_budget_respected(tmp_path):
    r = _run(tmp_path, {101: (3, 101, 80)}, {101: 9.0}, ft=1, bank=1.0)
    assert _pairs(r) == []                # 5.0 + 1.0 bank < 8.0
    r = _run(tmp_path, {101: (3, 101, 80)}, {101: 9.0}, ft=1, bank=3.0,
             name='b')
    assert _pairs(r) == [(12, 101)]


def test_club_rule_respected(tmp_path):
    # Club 1 already has 3 squad players (ids 3, 4, 5 moved there).
    players = _squad_players()
    for pid in (3, 4, 5):
        et, _, price = players[pid]
        players[pid] = (et, 1, price)
    players[101] = (3, 1, 50)
    db = _db(tmp_path, players)
    opt = _Opt(db, {**BASE, 101: 9.0})
    r = opt.optimize_transfers(current_team=_team(players), ml_predictions={},
                               current_gw=GW, free_transfers=1, bank=0.0,
                               horizon=H)
    assert _pairs(r) == []


def test_number_of_transfers_bounded_by_free_transfers(tmp_path):
    extra = {101: (3, 101, 50), 102: (4, 102, 50)}
    preds = {101: 7.0, 102: 7.0}
    r1 = _run(tmp_path, extra, preds, ft=1, name='a')
    assert len(_pairs(r1)) == 1
    r2 = _run(tmp_path, extra, preds, ft=2, name='b')
    assert sorted(i for _, i in _pairs(r2)) == [101, 102]
    outs = [o for o, _ in _pairs(r2)]
    assert len(set(outs)) == 2


def test_no_hits_by_default(tmp_path):
    extra = {101: (3, 101, 50), 102: (4, 102, 50), 103: (2, 103, 50)}
    preds = {101: 9.0, 102: 9.0, 103: 9.0}
    r = _run(tmp_path, extra, preds, ft=2)
    assert len(_pairs(r)) == 2


def test_small_gain_kept_at_ft_cap_only(tmp_path):
    # +1 over the horizon: below the FT bar, but at 5 banked FTs an
    # unused one is lost, so it is taken.
    extra = {101: (3, 101, 50)}
    preds = {101: 4.25}                   # replaces a 4.0 MID starter
    r = _run(tmp_path, extra, preds, ft=1, name='a')
    assert _pairs(r) == []
    r = _run(tmp_path, extra, preds, ft=5, name='b')
    assert len(_pairs(r)) == 1


def test_forced_transfer_then_optional_on_remaining_ft(tmp_path):
    players = _squad_players()
    players.update({101: (3, 101, 50), 102: (2, 102, 50)})
    db = _db(tmp_path, players)
    unavailable = [{'player_id': 3, 'web_name': 'P3', 'element_type': 2,
                    'now_cost': 50, 'selling_price': 50, 'reason': 'injured'}]
    opt = _Opt(db, {**BASE, 3: 0.0, 101: 7.0, 102: 4.0}, unavailable)
    r = opt.optimize_transfers(current_team=_team(players), ml_predictions={},
                               current_gw=GW, free_transfers=2, bank=0.0,
                               horizon=H)
    forced = [(t.player_out_id, t.player_in_id) for t in r['forced_transfers']]
    assert forced == [(3, 102)]
    optional = [(t.player_out_id, t.player_in_id)
                for t in r['optional_transfers']]
    assert optional == [(12, 101)]
    ins = [i for _, i in _pairs(r)]
    outs = [o for o, _ in _pairs(r)]
    assert len(set(ins)) == len(ins) and len(set(outs)) == len(outs)


def test_legacy_path_still_available(tmp_path, monkeypatch):
    monkeypatch.setattr(TransferOptimizer, 'XI_AWARE', False)
    r = _run(tmp_path, {101: (3, 101, 50)}, {101: 9.0}, ft=1)
    assert 'recommended_transfers' in r


# --- review fixes (gpt-5.6-sol, 2026-11-29) -------------------------------

def test_unavailable_record_carries_selling_price(tmp_path):
    players = _squad_players()
    db = _db(tmp_path, players)
    db.execute_update("UPDATE players SET status = 'u' WHERE id = 3")
    team = _team(players)
    for p in team:
        if p['player_id'] == 3:
            p['now_cost'], p['selling_price'] = 70, 60
    opt = TransferOptimizer(db)
    rec = [u for u in opt.identify_unavailable_players(team)
           if u['player_id'] == 3]
    assert rec and rec[0]['selling_price'] == 60


def test_forced_replacement_respects_club_rule(tmp_path):
    players = _squad_players()
    for pid in (4, 5, 6):                  # three DEFs at club 1
        et, _, price = players[pid]
        players[pid] = (et, 1, price)
    players[101] = (2, 1, 50)              # best replacement, also club 1
    players[102] = (2, 102, 50)
    db = _db(tmp_path, players)
    unavailable = [{'player_id': 3, 'web_name': 'P3', 'element_type': 2,
                    'now_cost': 50, 'selling_price': 50, 'reason': 'gone'}]
    opt = _Opt(db, {**BASE, 3: 0.0, 101: 9.0, 102: 3.0}, unavailable)
    r = opt.optimize_transfers(current_team=_team(players), ml_predictions={},
                               current_gw=GW, free_transfers=1, bank=0.0,
                               horizon=H)
    assert [(t.player_out_id, t.player_in_id)
            for t in r['forced_transfers']] == [(3, 102)]


def test_forced_replacement_not_resold(tmp_path):
    # 102 came in this week as a forced replacement and is now the
    # squad's weakest DEF, so he is the natural sale for upgrade 103.
    # A protected player must not be sold in the same pass.
    players = _squad_players()
    players.update({102: (2, 102, 50), 103: (2, 103, 50)})
    db = _db(tmp_path, players)
    opt = _Opt(db, {**BASE, 102: 0.5, 103: 9.0})
    team = [p for p in _team(players) if p['player_id'] != 3]
    team.append({'player_id': 102, 'web_name': 'P102', 'element_type': 2,
                 'now_cost': 50, 'selling_price': 50})
    multi = opt._get_multi_gw_predictions(GW, H)
    free, _ = opt._xi_aware_optional(team, multi, GW, H, 0.0, 1)
    assert [(t.player_out_id, t.player_in_id) for t in free] == [(102, 103)]
    kept, _ = opt._xi_aware_optional(team, multi, GW, H, 0.0, 1,
                                     protected={102})
    assert kept and kept[0].player_out_id != 102
    assert kept[0].player_in_id == 103


def test_candidate_ranked_low_on_raw_xp_still_evaluated(tmp_path, monkeypatch):
    # 30 benchable MIDs with big raw totals vs one whose xP lands where
    # the XI is weak: only full evaluation finds him.
    players = _squad_players()
    preds = dict(BASE)
    for k in range(30):
        players[200 + k] = (3, 200 + k, 50)
    players[300] = (3, 300, 50)
    db = _db(tmp_path, players)

    class Opt(_Opt):
        def _get_multi_gw_predictions(self, start_gw, horizon):
            m = {pid: {GW: xp, GW + 1: xp} for pid, xp in BASE.items()}
            for k in range(30):
                m[200 + k] = {GW: 4.0, GW + 1: 4.0}     # never beats a 4.0
            m[300] = {GW: 0.0, GW + 1: 7.0}
            return m

    opt = Opt(db, preds)
    r = opt.optimize_transfers(current_team=_team(players), ml_predictions={},
                               current_gw=GW, free_transfers=1, bank=0.0,
                               horizon=H)
    assert [i for _, i in _pairs(r)] == [300]


def test_optimizer_failure_alerts_and_falls_back(monkeypatch):
    """Slack is muted: a fallback to the basic rule must reach ntfy."""
    import asyncio
    from agents import manager_agent_v2 as m
    from notifications import ntfy
    sent = []
    monkeypatch.setattr(ntfy, 'send', lambda msg, **kw: sent.append((msg, kw)))
    mgr = m.RonManager.__new__(m.RonManager)
    mgr.use_ml = True
    mgr.config = {}

    class Boom:
        def optimize_transfers(self, **kw):
            raise RuntimeError('boom')
    mgr.transfer_optimizer = Boom()
    monkeypatch.setattr(mgr, '_decide_transfers_fallback',
                        lambda team, gw: ['fallback'], raising=False)
    out = asyncio.run(mgr.decide_transfers(current_team=[], gameweek=13,
                                           free_transfers=1, bank=0.0))
    assert out == ['fallback']
    assert sent and sent[0][1]['priority'] == 'high'
