"""連続認識（audio.cpp）の検証。実サーバーの代わりに、同じ形式で応答する HTTP サーバーを使う。"""
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import numpy as np
import pytest

from fm_radio_station.asr_core.asr.audio_cpp import AudioCppError, AudioCppStream
from fm_radio_station.asr_core.config import ASRConfig
from fm_radio_station.asr_core.continuous_service import ContinuousASRService
from fm_radio_station.asr_core.runner import ThreadedASRSession

MODEL = "vibevoice-asr-streaming-7b"


class FakeServer:
    """リクエストごとに ``script(handler, read_chunk, delta)`` を実行する。"""

    def __init__(self, script):
        self.requests = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_POST(self):
                outer.requests.append(parse_qs(urlsplit(self.path).query))

                def read_chunk():
                    size = int(self.rfile.readline().strip() or b"0", 16)
                    data = self.rfile.read(size)
                    self.rfile.readline()
                    return data

                def event(obj):
                    data = b"data: " + (obj if isinstance(obj, bytes) else json.dumps(obj).encode()) + b"\n\n"
                    self.wfile.write(b"%x\r\n" % len(data) + data + b"\r\n")
                    self.wfile.flush()

                def headers():
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()

                self.close_connection = True
                try:
                    script(len(outer.requests), self, headers, read_chunk, event)
                except OSError:
                    pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def serve():
    servers = []

    def start(script):
        servers.append(FakeServer(script))
        return servers[-1]

    yield start
    for s in servers:
        s.close()


@pytest.fixture
def cfg(tmp_path):
    model = tmp_path / "m.gguf"
    model.write_bytes(b"x")

    def make(url, **kw):
        return ASRConfig(asr_model=MODEL, audio_cpp_url=url, speech_model=str(model), **kw)

    return make


def _delta(text):
    return {"type": "transcript.text.delta", "delta": text}


def _echo(n, handler, headers, read_chunk, event):
    """受信のたびに 1 つ返し、終端で done を返す。"""
    headers()
    i = 0
    while read_chunk():
        event(_delta(f"Speaker {i % 2}: 発言{i}。"))
        i += 1
    event({"type": "transcript.text.done", "text": ""})
    event(b"[DONE]")


def _pcm(sec):
    return np.zeros(int(sec * 16000), dtype=np.int16).tobytes()


def _wait(poll, count, timeout=5.0):
    got, end = [], time.time() + timeout
    while len(got) < count and time.time() < end:
        got += poll()
        time.sleep(0.01)
    return got


def test_profile_selects_continuous_backend(monkeypatch):
    monkeypatch.setenv("SPEECH_CPP_MODEL", "/somewhere/haas.gguf")
    c = ASRConfig(asr_model=MODEL)
    assert c.backend == "audio_cpp" and c.is_continuous
    assert c.speech_model != "/somewhere/haas.gguf"  # speech.cpp 用の上書きは効かない
    haas = ASRConfig(asr_model="haas-ja-v1.5")
    assert not haas.is_continuous and haas.speech_model == "/somewhere/haas.gguf"


def test_results_arrive_while_audio_is_still_being_sent(serve, cfg):
    server = serve(_echo)
    session = ThreadedASRSession(cfg(server.url, speech_options={"prompt": "東京 FM"}))
    session.start()
    try:
        assert isinstance(session._service, ContinuousASRService)
        session.feed(_pcm(3))
        first = _wait(session.poll, 1)
        session.feed(_pcm(3))
        second = _wait(session.poll, 1)
    finally:
        session.stop()
    assert [(r.segment_id, r.speaker, r.text) for r in first + second] == [
        (0, "0", "発言0。"), (1, "1", "発言1。")
    ]
    assert first[0].t_start <= first[0].t_end <= second[0].t_start <= second[0].t_end <= 6.0
    assert server.requests[0] == {
        "model": [MODEL], "sample_rate": ["16000"], "channels": ["1"],
        "sample_format": ["s16le"], "prompt": ["東京 FM"],
    }


@pytest.mark.parametrize("failure", ["error_event", "drop", "busy"])
def test_reconnects_after_failure(serve, cfg, failure):
    def script(n, handler, headers, read_chunk, event):
        if n > 1:
            return _echo(n, handler, headers, read_chunk, event)
        if failure == "busy":
            read_chunk()
            handler.send_error(503, "server_busy")
            return
        headers()
        read_chunk()
        event(_delta("Speaker 0: 途中"))
        if failure == "error_event":
            event({"type": "error", "error": {"message": "boom"}})
        else:
            handler.connection.shutdown(socket.SHUT_RDWR)

    server = serve(script)
    session = ThreadedASRSession(cfg(server.url))
    session.start()
    session._service._retry_sec = 0.05
    try:
        session.feed(_pcm(1))
        expected = [] if failure == "busy" else ["途中"]
        got = _wait(session.poll, len(expected))
        assert [r.text for r in got] == expected  # 切れる前に届いた分は失われない
        got = []
        end = time.time() + 5
        while not got and time.time() < end:
            session.feed(_pcm(0.5))
            time.sleep(0.05)
            got = session.poll()
    finally:
        session.stop()
    assert got and got[0].speaker == "0" and len(server.requests) == 2


def test_server_down_does_not_break_the_session(cfg):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    session = ThreadedASRSession(cfg(f"http://127.0.0.1:{port}"))
    session.start()
    session.feed(_pcm(1))
    assert session.poll() == []
    t = time.time()
    session.stop()
    assert time.time() - t < 2


def test_stop_does_not_wait_for_a_silent_server(serve, cfg, monkeypatch):
    """モデルの読み込み中や他のリクエスト待ちで応答が無くても、停止は待たされない。"""
    import fm_radio_station.asr_core.continuous_service as mod

    monkeypatch.setattr(mod, "_CLOSE_TIMEOUT_SEC", 0.2)
    release = threading.Event()
    server = serve(lambda *a: release.wait(20))
    session = ThreadedASRSession(cfg(server.url))
    session.start()
    session.feed(_pcm(1))
    time.sleep(0.1)
    worker, loop_thread = session._service._worker, session._thread
    t = time.time()
    session.stop()
    release.set()
    assert time.time() - t < 2
    assert not worker.is_alive() and not loop_thread.is_alive()


def test_old_audio_is_dropped_when_recognition_falls_behind(cfg):
    import asyncio

    async def run():
        service = ContinuousASRService(cfg("http://127.0.0.1:9", live_max_backlog_sec=5.0))
        service._worker = threading.Thread()  # 接続せず、キューの動きだけを見る
        for _ in range(20):
            await service.push_audio(_pcm(1))
        return service

    service = asyncio.run(run())
    assert service._queued == 5 * 16000
    assert [pos // 16000 for pos, _ in service._queue] == [15, 16, 17, 18, 19]


def test_start_fails_when_the_model_is_missing():
    session = ThreadedASRSession(ASRConfig(asr_model=MODEL, speech_model="/nonexistent.gguf"))
    with pytest.raises(RuntimeError, match="未配置"):
        session.start()


def test_stream_reports_truncated_response(serve, cfg):
    def script(n, handler, headers, read_chunk, event):
        headers()
        event(_delta("あ"))
        handler.connection.shutdown(socket.SHUT_RDWR)

    stream = AudioCppStream(cfg(serve(script).url))
    deltas = stream.deltas()
    assert next(deltas) == "あ"
    with pytest.raises(AudioCppError):
        next(deltas)
    stream.close()
    stream.close()
