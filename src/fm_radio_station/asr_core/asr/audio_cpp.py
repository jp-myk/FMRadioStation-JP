"""audio.cpp サーバーによる連続音声認識（VibeVoice-ASR-Streaming）。

``POST /v1/audio/transcriptions/live`` に 16kHz モノラル int16 の PCM を chunked で送り続け、
同じ接続で SSE の差分テキストを受け取る。話者番号は 1 本の接続の中でだけ一貫するため、
発話ごとに区切る ``ASRBackend`` ではなく、専用のストリームとして扱う。
"""
import http.client
import json
import os
import socket
import threading
import time
from collections.abc import Iterator
from urllib.parse import urlencode, urlsplit

import numpy as np
from loguru import logger

from fm_radio_station.asr_core.asr.backend import ASRBackend
from fm_radio_station.asr_core.config import ASRConfig

# モデルが 1 回に処理する音声: 22 フレーム + 先読み 4 フレーム（1 フレーム = 3200 / 24000 秒）。
# preprocessor_config.json の chunk_frames / lookahead_frames / speech_tok_compress_ratio と対応する。
CHUNK_SEC = 22 * 3200 / 24000
LOOKAHEAD_SEC = 4 * 3200 / 24000
# audio.cpp はこの長さがたまるごとに音声をモデルへ渡す（端数は次の音声か終端まで待つ）。
FEED_SEC = 0.25
# モデルの解放を頼んでから、応答を待つ時間。サーバーは認識中の処理を終えてから応答する。
_UNLOAD_TIMEOUT_SEC = 30.0
# サーバーが起動・終了の途中で接続を切ったとき、試し直す時間
_UNLOAD_RETRY_SEC = 10.0

# 読み込みが済んだと分かっていないリクエストを、最後に送った時刻（サーバーの URL ごと）。
# サーバーは、リクエストを受けるとモデルを読み込み、途中で接続を切っても最後まで読み込む。
# その間は解放を頼んでも、何もせずに成功と答える。
_maybe_loading: dict[str, float] = {}


class AudioCppError(RuntimeError):
    """audio.cpp サーバーとの通信、またはサーバー側の認識の失敗。"""


def audio_cpp_available(config: ASRConfig) -> bool:
    """モデルが配置済みなら True。サーバーは後から起動してもよいので、ここでは確かめない。"""
    return bool(config.audio_cpp_url and config.speech_model and os.path.exists(config.speech_model))


def audio_cpp_server_running(config: ASRConfig, *, timeout: float = 1.0) -> bool:
    """サーバーが応答すれば True。"""
    try:
        return _request(config, "GET", "/health", timeout=timeout)[0] == 200
    except (OSError, http.client.HTTPException):
        return False


def _request(
    config: ASRConfig, method: str, path: str, body: dict | None = None, *, timeout: float
) -> tuple[int, bytes]:
    """JSON の短いリクエストを 1 回送り、(ステータス, 本文) を返す。"""
    url = urlsplit(config.audio_cpp_url)
    conn = http.client.HTTPConnection(url.hostname or "127.0.0.1", url.port or 80, timeout=timeout)
    try:
        payload = None if body is None else json.dumps(body)
        headers = {} if body is None else {"Content-Type": "application/json"}
        conn.request(method, url.path.rstrip("/") + path, payload, headers)
        response = conn.getresponse()
        return response.status, response.read()
    finally:
        conn.close()


class AudioCppModel(ASRBackend):
    """audio.cpp サーバー上のモデルの読み込みと解放。認識は ``AudioCppStream`` で行う。"""

    def __init__(self, config: ASRConfig):
        """設定を保持するだけで、サーバーには触れない。"""
        self._config = config
        self._stream: AudioCppStream | None = None

    @property
    def available(self) -> bool:
        """モデルが配置済みなら True。"""
        return audio_cpp_available(self._config)

    def start(self) -> None:
        """短い無音を認識させてモデルを読み込ませ、終わるまで待つ。失敗は ``AudioCppError``。"""
        stream = self._stream = AudioCppStream(self._config)
        timer = threading.Timer(self._config.asr_timeout_sec, stream.close)
        timer.daemon = True
        timer.start()
        try:
            stream.send(np.zeros(self._config.sample_rate // 2, dtype="<i2").tobytes())
            stream.finish()
            for _ in stream.deltas():
                pass
        finally:
            timer.cancel()
            stream.close()
            self._stream = None

    def transcribe(self, samples: np.ndarray, sample_rate: int) -> str:
        """話者番号を保てないため、区間ごとの認識には対応しない。"""
        raise NotImplementedError("audio_cpp は連続認識（AudioCppStream）でのみ使えます")

    def close(self) -> None:
        """サーバーにモデルを解放させる。確かめられなくても警告だけで終わる。"""
        try:
            self.release()
        except AudioCppError as e:
            logger.warning(f"[asr_core] {e}")

    def release(self) -> None:
        """サーバーにモデルを解放させ、載っていないことを確かめる。

        サーバーが動いていなければ、載っていないとみなす。確かめられなければ ``AudioCppError``。
        """
        stream = self._stream
        if stream is not None:
            stream.close()
        url = self._config.audio_cpp_url
        retry_until = time.monotonic() + _UNLOAD_RETRY_SEC
        while True:
            try:
                unloaded = self._request_unload()
            except (ConnectionRefusedError, socket.gaierror):
                break  # サーバーが動いていない
            except TimeoutError as e:
                raise AudioCppError(
                    "audio.cpp サーバーが応答しないため、モデルの解放を確認できません"
                    "（docker compose restart audio-cpp で直ることがあります）"
                ) from e
            except (OSError, http.client.HTTPException, ValueError) as e:
                if time.monotonic() >= retry_until:
                    raise AudioCppError(f"audio.cpp のモデルの解放を確認できません: {e}") from e
                time.sleep(0.5)
                continue
            opened = _maybe_loading.get(url)
            if unloaded or opened is None:
                break
            if time.monotonic() - opened > self._config.asr_timeout_sec:
                break  # 読み込みの上限を過ぎた。サーバーが途中で再起動したなど
            time.sleep(0.2)  # 読み込みの途中かもしれない。載るのを待って解放する
        _maybe_loading.pop(url, None)

    def _request_unload(self) -> bool:
        """解放を 1 回頼み、載っていたモデルを解放したら True、載っていなければ False を返す。"""
        model = self._config.asr_model
        status, body = _request(
            self._config,
            "POST",
            "/v1/tasks/unload_models",
            {"model_ids": [model]},
            timeout=_UNLOAD_TIMEOUT_SEC,
        )
        if status != 200:
            raise ValueError(f"HTTP {status}: {body[:200].decode('utf-8', 'replace')}")
        try:
            return model in json.loads(body)["unloaded"]
        except (KeyError, TypeError) as e:
            raise ValueError(f"想定外の応答: {body[:200]!r}") from e


class AudioCppStream:
    """認識リクエスト 1 本。``send`` と ``deltas`` は別のスレッドから同時に呼べる。"""

    def __init__(self, config: ASRConfig, *, connect_timeout: float = 5.0):
        """サーバーに接続し、リクエストヘッダーまで送る。接続できなければ ``AudioCppError``。"""
        url = urlsplit(config.audio_cpp_url)
        query = {
            "model": config.asr_model,
            "sample_rate": config.sample_rate,
            "channels": 1,
            "sample_format": "s16le",
        }
        prompt = str((config.speech_options or {}).get("prompt") or "").strip()
        if prompt:
            query["prompt"] = prompt
        self._closed = False
        self._url = config.audio_cpp_url
        self._conn = http.client.HTTPConnection(
            url.hostname or "127.0.0.1", url.port or 80, timeout=connect_timeout
        )
        try:
            self._conn.putrequest(
                "POST", f"{url.path.rstrip('/')}/v1/audio/transcriptions/live?{urlencode(query)}"
            )
            self._conn.putheader("Content-Type", "application/octet-stream")
            self._conn.putheader("Transfer-Encoding", "chunked")
            _maybe_loading[self._url] = time.monotonic()
            self._conn.endheaders()
        except OSError as e:
            _maybe_loading.pop(self._url, None)
            self._conn.close()
            raise AudioCppError(f"audio.cpp サーバーに接続できません ({config.audio_cpp_url}): {e}") from e
        # モデルの読み込みや他のリクエストの完了を待つ間は黙るため、以後は時間で切らない。
        # 待つのをやめるときは close() を呼ぶ。
        self._conn.sock.settimeout(None)
        # 応答ヘッダーを読むと HTTPConnection は socket を手放すことがあるので、送信用に複製する。
        self._sock: socket.socket = self._conn.sock.dup()

    def send(self, pcm: bytes) -> None:
        """PCM を送る。サーバーが読むまでブロックすることがある。"""
        if pcm:
            self._sendall(b"%x\r\n" % len(pcm) + pcm + b"\r\n")

    def finish(self) -> None:
        """音声の終わりを伝える。残りの認識結果は ``deltas`` に届く。"""
        self._sendall(b"0\r\n\r\n")

    def _sendall(self, data: bytes) -> None:
        """socket に書き、失敗を ``AudioCppError`` にそろえる。"""
        try:
            self._sock.sendall(data)
        except OSError as e:
            raise AudioCppError(f"音声を送信できません: {e}") from e

    def deltas(self) -> Iterator[str]:
        """差分テキストを届いた順に返す。正常に終われば止まり、途中で切れたら ``AudioCppError``。"""
        try:
            yield from self._read_deltas()
        except AudioCppError:
            if not self._closed:  # サーバーから断られた・切られたので、読み込みは続いていない
                _maybe_loading.pop(self._url, None)
            raise

    def _read_deltas(self) -> Iterator[str]:
        """``deltas`` の本体。"""
        try:
            response = self._conn.getresponse()
            if response.status != 200:
                body = response.read(2000).decode("utf-8", "replace")
                raise AudioCppError(f"HTTP {response.status}: {body}")
            for raw in response:
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                _maybe_loading.pop(self._url, None)  # 結果が返れば、読み込みは済んでいる
                data = line[len("data:"):].strip()
                if data == "[DONE]":
                    return
                event = json.loads(data)
                kind = event.get("type")
                if kind == "transcript.text.delta":
                    yield event.get("delta") or ""
                elif kind == "transcript.text.done":
                    return
                elif kind == "error" or "error" in event:
                    raise AudioCppError(f"認識エラー: {event.get('error')}")
        except (OSError, http.client.HTTPException, ValueError, AttributeError) as e:
            # close() が別スレッドから socket を閉じたときも、ここに来る
            raise AudioCppError(f"認識結果を受信できません: {e}") from e
        raise AudioCppError("認識の途中で接続が切れました")

    def close(self) -> None:
        """接続を切る。どのスレッドからでも、何度でも呼べる。待っている側はすぐに抜ける。"""
        if self._closed:
            return
        self._closed = True
        try:
            self._sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self._sock.close()
