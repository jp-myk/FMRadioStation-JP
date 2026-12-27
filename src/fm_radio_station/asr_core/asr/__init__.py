"""ASR バックエンドのファクトリ。

config.backend の文字列から具体実装を生成する。backend は asr_model のプロファイル
（config/asr.yaml）由来。新しいランタイムを足す場合はここに分岐を 1 行加える。
発話ごとに区切らない audio_cpp は対象外で、``continuous_service`` と ``file_transcribe`` が
``audio_cpp.AudioCppStream`` を直接使う。
"""
import os
import shutil

from fm_radio_station.asr_core.asr.audio_cpp import (
    AudioCppModel,
    audio_cpp_available,
    audio_cpp_server_running,
)
from fm_radio_station.asr_core.asr.backend import ASRBackend
from fm_radio_station.asr_core.asr.speech_cpp import SpeechCppBackend
from fm_radio_station.asr_core.config import ASRConfig, asr_model_names


def build_backend(config: ASRConfig) -> ASRBackend:
    """Instantiate and return the ASR backend selected by *config.backend*."""
    if config.backend == "speech_cpp":
        return SpeechCppBackend(config)
    raise ValueError(f"未知の ASR backend: {config.backend!r}（対応: speech_cpp）")


def build_model(config: ASRConfig) -> ASRBackend:
    """読み込みと解放の単位になるモデルを返す（``model_manager`` 用。audio_cpp も含む）。"""
    return AudioCppModel(config) if config.is_continuous else build_backend(config)


def release_other_models(config: ASRConfig) -> None:
    """*config* 以外のモデルで、別のサーバーに載ったままのものを解放する。

    Web UI だけを再起動したときなど、自分が読み込んだ覚えのないモデルが残っていることがある。
    載っていないことを確かめられなければ例外を送出する。
    """
    for name in asr_model_names():
        if name == config.asr_model:
            continue
        other = ASRConfig(asr_model=name)
        if other.is_continuous and audio_cpp_available(other):
            AudioCppModel(other).release()


def unavailable_reason(config: ASRConfig) -> str | None:
    """このモデルを使えない理由を画面向けの文で返す。使えるなら None。"""
    if not config.speech_model or not os.path.exists(config.speech_model):
        return "モデルが未取得です（scripts/install_models.sh で取得）"
    if config.is_continuous:
        if not audio_cpp_available(config) or not audio_cpp_server_running(config):
            return "audio.cpp サーバーが起動していないか、応答しません（docker compose up -d audio-cpp）"
    elif shutil.which(config.speech_bin or "") is None:
        return "speech.cpp が未導入です（scripts/install_speech_cli.sh で導入）"
    return None


__all__ = [
    "ASRBackend",
    "SpeechCppBackend",
    "build_backend",
    "build_model",
    "release_other_models",
    "unavailable_reason",
]
