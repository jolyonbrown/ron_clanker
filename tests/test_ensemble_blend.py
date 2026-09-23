"""Champion-challenger blend between the component prior and the ML
ensemble (ron_clanker-ptwr parts 2-3): the ML member earns weight only
through scored out-of-sample GWs, capped so the component keeps a voice.
"""

import pytest

from agents.synthesis.engine import DecisionSynthesisEngine


class _FakeDB:
    def __init__(self, scores=None, raise_on_query=False):
        self.scores = scores or []
        self.raise_on_query = raise_on_query

    def execute_query(self, query, params=()):
        if self.raise_on_query:
            raise RuntimeError("no such table: model_scores")
        return [{'gameweek': g, 'model': m, 'mse': mse}
                for g, m, mse in sorted(self.scores, reverse=True)]


def _weight(scores=None, **kw):
    eng = DecisionSynthesisEngine.__new__(DecisionSynthesisEngine)
    eng.db = _FakeDB(scores, **kw)
    return eng._ml_blend_weight()


def test_no_scores_table_means_component_only():
    assert _weight(raise_on_query=True) == 0.0


def test_one_scored_gw_is_not_enough():
    assert _weight([(6, 'component', 9.0), (6, 'ml', 4.0)]) == 0.0


def test_component_only_history_gives_ml_nothing():
    # GW1-5 are seeded component-only — no head-to-head evidence
    scores = [(g, 'component', 9.0) for g in range(1, 6)]
    assert _weight(scores) == 0.0


def test_equal_error_splits_evenly():
    scores = [(g, m, 8.0) for g in (6, 7) for m in ('component', 'ml')]
    assert _weight(scores) == pytest.approx(0.5)


def test_inverse_mse_weighting():
    scores = [(g, 'component', 9.0) for g in (6, 7)] + \
             [(g, 'ml', 6.0) for g in (6, 7)]
    # (1/6) / (1/6 + 1/9) = 0.6
    assert _weight(scores) == pytest.approx(0.6)


def test_weight_is_capped():
    scores = [(g, 'component', 20.0) for g in (6, 7)] + \
             [(g, 'ml', 1.0) for g in (6, 7)]
    assert _weight(scores) == DecisionSynthesisEngine.ML_WEIGHT_CAP


def test_only_recent_window_counts():
    # ML was terrible long ago, good recently: the window forgets GW6
    scores = [(6, 'component', 8.0), (6, 'ml', 80.0)] + \
             [(g, m, 8.0) for g in (7, 8, 9) for m in ('component', 'ml')]
    assert _weight(scores) == pytest.approx(0.5)
