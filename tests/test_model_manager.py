"""ModelManager（モデルを同時に 1 つだけ載せる）の検証。"""
import threading
import time

import numpy as np
import pytest

from fm_radio_station.asr_core.asr import ASRBackend
from fm_radio_station.asr_core.model_manager import ModelManager, SwitchRejected

HAAS, PARAKEET, QWEN = "haas-ja-v1.5", "parakeet-tdt-0.6b-ja", "qwen3-asr-1.7b"
AUDIO = np.zeros(1600, dtype=np.int16)


class World:
    """載っているモデルを数え、読み込みと解放の順序を記録する。"""

    def __init__(self):
        self.log = []
        self.resident = 0
        self.max_resident = 0
        self.broken = set()
        self.missing = {}
        self.leftover = None
        self.server_hung = False
        self.load_gate = threading.Event()
        self.load_gate.set()

    def build(self, config):
        world = self

        class Backend(ASRBackend):
            loaded = False

            def start(self):
                world.load_gate.wait(5)
                if config.asr_model in world.broken:
                    raise RuntimeError("壊れています")
                self.loaded = True
                world.resident += 1
                world.max_resident = max(world.max_resident, world.resident)
                world.log.append(("load", config.asr_model))

            def transcribe(self, samples, sample_rate):
                assert self.loaded
                return config.asr_model

            def close(self):
                if self.loaded:
                    time.sleep(0.02)  # 解放には時間がかかる
                    self.loaded = False
                    world.resident -= 1
                    world.log.append(("unload", config.asr_model))

            def release(self):
                if world.server_hung:
                    raise RuntimeError("応答しません")
                self.close()

        return Backend()

    def manager(self, model=HAAS, **kw):
        return ModelManager(
            model,
            build=self.build,
            check=lambda c: self.missing.get(c.asr_model),
            release_others=self.release_others,
            **kw,
        )

    def release_others(self, config):
        """別のサーバーに残ったモデル（``leftover``）を解放する。"""
        if self.server_hung:
            raise RuntimeError("応答しません")
        if self.leftover:
            self.log.append(("unload", self.leftover))
            self.leftover = None
            self.resident -= 1


@pytest.fixture
def world():
    return World()


def _wait(condition, timeout=3.0):
    end = time.time() + timeout
    while not condition() and time.time() < end:
        time.sleep(0.005)
    assert condition()


def test_nothing_is_loaded_until_first_use(world):
    m = world.manager()
    assert m.status()["state"] == "unloaded" and world.log == []
    lease = m.lease()
    assert lease.transcribe(AUDIO, 16000) == HAAS
    assert m.status()["state"] == "ready"
    lease.close()


def test_live_and_file_transcription_share_one_model(world):
    m = world.manager()
    live, file = m.lease(), m.lease()
    live.start()
    file.start()
    live.close()
    assert file.transcribe(AUDIO, 16000) == HAAS  # 片方が終わっても載ったまま
    assert world.log == [("load", HAAS)]


def test_switch_unloads_before_loading(world):
    m = world.manager()
    lease = m.lease()
    lease.start()
    calls = []

    def before():
        calls.append("before")
        assert m.switching
        lease.close()

    m.switch(PARAKEET, before=before, after=lambda ok: calls.append(ok)).join(3)
    assert calls == ["before", True]
    assert world.log == [("load", HAAS), ("unload", HAAS), ("load", PARAKEET)]
    assert world.max_resident == 1
    assert m.model == PARAKEET and m.status()["state"] == "ready"


def test_repeated_switching_never_holds_two_models(world):
    m = world.manager()
    for name in [PARAKEET, QWEN, HAAS, PARAKEET]:
        m.switch(name).join(3)
        assert m.model == name and world.resident == 1
    assert world.max_resident == 1


def test_failed_switch_restores_the_previous_model(world):
    world.broken.add(QWEN)
    m = world.manager()
    results = []
    m.switch(QWEN, after=results.append).join(3)
    status = m.status()
    assert results == [False]
    assert status["model"] == HAAS and status["state"] == "ready"
    assert "Qwen3-ASR 1.7B" in status["error"] and "壊れています" in status["error"]
    assert world.max_resident == 1
    m.switch(HAAS).join(3)  # 選び直すとエラー表示が消える
    assert m.status()["error"] is None


def test_switch_is_rejected_when_it_cannot_run(world):
    world.missing[QWEN] = "モデルが未取得です"
    m = world.manager()
    with pytest.raises(SwitchRejected) as e:
        m.switch("no-such-model")
    assert e.value.unknown
    with pytest.raises(SwitchRejected, match="未取得") as e:
        m.switch(QWEN)
    assert not e.value.unknown
    m.begin_job()
    with pytest.raises(SwitchRejected, match="字幕生成中"):
        m.switch(PARAKEET)
    assert m.status()["busy"]
    m.end_job()
    assert m.switch(HAAS) is None  # すでに選択中
    assert world.log == []


def test_only_one_switch_at_a_time(world):
    m = world.manager()
    world.load_gate.clear()
    first = m.switch(PARAKEET)
    assert m.status()["state"] == "switching" and m.status()["switching_to"] == PARAKEET
    with pytest.raises(SwitchRejected):
        m.switch(QWEN)
    with pytest.raises(SwitchRejected):
        m.begin_job()
    world.load_gate.set()
    first.join(3)
    assert m.model == PARAKEET


def test_old_lease_cannot_use_the_new_model(world):
    m = world.manager()
    old = m.lease()
    old.start()
    m.switch(PARAKEET).join(3)
    with pytest.raises(RuntimeError, match="変更されました"):
        old.transcribe(AUDIO, 16000)


def test_idle_model_is_released_and_reloaded(world):
    m = world.manager(idle_sec=0.05)
    lease = m.lease()
    lease.start()
    time.sleep(0.15)
    assert world.resident == 1  # 使っている間は解放しない
    lease.close()
    _wait(lambda: world.resident == 0)
    assert m.status()["state"] == "unloaded"
    again = m.lease()
    assert again.transcribe(AUDIO, 16000) == HAAS
    again.close()
    m.shutdown()


def test_model_loaded_by_a_switch_is_also_released_when_idle(world):
    m = world.manager(idle_sec=0.05)
    m.switch(PARAKEET).join(3)
    _wait(lambda: world.resident == 0)


def test_lease_closed_while_loading_does_not_leave_the_model_resident(world):
    m = world.manager(idle_sec=0.05)
    world.load_gate.clear()
    lease = m.lease()
    thread = threading.Thread(target=lease.start)
    thread.start()
    time.sleep(0.02)
    lease.close()
    world.load_gate.set()
    thread.join(3)
    _wait(lambda: ("unload", HAAS) in world.log)
    assert world.resident == 0


def test_gives_up_after_repeated_load_failures(world):
    world.broken.add(HAAS)
    attempts = []
    build = world.build
    m = ModelManager(
        HAAS,
        build=lambda c: attempts.append(1) or build(c),
        check=lambda c: None,
        release_others=lambda c: None,
    )
    lease = m.lease()
    for _ in range(6):
        with pytest.raises(RuntimeError):
            lease.transcribe(AUDIO, 16000)
    assert len(attempts) == 3
    lease.close()
    world.broken.clear()
    assert m.lease().transcribe(AUDIO, 16000) == HAAS  # 次に使い始めるときは試し直す


def test_unknown_saved_model_falls_back_to_the_default(world):
    assert world.manager("removed-model").model == HAAS


def test_switch_is_cancelled_when_the_release_cannot_be_confirmed(world):
    m = world.manager()
    lease = m.lease()
    lease.start()
    world.server_hung = True
    results = []
    m.switch(PARAKEET, after=results.append).join(3)
    status = m.status()
    assert results == [False] and world.log == [("load", HAAS)]  # 次のモデルは読み込まない
    assert status["model"] == HAAS and status["state"] == "ready"
    assert "変更を中止しました" in status["error"] and "応答しません" in status["error"]
    assert lease.transcribe(AUDIO, 16000) == HAAS  # 今のモデルはそのまま使える
    world.server_hung = False
    m.switch(PARAKEET).join(3)
    assert m.model == PARAKEET and m.status()["error"] is None and world.max_resident == 1


def test_model_left_by_a_previous_run_is_released_before_loading(world):
    world.leftover, world.resident = "vibevoice", 1  # Web UI だけが再起動した
    m = world.manager()
    m.lease().start()
    assert world.log == [("unload", "vibevoice"), ("load", HAAS)] and world.max_resident <= 1


def test_nothing_is_loaded_while_another_model_may_remain(world):
    world.server_hung = True
    m = world.manager()
    with pytest.raises(RuntimeError, match="応答しません"):
        m.lease().start()
    assert world.log == [] and m.status()["state"] == "unloaded"
    world.server_hung = False
    assert m.lease().transcribe(AUDIO, 16000) == HAAS


def test_idle_release_is_retried_until_it_is_confirmed(world):
    m = world.manager(idle_sec=0.05)
    world.server_hung = False
    m.switch(PARAKEET).join(3)
    world.server_hung = True
    time.sleep(0.15)
    assert world.resident == 1 and m.status()["state"] == "ready"
    world.server_hung = False
    _wait(lambda: world.resident == 0)
