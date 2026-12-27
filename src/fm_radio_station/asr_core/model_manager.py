"""音声認識モデルの読み込みと解放を 1 か所に集める（同時に載せるのは常に 1 つ）。

ライブ字幕と録音の字幕生成は ``lease()`` で同じモデルを共有する。モデルの切り替え
（``switch``）は、いまのモデルの解放が終わってから次を読み込む。誰も使わなくなって
``idle_sec`` たったら解放し、次に使うときに読み込み直す。
"""
import threading
from collections.abc import Callable

import numpy as np
from loguru import logger

from fm_radio_station.asr_core.asr import (
    ASRBackend,
    build_model,
    release_other_models,
    unavailable_reason,
)
from fm_radio_station.asr_core.config import (
    ASRConfig,
    asr_model_names,
    asr_model_profile,
)

# 区間ごとの認識で、読み込みの失敗がこの回数続いたら、次に使い始めるまで試さない
_MAX_LOAD_FAILURES = 3


def _label(config: ASRConfig) -> str:
    """画面に出すモデル名。"""
    return asr_model_profile(config.asr_model).get("label") or config.asr_model


class SwitchRejected(RuntimeError):
    """モデルの変更を受け付けられない。``unknown`` は、その名前のモデルが無いことを示す。"""

    def __init__(self, message: str, *, unknown: bool = False):
        super().__init__(message)
        self.unknown = unknown


class ModelLease(ASRBackend):
    """共有モデルの利用権。``close`` は利用をやめるだけで、モデルは載せたままにする。"""

    def __init__(self, manager: "ModelManager", config: ASRConfig):
        """``ModelManager.lease`` から作る。``config`` は、この利用権が指すモデルの設定。"""
        self.config = config
        self._manager = manager
        self._closed = False
        self._busy = 0

    @property
    def available(self) -> bool:
        """モデルとランタイムがそろっていれば True。"""
        return unavailable_reason(self.config) is None

    def start(self) -> None:
        """モデルを読み込む（読み込み済みなら何もしない）。"""
        self._model()

    def transcribe(self, samples: np.ndarray, sample_rate: int) -> str:
        """共有モデルで 1 区間を認識する。"""
        self._busy += 1
        try:
            return self._model().transcribe(samples, sample_rate)
        finally:
            self._busy -= 1

    def close(self) -> None:
        """利用をやめる。認識が終わらないまま閉じられたら、モデルごと止めて待ちを解く。"""
        if self._closed:
            return
        self._closed = True
        self._manager._release(self, stuck=self._busy > 0)

    def _model(self) -> ASRBackend:
        """読み込み済みのモデルを返す。"""
        if self._closed:
            raise RuntimeError("音声認識は終了しています")
        return self._manager._ensure_loaded(self)


class ModelManager:
    def __init__(
        self,
        model: str | None = None,
        *,
        idle_sec: float = 300.0,
        make_config: Callable[[str], ASRConfig] = lambda name: ASRConfig(asr_model=name),
        build: Callable[[ASRConfig], ASRBackend] = build_model,
        check: Callable[[ASRConfig], str | None] = unavailable_reason,
        release_others: Callable[[ASRConfig], None] = release_other_models,
    ):
        """``model`` が無い・未知なら設定ファイルの既定を使う。ここでは何も読み込まない。"""
        self._idle_sec = idle_sec
        self._make_config = make_config
        self._build = build
        self._check = check
        self._release_others = release_others
        self._load_lock = threading.RLock()  # 読み込みと解放を直列化する（長く持つ）
        self._lock = threading.Lock()  # 以下の値だけを守る（短く持つ）
        self._config = make_config(model) if model in asr_model_names() else ASRConfig()
        self._loaded: ASRBackend | None = None
        self._state = "unloaded"  # unloaded | loading | ready
        self._error: str | None = None
        self._load_failures = 0
        self._switching_to: str | None = None
        self._jobs = 0
        self._leases: set[ModelLease] = set()
        self._idle_timer: threading.Timer | None = None

    # ------------------------------------------------------------------ 状態
    @property
    def model(self) -> str:
        """選択中のモデル名。"""
        return self._config.asr_model

    @property
    def config(self) -> ASRConfig:
        """選択中のモデルの設定。"""
        return self._config

    @property
    def switching(self) -> bool:
        """モデルを切り替えている途中なら True。"""
        return self._switching_to is not None

    def unavailable_reason(self) -> str | None:
        """選択中のモデルを使えない理由。使えるなら None。"""
        return self._check(self._config)

    def status(self) -> dict:
        """画面と API に出す状態とモデル一覧。"""
        with self._lock:
            state = "switching" if self._switching_to else self._state
            result = {
                "model": self.model,
                "state": state,
                "switching_to": self._switching_to,
                "error": self._error,
                "busy": self._jobs > 0,
            }
        result["models"] = [self._describe(name) for name in asr_model_names()]
        return result

    def _describe(self, name: str) -> dict:
        """モデル 1 つ分の表示情報。"""
        profile = asr_model_profile(name)
        return {
            "id": name,
            "label": profile.get("label") or name,
            "description": profile.get("description") or "",
            "speakers": bool(profile.get("speakers")),
            "unavailable_reason": self._check(self._make_config(name)),
        }

    # ------------------------------------------------------------------ 利用
    def lease(self) -> ModelLease:
        """選択中のモデルの利用権を返す。使い終わったら ``close`` すること。"""
        with self._lock:
            lease = ModelLease(self, self._config)
            self._load_failures = 0
            self._leases.add(lease)
            self._cancel_idle_timer()
        return lease

    def begin_job(self) -> None:
        """途中でモデルを変えられない仕事（録音の字幕生成）を始める。``end_job`` まで切り替えを断る。

        切り替え中なら ``SwitchRejected``。
        """
        with self._lock:
            if self._switching_to:
                raise SwitchRejected("音声認識モデルを切り替えています。終わってから試してください")
            self._jobs += 1

    def end_job(self) -> None:
        """``begin_job`` で始めた仕事を終える。"""
        with self._lock:
            self._jobs -= 1

    # ------------------------------------------------------------------ 切り替え
    def switch(
        self,
        model: str,
        *,
        before: Callable[[], None] = lambda: None,
        after: Callable[[bool], None] = lambda ok: None,
    ) -> threading.Thread | None:
        """モデルの切り替えを裏で始める。すでに選択中で失敗も無ければ何もせず None を返す。

        ``before`` は解放の前（ライブ字幕の停止）、``after(成否)`` は読み込みの後に呼ぶ。
        読み込みに失敗したら元のモデルに戻す。解放を確かめられなければ、変更を中止する。
        """
        if model not in asr_model_names():
            raise SwitchRejected(f"未知のモデルです: {model}", unknown=True)
        config = self._make_config(model)
        reason = self._check(config)
        if reason:
            raise SwitchRejected(reason)
        with self._lock:
            if self._switching_to:
                raise SwitchRejected("別のモデルへの切り替えが終わっていません")
            if self._jobs:
                raise SwitchRejected("字幕生成中は変更できません")
            if model == self.model and self._error is None:
                return None
            self._switching_to = model
            self._error = None
            self._cancel_idle_timer()
        thread = threading.Thread(
            target=self._switch, args=(config, before, after), name="asr-switch", daemon=True
        )
        thread.start()
        return thread

    def _switch(
        self, config: ASRConfig, before: Callable[[], None], after: Callable[[bool], None]
    ) -> None:
        """``switch`` の本体。必ず ``switching`` を解いて終わる。"""
        previous = self._config
        error: str | None = None
        try:
            before()
            with self._load_lock:
                try:
                    self._unload()
                except Exception as e:  # 載ったままなら次を読み込まない
                    error = f"{_label(previous)} を解放できないため、変更を中止しました: {e}"
                    raise
                self._config = config
                try:
                    self._load()
                    logger.info(f"[asr] モデルを {previous.asr_model} から {config.asr_model} に変更")
                except Exception as e:  # noqa: BLE001 - 何で失敗しても元のモデルに戻す
                    logger.error(f"[asr] {config.asr_model} を読み込めません: {e}")
                    error = f"{_label(config)} を読み込めませんでした: {e}"
                    self._config = previous
                    self._load()
        except Exception as e:  # noqa: BLE001 - 切り替え中のまま固まらせない
            logger.error(f"[asr] モデルの切り替えに失敗: {e}")
            error = error or str(e)
        finally:
            with self._lock:
                self._switching_to = None
                self._error = error
            try:
                after(error is None)
            finally:
                self._arm_idle_timer()

    # ------------------------------------------------------------------ 読み込みと解放
    def _ensure_loaded(self, lease: ModelLease) -> ASRBackend:
        """モデルを読み込んで返す。切り替え後の古い利用権には使わせない。"""
        with self._load_lock:
            if lease not in self._leases or lease.config is not self._config:
                raise RuntimeError("音声認識モデルが変更されました")
            if self._loaded is None and self._load_failures >= _MAX_LOAD_FAILURES:
                raise RuntimeError(f"{self.model} を読み込めないため、認識を中止しています")
            backend = self._loaded or self._load()
            self._arm_idle_timer()  # 読み込み中に利用権が返されていた場合に備える
            return backend

    def _load(self) -> ASRBackend:
        """選択中のモデルを読み込む。``_load_lock`` を持って呼ぶ。"""
        assert self._loaded is None
        self._state = "loading"
        backend = self._build(self._config)
        try:
            self._release_others(self._config)
            backend.start()
            if not backend.available:
                raise RuntimeError(self._check(self._config) or "音声認識を起動できません")
        except Exception:
            self._state = "unloaded"
            if not self._config.is_continuous:  # 連続認識は間隔を空けて自分で試し直す
                self._load_failures += 1
            backend.close()
            raise
        self._load_failures = 0
        self._loaded = backend
        self._state = "ready"
        return backend

    def _unload(self) -> None:
        """載っているモデルを解放し、終わるまで待つ。``_load_lock`` を持って呼ぶ。

        解放を確かめられなければ例外を送出し、載ったままとして扱う。
        """
        if self._loaded is not None:
            self._loaded.release()
        self._loaded = None
        self._state = "unloaded"

    def _release(self, lease: ModelLease, *, stuck: bool) -> None:
        """利用権を返す。最後の 1 つなら、一定時間後にモデルを解放する。"""
        with self._lock:
            self._leases.discard(lease)
        backend = self._loaded
        if stuck and backend is not None:
            backend.close()  # 認識中の呼び出しを抜けさせる
            with self._load_lock:
                if self._loaded is backend:
                    self._unload()
        self._arm_idle_timer()

    def _arm_idle_timer(self) -> None:
        """誰も使っていなければ、解放までの時間を計り始める。"""
        with self._lock:
            self._cancel_idle_timer()
            if self._leases or self._loaded is None or self._switching_to:
                return
            self._idle_timer = threading.Timer(self._idle_sec, self._unload_if_idle)
            self._idle_timer.daemon = True
            self._idle_timer.start()

    def _cancel_idle_timer(self) -> None:
        """解放の予約を取り消す。``_lock`` を持って呼ぶ。"""
        if self._idle_timer is not None:
            self._idle_timer.cancel()
            self._idle_timer = None

    def _unload_if_idle(self) -> None:
        """使われないままなら解放する。"""
        with self._load_lock:
            with self._lock:
                if self._leases or self._switching_to:
                    return
            if self._loaded is not None:
                logger.info(f"[asr] 使われていないため {self.model} を解放します")
                try:
                    self._unload()
                except Exception as e:  # noqa: BLE001 - 時間を置いて試し直す
                    logger.warning(f"[asr] {e}")
                    self._arm_idle_timer()

    def shutdown(self) -> None:
        """終了時にモデルを解放する。"""
        with self._lock:
            self._cancel_idle_timer()
        with self._load_lock:
            self._unload()
