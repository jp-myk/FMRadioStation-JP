"""再生中の切断と再接続の検証。受信機だけを偽物にし、FIFO・ffmpeg・HTTP は本物を使う。"""
import http.client
import shutil
import threading
import time

import pytest

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg が必要")
STATION = "FMT"


class FakeReceiver:
    """実際の受信機と同じく、止めるまで FIFO に PCM を書き続ける。"""

    running = 0
    silent = False  # True なら 1 バイトも出さない（チューナーの不調）

    def __init__(self, freq, sdr_rate, fifo_path, desired_audio_rate=16000, gain=40):
        self._path = fifo_path
        self._stop = threading.Event()

    def start(self):
        FakeReceiver.running += 1
        self._fifo = open(self._path, "wb", buffering=0)  # noqa: SIM115 - _run が閉じる
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self):
        try:
            while not self._stop.is_set():
                if FakeReceiver.silent:
                    time.sleep(0.01)
                else:
                    self._fifo.write(b"\x01\x02" * 1600)
                    time.sleep(0.005)
        except OSError:
            pass
        finally:
            self._fifo.close()

    def stop(self):
        self._stop.set()

    def wait(self):
        self._thread.join()  # GNU Radio と同じく、書き込みが詰まっていれば戻らない
        FakeReceiver.running -= 1


@pytest.fixture
def connect(webui, base_url, monkeypatch):
    monkeypatch.setattr(webui, "StreamingFMReceiver", FakeReceiver)
    monkeypatch.setattr(webui, "StreamingAMReceiver", FakeReceiver)
    monkeypatch.setattr(webui, "_ASR_ENABLED", False)
    monkeypatch.setattr(FakeReceiver, "running", 0)
    monkeypatch.setattr(FakeReceiver, "silent", False)
    host = base_url.removeprefix("http://")
    opened = []

    def open_stream(client="tab-1", agent="iPhone Safari", timeout=10):
        conn = http.client.HTTPConnection(host, timeout=timeout)
        opened.append(conn)
        conn.request(
            "GET", f"/stream/{STATION}?asr=0&client={client}", headers={"User-Agent": agent}
        )
        response = conn.getresponse()
        return conn, response

    yield open_stream
    for conn in opened:
        conn.close()
    _released(webui)


def _released(webui, timeout=8.0):
    """チューナーが解放されるのを待つ。"""
    if not webui._sdr_lock.acquire(timeout=timeout):
        return False
    webui._sdr_lock.release()
    return True


def _close(conn, response):
    response.close()
    conn.close()


@pytest.mark.parametrize("agent", ["iPhone Safari", "Android Chrome Safari"])
@pytest.mark.parametrize("silent", [False, True])
def test_tuner_is_released_when_the_client_disappears(connect, webui, agent, silent, monkeypatch):
    monkeypatch.setattr(FakeReceiver, "silent", silent)
    conn, response = connect(agent=agent)
    assert response.status == 200
    if not silent:
        assert response.read(10)
    _close(conn, response)
    assert _released(webui), "切断後もチューナーをつかんだまま"
    assert FakeReceiver.running == 0 and webui._active_streamers == {}


def test_same_player_can_connect_again_while_the_first_is_open(connect, webui):
    """iPhone は再生の開始時に、前の接続を閉じきる前にもう一度つなぐ。"""
    first, r1 = connect()
    assert r1.status == 200 and r1.read(10)
    second, r2 = connect()
    assert r2.status == 200 and r2.read(5000)
    _close(first, r1)
    time.sleep(0.5)  # 古い接続の後始末が、新しい配信を壊さない
    assert r2.read(5000) and FakeReceiver.running == 1 and STATION in webui._active_streamers
    _close(second, r2)
    assert _released(webui)


def test_takes_over_from_a_player_that_stopped_reading(connect, webui):
    """回線が切れて受け取られないまま残った配信からも、引き継げる。"""
    connect()
    time.sleep(4)  # 読まないので、送信側のバッファまで埋まる
    second, r2 = connect()
    assert r2.status == 200 and r2.read(5000)
    assert FakeReceiver.running == 1
    _close(second, r2)
    assert _released(webui)


def test_another_device_does_not_take_the_tuner(connect, webui):
    _, r1 = connect(client="tab-1")
    assert r1.read(10)
    _, r2 = connect(client="tab-2")
    assert r2.status == 409
    assert r1.read(5000) and FakeReceiver.running == 1


def test_waits_for_a_slow_release(connect, webui):
    """受信機の停止に時間がかかっても、以前の 3 秒では諦めない。"""
    webui._sdr_lock.acquire()
    timer = threading.Timer(4.0, webui._sdr_lock.release)
    timer.start()
    _, response = connect(timeout=15)
    timer.join()
    assert response.status == 200
