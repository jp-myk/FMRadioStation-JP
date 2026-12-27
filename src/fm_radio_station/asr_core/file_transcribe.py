"""録音済み WAV ファイルをまとめて WebVTT 字幕へ変換するバッチヘルパ。

silero-vad の ``get_speech_timestamps`` を torch 非依存で再現した
``asr_core.vad.get_speech_timestamps`` でファイル全体の発話区間を検出し
（threshold / min_speech_duration_ms / min_silence_duration_ms / speech_pad_ms /
max_speech_duration_s は ``config/vad.yaml`` 由来）、各区間を ASR backend で認識して
WebVTT のキューとして書き出す。区間の開始・終了サンプルがそのまま再生時刻
（``audio.currentTime``）にアラインメントできる。

検出パラメータは ``asr_core.config.ASRConfig`` 経由で ``config/vad.yaml`` から読む。
ASR 実行は ``build_backend(config)`` が選択モデルの backend を生成し、1 ファイルの全区間で
同じ backend（speech.cpp の常駐ワーカー）を使い回してから閉じる。

話者推定付きモデル（``config.is_continuous``）では区間に切らず、ファイル全体を 1 本の
ストリームで認識し、``話者N：本文`` のキューにする（``_transcribe_continuous``）。
"""
import math
import os
import queue
import threading

import numpy as np
from loguru import logger

from fm_radio_station.asr_core.asr import (
    ASRBackend,
    build_backend,
    build_model,
    unavailable_reason,
)
from fm_radio_station.asr_core.asr.audio_cpp import (
    CHUNK_SEC,
    FEED_SEC,
    LOOKAHEAD_SEC,
    AudioCppError,
    AudioCppStream,
)
from fm_radio_station.asr_core.config import ASRConfig
from fm_radio_station.asr_core.results import format_speaker_text
from fm_radio_station.asr_core.speaker_text import SpeakerLineAssembler
from fm_radio_station.asr_core.vad import SileroVad, get_speech_timestamps
from fm_radio_station.asr_core.wav_io import read_wav_int16

# 文字の出ない区間（無音・音楽）では差分が届かない。この時間だけ待って次へ進む。
_EMPTY_CHUNK_SEC = 1.5


def asr_batch_available(config: ASRConfig | None = None) -> bool:
    """字幕生成に必要な要素が揃っていれば True。

    選択 backend が利用可能（バイナリ＋モデル解決済み）で、silero-vad の ONNX モデルが
    実在することを確認する（VAD は torch 非依存の自前実装＋同梱 onnx を使う）。
    """
    config = config or ASRConfig()
    if config.is_continuous:
        return unavailable_reason(config) is None
    return (
        build_backend(config).available
        and os.path.exists(config.vad_model_path)
    )


def _fmt_ts(sec: float) -> str:
    """秒 → WebVTT タイムスタンプ ``HH:MM:SS.mmm``（ミリ秒区切りはピリオド）。"""
    if sec < 0:
        sec = 0.0
    h = int(sec // 3600)
    m = int((sec % 3600) // 60)
    s = sec % 60
    return f"{h:02d}:{m:02d}:{s:06.3f}"


def _write_vtt(cues: list[tuple[float, float, str]], vtt_path: str) -> None:
    """(start, end, text) 列を WebVTT として ``vtt_path`` へ原子的に書き出す。"""
    lines = ["WEBVTT", ""]
    for start, end, text in cues:
        text = text.strip()
        if not text:
            continue
        if end <= start:
            end = start + 0.5
        lines.append(f"{_fmt_ts(start)} --> {_fmt_ts(end)}")
        lines.append(text)
        lines.append("")
    os.makedirs(os.path.dirname(vtt_path) or ".", exist_ok=True)
    tmp = vtt_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    os.replace(tmp, vtt_path)


def _detect_speech(samples: np.ndarray, sample_rate: int, config: ASRConfig) -> list[dict]:
    """torch 非依存の自前 get_speech_timestamps で発話区間を検出する。"""
    vad = SileroVad(config)
    return get_speech_timestamps(
        samples,
        vad,
        sample_rate=sample_rate,
        threshold=config.vad_threshold,
        min_speech_duration_ms=config.min_speech_ms,
        min_silence_duration_ms=config.silence_end_ms,
        speech_pad_ms=config.speech_pad_ms,
        max_speech_duration_s=config.max_segment_sec,
        window_size_samples=config.vad_frame_samples,
    )


def _transcribe_continuous(
    samples: np.ndarray, sample_rate: int, config: ASRConfig
) -> list[tuple[float, float, str]]:
    """話者推定付きモデルでファイル全体を認識し、キューの列を返す。

    結果に時刻が付かないため、モデルが 1 回に処理する分だけ音声を送っては結果を待ち、
    送った位置をその文字の時刻とみなす（約 3 秒単位の目安）。
    """
    if sample_rate != config.sample_rate:
        raise ValueError(f"{config.sample_rate} Hz の WAV だけに対応しています: {sample_rate} Hz")
    stream = AudioCppStream(config)
    received: queue.Queue[str | AudioCppError | None] = queue.Queue()

    def read() -> None:
        """差分を受け取ってキューに積む。最後に None か例外を積む。"""
        try:
            for delta in stream.deltas():
                received.put(delta)
            received.put(None)
        except AudioCppError as e:
            received.put(e)

    def take(timeout: float | None) -> str | None:
        """次の差分を返す。時間切れなら空文字、終わりなら None。"""
        try:
            item = received.get(timeout=timeout)
        except queue.Empty:
            return ""
        if isinstance(item, AudioCppError):
            raise item
        return item

    assembler = SpeakerLineAssembler()
    lines = []
    reader = threading.Thread(target=read, name="asr-vtt-read", daemon=True)
    reader.start()
    try:
        step = int(FEED_SEC * sample_rate)
        pcm = samples.astype("<i2", copy=False)
        sent = index = 0
        while True:
            needed = ((index + 1) * CHUNK_SEC + LOOKAHEAD_SEC) * sample_rate
            end = math.ceil(needed / step) * step
            if end >= len(pcm):
                break
            stream.send(pcm[sent:end].tobytes())
            sent = end
            delta = take(_EMPTY_CHUNK_SEC)
            if delta is None:
                raise AudioCppError("音声を送り終える前に認識が終わりました")
            lines += assembler.feed(delta, index * CHUNK_SEC, (index + 1) * CHUNK_SEC)
            index += 1
        stream.send(pcm[sent:].tobytes())
        stream.finish()
        start, stop = index * CHUNK_SEC, max(len(pcm) / sample_rate, index * CHUNK_SEC)
        while (delta := take(None)) is not None:
            lines += assembler.feed(delta, start, stop)
    finally:
        stream.close()
        reader.join()
    lines += assembler.flush()
    return [(x.t_start, x.t_end, format_speaker_text(x.speaker, x.text)) for x in lines]


def transcribe_wav_to_vtt(
    wav_path: str,
    vtt_path: str,
    config: ASRConfig | None = None,
    backend: ASRBackend | None = None,
) -> None:
    """WAV を認識し WebVTT を ``vtt_path`` に書き出す（同期・完了までブロック）。

    ``backend`` を渡すと、読み込み済みのモデルを使える（``ModelManager.lease`` など。
    終わると ``close`` を呼ぶ）。バイナリ／モデル未設定や読み込み失敗時は例外を送出する。
    """
    config = config or ASRConfig()
    if backend is None:
        backend = build_model(config) if config.is_continuous else build_backend(config)
    if not backend.available:
        raise RuntimeError(
            f"ASR backend '{config.backend}' が利用できません"
            "（バイナリまたは GGUF モデルが未配置）"
        )
    if not os.path.exists(wav_path):
        raise FileNotFoundError(wav_path)

    samples, sample_rate = read_wav_int16(wav_path)
    if config.is_continuous:
        try:
            backend.start()
            cues = _transcribe_continuous(samples, sample_rate, config)
        finally:
            backend.close()
    else:
        cues = _transcribe_segments(samples, sample_rate, config, backend, wav_path)
    if not cues:
        raise RuntimeError(
            "字幕を生成できませんでした（発話が検出されないか認識結果が空でした）"
        )
    _write_vtt(cues, vtt_path)


def _transcribe_segments(
    samples: np.ndarray, sample_rate: int, config: ASRConfig, backend: ASRBackend, wav_path: str
) -> list[tuple[float, float, str]]:
    """VAD で発話区間に切り、区間ごとに認識してキューの列を返す。終わると backend を閉じる。"""
    speech = _detect_speech(samples, sample_rate, config)
    logger.info(f"VAD: {len(speech)} 区間を検出 ({os.path.basename(wav_path)})")

    # broadcast 音声では silero-vad が発話を検出できないことがある（config.py 参照）。
    # VAD が空を返した場合は service.py と同じ固定長+RMSフィルタのフォールバックを使う。
    if not speech:
        logger.warning(
            f"VAD が発話区間を検出しませんでした。固定長フォールバックに切り替えます "
            f"(chunk={config.live_fallback_segment_sec}s, min_rms={config.live_fallback_min_rms})"
        )
        chunk_samples = int(config.live_fallback_segment_sec * sample_rate)
        min_rms = config.live_fallback_min_rms
        speech = []
        for start in range(0, len(samples), chunk_samples):
            end = min(start + chunk_samples, len(samples))
            chunk = samples[start:end]
            rms = float(np.sqrt(np.mean(chunk.astype(np.float64) ** 2)))
            if rms >= min_rms:
                speech.append({"start": start, "end": end})
        logger.info(f"フォールバック: RMS フィルタ後 {len(speech)} 区間")

    cues: list[tuple[float, float, str]] = []
    try:
        for seg in speech:
            start, end = int(seg["start"]), int(seg["end"])
            chunk = samples[start:end]
            if chunk.shape[0] == 0:
                continue
            text = backend.transcribe(chunk, sample_rate)
            if text:
                cues.append((start / sample_rate, end / sample_rate, text))
    finally:
        backend.close()
    return cues
