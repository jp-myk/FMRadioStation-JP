"""切断を確実に検知して後始末をするストリーミング応答。"""
from collections.abc import Callable, Generator

import anyio
from starlette.concurrency import run_in_threadpool
from starlette.responses import StreamingResponse
from starlette.types import Receive, Scope, Send


class CleanupStreamingResponse(StreamingResponse):
    """応答が終わるとき（クライアントの切断を含む）に必ず ``on_close`` を呼ぶ。

    ``StreamingResponse`` は切断されると同期ジェネレータを途中で放置するため、その
    ``finally`` に書いた後始末がいつ動くか分からない。チューナーを握ったままになり、
    次の再生が「使用中」で断られる原因になる。
    """

    def __init__(self, content: Generator[bytes, None, None], on_close: Callable[[], None], **kw):
        """``on_close`` は別スレッドから複数回呼ばれることがある。何度呼んでも安全なこと。"""
        super().__init__(content, **kw)
        self._content = content
        self._on_close = on_close

    async def listen_for_disconnect(self, receive: Receive) -> None:
        """切断を待ち、先に音源を止める（データ待ちで止まっている読み出しを抜けさせる）。"""
        await super().listen_for_disconnect(receive)
        await run_in_threadpool(self._on_close)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """応答を送り、どう終わっても後始末をしてから戻る。"""
        try:
            await super().__call__(scope, receive, send)
        finally:
            with anyio.CancelScope(shield=True):
                await run_in_threadpool(self._finish)

    def _finish(self) -> None:
        """音源を止め、ジェネレータの ``finally``（ffmpeg の終了など）を動かす。"""
        try:
            self._on_close()
        finally:
            self._content.close()
