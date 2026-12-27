"""話者推定付きモデルでの録音の字幕生成（WAV → WebVTT）の検証。"""
import wave

import pytest

from fm_radio_station.asr_core import file_transcribe
from fm_radio_station.asr_core.asr.audio_cpp import (
    CHUNK_SEC,
    LOOKAHEAD_SEC,
    AudioCppError,
)
from tests.test_continuous_service import cfg, serve  # noqa: F401 - fixture


@pytest.fixture
def wav(tmp_path):
    path = tmp_path / "in.wav"
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(bytes(32000 * 10))  # 10 秒 = 3 回分と端数
    return str(path)


def _model(texts, received):
    """本物と同じく、必要な分が届くたびに 1 回分の結果を返す（空なら何も返さない）。"""

    def script(_n, _handler, headers, read_chunk, event):
        headers()
        got = index = 0
        while data := read_chunk():
            got += len(data)
            while got >= ((index + 1) * CHUNK_SEC + LOOKAHEAD_SEC) * 32000 - 1:
                if texts[index]:
                    event({"type": "transcript.text.delta", "delta": texts[index]})
                index += 1
        received.append(got)
        for text in texts[index:]:
            event({"type": "transcript.text.delta", "delta": text})
        event({"type": "transcript.text.done"})
        event(b"[DONE]")

    return script


def _run(serve, cfg, wav, tmp_path, script):  # noqa: F811
    out = tmp_path / "out.vtt"
    file_transcribe.transcribe_wav_to_vtt(wav, str(out), cfg(serve(script).url))
    lines = out.read_text(encoding="utf-8").split("\n")
    return [(lines[i], lines[i + 1]) for i in range(len(lines)) if "-->" in lines[i]]


@pytest.fixture(autouse=True)
def _no_warm_up(monkeypatch):
    from fm_radio_station.asr_core.asr.audio_cpp import AudioCppModel

    monkeypatch.setattr(AudioCppModel, "start", lambda self: None)
    monkeypatch.setattr(AudioCppModel, "close", lambda self: None)


def test_cues_have_speakers_and_times(serve, cfg, wav, tmp_path):  # noqa: F811
    received = []
    script = _model(["Speaker 0: おはよう。", "Speaker 1: はい。", "Speaker 0: では。", "また。"], received)
    cues = _run(serve, cfg, wav, tmp_path, script)
    assert [text for _, text in cues] == [
        "話者0：おはよう。", "話者1：はい。", "話者0：では。", "話者0：また。"
    ]
    assert cues[0][0].startswith("00:00:00.000 --> 00:00:02.933")
    assert cues[-1][0].endswith("00:00:10.000")
    assert received == [320000]  # 端数も含めて全部送っている


def test_silent_part_does_not_shift_later_cues(serve, cfg, wav, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(file_transcribe, "_EMPTY_CHUNK_SEC", 0.3)
    cues = _run(serve, cfg, wav, tmp_path, _model(["Speaker 0: あ。", "", "い。", ""], []))
    assert [time[:12] for time, _ in cues] == ["00:00:00.000", "00:00:05.867"]


def test_failure_leaves_no_file(serve, cfg, wav, tmp_path):  # noqa: F811
    def script(_n, _handler, headers, read_chunk, event):
        headers()
        read_chunk()
        event({"type": "error", "error": {"message": "out of memory"}})

    with pytest.raises(AudioCppError, match="out of memory"):
        _run(serve, cfg, wav, tmp_path, script)
    assert not (tmp_path / "out.vtt").exists()
