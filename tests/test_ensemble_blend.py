"""Champion-challenger blend between the component prior and its
challengers (ML, plbet): weights fitted by constrained stacking over the
pooled player errors of recent scored GWs (ron_clanker-ullt), each
challenger >= 0, capped together so the component keeps a voice.
"""

import itertools
import random

import pytest

from agents.synthesis.engine import DecisionSynthesisEngine

CAP = DecisionSynthesisEngine.ML_WEIGHT_CAP


class _FakeDB:
    """shadow = {gw: {model: {pid: xp}}}, actual = {gw: {pid: pts}}.
    A GW counts as scored for every model in its shadow unless `scored`
    says otherwise ({gw: models})."""

    def __init__(self, shadow=None, actual=None, scored=None,
                 raise_on_query=False, raise_on=None):
        self.shadow = shadow or {}
        self.actual = actual or {}
        self.scored = scored
        self.raise_on_query = raise_on_query
        self.raise_on = raise_on

    def execute_query(self, query, params=()):
        if self.raise_on_query:
            raise RuntimeError("no such table: model_scores")
        if self.raise_on and self.raise_on in query:
            raise RuntimeError("database is locked")
        if 'FROM model_scores' in query:
            scored = self.scored if self.scored is not None else {
                g: set(ms) for g, ms in self.shadow.items()}
            return [{'gameweek': g, 'model': m}
                    for g, ms in scored.items() for m in ms if m in params]
        if 'SELECT DISTINCT gameweek, model FROM prediction_shadow' in query:
            return [{'gameweek': g, 'model': m}
                    for g, preds in self.shadow.items()
                    for m, rows in preds.items() if rows]
        g = params[0]
        if 'FROM prediction_shadow' in query:
            return [{'player_id': pid, 'model': m, 'xp': xp}
                    for m, preds in self.shadow.get(g, {}).items()
                    for pid, xp in preds.items()]
        if 'FROM player_gameweek_history' in query:
            return [{'player_id': pid, 'pts': pts}
                    for pid, pts in self.actual.get(g, {}).items()]
        raise AssertionError(query)


def _weights(challengers=('ml', 'plbet'), **db):
    eng = DecisionSynthesisEngine.__new__(DecisionSynthesisEngine)
    eng.db = _FakeDB(**db)
    return eng._blend_weights(list(challengers))


def _gw(n=40, seed=0, **members):
    """One GW: actuals plus each member as a function of
    (actual, component, rng)."""
    rng = random.Random(seed)
    actual, preds = {}, {m: {} for m in ('component', *members)}
    for pid in range(1, n + 1):
        a = rng.choice([0, 1, 2, 2, 3, 5, 6, 8, 12])
        c = max(2.0, a + rng.gauss(0, 2.5))
        actual[pid] = a
        preds['component'][pid] = c
        for m, f in members.items():
            preds[m][pid] = f(a, c, rng)
    return preds, actual


def _season(gws, **members):
    shadow, actual = {}, {}
    for g in gws:
        shadow[g], actual[g] = _gw(seed=g, **members)
    return {'shadow': shadow, 'actual': actual}


class TestEligibility:
    def test_no_scores_table_means_component_only(self):
        assert _weights(['ml'], raise_on_query=True) == {'component': 1.0}

    def test_no_challengers(self):
        assert _weights([]) == {'component': 1.0}

    def test_one_scored_gw_is_not_enough(self):
        db = _season([6], ml=lambda a, c, r: a)
        assert _weights(['ml'], **db) == {'component': 1.0}

    def test_component_only_history_gives_nothing(self):
        # GW1-5 are seeded component-only — no head-to-head evidence
        db = _season([1, 2, 3, 4, 5])
        assert _weights(['ml'], **db) == {'component': 1.0}

    def test_unscored_gw_is_ignored_even_with_results(self):
        # a GW in progress has shadow rows and partial points but no
        # model_scores rows yet
        db = _season([6, 7, 8], ml=lambda a, c, r: a)
        db['scored'] = {6: {'component', 'ml'}}
        assert _weights(['ml'], **db) == {'component': 1.0}


class TestFit:
    def test_perfect_challenger_hits_the_cap(self):
        db = _season([6, 7], ml=lambda a, c, r: float(a))
        assert _weights(['ml'], **db) == {'component': round(1 - CAP, 3),
                                          'ml': CAP}

    def test_copy_of_component_earns_nothing(self):
        # singular fit: the challenger adds no information
        db = _season([6, 7], ml=lambda a, c, r: c)
        assert _weights(['ml'], **db) == {'component': 1.0, 'ml': 0.0}

    def test_correlated_noise_earns_little(self):
        # the ullt case: the component plus its own noise has an MSE
        # close to the component's, so inverse-MSE gave it ~0.45; it
        # adds nothing, so the fit gives it next to nothing
        db = _season([6, 7, 8],
                     ml=lambda a, c, r: max(0.0, c + r.gauss(0, 1.0)))
        assert _weights(['ml'], **db)['ml'] < 0.15

    def test_harmful_challenger_is_clipped_at_zero(self):
        # errors anti-aligned with the truth: unconstrained LS wants w < 0
        db = _season([6, 7], ml=lambda a, c, r: 2 * c - a)
        assert _weights(['ml'], **db) == {'component': 1.0, 'ml': 0.0}

    def test_single_challenger_closed_form(self):
        db = _season([6, 7], ml=lambda a, c, r:
                     c + r.gauss(0, 2) + 0.3 * (a - c))
        y, x = [], []
        for g in (6, 7):
            for pid, a in db['actual'][g].items():
                c = db['shadow'][g]['component'][pid]
                y.append(a - c)
                x.append(db['shadow'][g]['ml'][pid] - c)
        expected = sum(i * j for i, j in zip(x, y)) / sum(i * i for i in x)
        assert 0 < expected < CAP
        assert _weights(['ml'], **db)['ml'] == round(expected, 3)

    def test_weights_sum_to_one(self):
        db = _season([6, 7, 8], ml=lambda a, c, r: (a + c) / 2,
                     plbet=lambda a, c, r: c + 0.2 * (a - c))
        w = _weights(**db)
        assert set(w) == {'component', 'ml', 'plbet'}
        assert sum(w.values()) == pytest.approx(1.0, abs=1e-3)

    def test_cap_is_pinned(self):
        # policy constant: the component prior always keeps >= 0.2
        assert CAP == 0.8

    def test_rounding_cannot_breach_the_cap(self, monkeypatch):
        # feasible fit, but 0.0005 and 0.7995 round to 0.001 + 0.800
        fit = staticmethod(lambda y, X, cap: [0.0005, cap - 0.0005])
        monkeypatch.setattr(DecisionSynthesisEngine, '_stack_weights', fit)
        db = _season([6, 7, 8], ml=lambda a, c, r: float(a),
                     plbet=lambda a, c, r: float(a))
        w = _weights(**db)
        assert w['component'] == pytest.approx(1 - CAP)
        assert w['ml'] + w['plbet'] == pytest.approx(CAP)

    def test_two_perfect_challengers_share_the_cap(self):
        db = _season([6, 7, 8], ml=lambda a, c, r: float(a),
                     plbet=lambda a, c, r: float(a))
        w = _weights(**db)
        assert w['component'] == pytest.approx(1 - CAP, abs=1e-3)


def _closed_form(db, gws):
    y, x = [], []
    for g in gws:
        for pid, a in db['actual'][g].items():
            c = db['shadow'][g]['component'][pid]
            y.append(a - c)
            x.append(db['shadow'][g]['ml'][pid] - c)
    return round(sum(i * j for i, j in zip(x, y)) / sum(i * i for i in x), 3)


class TestWindow:
    def test_window_is_the_latest_three(self):
        db = _season([5, 6, 7, 8], ml=lambda a, c, r:
                     c + r.gauss(0, 2) + 0.3 * (a - c))
        got = _weights(['ml'], **db)['ml']
        assert got == _closed_form(db, (6, 7, 8))
        assert got != _closed_form(db, (7, 8))
        assert got != _closed_form(db, (5, 6, 7, 8))

    def test_joint_fit_needs_a_full_window(self):
        # GW10's position: ml scored GW6-9, plbet only GW8-9. Two shared
        # GWs is too few for a joint fit, so plbet sits out and ml keeps
        # its own three-GW window
        db = _season([6, 7, 8, 9], ml=lambda a, c, r:
                     c + r.gauss(0, 2) + 0.3 * (a - c),
                     plbet=lambda a, c, r: float(a))
        db['scored'] = {6: {'component', 'ml'}, 7: {'component', 'ml'},
                        8: {'component', 'ml', 'plbet'},
                        9: {'component', 'ml', 'plbet'}}
        w = _weights(**db)
        assert set(w) == {'component', 'ml'}
        assert w['ml'] == _closed_form(db, (7, 8, 9))

    def test_joint_fit_with_a_full_window(self):
        db = _season([7, 8, 9], ml=lambda a, c, r: (a + c) / 2,
                     plbet=lambda a, c, r: float(a))
        assert set(_weights(**db)) == {'component', 'ml', 'plbet'}

    def test_scored_gw_without_shadow_rows_does_not_count(self):
        # model_scores lists ml at GW7 but its shadow rows are gone:
        # fitting them as zeros would drag ml's weight down
        db = _season([6, 7, 8], ml=lambda a, c, r:
                     c + r.gauss(0, 2) + 0.3 * (a - c))
        expected = _closed_form(db, (6, 8))
        db['shadow'][7]['ml'] = {}
        db['scored'] = {g: {'component', 'ml'} for g in (6, 7, 8)}
        assert _weights(['ml'], **db)['ml'] == expected

    def test_fit_failure_falls_back_to_component(self):
        db = _season([6, 7], ml=lambda a, c, r: float(a))
        assert _weights(['ml'], raise_on='FROM player_gameweek_history',
                        **db) == {'component': 1.0}

    def test_only_recent_window_counts(self):
        # ML was perfect at GW5, a copy of the component since: the
        # window forgets GW5
        db = _season([6, 7, 8], ml=lambda a, c, r: c)
        db['shadow'][5], db['actual'][5] = _gw(seed=99,
                                               ml=lambda a, c, r: float(a))
        assert _weights(['ml'], **db)['ml'] == 0.0

    def test_challenger_short_of_history_sits_out(self):
        # plbet scored only at GW8: ML is fitted on its own GW6-8 window
        db = _season([6, 7, 8], ml=lambda a, c, r: (a + c) / 2,
                     plbet=lambda a, c, r: float(a))
        db['scored'] = {6: {'component', 'ml'}, 7: {'component', 'ml'},
                        8: {'component', 'ml', 'plbet'}}
        both = _weights(**db)
        assert 'plbet' not in both
        assert both == _weights(['ml'], **db)

    def test_no_shared_window_drops_the_shorter_history(self):
        db = _season([5, 6, 7, 8], ml=lambda a, c, r: (a + c) / 2,
                     plbet=lambda a, c, r: float(a))
        # ml: 5,6,7 (3 GWs); plbet: 7,8 (2); shared {7} is too short
        db['scored'] = {5: {'component', 'ml'}, 6: {'component', 'ml'},
                        7: {'component', 'ml', 'plbet'},
                        8: {'component', 'plbet'}}
        assert set(_weights(**db)) == {'component', 'ml'}

    def test_tie_drops_the_later_challenger(self):
        # window GW7-9: ml has 7,8 and plbet 8,9, so they tie on two
        db = _season([6, 7, 8, 9], ml=lambda a, c, r: (a + c) / 2,
                     plbet=lambda a, c, r: float(a))
        db['scored'] = {6: {'component', 'ml'}, 7: {'component', 'ml'},
                        8: {'component', 'ml', 'plbet'},
                        9: {'component', 'plbet'}}
        assert set(_weights(**db)) == {'component', 'ml'}

    @staticmethod
    def _outage(through):
        """ml scored GW6..through; plbet GW8-10, absent GW11-12 (the
        Understat outage), back from GW13."""
        gws = list(range(6, through + 1))
        db = _season(gws, ml=lambda a, c, r:
                     c + r.gauss(0, 2) + 0.3 * (a - c),
                     plbet=lambda a, c, r: float(a))
        db['scored'] = {g: {'component', 'ml'}
                        | ({'plbet'} if g in (8, 9, 10) or g >= 13
                           else set()) for g in gws}
        return db

    def test_returning_challenger_is_not_fitted_on_stale_gws(self):
        # GW13's deadline: plbet's only scored GWs are 8-10. Fitting on
        # them would also drag ml's window back from 10-12 to 8-10
        db = self._outage(12)
        w = _weights(**db)
        assert set(w) == {'component', 'ml'}
        assert w['ml'] == _closed_form(db, (10, 11, 12))

    def test_returning_challenger_reearns_on_fresh_gws(self):
        # back for GW13-14: two recent GWs, short of a joint window
        assert set(_weights(**self._outage(14))) == {'component', 'ml'}
        # GW13-15 scored: a full shared window of fresh GWs
        assert set(_weights(**self._outage(15))) == {'component', 'ml',
                                                     'plbet'}

    def test_lone_challenger_that_lapsed_sits_out(self):
        # only plbet is offered and its last two GWs are outside the window
        db = self._outage(12)
        assert _weights(['plbet'], **db) == {'component': 1.0}


class TestUniverse:
    def test_fringe_players_are_excluded(self):
        # a player every member rates below DECISION_XP never enters the
        # fit, however wrong the component is about him
        db = _season([6, 7], ml=lambda a, c, r: c)
        for g in (6, 7):
            db['shadow'][g]['component'][999] = 0.5
            db['shadow'][g]['ml'][999] = 1.9
            db['actual'][g][999] = 20
        assert _weights(['ml'], **db)['ml'] == 0.0

    @pytest.mark.parametrize('extra, widens', [('nofeed', False),
                                               ('newmember', True)])
    def test_diagnostic_member_does_not_widen_the_fit(self, extra, widens):
        # ml copies the component except on a fringe player only `extra`
        # rates above DECISION_XP; were he in the fit, ml's closer guess
        # would earn it weight. A real member widens the universe; the
        # 'nofeed' diagnostic must not.
        db = _season([6, 7], ml=lambda a, c, r: c)
        for g in (6, 7):
            db['shadow'][g]['component'][999] = 0.5
            db['shadow'][g]['ml'][999] = 1.9
            db['shadow'][g][extra] = {999: 9.0}
            db['actual'][g][999] = 20
        assert (_weights(['ml'], **db)['ml'] > 0) is widens

    def test_missing_prediction_and_actual_count_as_zero(self):
        # ml has no row for player 1 and he scored nothing (no history
        # row): ml's implicit 0 is right, the component's 6.0 is wrong
        shadow = {g: {'component': {1: 6.0, 2: 3.0}, 'ml': {2: 3.0}}
                  for g in (6, 7)}
        actual = {g: {} for g in (6, 7)}
        scored = {g: {'component', 'ml'} for g in (6, 7)}
        w = _weights(['ml'], shadow=shadow, actual=actual, scored=scored)
        assert w['ml'] == CAP


class TestSolver:
    @pytest.mark.parametrize('k', [1, 2, 3])
    def test_always_feasible(self, k):
        rng = random.Random(k)
        for _ in range(300):
            n = rng.randint(1, 40)
            X = [[rng.gauss(0, 1) for _ in range(k)] for _ in range(n)]
            y = [rng.gauss(0, 2) for _ in range(n)]
            got = DecisionSynthesisEngine._stack_weights(y, X, CAP)
            assert min(got) >= 0 and sum(got) <= CAP + 1e-9


    @pytest.mark.parametrize('seed', range(8))
    def test_matches_brute_force(self, seed):
        rng = random.Random(seed)
        X = [[rng.gauss(0, 1), rng.gauss(0, 1)] for _ in range(60)]
        true = [rng.uniform(-0.5, 1.0), rng.uniform(-0.5, 1.0)]
        y = [true[0] * a + true[1] * b + rng.gauss(0, 0.5) for a, b in X]

        def sse(w):
            return sum((yi - w[0] * a - w[1] * b) ** 2
                       for yi, (a, b) in zip(y, X))

        got = DecisionSynthesisEngine._stack_weights(y, X, CAP)
        assert min(got) >= 0 and sum(got) <= CAP + 1e-9
        grid = [i / 200 for i in range(int(CAP * 200) + 1)]
        brute = min(sse((a, b)) for a, b in itertools.product(grid, grid)
                    if a + b <= CAP + 1e-12)
        assert sse(got) <= brute + 1e-9
