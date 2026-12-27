"""「詳細設定」のモデル切り替え API と、再生中の字幕の引き継ぎの検証。"""
import json
import time
import urllib.error
import urllib.request

import numpy as np
import pytest


class Client:
    """本物の HTTP で呼ぶ小さなクライアント（テスト用の追加依存を増やさないため）。"""

    def __init__(self, base):
        self._base = base

    def _send(self, method, path, body=None):
        request = urllib.request.Request(
            self._base + path,
            method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as r:
                return Response(r.status, r.read().decode())
        except urllib.error.HTTPError as e:
            return Response(e.code, e.read().decode())

    def get(self, path):
        return self._send("GET", path)

    def put(self, path, json):
        return self._send("PUT", path, json)


class Response:
    def __init__(self, status_code, text):
        self.status_code = status_code
        self.text = text

    def json(self):
        return json.loads(self.text)


@pytest.fixture
def client(webui, base_url, monkeypatch, tmp_path):
    from fm_radio_station.asr_core import ModelManager
    from fm_radio_station.asr_core.asr import ASRBackend

    monkeypatch.setenv("SETTINGS_FILE", str(tmp_path / "settings.json"))

    class Backend(ASRBackend):
        def __init__(self, config):
            self.config = config

        def transcribe(self, samples, sample_rate):
            return self.config.asr_model

    def check(config):
        return "モデルが未取得です" if config.asr_model == "qwen3-asr-1.7b" else None

    monkeypatch.setattr(webui, "_asr_models", ModelManager(build=Backend, check=check))
    monkeypatch.setattr(webui, "_ASR_ENABLED", True)
    yield Client(base_url)
    webui._stop_asr()


def _wait_ready(client):
    for _ in range(300):
        data = client.get("/api/settings/asr").json()
        if data["state"] != "switching":
            return data
        time.sleep(0.01)
    raise AssertionError("切り替えが終わらない")


def test_page_and_menu(client):
    page = client.get("/settings")
    assert page.status_code == 200 and "字幕設定" in page.text
    assert 'href="/settings"' in client.get("/recording").text


def test_status_lists_models(client):
    data = client.get("/api/settings/asr").json()
    models = {m["id"]: m for m in data["models"]}
    assert data["model"] == "haas-ja-v1.5" and data["state"] == "unloaded"
    assert models["vibevoice-asr-streaming-7b"]["speakers"] is True
    assert models["haas-ja-v1.5"]["speakers"] is False
    assert models["qwen3-asr-1.7b"]["unavailable_reason"] == "モデルが未取得です"
    assert all(m["label"] and m["description"] for m in models.values())


def test_change_is_applied_and_saved(client, tmp_path):
    response = client.put("/api/settings/asr", json={"model": "parakeet-tdt-0.6b-ja"})
    assert response.status_code == 202
    data = _wait_ready(client)
    assert (data["model"], data["state"], data["error"]) == ("parakeet-tdt-0.6b-ja", "ready", None)
    assert json.loads((tmp_path / "settings.json").read_text()) == {"asr_model": "parakeet-tdt-0.6b-ja"}


def test_rejections(client, webui):
    assert client.put("/api/settings/asr", json={"model": "nope"}).status_code == 400
    assert client.put("/api/settings/asr", json={}).status_code == 422
    response = client.put("/api/settings/asr", json={"model": "qwen3-asr-1.7b"})
    assert response.status_code == 409 and response.json()["error"] == "モデルが未取得です"
    webui._asr_models.begin_job()
    response = client.put("/api/settings/asr", json={"model": "parakeet-tdt-0.6b-ja"})
    assert response.status_code == 409 and "字幕生成中" in response.json()["error"]


def test_switch_during_playback_keeps_captions_and_continues(client, webui, monkeypatch):
    """放送中に変更しても、それまでの字幕を残したまま新しいモデルの字幕が続く。"""
    from fm_radio_station.asr_core import service

    class Vad:
        def __init__(self, config):
            pass

        def probability(self, frame):
            return 1.0 if np.abs(frame).mean() > 100 else 0.0

    monkeypatch.setattr(service, "SileroVad", Vad)
    speech = np.full(16000, 8000, dtype=np.int16).tobytes()
    silence = np.zeros(16000, dtype=np.int16).tobytes()

    def play_until(count):
        for _ in range(100):
            webui._on_pcm(speech)
            webui._on_pcm(silence)
            data = client.get("/api/transcript/FMT").json()
            if len(data["segments"]) >= count:
                return data
            time.sleep(0.02)
        raise AssertionError(data)

    webui._start_asr("FMT")
    before = play_until(1)
    client.put("/api/settings/asr", json={"model": "parakeet-tdt-0.6b-ja"})
    assert client.get("/api/transcript/FMT").json()["available"] is True  # 画面の字幕を消させない
    _wait_ready(client)
    count = len(client.get("/api/transcript/FMT").json()["segments"])
    after = play_until(count + 1)["segments"]
    assert after[: len(before["segments"])] == before["segments"]
    assert after[-1]["text"] == "parakeet-tdt-0.6b-ja" and after[-1]["speaker"] is None
    assert [s["segment_id"] for s in after] == list(range(len(after)))
    assert [s["t_start"] for s in after] == sorted(s["t_start"] for s in after)


def test_stopped_playback_does_not_restart_captions(client, webui):
    webui._start_asr("FMT")
    webui._stop_asr()
    client.put("/api/settings/asr", json={"model": "parakeet-tdt-0.6b-ja"})
    _wait_ready(client)
    time.sleep(0.05)
    assert webui._asr_session is None


@pytest.mark.parametrize("content", ["{broken", "[]", ""])
def test_broken_settings_file_is_ignored(content, tmp_path, monkeypatch):
    from fm_radio_station.settings import load_settings, save_setting

    path = tmp_path / "s.json"
    path.write_text(content)
    monkeypatch.setenv("SETTINGS_FILE", str(path))
    assert load_settings() == {}
    save_setting("asr_model", "x")
    save_setting("other", 1)
    assert load_settings() == {"asr_model": "x", "other": 1}
