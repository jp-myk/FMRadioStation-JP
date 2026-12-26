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
"""
import os

import numpy as np
from loguru import logger

from fm_radio_station.asr_core.asr import build_backend
from fm_radio_station.asr_core.config import ASRConfig
from fm_radio_station.asr_core.vad import SileroVad, get_speech_timestamps
from fm_radio_station.asr_core.wav_io import read_wav_int16


def asr_batch_available(config: ASRConfig | None = None) -> bool:
    """字幕生成に必要な要素が揃っていれば True。

    選択 backend が利用可能（バイナリ＋モデル解決済み）で、silero-vad の ONNX モデルが
    実在することを確認する（VAD は torch 非依存の自前実装＋同梱 onnx を使う）。
    """
    config = config or ASRConfig()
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


def transcribe_wav_to_vtt(
    wav_path: str, vtt_path: str, config: ASRConfig | None = None
) -> None:
    """WAV を認識し WebVTT を ``vtt_path`` に書き出す（同期・完了までブロック）。

    バイナリ／モデル未設定や読み込み失敗時は例外を送出する。
    """
    config = config or ASRConfig()
    backend = build_backend(config)
    if not backend.available:
        raise RuntimeError(
            f"ASR backend '{config.backend}' が利用できません"
            "（バイナリまたは GGUF モデルが未配置）"
        )
    if not os.path.exists(wav_path):
        raise FileNotFoundError(wav_path)

    samples, sample_rate = read_wav_int16(wav_path)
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
    if not cues:
        raise RuntimeError(
            "字幕を生成できませんでした（発話が検出されないか認識結果が空でした）"
        )
    _write_vtt(cues, vtt_path)
