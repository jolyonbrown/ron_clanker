"""The PyTorch members stay out of the 'ml' shadow member by default.

Installing torch must not silently change what the ML member predicts:
the stored neural/transformer models predate the 2026-27 feature set
and have never been scored live.
"""

from ml.prediction.model import PlayerPerformancePredictor


def test_torch_members_off_by_default(tmp_path):
    predictor = PlayerPerformancePredictor(model_dir=tmp_path)
    assert predictor.use_neural is False
    assert predictor.neural_ensemble is None
    assert predictor.use_transformer is False
    assert predictor.transformer_predictor is None
