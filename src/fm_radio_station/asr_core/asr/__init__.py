"""ASR バックエンドのファクトリ。

config.backend の文字列から具体実装を生成する。backend は asr_model のプロファイル
（config/asr.yaml）由来。新しいランタイムを足す場合はここに分岐を 1 行加える。
"""
from fm_radio_station.asr_core.asr.backend import ASRBackend
from fm_radio_station.asr_core.asr.speech_cpp import SpeechCppBackend
from fm_radio_station.asr_core.config import ASRConfig


def build_backend(config: ASRConfig) -> ASRBackend:
    """Instantiate and return the ASR backend selected by *config.backend*."""
    if config.backend == "speech_cpp":
        return SpeechCppBackend(config)
    raise ValueError(f"未知の ASR backend: {config.backend!r}（対応: speech_cpp）")


__all__ = ["ASRBackend", "SpeechCppBackend", "build_backend"]
