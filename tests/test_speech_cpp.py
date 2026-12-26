"""SpeechCppBackend の検証（speech.cpp のバイナリとモデルは不要）。

``speech worker`` の JSON Lines を話す偽の実行ファイルを実プロセスとして起動し、
プロセスの再利用・再起動・終了を確認する。偽ワーカーの挙動は音声の先頭サンプル値で選ぶ。
"""
import json
import os
import stat
import sys
import threading
import time

import numpy as np
import pytest

import fm_radio_station.asr_core.config as config_module
from fm_radio_station.asr_core.asr import SpeechCppBackend, build_backend
from fm_radio_station.asr_core.config import ASRConfig

ECHO, ERROR, HANG, DIE = 1, 2, 3, 4  # 先頭サンプル値 → 偽ワーカーの挙動

_FAKE_WORKER = """#!{python}
import base64, json, os, struct, sys, time

def out(**message):
    print(json.dumps(message), flush=True)

with open({log!r}, "a") as f:
    f.write(json.dumps({{"pid": os.getpid(), "argv": sys.argv[1:]}}) + "\\n")
print("loading", file=sys.stderr, flush=True)
mode = {mode!r}
if mode == "fatal":
    out(type="fatal", error={{"code": "model_file", "option": None, "message": "bad gguf"}})
    sys.exit(1)
if mode == "slow":
    time.sleep(60)
out(type="ready", protocol=3 if mode == "old" else 4, version="0", defaults={{}}, model={{}})
pcm = b""
for line in sys.stdin:
    m = json.loads(line)
    if m["type"] == "chunk":
        pcm = base64.b64decode(m["pcm"])
        continue
    kind = struct.unpack("<h", pcm[:2])[0]
    if kind == 2:
        out(type="error", id=m["id"], error={{"code": "out_of_range", "option": "x", "message": "boom"}})
    elif kind == 3:
        time.sleep(60)
    elif kind == 4:
        print("crashed here", file=sys.stderr, flush=True)
        os._exit(9)
    else:
        out(type="progress", id=m["id"], done=0.5)
        text = json.dumps({{"pid": os.getpid(), "bytes": len(pcm), "request": m}})
        out(type="end", id=m["id"], text=" " + text + " ", stop="complete")
"""


@pytest.fixture
def make(tmp_path):
    """偽ワーカーを使う backend を作る。作った backend はテスト後に必ず閉じる。"""
    made = []
    log = tmp_path / "starts.jsonl"

    def _make(mode="ok", **overrides):
        path = tmp_path / f"speech-{mode}"
        path.write_text(_FAKE_WORKER.format(python=sys.executable, log=str(log), mode=mode))
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
        settings = {
            "asr_model": "haas-ja-v1.5",
            "speech_bin": str(path),
            "speech_model": "m.gguf",
            "speech_device": "auto",
            "speech_threads": 0,
            "asr_timeout_sec": 10.0,
            **overrides,
        }
        backend = SpeechCppBackend(ASRConfig(**settings))
        backend.starts = lambda: (  # type: ignore[attr-defined]
            [json.loads(ln) for ln in log.read_text().splitlines()] if log.exists() else []
        )
        made.append(backend)
        return backend

    yield _make
    for backend in made:
        backend.close()


def _audio(kind=ECHO, n=1600):
    samples = np.zeros(n, dtype=np.int16)
    samples[0] = kind
    return samples


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _wait_for(condition, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "条件が時間内に成立しない"
        time.sleep(0.01)


def test_reuses_one_process_and_passes_audio_and_options(make):
    backend = make(
        speech_language="ja",
        speech_options={"transcript_mode": "intended"},
        speech_device="cpu",
        speech_threads=4,
    )
    assert backend.starts() == []  # 生成しただけでは起動しない（可用性判定で使うため）
    first = json.loads(backend.transcribe(_audio(n=1600), 16000))
    second = json.loads(backend.transcribe(_audio(n=800), 16000))

    assert first["pid"] == second["pid"]
    assert (first["bytes"], second["bytes"]) == (3200, 1600)
    request = first["request"]
    assert request["sample_rate"] == 16000
    assert request["language"] == "ja"
    assert request["transcript_mode"] == "intended"
    assert request["id"] != second["request"]["id"]
    assert [s["argv"] for s in backend.starts()] == [
        ["worker", "m.gguf", "--device", "cpu", "--threads", "4"]
    ]


def test_start_preloads_the_worker(make):
    backend = make()
    backend.start()
    assert len(backend.starts()) == 1
    backend.transcribe(_audio(), 16000)
    assert len(backend.starts()) == 1


def test_request_error_keeps_the_worker(make):
    backend = make()
    with pytest.raises(RuntimeError, match="out_of_range.*boom"):
        backend.transcribe(_audio(ERROR), 16000)
    assert backend.transcribe(_audio(), 16000)
    assert len(backend.starts()) == 1


def test_timeout_kills_the_worker_and_the_next_segment_restarts_it(make):
    backend = make(asr_timeout_sec=2.0)
    backend.start()
    with pytest.raises(RuntimeError, match="2 秒以内"):
        backend.transcribe(_audio(HANG), 16000)
    assert not _alive(backend.starts()[0]["pid"])
    assert backend.transcribe(_audio(), 16000)
    assert len(backend.starts()) == 2


def test_crash_reports_stderr_and_the_next_segment_restarts(make):
    backend = make()
    with pytest.raises(RuntimeError, match="crashed here"):
        backend.transcribe(_audio(DIE), 16000)
    assert backend.transcribe(_audio(), 16000)
    assert len(backend.starts()) == 2


@pytest.mark.parametrize("mode, message", [("fatal", "bad gguf"), ("old", "プロトコル 3")])
def test_gives_up_after_repeated_start_failures(make, mode, message):
    backend = make(mode)
    for _ in range(3):
        assert backend.available
        with pytest.raises(RuntimeError, match=message):
            backend.transcribe(_audio(), 16000)
    assert not backend.available
    assert backend.transcribe(_audio(), 16000) == ""
    assert len(backend.starts()) == 3


def test_close_stops_the_process_and_is_final(make):
    backend = make()
    backend.start()
    pid = backend.starts()[0]["pid"]
    backend.close()
    backend.close()
    assert not _alive(pid)
    assert backend.transcribe(_audio(), 16000) == ""
    assert len(backend.starts()) == 1


@pytest.mark.parametrize("mode", ["ok", "slow"])  # 認識の途中 / モデル読み込みの途中
def test_close_interrupts_work_in_progress(make, mode):
    backend = make(mode, asr_timeout_sec=60.0)
    results = []
    thread = threading.Thread(
        target=lambda: results.append(backend.transcribe(_audio(HANG), 16000)), daemon=True
    )
    thread.start()
    _wait_for(backend.starts)
    time.sleep(0.2)
    backend.close()
    thread.join(timeout=5.0)
    assert results == [""]
    assert not _alive(backend.starts()[0]["pid"])


@pytest.mark.parametrize("overrides", [{"speech_bin": "no-such-speech"}, {"speech_model": ""}])
def test_disabled_without_binary_or_model(make, overrides):
    backend = make(**overrides)
    assert backend.available is False
    backend.start()
    assert backend.transcribe(_audio(), 16000) == ""
    assert backend.starts() == []


# --- 設定（asr_model → プロファイル） ---

def test_haas_is_the_default_model(monkeypatch, tmp_path):
    assert config_module._ASR_DEFAULTS["model"] == "haas-ja-v1.5"
    monkeypatch.setenv("ASR_CONFIG", str(tmp_path / "missing.yaml"))
    assert config_module._load_asr_config()["model"] == "haas-ja-v1.5"
    monkeypatch.delenv("ASR_CONFIG")
    shipped = os.path.join(os.path.dirname(__file__), "..", "config", "asr.yaml")
    monkeypatch.setenv("ASR_CONFIG", shipped)
    assert config_module._load_asr_config()["model"] == "haas-ja-v1.5"


@pytest.mark.parametrize(
    "model, filename",
    [
        ("haas-ja-v1.5", "Haas-629M-ja-v1.5-Q8_0.gguf"),
        ("parakeet-tdt-0.6b-ja", "parakeet-tdt_ctc-0.6B-ja-Q8_0.gguf"),
        ("nemotron-3.5-asr-streaming-0.6b", "nemotron-3.5-asr-streaming-0.6B-Q8_0.gguf"),
        ("qwen3-asr-1.7b", "Qwen3-ASR-1.7B-Q8_0.gguf"),
    ],
)
def test_every_profile_resolves_to_a_speech_cpp_model(monkeypatch, tmp_path, model, filename):
    monkeypatch.delenv("SPEECH_CPP_MODEL", raising=False)
    monkeypatch.setattr(config_module, "_DEFAULT_MODELS_DIR", str(tmp_path))
    assert ASRConfig(asr_model=model).speech_model == ""  # 未配置なら無効化される

    path = tmp_path / "speech.cpp" / filename
    path.parent.mkdir()
    path.touch()
    cfg = ASRConfig(asr_model=model)
    assert cfg.speech_model == str(path)
    assert cfg.speech_language
    assert isinstance(build_backend(cfg), SpeechCppBackend)


def test_paths_can_be_overridden_by_environment(monkeypatch):
    monkeypatch.setenv("SPEECH_CPP_BIN", "/opt/speech")
    monkeypatch.setenv("SPEECH_CPP_MODEL", "/opt/x.gguf")
    cfg = ASRConfig()
    assert (cfg.speech_bin, cfg.speech_model) == ("/opt/speech", "/opt/x.gguf")
