"""連続音声認識サービス — 話者推定付きモデル（VibeVoice-ASR-Streaming）用。

``StreamingASRService`` は VAD で発話ごとに区切って認識するが、話者番号は 1 本の接続の
中でしか一貫しない。そこで受信した音声を区切らずに送り続け、届いた差分テキストを
話者ごとの行に組み立てる。公開 API は ``StreamingASRService`` と同じ。

    push_audio(chunk) → _queue → 送信スレッド ⇄ audio.cpp サーバー
                                 受信スレッド → SpeakerLineAssembler → get_results()

サーバーが落ちていても音声の配信には影響させない。間隔を空けて接続し直す
（話者番号は接続ごとに振り直される）。
"""
import asyncio
import threading
from collections import deque

from loguru import logger

from fm_radio_station.asr_core.asr import ASRBackend
from fm_radio_station.asr_core.asr.audio_cpp import (
    CHUNK_SEC,
    LOOKAHEAD_SEC,
    AudioCppError,
    AudioCppStream,
    audio_cpp_available,
)
from fm_radio_station.asr_core.config import ASRConfig
from fm_radio_station.asr_core.results import ASRResult
from fm_radio_station.asr_core.speaker_text import SpeakerLine, SpeakerLineAssembler

_BYTES_PER_SAMPLE = 2
_CLOSE_TIMEOUT_SEC = 3.0
_RETRY_MAX_SEC = 30.0


class ContinuousASRService:
    def __init__(
        self,
        config: ASRConfig | None = None,
        *,
        backend: ASRBackend | None = None,
        retry_sec: float = 1.0,
    ):
        """``backend`` を渡すと、接続の前に読み込み（``start``）、閉じるときに ``close`` を呼ぶ。

        ``retry_sec`` は切断後、最初に接続し直すまでの間隔（失敗が続くと倍々に延ばす）。
        """
        self._backend = backend
        self._cfg = config or ASRConfig(asr_model="vibevoice-asr-streaming-7b")
        self._retry_sec = retry_sec
        self._max_backlog = int(self._cfg.live_max_backlog_sec * self._cfg.sample_rate)
        # 以下は _cond で守る
        self._cond = threading.Condition()
        self._queue: deque[tuple[int, bytes]] = deque()  # (先頭サンプル位置, PCM)
        self._queued = 0  # _queue にあるサンプル数
        self._received = 0  # push_audio で受け取った累計サンプル数
        self._finishing = False
        self._aborted = False
        self._dropping = False
        self._stream: AudioCppStream | None = None
        self._results: list[ASRResult] = []
        self._next_id = 0
        self._sent = 0  # サーバーへ送り終えた位置（ストリーム先頭からのサンプル数）
        self._worker: threading.Thread | None = None

    # ------------------------------------------------------------------ 公開 API
    async def start(self) -> None:
        """接続スレッドを起動する。モデルの読み込みやサーバーの起動は待たない。"""
        if self._worker is not None:
            return
        if not audio_cpp_available(self._cfg):
            raise RuntimeError(
                f"モデル {self._cfg.asr_model} が未配置です（scripts/install_models.sh を参照）"
            )
        self._worker = threading.Thread(target=self._run, name="asr-continuous", daemon=True)
        self._worker.start()

    async def push_audio(self, chunk: bytes) -> None:
        """生の little-endian int16 PCM バイト列を投入する（安価・即 return）。"""
        if self._worker is None:
            raise RuntimeError("start() を先に呼んでください")
        samples = len(chunk) // _BYTES_PER_SAMPLE
        with self._cond:
            self._queue.append((self._received, chunk[: samples * _BYTES_PER_SAMPLE]))
            self._received += samples
            self._queued += samples
            if self._queued > self._max_backlog:
                if not self._dropping:
                    logger.warning("[asr_core] 認識が追いつかないため、古い音声を読み飛ばします")
                self._dropping = True
                while self._queued > self._max_backlog and len(self._queue) > 1:
                    self._queued -= len(self._queue.popleft()[1]) // _BYTES_PER_SAMPLE
            self._cond.notify_all()

    async def get_results(self) -> list[ASRResult]:
        """たまっている認識結果を回収する。``aclose()`` の後でも回収できる。"""
        with self._cond:
            results, self._results = self._results, []
        return results

    async def aclose(self) -> None:
        """送信済みの音声の結果を短時間だけ待って閉じる。"""
        if self._worker is None:
            return
        with self._cond:
            self._finishing = True
            self._cond.notify_all()
        await asyncio.to_thread(self._worker.join, _CLOSE_TIMEOUT_SEC)
        if self._worker.is_alive():
            # モデルの読み込み中・他のリクエスト待ちなど。待たずに打ち切る。
            self.close_backend()
            await asyncio.to_thread(self._worker.join, _CLOSE_TIMEOUT_SEC)
        self._worker = None
        if self._backend is not None:
            self._backend.close()

    def close_backend(self) -> None:
        """接続を切って認識を打ち切る。どのスレッドからでも呼べる。"""
        with self._cond:
            self._aborted = True
            stream = self._stream
            self._cond.notify_all()
        if stream is not None:
            stream.close()

    # ------------------------------------------------------------------ 内部
    def _run(self) -> None:
        """接続を保ち、切れたら間隔を空けてつなぎ直す（スレッド本体）。"""
        delay = self._retry_sec
        while True:
            sent_before = self._sent
            try:
                if self._backend is not None:
                    self._backend.start()
                self._run_stream()
                return
            except RuntimeError as e:  # AudioCppError を含む
                with self._cond:
                    if self._aborted or self._finishing:
                        return
                    if self._sent > sent_before:
                        delay = self._retry_sec
                    logger.warning(f"[asr_core] {e}。{delay:.0f} 秒後に接続し直します")
                    self._cond.wait_for(lambda: self._aborted or self._finishing, timeout=delay)
                    if self._aborted or self._finishing:
                        return
                delay = min(delay * 2, _RETRY_MAX_SEC)

    def _run_stream(self) -> None:
        """リクエスト 1 本を、終了の指示か失敗まで続ける。"""
        stream = AudioCppStream(self._cfg)
        with self._cond:
            self._stream = stream
            aborted = self._aborted
        failure: list[AudioCppError] = []
        reader = threading.Thread(
            target=self._read, args=(stream, failure), name="asr-continuous-read", daemon=True
        )
        try:
            if aborted:
                raise AudioCppError("認識を中止しました")
            reader.start()
            while (item := self._next_audio(failure)) is not None:
                position, pcm = item
                stream.send(pcm)
                self._sent = position + len(pcm) // _BYTES_PER_SAMPLE
            if not failure:
                stream.finish()
                reader.join()
        except AudioCppError as e:
            failure.append(e)
        finally:
            stream.close()
            if reader.ident is not None:
                reader.join()
            with self._cond:
                self._stream = None
        if failure:
            # 送信の失敗より、サーバーが返した理由（先に記録される）を優先して伝える
            raise failure[0]

    def _next_audio(self, failure: list[AudioCppError]) -> tuple[int, bytes] | None:
        """次に送る音声を返す。終了の指示か受信側の失敗があれば None。"""
        with self._cond:
            self._cond.wait_for(
                lambda: self._queue or self._finishing or self._aborted or failure
            )
            # 閉じるときは残りを送らない。送り終えるまで停止や選局を待たせてしまう。
            if self._finishing or self._aborted or failure:
                return None
            item = self._queue.popleft()
            self._queued -= len(item[1]) // _BYTES_PER_SAMPLE
            if not self._queue:
                self._dropping = False
            return item

    def _read(self, stream: AudioCppStream, failure: list[AudioCppError]) -> None:
        """差分テキストを読み、行にまとめて結果に積む（受信スレッド本体）。"""
        assembler = SpeakerLineAssembler()
        t_last = self._sent / self._cfg.sample_rate
        try:
            for delta in stream.deltas():
                # 時刻は返ってこないので、送り終えた位置から逆算する（約 3 秒単位の目安）
                t_end = max(t_last, self._sent / self._cfg.sample_rate - LOOKAHEAD_SEC)
                self._publish(assembler.feed(delta, max(t_last, t_end - CHUNK_SEC), t_end))
                t_last = t_end
        except AudioCppError as e:
            with self._cond:
                failure.append(e)
                self._cond.notify_all()
            stream.close()  # 送信側がブロックしていれば抜けさせる
        self._publish(assembler.flush())

    def _publish(self, lines: list[SpeakerLine]) -> None:
        """確定した行を認識結果として積む。"""
        with self._cond:
            for line in lines:
                self._results.append(
                    ASRResult(
                        segment_id=self._next_id,
                        text=line.text,
                        is_final=True,
                        t_start=line.t_start,
                        t_end=line.t_end,
                        speaker=line.speaker,
                    )
                )
                self._next_id += 1
