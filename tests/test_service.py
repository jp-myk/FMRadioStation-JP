"""StreamingASRService の非同期結合検証（VAD/backend をフェイク注入）。"""
import asyncio
import time

import numpy as np

from fm_radio_station.asr_core.asr.backend import ASRBackend
from fm_radio_station.asr_core.config import ASRConfig
from fm_radio_station.asr_core.service import StreamingASRService


class FakeVad:
    """振幅で speech/silence を決める決定的 VAD。"""
    def probability(self, frame: np.ndarray) -> float:
        return 1.0 if np.abs(frame).mean() > 100 else 0.0


class FakeBackend(ASRBackend):
    def __init__(self):
        self.calls = 0

    def transcribe(self, samples, sample_rate):
        self.calls += 1
        return f"text{self.calls}"


def _pcm(value, n):
    return np.full(n, value, dtype=np.int16).tobytes()


def test_push_audio_is_non_blocking():
    async def run():
        svc = StreamingASRService(ASRConfig(), vad=FakeVad(), backend=FakeBackend())
        await svc.start()
        t0 = time.perf_counter()
        await svc.push_audio(_pcm(0, 16000))
        elapsed = time.perf_counter() - t0
        await svc.aclose()
        return elapsed

    assert asyncio.run(run()) < 0.05  # キューに置くだけなので即返る


def test_speech_segment_produces_final_result():
    async def run():
        cfg = ASRConfig(context_sec=0.0)
        backend = FakeBackend()
        svc = StreamingASRService(cfg, vad=FakeVad(), backend=backend)
        await svc.start()

        # 発話 1秒（高振幅）→ 無音 1秒（終端トリガ）
        await svc.push_audio(_pcm(8000, 16000))
        await svc.push_audio(_pcm(0, 16000))

        # consumer / executor が回るのを待って結果を回収
        results = []
        for _ in range(50):
            results = await svc.get_results()
            if results:
                break
            await asyncio.sleep(0.02)
        await svc.aclose()
        return results

    results = asyncio.run(run())
    assert len(results) == 1
    r = results[0]
    assert r.is_final is True
    assert r.text == "text1"
    assert r.t_end > r.t_start


def test_no_speech_produces_no_result():
    async def run():
        svc = StreamingASRService(ASRConfig(), vad=FakeVad(), backend=FakeBackend())
        await svc.start()
        await svc.push_audio(_pcm(0, 16000))
        await svc.push_audio(_pcm(0, 16000))
        await asyncio.sleep(0.1)
        await svc.aclose()
        return await svc.get_results()

    assert asyncio.run(run()) == []


def test_energetic_audio_falls_back_to_fixed_segment_when_vad_misses_speech():
    class NoSpeechVad:
        def probability(self, frame: np.ndarray) -> float:
            return 0.0

    async def run():
        cfg = ASRConfig(
            live_fallback_segment_sec=1.0,
            live_fallback_min_rms=300.0,
        )
        backend = FakeBackend()
        svc = StreamingASRService(cfg, vad=NoSpeechVad(), backend=backend)
        await svc.start()

        # silero-vad が broadcast 音声を speech と判定できない場合でも、
        # 十分な音量があるライブ音声は固定長フォールバックで ASR に流す。
        await svc.push_audio(_pcm(5000, 16384))

        results = []
        for _ in range(50):
            results = await svc.get_results()
            if results:
                break
            await asyncio.sleep(0.02)
        await svc.aclose()
        return results

    results = asyncio.run(run())
    assert len(results) == 1
    assert results[0].segment_id == 0
    assert results[0].text == "text1"
    assert results[0].t_end > results[0].t_start


def test_long_speech_is_not_also_sent_as_fallback_segments():
    """発話が固定長フォールバックより長く続いても、同じ音声を二重に認識しない。"""
    async def run():
        cfg = ASRConfig(
            context_sec=0.0,
            max_segment_sec=6.0,
            live_fallback_segment_sec=1.0,
            live_fallback_min_rms=300.0,
        )
        async with StreamingASRService(cfg, vad=FakeVad(), backend=FakeBackend()) as svc:
            await svc.push_audio(_pcm(8000, 16000 * 4))
            await svc.push_audio(_pcm(0, 16000))
        return await svc.get_results()

    results = asyncio.run(run())
    assert len(results) == 1
    assert results[0].t_start == 0.0
    assert results[0].t_end > 4.0


def test_backend_is_preloaded_and_closed():
    class RecordingBackend(FakeBackend):
        def __init__(self):
            super().__init__()
            self.events = []

        def start(self):
            self.events.append("start")
            raise RuntimeError("事前読み込みの失敗ではサービスを止めない")

        def transcribe(self, samples, sample_rate):
            self.events.append("transcribe")
            return "x"

        def close(self):
            self.events.append("close")

    async def run():
        backend = RecordingBackend()
        cfg = ASRConfig(context_sec=0.0)
        async with StreamingASRService(cfg, vad=FakeVad(), backend=backend) as svc:
            await svc.push_audio(_pcm(8000, 16000))
        return backend.events

    # 終端で flush された区間を認識し終えてから閉じる
    assert asyncio.run(run()) == ["start", "transcribe", "close"]
