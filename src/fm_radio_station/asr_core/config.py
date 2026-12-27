"""ASR パイプラインの設定。

WebUI 側からは ``ASRConfig()`` で既定値、あるいは個別フィールドを上書きして使う。
VAD パラメータは ``config/vad.yaml`` から読み込む（無ければ組み込み既定値に
フォールバック）。speech.cpp のバイナリ・モデルパスは環境変数で上書きできる。
"""
import copy
import os
from dataclasses import dataclass, field

import yaml

from fm_radio_station import paths

# config/vad.yaml が無い／読めないときの組み込み既定値（キーは vad.yaml と対応）。
_VAD_DEFAULTS = {
    "threshold": 0.4,
    "min_speech_duration_ms": 250,
    "min_silence_duration_ms": 100,
    "speech_pad_ms": 30,
    "frame_samples": 512,
    "max_speech_duration_s": 18,
    "context_sec": 0.5,
}


def _load_vad_config() -> dict:
    """``config/vad.yaml`` の ``vad:`` セクションを読み込む。

    ファイルが無い／壊れている場合は ``_VAD_DEFAULTS`` にフォールバックする
    （VAD 設定は必須ではなく、欠けても既定値で動かしたいため）。
    """
    path = paths.vad_config_file()
    cfg = dict(_VAD_DEFAULTS)
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        cfg.update(data.get("vad") or {})
    except (OSError, yaml.YAMLError):
        pass
    return cfg


_VAD = _load_vad_config()



# config/asr.yaml が無い／読めないときの組み込み既定値（キーは asr.yaml と対応）。
# model: 使用モデル名（models のキー）。device / threads: speech.cpp の実行デバイスと CPU スレッド数。
# models: モデルごとのプロファイル。label / description / speakers は設定画面の表示用、filename は MODELS_DIR からの相対パス、language は
# BCP-47 タグか auto、options は speech.cpp の要求オプション。
_ASR_DEFAULTS = {
    "model": "haas-ja-v1.5",
    "device": "auto",
    "threads": 0,
    "live_fallback_segment_sec": 10.0,
    "live_fallback_min_rms": 300.0,
    "models": {
        "haas-ja-v1.5": {
            "backend": "speech_cpp",
            "label": "Haas ja v1.5",
            "description": "日本語専用・句読点つき。軽くて速い",
            "filename": "speech.cpp/Haas-629M-ja-v1.5-Q8_0.gguf",
            "language": "ja",
            "options": {"transcript_mode": "verbatim"},
        },
        "parakeet-tdt-0.6b-ja": {
            "backend": "speech_cpp",
            "label": "Parakeet TDT 0.6B ja",
            "description": "日本語専用。軽くて速い",
            "filename": "speech.cpp/parakeet-tdt_ctc-0.6B-ja-Q8_0.gguf",
            "language": "ja",
        },
        "nemotron-3.5-asr-streaming-0.6b": {
            "backend": "speech_cpp",
            "label": "Nemotron 3.5 ASR 0.6B",
            "description": "多言語。軽い",
            "filename": "speech.cpp/nemotron-3.5-asr-streaming-0.6B-Q8_0.gguf",
            "language": "ja",
        },
        "qwen3-asr-1.7b": {
            "backend": "speech_cpp",
            "label": "Qwen3-ASR 1.7B",
            "description": "多言語。ほかの軽いモデルより時間がかかる",
            "filename": "speech.cpp/Qwen3-ASR-1.7B-Q8_0.gguf",
            "language": "auto",
        },
        "vibevoice-asr-streaming-7b": {
            "backend": "audio_cpp",
            "label": "VibeVoice ASR Streaming 7B",
            "description": "多言語。誰が話したかを番号で表示する。字幕は数秒遅れる。VRAM 8GB の NVIDIA GPU が必要",
            "speakers": True,
            "filename": "audio.cpp/vibevoice-asr-streaming-7b-q4_k.gguf",
        },
    },
}


def _load_asr_config() -> dict:
    """``config/asr.yaml`` の ``asr:`` セクションを読み込む。

    ファイルが無い／壊れている場合は ``_ASR_DEFAULTS`` にフォールバックする
    （VAD 設定と同じ方針）。``models`` はプロファイル単位でマージし、既定のモデルを
    残したまま yaml 側の上書き・追加を反映する。
    """
    path = paths.asr_config_file()
    cfg = copy.deepcopy(_ASR_DEFAULTS)
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        section = data.get("asr") or {}
        if section.get("model"):
            cfg["model"] = section["model"]
        for key in ["device", "threads", "live_fallback_segment_sec", "live_fallback_min_rms"]:
            if key in section:
                cfg[key] = section[key]
        for name, profile in (section.get("models") or {}).items():
            cfg["models"][name] = {**cfg["models"].get(name, {}), **(profile or {})}
    except (OSError, yaml.YAMLError):
        pass
    if cfg["model"] not in cfg["models"]:
        cfg["model"] = _ASR_DEFAULTS["model"]
    return cfg


_ASR = _load_asr_config()


def _asr_profile(model: str) -> dict:
    """モデル名 → プロファイル（backend と backend 別パラメータ）。未知なら既定モデル。"""
    return _ASR["models"].get(model) or _ASR["models"][_ASR_DEFAULTS["model"]]


def asr_model_names() -> list[str]:
    """選べるモデル名（プロファイルの定義順）。"""
    return list(_ASR["models"])


def asr_model_profile(model: str) -> dict:
    """モデルのプロファイルの写し。"""
    return dict(_asr_profile(model))


# VAD（onnx）・ASR（gguf）の両モデルを置く単一ディレクトリ。
# 既定はリポジトリ直下（コンテナでは /app）の data/models。GGUF はイメージに焼かず
# ./data をマウントして供給する設計のため、小さな VAD onnx も同じ data/models に揃える。
# MODELS_DIR で一括変更でき、個別パスは SILERO_VAD_ONNX / SPEECH_CPP_MODEL で上書きできる。
_DEFAULT_MODELS_DIR = str(paths.models_dir())


def _resolve_model_path(filename: str, backend: str) -> str:
    """ASR モデル（gguf）のパスを ``filename`` から解決して返す。

    speech.cpp のモデルでは SPEECH_CPP_MODEL を優先（モデル名に依らず明示パスを使う）。無ければ
    data/models/<filename> を使うが、ファイルが実在する時だけパスを返し、不在なら "" を返す。
    これにより未配置時は ASR を graceful に無効化する。
    """
    env = os.environ.get("SPEECH_CPP_MODEL")
    if env and backend == "speech_cpp":
        return env
    if not filename:
        return ""
    path = os.path.join(_DEFAULT_MODELS_DIR, filename)
    return path if os.path.exists(path) else ""


def _default_speech_bin() -> str:
    """speech.cpp の ``speech`` コマンドの既定値を返す。

    SPEECH_CPP_BIN、``scripts/install_speech_cli.sh`` の導入先
    （``.cache/speech.cpp/bin/speech``）、PATH 上の ``speech`` の順に探す。
    """
    env = os.environ.get("SPEECH_CPP_BIN")
    if env:
        return env
    local_bin = str(paths.cache_dir() / "speech.cpp" / "bin" / "speech")
    return local_bin if os.path.exists(local_bin) else "speech"


@dataclass
class ASRConfig:
    # --- 音声フォーマット（既存パイプラインに合わせて 16k/mono/int16 固定） ---
    sample_rate: int = 16000

    # --- 入力チャンク ---
    input_chunk_sec: float = 1.0  # WebUI が push_audio する単位（参考値）

    # --- VAD（既定値は config/vad.yaml 由来。個別に上書きも可） ---
    vad_frame_samples: int = field(default_factory=lambda: int(_VAD["frame_samples"]))
    vad_threshold: float = field(default_factory=lambda: float(_VAD["threshold"]))

    # --- セグメント化（無音終端 / 最大長 / 最小長 / 余白 / 文脈付与） ---
    # silence_end_ms ← min_silence_duration_ms（この長さ以上の無音で発話を区切る）
    silence_end_ms: int = field(default_factory=lambda: int(_VAD["min_silence_duration_ms"]))
    # min_speech_ms ← min_speech_duration_ms（これ未満は雑音として破棄）
    min_speech_ms: int = field(default_factory=lambda: int(_VAD["min_speech_duration_ms"]))
    # max_segment_sec ← max_speech_duration_s（1 セグメント上限）
    max_segment_sec: float = field(default_factory=lambda: float(_VAD["max_speech_duration_s"]))
    # speech_pad_ms: 検出区間の前後に付与するパディング余白
    speech_pad_ms: int = field(default_factory=lambda: int(_VAD["speech_pad_ms"]))
    context_sec: float = field(default_factory=lambda: float(_VAD["context_sec"]))
    # ライブ配信向けフォールバック: broadcast 音声では silero-vad が発話を検出できず
    # 「認識待機中」のままになることがあるため、一定以上の音量がある区間は固定長で
    # ASR に渡す。通常の VAD セグメントが確定した場合は重複を避けるため破棄される。
    live_fallback_segment_sec: float = field(
        default_factory=lambda: float(_ASR["live_fallback_segment_sec"])
    )
    live_fallback_min_rms: float = field(
        default_factory=lambda: float(_ASR["live_fallback_min_rms"])
    )

    # --- ASR バックエンド ---
    # 使用モデル（config/asr.yaml の models キー）。これに応じて backend と各パラメータを
    # __post_init__ で派生する。ASRConfig(asr_model="qwen3-asr-1.7b") のようにコードからも切替できる。
    asr_model: str = field(default_factory=lambda: _ASR["model"])
    # backend は None のとき asr_model のプロファイルから派生（既定 speech_cpp）。
    backend: str | None = None

    # --- speech_cpp バックエンド（speech.cpp の常駐ワーカー） ---
    speech_bin: str = field(default_factory=_default_speech_bin)
    speech_device: str = field(default_factory=lambda: str(_ASR["device"] or ""))  # speech devices の名前
    speech_threads: int = field(default_factory=lambda: int(_ASR["threads"] or 0))  # 0 で自動
    # 以下 3 つは None のとき asr_model のプロファイルから派生する（None センチネル）。
    speech_model: str | None = None  # GGUF パス
    speech_language: str | None = None  # BCP-47 タグか auto。空なら渡さない（モデルの既定）
    speech_options: dict | None = None  # モデル別の要求オプション（transcript_mode, prompt など）
    asr_timeout_sec: float = 120.0  # 1 セグメント推論・モデル読み込みそれぞれの上限

    # --- audio_cpp バックエンド（audio.cpp サーバーへの連続認識） ---
    # モデル（speech_model）はサーバーが読む。こちらでは配置済みかどうかの判定にだけ使う。
    audio_cpp_url: str = field(
        default_factory=lambda: os.environ.get("AUDIO_CPP_URL") or "http://127.0.0.1:8080"
    )
    live_max_backlog_sec: float = 60.0  # 送信待ちの音声がこれを超えたら古い分を捨てる

    # --- VAD モデル ---
    vad_model_path: str = field(
        default_factory=lambda: os.environ.get(
            "SILERO_VAD_ONNX",
            os.path.join(_DEFAULT_MODELS_DIR, "silero_vad.onnx"),
        )
    )

    def __post_init__(self) -> None:
        """未指定（None）の ASR 設定を asr_model のプロファイルから補完する。"""
        profile = _asr_profile(self.asr_model)
        if self.backend is None:
            self.backend = profile.get("backend", "speech_cpp")
        if self.speech_model is None:
            self.speech_model = _resolve_model_path(profile.get("filename", ""), self.backend)
        if self.speech_language is None:
            self.speech_language = profile.get("language") or ""
        if self.speech_options is None:
            self.speech_options = dict(profile.get("options") or {})

    # --- 派生値 ---
    @property
    def is_continuous(self) -> bool:
        """True なら、発話ごとに区切らず音声を流し続けて認識する（話者番号を保つため）。"""
        return self.backend == "audio_cpp"

    @property
    def frame_sec(self) -> float:
        """Duration of one VAD frame in seconds."""
        return self.vad_frame_samples / self.sample_rate

    @property
    def silence_end_frames(self) -> int:
        """Number of consecutive silent frames required to end a speech segment."""
        return max(1, round((self.silence_end_ms / 1000.0) / self.frame_sec))

    @property
    def min_speech_frames(self) -> int:
        """Minimum number of speech frames a segment must contain to be kept."""
        return max(1, round((self.min_speech_ms / 1000.0) / self.frame_sec))

    @property
    def max_segment_samples(self) -> int:
        """Maximum segment length in samples before a forced cut is applied."""
        return int(self.max_segment_sec * self.sample_rate)

    @property
    def context_samples(self) -> int:
        """Pre-roll context length in samples prepended to each speech segment."""
        return int(self.context_sec * self.sample_rate)

    @property
    def speech_pad_samples(self) -> int:
        """Number of trailing silence samples retained as padding after each segment."""
        return int((self.speech_pad_ms / 1000.0) * self.sample_rate)
