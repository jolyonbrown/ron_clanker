"""plbet per-player feed (contract v3) as an ensemble member: the loader
fails open, the component prior substitutes exactly the fed inputs, and
the blend gives a third member weight only through scored GWs.
"""

import json
from datetime import datetime, timedelta, timezone

import pytest

from agents.synthesis.engine import DecisionSynthesisEngine
from data.database import Database
from ml.prediction.component_prior import ComponentColdStart, ASSIST_CORRECTION
from ml.prediction.player_feed import availability_category, load_player_feed

NOW = datetime(2026, 10, 20, 12, 0, tzinfo=timezone.utc)


def _player(el, **kw):
    rec = {'fpl_element': el, 'opta_code': f'p{el}', 'p_start': 0.9,
           'p60_if_start': 0.95, 'p_sub_appearance': 0.05,
           'xg_if_start': 0.4, 'xa_if_start': 0.2}
    rec.update(kw)
    return rec


def _feed(tmp_path, fixtures, generated=NOW, version=1):
    path = tmp_path / 'feed.json'
    path.write_text(json.dumps({
        'schema_version': version,
        'generated_at': generated.isoformat(),
        'fixtures': fixtures}))
    return path


def _fixture(gw, home_players, away_players, home_status='ok', away_status='ok'):
    return {'gameweek': gw, 'sides': {
        'home': {'status': home_status, 'players': home_players},
        'away': {'status': away_status, 'players': away_players}}}


class TestLoader:
    def test_reads_ok_sides_for_the_gameweek(self, tmp_path):
        path = _feed(tmp_path, [_fixture(8, [_player(1)], [_player(2)])])
        feed = load_player_feed(8, path, now=NOW)
        assert set(feed) == {1, 2}
        assert feed[1]['xg_if_start'] == pytest.approx(0.4)

    def test_other_gameweek_is_ignored(self, tmp_path):
        path = _feed(tmp_path, [_fixture(8, [_player(1)], [_player(2)])])
        assert load_player_feed(9, path, now=NOW) == {}

    def test_refused_side_fails_open(self, tmp_path):
        path = _feed(tmp_path, [_fixture(8, [_player(1)], [],
                                         away_status='refused')])
        assert set(load_player_feed(8, path, now=NOW)) == {1}

    def test_unlinked_and_incomplete_players_skipped(self, tmp_path):
        path = _feed(tmp_path, [_fixture(
            8, [_player(None), _player(3, p60_if_start=None)], [_player(4)])])
        assert set(load_player_feed(8, path, now=NOW)) == {4}

    def test_stale_file_ignored(self, tmp_path):
        path = _feed(tmp_path, [_fixture(8, [_player(1)], [])],
                     generated=NOW - timedelta(hours=30))
        assert load_player_feed(8, path, now=NOW) == {}

    def test_unknown_schema_ignored(self, tmp_path):
        path = _feed(tmp_path, [_fixture(8, [_player(1)], [])], version=2)
        assert load_player_feed(8, path, now=NOW) == {}

    def test_missing_or_garbage_file_ignored(self, tmp_path):
        assert load_player_feed(8, tmp_path / 'nope.json', now=NOW) == {}
        bad = tmp_path / 'bad.json'
        bad.write_text('{not json')
        assert load_player_feed(8, bad, now=NOW) == {}


@pytest.fixture(scope='module')
def model():
    return ComponentColdStart(Database())


def _setup(model):
    p = {'id': 999911, 'code': 999911, 'web_name': 'Feedman',
         'element_type': 3, 'team_id': 1, 'now_cost': 80, 'status': 'a',
         'chance_of_playing_next_round': None, 'penalties_order': None,
         'corners_and_indirect_freekicks_order': None,
         'direct_freekicks_order': None}
    model.hist[p['code']] = {
        'code': p['code'], 'minutes': 3000, 'starts': 34,
        'expected_goals': '5.0', 'expected_goals_per_90': '0.30',
        'expected_assists_per_90': '0.20',
        'defensive_contribution_per_90': '8.0', 'saves_per_90': '0',
        'bonus': 17, 'yellow_cards': 5, 'penalties_order': None,
        'corners_and_indirect_freekicks_order': None,
        'direct_freekicks_order': None}
    eff = model._effective_history(p, None, ())
    fc = {'opp': 2, 'home': True, 'att_scale': 1.0, 'lam': 1.2,
          'def_scale': 1.0, 'venue': 1.0}
    return p, eff, fc


class TestSubstitution:
    def test_fed_inputs_replace_ours(self, model):
        p, eff, fc = _setup(model)
        fed = {'p_start': 0.5, 'p60_if_start': 0.8, 'p_sub_appearance': 0.3,
               'xg_if_start': 0.6, 'xa_if_start': 0.1}
        model._feed = {p['id']: fed}
        try:
            bd = {}
            model._component_xp(p, eff, fc, breakdown=bd)
        finally:
            model._feed = {}
        assert bd['p_start'] == pytest.approx(0.5)
        assert bd['p60'] == pytest.approx(0.8)
        assert bd['e_goals'] == pytest.approx(
            0.6 * model.corrections['goals'] * 0.5, abs=1e-4)
        assert bd['e_assists'] == pytest.approx(
            0.1 * ASSIST_CORRECTION * model.corrections['assists'] * 0.5,
            abs=1e-4)

    def test_unfed_player_unchanged(self, model):
        p, eff, fc = _setup(model)
        base = model._component_xp(p, eff, fc)
        model._feed = {123456: {'p_start': 0.1, 'p60_if_start': 0.1,
                                'p_sub_appearance': 0.0,
                                'xg_if_start': 0.0, 'xa_if_start': 0.0}}
        try:
            assert model._component_xp(p, eff, fc) == pytest.approx(base)
        finally:
            model._feed = {}

    def test_more_goals_more_points(self, model):
        p, eff, fc = _setup(model)
        fed = {'p_start': 0.9, 'p60_if_start': 0.95, 'p_sub_appearance': 0.05,
               'xg_if_start': 0.2, 'xa_if_start': 0.1}
        model._feed = {p['id']: fed}
        try:
            low = model._component_xp(p, eff, fc)
            model._feed = {p['id']: dict(fed, xg_if_start=0.6)}
            high = model._component_xp(p, eff, fc)
        finally:
            model._feed = {}
        assert high - low == pytest.approx(0.4 * 5 * 0.9, rel=1e-6)  # MID goal = 5


class TestValidation:
    @pytest.mark.parametrize('field,value', [
        ('p_start', float('nan')), ('p_start', 1.5), ('p60_if_start', -0.1),
        ('xg_if_start', float('inf')), ('xa_if_start', 'Infinity'),
        ('p_sub_appearance', True)])
    def test_bad_values_fail_open(self, tmp_path, field, value):
        path = tmp_path / 'feed.json'
        rec = _player(7, **{field: value})
        path.write_text(json.dumps({
            'schema_version': 1, 'generated_at': NOW.isoformat(),
            'fixtures': [_fixture(8, [rec, _player(8)], [])]}))
        assert set(load_player_feed(8, path, now=NOW)) == {8}

    def test_start_plus_sub_cannot_exceed_one(self, tmp_path):
        path = _feed(tmp_path, [_fixture(
            8, [_player(1, p_start=0.8, p_sub_appearance=0.3)], [])])
        assert load_player_feed(8, path, now=NOW) == {}


class TestCameo:
    def test_fed_cameo_uses_sub_appearance(self, model):
        p, eff, fc = _setup(model)
        fed = {'p_start': 0.0, 'p60_if_start': 0.9, 'p_sub_appearance': 0.4,
               'xg_if_start': 0.3, 'xa_if_start': 0.1}
        model._feed = {p['id']: fed}
        try:
            xp = model._component_xp(p, eff, fc)
        finally:
            model._feed = {}
        # never starts: only the cameo term remains (0.4 x 1.2), not
        # the unfed (1 - p_start) x 0.5 x 1.2 = 0.6
        assert xp == pytest.approx(0.4 * 1.2)


class TestPredictPass:
    """Breakdown guard and feed reset, on the real DB with the store
    spied out (nothing is written)."""

    def test_feed_pass_stores_nothing_and_resets(self, model, monkeypatch):
        calls = []
        monkeypatch.setattr(model, '_store_breakdowns',
                            lambda gw, bd: calls.append(gw))
        gw = model.db.execute_query(
            "SELECT MAX(event) AS gw FROM fixtures")[0]['gw']
        plain = model.predict_gameweek(gw)
        assert calls == [gw]
        some = next(iter(plain))
        fed = {some: {'p_start': 0.0, 'p60_if_start': 0.0,
                      'p_sub_appearance': 0.0, 'xg_if_start': 0.0,
                      'xa_if_start': 0.0}}
        model.predict_gameweek(gw, player_feed=fed)
        assert calls == [gw]            # feed pass did not store
        assert model._feed == {}        # and left no feed behind
        assert model.predict_gameweek(gw) == plain


class _RowsDB:
    def __init__(self, dgw_teams, team_of):
        self.dgw_teams, self.team_of = dgw_teams, team_of

    def execute_query(self, query, params=()):
        if 'HAVING' in query:
            return [{'team': t} for t in self.dgw_teams]
        return [{'id': pid, 'team_id': t} for pid, t in self.team_of.items()]


class TestDoubleGameweek:
    def test_dgw_team_players_dropped_from_feed(self):
        eng = DecisionSynthesisEngine.__new__(DecisionSynthesisEngine)
        eng.db = _RowsDB(dgw_teams=[5], team_of={1: 5, 2: 6})
        feed = {1: {'p_start': 1.0}, 2: {'p_start': 1.0}}
        assert set(eng._single_fixture_only(feed, 20)) == {2}

    def test_no_dgw_keeps_everything(self):
        eng = DecisionSynthesisEngine.__new__(DecisionSynthesisEngine)
        eng.db = _RowsDB(dgw_teams=[], team_of={1: 5})
        assert set(eng._single_fixture_only({1: {}}, 8)) == {1}

    def test_member_fails_open_on_db_error(self, monkeypatch):
        import ml.prediction.player_feed as pf

        class Boom:
            def execute_query(self, *a, **k):
                raise RuntimeError('database is locked')
        eng = DecisionSynthesisEngine.__new__(DecisionSynthesisEngine)
        eng.db = Boom()
        monkeypatch.setattr(pf, 'load_player_feed', lambda gw: {1: {}})
        assert eng._plbet_member(8) is None


class TestShadowSnapshot:
    def test_absent_member_rows_are_replaced(self, tmp_path):
        db = Database(str(tmp_path / 'shadow.db'))
        db.execute_update(
            "INSERT OR REPLACE INTO gameweeks (id, name, deadline_time) "
            "VALUES (40, 'GW40', '2099-01-01T00:00:00Z')")
        eng = DecisionSynthesisEngine.__new__(DecisionSynthesisEngine)
        eng.db = db
        eng._store_shadow(40, {'component': {1: 2.0}, 'plbet': {1: 3.0},
                               'blend': {1: 2.5}})
        eng._store_shadow(40, {'component': {1: 2.1}, 'blend': {1: 2.1}})
        models = {r['model'] for r in db.execute_query(
            "SELECT model FROM prediction_shadow WHERE gameweek = 40")}
        assert models == {'component', 'blend'}


# --- news-aware fields (xi-start-v2, additive) ----------------------------

def _news(el, **kw):
    rec = {'category': 'D50', 'fpl_element': el, 'p_start': 0.3,
           'p_sub_appearance': 0.25, 'xg_if_start': 0.5, 'xa_if_start': 0.15}
    rec.update(kw)
    return rec


def _news_feed(tmp_path, players, run_news=None, side_news='on',
               composition=None):
    run = {'model': 'xi-start-v2', 'status': 'on', 'reason': None,
           'fpl_fetched_at': (NOW - timedelta(hours=1)).isoformat()}
    if composition:
        run['composition'] = composition
    if run_news is not None:
        run = run_news
    fx = {'gameweek': 8, 'sides': {
        'home': {'status': 'ok', 'news': {'status': side_news},
                 'players': players},
        'away': {'status': 'ok', 'news': {'status': 'on'}, 'players': []}}}
    path = tmp_path / 'feed.json'
    path.write_text(json.dumps({'schema_version': 1,
                                'generated_at': NOW.isoformat(),
                                'news': run, 'fixtures': [fx]}))
    return path


class TestNewsLoader:
    def test_news_values_replace_plain(self, tmp_path):
        path = _news_feed(tmp_path, [_player(1, news=_news(1))])
        rec = load_player_feed(8, path, now=NOW)[1]
        assert rec['news'] is True
        assert rec['p_start'] == pytest.approx(0.3)
        assert rec['xg_if_start'] == pytest.approx(0.5)
        assert rec['xa_if_start'] == pytest.approx(0.15)
        assert rec['p60_if_start'] == pytest.approx(0.95)   # plain: no news p60
        assert rec['sub_unmarked'] is True                  # unmarked file
        assert rec['category'] == 'D50'
        assert rec['plain']['p_start'] == pytest.approx(0.9)
        assert rec['plain']['news'] is False

    def test_not_in_fpl_counts_as_ok(self, tmp_path):
        path = _news_feed(tmp_path, [_player(1, news=_news(1, category='NOT_IN_FPL'))])
        assert load_player_feed(8, path, now=NOW)[1]['category'] == 'OK'

    @pytest.mark.parametrize('cat', [None, 3, ['OK']])
    def test_news_without_category_uses_plain(self, tmp_path, cat):
        path = _news_feed(tmp_path, [_player(1, news=_news(1, category=cat))])
        assert load_player_feed(8, path, now=NOW)[1]['news'] is False

    @pytest.mark.parametrize('kw', [
        {'run_news': {'status': 'off', 'reason': 'fetch'}},
        {'side_news': 'off'},
        {'run_news': {'status': 'on', 'model': 'xi-start-v3',
                      'fpl_fetched_at': NOW.isoformat()}},
        {'run_news': {'status': 'on', 'fpl_fetched_at': NOW.isoformat()}},
        {'run_news': {'status': 'on', 'model': 'xi-start-v2'}},
        {'run_news': {'status': 'on', 'model': 'xi-start-v2',
                      'fpl_fetched_at': 'yesterday'}},
        {'run_news': {'status': 'on', 'model': 'xi-start-v2',
                      'fpl_fetched_at': '2026-10-20T12:00:00'}},   # naive
        {'run_news': {'status': 'on', 'model': 'xi-start-v2',
                      'fpl_fetched_at': (NOW - timedelta(hours=7)).isoformat()}},
        {'run_news': {'status': 'on', 'model': 'xi-start-v2',
                      'fpl_fetched_at': (NOW + timedelta(hours=2)).isoformat()}},
        {'run_news': ['on']}])
    def test_news_off_uses_plain(self, tmp_path, kw):
        path = _news_feed(tmp_path, [_player(1, news=_news(1))], **kw)
        rec = load_player_feed(8, path, now=NOW)[1]
        assert rec['news'] is False
        assert rec['p_start'] == pytest.approx(0.9)

    def test_payload_without_news_block_uses_plain(self, tmp_path):
        path = _feed(tmp_path, [_fixture(8, [_player(1, news=_news(1))], [])])
        assert load_player_feed(8, path, now=NOW)[1]['news'] is False

    def test_null_player_news_uses_plain(self, tmp_path):
        path = _news_feed(tmp_path, [_player(1, news=None)])
        assert load_player_feed(8, path, now=NOW)[1]['news'] is False

    @pytest.mark.parametrize('bad', [
        {'xg_if_start': None}, {'p_start': float('nan')},
        {'p_start': 1.2}, {'fpl_element': None}, {'fpl_element': True},
        {'p_start': 0.9, 'p_sub_appearance': 0.2}])
    def test_bad_news_falls_back_to_plain(self, tmp_path, bad):
        path = _news_feed(tmp_path, [_player(1, news=_news(1, **bad))])
        rec = load_player_feed(8, path, now=NOW)[1]
        assert rec['news'] is False and rec['p_start'] == pytest.approx(0.9)

    def test_bad_plain_sub_keeps_valid_news(self, tmp_path):
        path = _news_feed(tmp_path, [_player(1, p_sub_appearance=None,
                                             news=_news(1))])
        assert load_player_feed(8, path, now=NOW)[1]['news'] is True

    def test_news_link_replaces_the_plain_link(self, tmp_path):
        path = _news_feed(tmp_path, [_player(1, news=_news(2))])
        feed = load_player_feed(8, path, now=NOW)
        assert set(feed) == {2} and feed[2]['news'] is True

    def test_relinked_element_keeps_its_own_news(self, tmp_path):
        path = _news_feed(tmp_path, [_player(1, news=_news(2)),
                                     _player(3, news=_news(1, p_start=0.6))])
        feed = load_player_feed(8, path, now=NOW)
        assert feed[1]['p_start'] == pytest.approx(0.6)
        assert feed[1]['news'] is True and feed[2]['news'] is True

    def test_unlinked_plain_row_can_carry_news(self, tmp_path):
        path = _news_feed(tmp_path, [_player(None, news=_news(5))])
        assert load_player_feed(8, path, now=NOW)[5]['news'] is True

    def test_marked_file_uses_news_sub(self, tmp_path):
        path = _news_feed(tmp_path, [_player(1, news=_news(1))],
                          composition='player-outlook-news-v2')
        rec = load_player_feed(8, path, now=NOW)[1]
        assert 'sub_unmarked' not in rec
        assert rec['p_sub_appearance'] == pytest.approx(0.25)

    @pytest.mark.parametrize('comp', ['player-outlook-news-v9',
                                      ['player-outlook-news-v2'], {}, 7])
    def test_unknown_composition_treated_as_unmarked(self, tmp_path, comp):
        path = _news_feed(tmp_path, [_player(1, news=_news(1))],
                          composition=comp)
        rec = load_player_feed(8, path, now=NOW)[1]
        assert rec['news'] is True and rec['sub_unmarked'] is True

    def test_first_news_listing_wins(self, tmp_path):
        """A DGW's second listing must not override the next fixture."""
        path = _news_feed(tmp_path, [_player(1, news=_news(1, p_start=0.3)),
                                     _player(1, news=_news(1, p_start=0.6))])
        assert load_player_feed(8, path, now=NOW)[1]['p_start'] == \
            pytest.approx(0.3)


class TestNewsAvailability:
    """News-aware inputs already include FPL availability: Ron's own
    factor is not applied again, except to a plain cameo term."""

    def _xp(self, model, fed, avail):
        p, eff, fc = _setup(model)
        p['_avail'] = avail
        model._feed = {p['id']: fed}
        try:
            return model._component_xp(p, eff, fc)
        finally:
            model._feed = {}

    def _fed(self, **kw):
        rec = {'p_start': 0.4, 'p60_if_start': 0.9, 'p_sub_appearance': 0.3,
               'xg_if_start': 0.3, 'xa_if_start': 0.1, 'category': 'OK'}
        rec.update(kw)
        return rec

    def test_plain_record_still_takes_ron_availability(self, model):
        fed = self._fed(news=False)
        assert self._xp(model, fed, 0.5) == pytest.approx(
            0.5 * self._xp(model, fed, 1.0))

    def test_marked_news_record_ignores_ron_availability(self, model):
        fed = self._fed(news=True)
        assert self._xp(model, fed, 0.25) == pytest.approx(
            self._xp(model, fed, 1.0))

    def test_unmarked_news_cameo_rebuilt_with_ron_availability(self, model):
        # rate = 0.3 / (1 - 0.4) = 0.5; cameo = (avail - p_start) x rate
        start_only = self._fed(news=True, p_sub_appearance=0.0,
                               sub_unmarked=True)
        with_cameo = self._fed(news=True, sub_unmarked=True)
        gap = (self._xp(model, with_cameo, 0.9)
               - self._xp(model, start_only, 0.9))
        assert gap == pytest.approx((0.9 - 0.4) * 0.5 * 1.2)

    def test_unmarked_unflagged_cameo_is_news_value(self, model):
        unmarked = self._fed(news=True, sub_unmarked=True)
        marked = self._fed(news=True)
        assert self._xp(model, unmarked, 1.0) == pytest.approx(
            self._xp(model, marked, 1.0))

    def test_unmarked_cameo_zero_when_ron_rules_out(self, model):
        start_only = self._fed(news=True, p_sub_appearance=0.0,
                               sub_unmarked=True)
        with_cameo = self._fed(news=True, sub_unmarked=True)
        assert self._xp(model, with_cameo, 0.0) == pytest.approx(
            self._xp(model, start_only, 0.0))

    def test_unmarked_certain_starter_has_no_cameo(self, model):
        fed = self._fed(news=True, p_start=1.0, p_sub_appearance=0.0,
                        sub_unmarked=True)
        assert self._xp(model, fed, 1.0) > 0

    def test_price_fit_excludes_ruled_out_players(self, model):
        def mk(i, cost, xp, avail):
            return ({'element_type': 3, 'now_cost': cost, '_avail': avail}, xp)
        base = [mk(i, 50 + 5 * i, 1.0 + 0.4 * i, 1.0) for i in range(12)]
        out = [mk(i, 120, 0.04, 0.0) for i in range(5)]
        assert model._fit_price_curves(base + out)[3] == \
            model._fit_price_curves(base)[3]
        doubtful = [mk(i, 120, 0.3, 0.5) for i in range(5)]
        assert model._fit_price_curves(base + doubtful)[3] != \
            model._fit_price_curves(base)[3]

    def test_ron_flag_disagreeing_uses_plain_values(self, model):
        """Ron re-collects FPL first, so a category mismatch means plbet's
        news predates Ron's flags: plain values, Ron's availability."""
        p, eff, fc = _setup(model)
        plain = self._fed(news=False, p_start=0.9, category=None)
        news = self._fed(news=True, p_start=0.4, category='OK', plain=plain)
        p.update(status='i', chance_of_playing_next_round=0, _avail=0.0)
        model._feed = {p['id']: news}
        try:
            assert model._component_xp(p, eff, fc) == 0.0
            p.update(status='d', chance_of_playing_next_round=50, _avail=0.5)
            via_news = model._component_xp(p, eff, fc)
            model._feed = {p['id']: plain}
            assert via_news == pytest.approx(model._component_xp(p, eff, fc))
        finally:
            model._feed = {}

    def test_disagreement_without_plain_uses_ron_inputs(self, model):
        p, eff, fc = _setup(model)
        p.update(status='d', chance_of_playing_next_round=75, _avail=0.75)
        base = model._component_xp(p, eff, fc)
        model._feed = {p['id']: self._fed(news=True, category='OK', plain=None)}
        try:
            assert model._component_xp(p, eff, fc) == pytest.approx(base)
        finally:
            model._feed = {}

    def test_agreeing_flag_keeps_news(self, model):
        p, eff, fc = _setup(model)
        p.update(status='d', chance_of_playing_next_round=75, _avail=0.75)
        news = self._fed(news=True, category='D75',
                         plain=self._fed(news=False, p_start=0.9))
        model._feed = {p['id']: news}
        try:
            got = model._component_xp(p, eff, fc)
        finally:
            model._feed = {}
        p['_avail'] = 1.0
        model._feed = {p['id']: news}
        try:
            assert got == pytest.approx(model._component_xp(p, eff, fc))
        finally:
            model._feed = {}


@pytest.mark.parametrize('status, chance, cat', [
    ('a', None, 'OK'), ('a', 100, 'OK'), ('d', 75, 'D75'), ('d', 50, 'D50'),
    ('i', 25, 'D25'), ('i', 0, 'OUT'), ('i', None, 'OUT'), ('s', 100, 'OUT'),
    ('n', None, 'OUT'), ('u', None, 'OUT'), ('a', 0, 'OUT'), ('d', None, 'OK')])
def test_availability_category_matches_plbet_rule(status, chance, cat):
    assert availability_category(status, chance) == cat


# --- 'nofeed' diagnostic member (ron_clanker-p9lg) ------------------------

class TestNofeedMember:
    """The component prior with plbet's match-model export switched off,
    on the real DB with the breakdown store spied out."""

    @staticmethod
    def _fake_export(model, gw):
        # one fixture of the GW with an extreme market view, so a pass
        # that reads the export visibly differs from one that does not
        f = model.db.execute_query(
            "SELECT team_h, team_a FROM fixtures WHERE event = ? LIMIT 1",
            (gw,))[0]
        rec = {'eg_home': 4.0, 'eg_away': 0.1, 'mkt_method': 'pinnacle:1x2',
               'mkt_eg_home': 4.0, 'mkt_eg_away': 0.1}
        return f, {(f['team_h'], f['team_a']): rec}

    def test_export_ignored_and_nothing_stored(self, model, monkeypatch):
        calls = []
        monkeypatch.setattr(model, '_store_breakdowns',
                            lambda gw, bd: calls.append(gw))
        gw = model.db.execute_query(
            "SELECT MAX(event) AS gw FROM fixtures")[0]['gw']
        f, export = self._fake_export(model, gw)
        monkeypatch.setattr(model, '_load_plbet_fixtures', lambda t: {})
        bare = model.predict_gameweek(gw)
        monkeypatch.setattr(model, '_load_plbet_fixtures', lambda t: export)
        fed = model.predict_gameweek(gw)
        calls.clear()
        nofeed = model.predict_gameweek(gw, fixture_feed=False)
        assert calls == []              # the diagnostic never calibrates
        assert nofeed == bare
        team_of = {r['id']: r['team_id'] for r in model.db.execute_query(
            "SELECT id, team_id FROM players")}
        home = [p for p in fed if team_of.get(p) == f['team_h']]
        assert any(fed[p] != nofeed[p] for p in home)
        # and the next default pass reads the export again
        assert model.predict_gameweek(gw) == fed

    def test_member_fails_open(self, monkeypatch):
        eng = DecisionSynthesisEngine.__new__(DecisionSynthesisEngine)

        class Boom:
            def predict_gameweek(self, *a, **k):
                raise RuntimeError('database is locked')
        eng._component_prior = Boom()
        assert eng._nofeed_member(8) is None

    def test_member_switches_the_export_off(self):
        seen = []

        class Spy:
            def predict_gameweek(self, gw, **kw):
                seen.append(kw)
                return {1: 2.0}

        class NoNews:
            def adjust_predictions(self, preds, gw, apply_fpl_status):
                return preds
        eng = DecisionSynthesisEngine.__new__(DecisionSynthesisEngine)
        eng._component_prior, eng.news_adjuster = Spy(), NoNews()
        eng._apply_dgw_multiplier = lambda preds, gw: preds
        assert eng._nofeed_member(8) == {1: 2.0}
        assert seen == [{'fixture_feed': False}]

    @pytest.mark.parametrize('step', ['news', 'dgw'])
    def test_any_failing_step_drops_the_member(self, step):
        # a partial result would be scored as the ablation, and an
        # exception would stop the deployed pass
        class Prior:
            def predict_gameweek(self, gw, **kw):
                return {1: 2.0}

        class News:
            def adjust_predictions(self, preds, gw, apply_fpl_status):
                if step == 'news':
                    raise RuntimeError('database is locked')
                return preds

        def dgw(preds, gw):
            if step == 'dgw':
                raise RuntimeError('database is locked')
            return preds
        eng = DecisionSynthesisEngine.__new__(DecisionSynthesisEngine)
        eng._component_prior, eng.news_adjuster = Prior(), News()
        eng._apply_dgw_multiplier = dgw
        assert eng._nofeed_member(8) is None

    def test_never_a_blend_challenger(self):
        assert 'nofeed' not in DecisionSynthesisEngine.CHALLENGERS


# --- plbet's Bzzoiro fallback feed (Understat outage, Nov 2026) ---------

import ml.prediction.player_feed as player_feed_mod


def _fx(fid, home, away, home_players=(), away_players=(),
        home_status='ok', away_status='ok', gw=12):
    return {'gameweek': gw, 'fpl_fixture_id': fid, 'sides': {
        'home': {'team': home, 'status': home_status,
                 'players': list(home_players)},
        'away': {'team': away, 'status': away_status,
                 'players': list(away_players)}}}


def _write(path, fixtures, generated=NOW, version=1, fallback=True,
           news=None):
    body = {'schema_version': version, 'generated_at': generated.isoformat(),
            'fixtures': fixtures}
    if fallback is True:
        body['fallback'] = {'feed': 'bzz-fallback-v1', 'source': 'bzzoiro'}
    elif fallback is not None:
        body['fallback'] = fallback
    if news is not None:
        body['news'] = news
    path.write_text(json.dumps(body))
    return path


@pytest.fixture
def feeds(tmp_path):
    """main feed: fixture 1 Ars (ok, player 1) v Che (refused);
    fixture 2 Liv v Eve, both refused. The fallback has every side ok
    with its own values (xg 0.7) and player ids 1-6."""
    main = _write(tmp_path / 'main.json', [
        _fx(1, 'Arsenal', 'Chelsea', [_player(1)], [], away_status='refused'),
        _fx(2, 'Liverpool', 'Everton', home_status='refused',
            away_status='refused')], fallback=None)

    def fb(**kw):
        fixtures = kw.pop('fixtures', None) or [
            _fx(1, 'Arsenal', 'Chelsea', [_player(1, xg_if_start=0.7),
                                         _player(5, xg_if_start=0.7)],
                [_player(2, xg_if_start=0.7)]),
            _fx(2, 'Liverpool', 'Everton', [_player(3, xg_if_start=0.7)],
                [_player(4, xg_if_start=0.7)])]
        return _write(tmp_path / 'fb.json', fixtures, **kw)
    return main, fb


class TestFallbackFeed:
    def test_refused_sides_come_from_the_fallback(self, feeds):
        main, fb = feeds
        feed = load_player_feed(12, main, now=NOW, fallback_path=fb())
        assert set(feed) == {1, 2, 3, 4}
        assert feed[2]['xg_if_start'] == pytest.approx(0.7)

    def test_main_ok_side_is_never_replaced(self, feeds):
        # Arsenal is ok in main: its values stand and the fallback's
        # extra Arsenal player (5) is not added
        main, fb = feeds
        feed = load_player_feed(12, main, now=NOW, fallback_path=fb())
        assert feed[1]['xg_if_start'] == pytest.approx(0.4)
        assert 5 not in feed

    def test_side_refused_in_both_stays_out(self, feeds):
        main, fb = feeds
        path = fb(fixtures=[
            _fx(1, 'Arsenal', 'Chelsea', [], [_player(2)]),
            _fx(2, 'Liverpool', 'Everton', [_player(3)], [_player(4)],
                away_status='refused')])
        assert set(load_player_feed(12, main, now=NOW,
                                    fallback_path=path)) == {1, 2, 3}

    @pytest.mark.parametrize('fixture', [
        _fx(9, 'Liverpool', 'Everton', [_player(3)], [_player(4)]),   # id
        _fx(2, 'Everton', 'Liverpool', [_player(3)], [_player(4)]),   # teams
        _fx(2, 'Liverpool', 'Everton', [_player(3)], [_player(4)], gw=13)])
    def test_side_must_match_fixture_venue_and_team(self, feeds, fixture):
        main, fb = feeds
        path = fb(fixtures=[fixture])
        assert set(load_player_feed(12, main, now=NOW,
                                    fallback_path=path)) == {1}

    @pytest.mark.parametrize('kw', [
        {'generated': NOW - timedelta(hours=30)},
        {'version': 2},
        {'fallback': None},
        {'fallback': {'feed': 'something-else'}},
        {'fallback': 'bzz-fallback-v1'}])
    def test_unusable_fallback_keeps_the_main_records(self, feeds, kw):
        main, fb = feeds
        assert set(load_player_feed(12, main, now=NOW,
                                    fallback_path=fb(**kw))) == {1}

    def test_missing_or_garbage_fallback_keeps_the_main_records(
            self, feeds, tmp_path):
        main, _ = feeds
        bad = tmp_path / 'bad.json'
        bad.write_text('{not json')
        for path in (tmp_path / 'nope.json', bad):
            assert set(load_player_feed(12, main, now=NOW,
                                        fallback_path=path)) == {1}

    def test_malformed_fallback_fixture_keeps_the_main_records(self, feeds):
        main, fb = feeds
        path = fb(fixtures=[{'gameweek': 12, 'fpl_fixture_id': 2,
                             'sides': ['not', 'a', 'dict']}])
        assert set(load_player_feed(12, main, now=NOW,
                                    fallback_path=path)) == {1}

    def test_unusable_main_file_is_not_rescued(self, feeds, tmp_path):
        # the fallback only fills sides a working main feed refused
        _, fb = feeds
        stale = _write(tmp_path / 'stale.json', [
            _fx(1, 'Arsenal', 'Chelsea', [], [], 'refused', 'refused')],
            generated=NOW - timedelta(hours=30), fallback=None)
        for main in (stale, tmp_path / 'nope.json'):
            assert load_player_feed(12, main, now=NOW,
                                    fallback_path=fb()) == {}

    def test_fallback_news_uses_its_own_news_block(self, feeds, tmp_path):
        on = {'model': 'xi-start-v2', 'status': 'on', 'reason': None,
              'composition': 'player-outlook-news-v2',
              'fpl_fetched_at': (NOW - timedelta(hours=1)).isoformat()}
        main = _write(tmp_path / 'main_news.json', [
            _fx(2, 'Liverpool', 'Everton', home_status='refused',
                away_status='refused')], fallback=None, news=on)
        fx = _fx(2, 'Liverpool', 'Everton', [_player(3, news=_news(3))],
                 [_player(4, news=_news(4))])
        for side in fx['sides'].values():
            side['news'] = {'status': 'on'}
        _, fb = feeds
        # fallback news switched off (news_stale) though main's is on
        off = dict(on, status='off', reason='news_stale')
        feed = load_player_feed(12, main, now=NOW,
                                fallback_path=fb(fixtures=[fx], news=off))
        assert feed[3]['news'] is False
        assert feed[3]['p_start'] == pytest.approx(0.9)
        # and on when the fallback's own block is on
        feed = load_player_feed(12, main, now=NOW,
                                fallback_path=fb(fixtures=[fx], news=on))
        assert feed[3]['news'] is True
        assert feed[3]['p_start'] == pytest.approx(0.3)
        assert 'sub_unmarked' not in feed[3]

    def test_live_paths_default_to_the_fallback(self, feeds, monkeypatch):
        main, fb = feeds
        monkeypatch.setattr(player_feed_mod, 'PLAYER_FEED', main)
        monkeypatch.setattr(player_feed_mod, 'FALLBACK_FEED', fb())
        # the engine's default call resolves to the live main path;
        # pass the patched one the same way
        assert set(player_feed_mod.load_player_feed(
            12, player_feed_mod.PLAYER_FEED, now=NOW)) == {1, 2, 3, 4}

    def test_other_paths_never_read_the_live_fallback(self, feeds,
                                                      monkeypatch):
        main, fb = feeds
        monkeypatch.setattr(player_feed_mod, 'FALLBACK_FEED', fb())
        assert set(load_player_feed(12, main, now=NOW)) == {1}
        assert set(load_player_feed(12, main, now=NOW,
                                    fallback_path=None)) == {1}

    def test_player_in_both_feeds_keeps_the_main_record(self, feeds):
        # player 1 is listed by main's ok Arsenal side and, after a
        # transfer, by the fallback's Chelsea side: main's record wins
        main, fb = feeds
        path = fb(fixtures=[_fx(1, 'Arsenal', 'Chelsea', [],
                                [_player(1, xg_if_start=0.7),
                                 _player(2, xg_if_start=0.7)])])
        feed = load_player_feed(12, main, now=NOW, fallback_path=path)
        assert set(feed) == {1, 2}
        assert feed[1]['xg_if_start'] == pytest.approx(0.4)

    @pytest.mark.parametrize('bad', [
        {'players': None}, {'players': ['not a dict']},
        {'players': [_player(2), 7]}])
    def test_malformed_matched_fallback_side_keeps_main_records(
            self, feeds, bad):
        # the Chelsea side matches and is 'ok' but its players are bad
        main, fb = feeds
        fx = _fx(1, 'Arsenal', 'Chelsea', [], [])
        fx['sides']['away'].update(bad)
        path = fb(fixtures=[fx])
        assert set(load_player_feed(12, main, now=NOW,
                                    fallback_path=path)) == {1}

    @pytest.mark.parametrize('el', ['1', 1.2, True])
    def test_non_int_fallback_element_cannot_overwrite_main(self, feeds, el):
        main, fb = feeds
        path = fb(fixtures=[_fx(1, 'Arsenal', 'Chelsea', [],
                                [_player(el, xg_if_start=0.7)])])
        feed = load_player_feed(12, main, now=NOW, fallback_path=path)
        assert set(feed) == {1}
        assert feed[1]['xg_if_start'] == pytest.approx(0.4)

    def test_fallback_news_cannot_beat_a_main_record(self, feeds, tmp_path):
        on = {'model': 'xi-start-v2', 'status': 'on', 'reason': None,
              'composition': 'player-outlook-news-v2',
              'fpl_fetched_at': (NOW - timedelta(hours=1)).isoformat()}
        main, fb = feeds
        fx = _fx(1, 'Arsenal', 'Chelsea', [],
                 [_player(1, news=_news(1)),                 # same player
                  _player(9, news=_news(1, fpl_element=1))])  # relinks to 1
        fx['sides']['away']['news'] = {'status': 'on'}
        feed = load_player_feed(12, main, now=NOW,
                                fallback_path=fb(fixtures=[fx], news=on))
        assert feed[1]['news'] is False                 # main's plain record
        assert feed[1]['xg_if_start'] == pytest.approx(0.4)

    def test_duplicate_news_target_drops_the_stale_plain_link(
            self, feeds, tmp_path):
        on = {'model': 'xi-start-v2', 'status': 'on', 'reason': None,
              'composition': 'player-outlook-news-v2',
              'fpl_fetched_at': (NOW - timedelta(hours=1)).isoformat()}
        main, fb = feeds
        fx = _fx(1, 'Arsenal', 'Chelsea', [],
                 [_player(2, news=_news(2)),
                  _player(9, news=_news(2, p_start=0.6))])   # 9 -> 2 again
        fx['sides']['away']['news'] = {'status': 'on'}
        feed = load_player_feed(12, main, now=NOW,
                                fallback_path=fb(fixtures=[fx], news=on))
        assert set(feed) == {1, 2}
        assert feed[2]['p_start'] == pytest.approx(0.3)     # first listing

    @pytest.mark.parametrize('el', [True, 1.0])
    def test_bad_plain_link_cannot_unlink_a_valid_player(self, tmp_path, el):
        # main feed: player 1, then a row whose plain link is True/1.0
        # and whose news link is 9; neither may pop player 1
        path = _news_feed(tmp_path, [_player(1), _player(el, news=_news(9))])
        assert set(load_player_feed(8, path, now=NOW)) == {1, 9}

    def test_bool_fallback_fixture_id_does_not_match(self, feeds):
        main, fb = feeds
        path = fb(fixtures=[_fx(True, 'Arsenal', 'Chelsea', [],
                                [_player(2)])])
        assert set(load_player_feed(12, main, now=NOW,
                                    fallback_path=path)) == {1}

    def test_side_listed_ok_and_refused_is_not_filled(self, tmp_path, feeds):
        # main lists Arsenal-Chelsea twice: away 'ok' once, refused once
        _, fb = feeds
        main = _write(tmp_path / 'dup.json', [
            _fx(1, 'Arsenal', 'Chelsea', [_player(1)], [_player(7)]),
            _fx(1, 'Arsenal', 'Chelsea', [], [], away_status='refused')],
            fallback=None)
        assert set(load_player_feed(12, main, now=NOW,
                                    fallback_path=fb())) == {1, 7}

    @pytest.mark.parametrize('main_team,fb_team', [
        (None, None), (True, 1), ('', ''), ('Chelsea', None)])
    def test_team_names_must_be_real_strings(self, tmp_path, feeds,
                                             main_team, fb_team):
        _, fb = feeds
        mfx = _fx(1, 'Arsenal', main_team, [_player(1)], [],
                  away_status='refused')
        main = _write(tmp_path / 'm.json', [mfx], fallback=None)
        path = fb(fixtures=[_fx(1, 'Arsenal', fb_team, [], [_player(2)])])
        assert set(load_player_feed(12, main, now=NOW,
                                    fallback_path=path)) == {1}

    def test_duplicated_fallback_side_is_dropped(self, feeds):
        main, fb = feeds
        path = fb(fixtures=[
            _fx(1, 'Arsenal', 'Chelsea', [], [_player(2)]),
            _fx(1, 'Arsenal', 'Chelsea', [], [_player(8)]),     # stale copy
            _fx(2, 'Liverpool', 'Everton', [_player(3)], [_player(4)])])
        assert set(load_player_feed(12, main, now=NOW,
                                    fallback_path=path)) == {1, 3, 4}
