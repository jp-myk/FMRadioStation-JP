"""speech.cpp の常駐ワーカー（``speech worker``）を使う ASR バックエンド。

``nyosegawa/speech.cpp`` の ``speech worker MODEL.gguf`` を 1 プロセス起動し、モデルを保持した
まま発話区間を順に認識させる。区間ごとのモデル読み込みが無いのでライブ字幕の遅延が小さい。
推論は別プロセスなので、クラッシュやメモリリークが Python 本体に波及しない。

プロトコルは stdin / stdout の JSON Lines（1 行 1 オブジェクト）:

    out {"type":"ready","protocol":4,...}                      起動完了（失敗時は fatal）
    in  {"type":"chunk","id":"1","seq":0,"pcm":"<base64>"}      16-bit LE mono PCM
    in  {"type":"transcribe","id":"1","sample_rate":16000,...}  language やモデル別オプション
    out {"type":"end","id":"1","text":"...","stop":"complete"}  または error / cancelled

仕様: https://github.com/nyosegawa/speech.cpp/blob/v0.20.1/docs/worker.md
"""
import base64
import json
import shutil
import subprocess
import threading
from collections import deque
from contextlib import contextmanager

import numpy as np
from loguru import logger

from fm_radio_station.asr_core.asr.backend import ASRBackend
from fm_radio_station.asr_core.config import ASRConfig

# このクライアントが話すプロトコル。ready の番号が違えば互換性が無い。
_PROTOCOL = 4
# 連続してこの回数だけ起動に失敗したら、区間ごとに再試行せず ASR を無効化する。
_MAX_START_FAILURES = 3


class _RequestError(RuntimeError):
    """ワーカーが ``error`` で答えた要求の失敗（ワーカー自体は使い続けられる）。"""


class _Worker:
    """``speech worker`` プロセス 1 個と、その JSON Lines の読み書き。"""

    def __init__(self, command: list[str]):
        """プロセスを起動する（モデルの読み込みは待たない。``wait_ready`` で待つ）。"""
        self._proc = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self._next_id = 0
        # stderr を読み続けないとパイプが詰まってワーカーが止まる。末尾だけ障害ログ用に残す。
        self._stderr_tail: deque[str] = deque(maxlen=20)
        self._stderr_thread = threading.Thread(
            target=self._drain_stderr, name="speech-worker-stderr", daemon=True
        )
        self._stderr_thread.start()

    def _drain_stderr(self) -> None:
        """Keep the worker's stderr pipe empty, remembering its last lines."""
        assert self._proc.stderr is not None
        for line in self._proc.stderr:
            self._stderr_tail.append(line.decode("utf-8", "replace").rstrip())

    @contextmanager
    def _deadline(self, seconds: float):
        """ブロック中の読み書きが *seconds* を超えたらプロセスを kill して解除する。"""
        expired = threading.Event()

        def expire() -> None:
            expired.set()
            self._proc.kill()

        timer = threading.Timer(seconds, expire)
        timer.daemon = True
        timer.start()
        try:
            yield
        except (OSError, RuntimeError) as e:
            if expired.is_set():
                raise RuntimeError(f"speech worker が {seconds:g} 秒以内に応答しませんでした") from e
            raise
        finally:
            timer.cancel()

    def _read(self) -> dict:
        """stdout から 1 メッセージ読む。終了していれば stderr の末尾つきで例外を送出する。"""
        assert self._proc.stdout is not None
        line = self._proc.stdout.readline()
        if not line:
            self._stderr_thread.join(timeout=1.0)
            raise RuntimeError("speech worker が終了しました: " + " / ".join(self._stderr_tail))
        try:
            message = json.loads(line)
        except ValueError:
            message = None
        if not isinstance(message, dict):
            raise RuntimeError(f"speech worker の出力が不正です: {line[:200]!r}")
        return message

    def wait_ready(self, timeout: float) -> None:
        """モデルの読み込み完了（``ready``）を待つ。"""
        with self._deadline(timeout):
            message = self._read()
        if message.get("type") != "ready":
            error = message.get("error") or {}
            raise RuntimeError(f"speech worker を起動できません: {error.get('message', message)}")
        if message.get("protocol") != _PROTOCOL:
            raise RuntimeError(
                f"speech worker のプロトコル {message.get('protocol')} には対応していません"
                f"（対応: {_PROTOCOL}）。scripts/install_speech_cli.sh の版を使ってください"
            )

    def transcribe(self, pcm: bytes, sample_rate: int, options: dict, timeout: float) -> str:
        """PCM を 1 要求として送り、認識テキストを返す。"""
        self._next_id += 1
        request_id = str(self._next_id)
        messages = [
            {
                "type": "chunk",
                "id": request_id,
                "seq": 0,
                "pcm": base64.b64encode(pcm).decode("ascii"),
            },
            {**options, "type": "transcribe", "id": request_id, "sample_rate": sample_rate},
        ]
        payload = "".join(json.dumps(m, ensure_ascii=False) + "\n" for m in messages)
        with self._deadline(timeout):
            assert self._proc.stdin is not None
            self._proc.stdin.write(payload.encode("utf-8"))
            self._proc.stdin.flush()
            while True:
                message = self._read()
                kind = message.get("type")
                # id の無い error は、どの要求にも対応付けられなかった行への応答。
                if kind == "error" and message.get("id") in (None, request_id):
                    error = message.get("error") or {}
                    raise _RequestError(
                        f"speech worker error ({error.get('code')}, {error.get('option')}): "
                        f"{error.get('message')}"
                    )
                if message.get("id") != request_id:
                    continue
                if kind == "end":
                    return str(message.get("text") or "").strip()
                if kind == "cancelled":
                    raise _RequestError("speech worker が認識を取り消しました")

    def stop(self) -> None:
        """プロセスを終了させて回収する。認識中の別スレッドには EOF が届く。"""
        self._proc.terminate()
        try:
            self._proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            self._proc.kill()
            self._proc.wait()


class SpeechCppBackend(ASRBackend):
    def __init__(self, config: ASRConfig):
        """設定を保持する。ワーカーは ``start`` か最初の ``transcribe`` で起動する。

        WebUI は可用性の判定だけのためにも backend を生成するので、ここでは起動しない。
        """
        self._model = config.speech_model
        self._device = config.speech_device
        self._threads = config.speech_threads
        self._options = dict(config.speech_options or {})
        if config.speech_language:
            self._options["language"] = config.speech_language
        self._timeout = config.asr_timeout_sec

        self._request_lock = threading.Lock()  # 認識を直列化する（close は待たない）
        self._state_lock = threading.Lock()  # _worker / _closed の差し替えだけを守る
        self._worker: _Worker | None = None
        self._closed = False
        self._start_failures = 0

        # バイナリ未導入／モデル未配置なら ASR を無効化して続行する（起動時に一度だけ警告）。
        self._resolved_bin = shutil.which(config.speech_bin) if config.speech_bin else None
        if self._resolved_bin is None:
            logger.warning(
                f"[asr_core] speech.cpp のバイナリ '{config.speech_bin}' が見つかりません。"
                "字幕生成を無効化して続行します。"
                "scripts/install_speech_cli.sh を実行するか SPEECH_CPP_BIN を設定してください。"
            )
        elif not self._model:
            logger.warning(
                f"[asr_core] ASR モデル '{config.asr_model}' の GGUF が未配置です。"
                "字幕生成を無効化して続行します。"
                "scripts/install_models.sh を実行するか SPEECH_CPP_MODEL を設定してください。"
            )

    @property
    def available(self) -> bool:
        """Return True when the binary and model exist and the worker has not been given up on."""
        return (
            self._resolved_bin is not None
            and bool(self._model)
            and self._start_failures < _MAX_START_FAILURES
        )

    def _build_command(self) -> list[str]:
        """ワーカーの起動コマンド ``speech worker MODEL [--device NAME] [--threads N]``。"""
        cmd = [str(self._resolved_bin), "worker", str(self._model)]
        if self._device:
            cmd += ["--device", self._device]
        if self._threads:
            cmd += ["--threads", str(self._threads)]
        return cmd

    def _ensure_worker(self) -> _Worker | None:
        """準備完了したワーカーを返す（無ければ起動する）。close 済みなら None。"""
        with self._state_lock:
            if self._closed:
                return None
            if self._worker is not None:
                return self._worker
        worker = None
        try:
            with self._state_lock:
                if self._closed:
                    return None
                # close() が読み込み中のプロセスも止められるよう、ready を待つ前に登録する。
                worker = self._worker = _Worker(self._build_command())
            worker.wait_ready(self._timeout)
        except (OSError, RuntimeError) as e:
            if worker is not None:
                self._discard(worker)
            if self._closed:
                return None
            self._start_failures += 1
            if self._start_failures >= _MAX_START_FAILURES:
                logger.error(
                    f"[asr_core] speech worker の起動に {self._start_failures} 回続けて"
                    f"失敗したため、字幕生成を無効化します: {e}"
                )
            raise
        self._start_failures = 0
        return worker

    def _discard(self, worker: _Worker) -> None:
        """使えなくなったワーカーを止める。次の認識で新しく起動される。"""
        with self._state_lock:
            if self._worker is worker:
                self._worker = None
        worker.stop()

    def start(self) -> None:
        """ワーカーを起動し、モデルの読み込みが終わるまで待つ。"""
        with self._request_lock:
            if self.available:
                self._ensure_worker()

    def transcribe(self, samples: np.ndarray, sample_rate: int) -> str:
        """int16 モノラルの *samples* を認識してテキストを返す。無効化時と close 後は空文字。"""
        with self._request_lock:
            if not self.available or samples.shape[0] == 0:
                return ""
            worker = self._ensure_worker()
            if worker is None:
                return ""
            try:
                return worker.transcribe(
                    samples.astype("<i2", copy=False).tobytes(),
                    sample_rate,
                    self._options,
                    self._timeout,
                )
            except _RequestError:
                raise
            except (OSError, RuntimeError):
                self._discard(worker)
                if self._closed:
                    return ""
                raise

    def close(self) -> None:
        """ワーカーを終了する。認識や読み込みの途中でも待たずに止め、以後は再起動しない。"""
        with self._state_lock:
            self._closed = True
            worker, self._worker = self._worker, None
        if worker is not None:
            worker.stop()
