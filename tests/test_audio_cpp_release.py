"""audio.cpp サーバーのモデルを、確実に解放できるかの検証。

偽サーバーは実サーバー（v0.9.9）と同じく、接続を切られても読み込みを最後まで続け、
読み込みの途中で解放を頼まれると、何もせずに成功と答える。
"""
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from fm_radio_station.asr_core import asr
from fm_radio_station.asr_core.asr import audio_cpp
from fm_radio_station.asr_core.asr.audio_cpp import (
    AudioCppError,
    AudioCppModel,
    AudioCppStream,
)
from fm_radio_station.asr_core.config import ASRConfig

MODEL = "vibevoice-asr-streaming-7b"


class LifecycleServer:
    def __init__(self, load_sec=0.0):
        self.loaded = False
        self.load_sec = load_sec
        self.unload_status = 200
        self.drop = 0  # この回数だけ、応答せずに接続を切る
        self.unloads = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                if self.path.endswith("/unload_models"):
                    outer.unloads += 1
                    self.rfile.read(int(self.headers["Content-Length"]))
                    if outer.drop:
                        outer.drop -= 1
                        self.connection.shutdown(socket.SHUT_RDWR)
                        return
                    unloaded, outer.loaded = [MODEL] if outer.loaded else [], False
                    body = json.dumps({"unloaded": unloaded, "not_found": []}).encode()
                    self.send_response(outer.unload_status)
                    self.end_headers()
                    self.wfile.write(body)
                    return
                time.sleep(outer.load_sec)
                outer.loaded = True
                try:
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'data: {"type":"transcript.text.done","text":""}\n\n')
                except OSError:
                    pass

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.http.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.http.server_address[1]}"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def close(self):
        self.http.shutdown()
        self.http.server_close()


@pytest.fixture
def server():
    server = LifecycleServer()
    yield server
    server.close()


@pytest.fixture
def config(server, tmp_path):
    model = tmp_path / "m.gguf"
    model.write_bytes(b"x")
    return ASRConfig(asr_model=MODEL, audio_cpp_url=server.url, speech_model=str(model))


def test_release_unloads_and_returns_at_once_when_nothing_is_loaded(server, config):
    model = AudioCppModel(config)
    model.start()
    assert server.loaded
    model.release()
    assert not server.loaded
    started = time.monotonic()
    model.release()  # サーバーが自分で解放した後など
    assert time.monotonic() - started < 0.15 and server.unloads == 2


def test_release_waits_for_a_load_that_outlives_its_request(server, config):
    server.load_sec = 0.5
    AudioCppStream(config).close()  # 読み込みの途中で字幕を止めた
    AudioCppModel(config).release()
    time.sleep(0.5)
    assert not server.loaded


def test_release_does_not_wait_after_the_server_refused_the_request(config):
    dead = ASRConfig(asr_model=MODEL, audio_cpp_url="http://127.0.0.1:9", speech_model=config.speech_model)
    with pytest.raises(AudioCppError):
        AudioCppStream(dead)
    assert dead.audio_cpp_url not in audio_cpp._maybe_loading
    AudioCppModel(dead).release()  # サーバーが無ければ、載っていない


def test_release_fails_when_the_server_does_not_answer(config, monkeypatch):
    monkeypatch.setattr(audio_cpp, "_UNLOAD_TIMEOUT_SEC", 0.1)
    with socket.create_server(("127.0.0.1", 0)) as hung:
        stuck = ASRConfig(
            asr_model=MODEL,
            audio_cpp_url=f"http://127.0.0.1:{hung.getsockname()[1]}",
            speech_model=config.speech_model,
        )
        with pytest.raises(AudioCppError, match="応答しない"):
            AudioCppModel(stuck).release()
        AudioCppModel(stuck).close()  # close は例外を出さない


def test_release_retries_dropped_connections_but_not_forever(server, config, monkeypatch):
    server.loaded, server.drop = True, 1
    AudioCppModel(config).release()
    assert not server.loaded
    monkeypatch.setattr(audio_cpp, "_UNLOAD_RETRY_SEC", 0.0)
    server.loaded, server.unload_status = True, 500
    with pytest.raises(AudioCppError, match="HTTP 500"):
        AudioCppModel(config).release()


def test_only_other_models_on_the_server_are_released(server, config, monkeypatch, tmp_path):
    monkeypatch.setenv("AUDIO_CPP_URL", server.url)
    monkeypatch.setattr("fm_radio_station.asr_core.config._DEFAULT_MODELS_DIR", str(tmp_path))
    server.loaded = True
    asr.release_other_models(ASRConfig(asr_model="haas-ja-v1.5"))
    assert server.unloads == 0  # VibeVoice を導入していなければ、サーバーに触れない
    path = tmp_path / "audio.cpp/vibevoice-asr-streaming-7b-q4_k.gguf"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"x")
    asr.release_other_models(ASRConfig(asr_model=MODEL))
    assert server.loaded
    asr.release_other_models(ASRConfig(asr_model="haas-ja-v1.5"))
    assert not server.loaded
