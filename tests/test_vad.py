"""SileroVad が ONNX モデルへ渡す入力の検証（実モデル不要・セッションをフェイクに差し替え）。

silero-vad は直前 64 sample の文脈を付けた 576 sample を要求する。512 sample だけでも
エラーにならず確率がほぼ 0 になるため、入力の形と中身をここで固定する。
"""
import numpy as np
import pytest

from fm_radio_station.asr_core import vad as vad_module
from fm_radio_station.asr_core.config import ASRConfig


class _FakeSession:
    """渡された入力を記録し、呼び出しごとに state を 1 進める。"""

    def __init__(self, *args, **kwargs):
        self.inputs = []
        self.states = []

    def run(self, _outputs, feed):
        self.inputs.append(feed["input"].copy())
        self.states.append(float(feed["state"][0, 0, 0]))
        return np.array([[0.5]], dtype=np.float32), feed["state"] + 1


@pytest.fixture
def vad(monkeypatch):
    monkeypatch.setattr(vad_module.ort, "InferenceSession", _FakeSession)
    return vad_module.SileroVad(ASRConfig())


def _frame(first, n=512):
    return np.arange(first, first + n, dtype=np.int16)


def test_each_frame_is_preceded_by_the_last_64_samples(vad):
    assert vad.probability(_frame(1000)) == 0.5
    vad.probability(_frame(1512))
    first, second = vad._session.inputs
    assert first.shape == second.shape == (1, 576)
    assert first.dtype == np.float32
    assert not first[0, :64].any()  # 先頭フレームの文脈は無音
    # 連続した音声なら、文脈とフレームもつながる
    np.testing.assert_allclose(second[0] * 32768, np.arange(1448, 2024))


def test_reset_clears_context_and_state(vad):
    vad.probability(_frame(1000))
    vad.reset()
    vad.probability(_frame(1512))
    assert not vad._session.inputs[1][0, :64].any()
    assert vad._session.states == [0.0, 0.0]


def test_short_frame_is_padded_and_long_frame_is_cut(vad):
    vad.probability(_frame(1, n=100))
    vad.probability(_frame(1, n=600))
    short, long = (x[0] for x in vad._session.inputs)
    assert short.shape == long.shape == (576,)
    assert short[64:164].all() and not short[164:].any()
    np.testing.assert_allclose(long[64:] * 32768, np.arange(1, 513))
