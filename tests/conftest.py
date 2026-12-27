"""webui を本物の HTTP サーバーとして動かすテスト用の fixture。"""
import sys
import threading
import time
import types

import pytest


@pytest.fixture(autouse=True, scope="session")
def _no_real_audio_cpp_server():
    """手元で動いている本物の audio.cpp サーバーに、テストから解放などを頼まないようにする。"""
    mp = pytest.MonkeyPatch()
    mp.setenv("AUDIO_CPP_URL", "http://127.0.0.1:9")
    yield
    mp.undo()


@pytest.fixture(scope="module")
def webui(tmp_path_factory):
    """実データに触れない場所で webui を読み込む（GNU Radio が無ければ受信部だけ偽物にする）。"""
    root = tmp_path_factory.mktemp("webui")
    mp = pytest.MonkeyPatch()
    for name in ["DATA_DIR", "RECORDINGS_DIR", "LOG_DIR"]:
        mp.setenv(name, str(root / name.lower()))
    mp.setenv("MODELS_DIR", str(root / "models"))
    name = "fm_radio_station.radio_core.receivers"
    try:
        __import__(name)
    except ImportError:
        stub = types.ModuleType(name)
        stub.__getattr__ = lambda attr: type(attr, (), {})
        mp.setitem(sys.modules, name, stub)
    mp.delitem(sys.modules, "fm_radio_station.apps.webui", raising=False)
    from fm_radio_station.apps import webui

    yield webui
    sys.modules.pop("fm_radio_station.apps.webui", None)
    mp.undo()


@pytest.fixture(scope="module")
def base_url(webui):
    import uvicorn

    server = uvicorn.Server(uvicorn.Config(webui.app, host="127.0.0.1", port=0, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.01)
    yield f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
    server.should_exit = True
    thread.join(5)
