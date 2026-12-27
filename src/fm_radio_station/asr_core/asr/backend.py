"""ASR バックエンドの抽象基底クラス。

``StreamingASRService`` は具体実装（speech.cpp など）を一切知らず、
この ABC の ``transcribe`` だけを呼ぶ。バックエンド差し替えは
``asr_core.asr.build_backend`` のファクトリで行う。
"""
from abc import ABC, abstractmethod

import numpy as np


class ASRBackend(ABC):
    """音声サンプル列 → テキストの推論器。"""

    @property
    def available(self) -> bool:
        """この backend が実際に推論できる状態か（バイナリ／モデルが揃っているか）。

        バッチ字幕（``file_transcribe``）が backend 種別に依らず可用性を判定するための
        共通インタフェース。既定 True。別プロセスを使う backend は解決済みバイナリ＋モデルの
        有無で上書きする。
        """
        return True

    def start(self) -> None:
        """モデルを事前に読み込む（任意・ブロッキング）。既定では何もしない。

        呼ばなくても ``transcribe`` は動く。最初の認識を待たせたくない呼び出し側が使う。
        """

    def close(self) -> None:
        """保持しているプロセスなどを解放する。既定では何もしない。

        複数回呼んでもよく、別スレッドが ``transcribe`` の途中でも呼べること。
        """

    @abstractmethod
    def transcribe(self, samples: np.ndarray, sample_rate: int) -> str:
        """int16 モノラルサンプル列を 1 回推論してテキストを返す（同期・ブロッキング）。

        この呼び出しは CPU 律速でブロックする想定。呼び出し側
        （``StreamingASRService``）が executor スレッドで実行することで
        イベントループを塞がないようにする。
        """
        raise NotImplementedError

    def release(self) -> None:
        """解放が済んだことまで確かめる ``close``。確かめられなければ例外を送出する。"""
        self.close()
