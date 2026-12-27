"""話者ラベル付きの逐次テキストを、話者ごとの字幕行に組み立てる。

VibeVoice-ASR-Streaming は約 3 秒ごとに ``Speaker 0: こんにちは。`` のような文字列の続きを
返す。同じ話者が話し続ける間はラベルが付かず、文の途中でも区切れるため、そのままでは
字幕にならない。ここでは次のどれかで 1 行を確定する:

- 話者が替わった
- 文末の記号が来た
- 行の先頭から ``max_hold_sec`` 以上たった
"""
import re
from dataclasses import dataclass

_LABEL = re.compile(r"Speaker\s*(\d+)\s*[:：]")
# 発話ではない音を表す印（[Noise] など）。字幕には出さない
_SOUND = re.compile(r"\[[A-Z][A-Za-z ]*\]")
# 次の差分に続きが来るかもしれない、末尾の書きかけのラベルと印
_PARTIAL_LABEL = re.compile(r"(?:S|Sp|Spe|Spea|Speak|Speake|Speaker\s*\d*\s*|\[(?:[A-Z][A-Za-z ]*)?)$")
_SENTENCE_END = re.compile(r"[。！？!?]+[」』）)”\"]*|\.(?=\s)")
_CJK = r"[\u3000-\u30ff\u3400-\u9fff\uf900-\ufaff\uff00-\uffef]"
_CJK_SPACE = re.compile(rf"(?<={_CJK})\s+(?={_CJK})")


@dataclass
class SpeakerLine:
    """確定した字幕 1 行。"""

    speaker: str | None
    text: str
    t_start: float
    t_end: float


def _clean(text: str) -> str:
    """差分のつなぎ目に入る余分な空白を除く（日本語の文字の間だけ）。"""
    return _CJK_SPACE.sub("", " ".join(text.split()))


class SpeakerLineAssembler:
    """テキストの差分を受け取り、確定した行を返す。

    差分の中の時刻は分からないので、文字数で按分する（同じ差分の中で話者が替わっても
    行の時刻が重ならないようにするため）。
    """

    def __init__(self, max_hold_sec: float = 5.5):
        """``max_hold_sec`` は、文末が来なくても行を確定するまでの長さ（音声の秒数）。"""
        self._max_hold_sec = max_hold_sec
        self._speaker: str | None = None
        self._text = ""  # 確定していない行
        self._times: list[tuple[float, float]] = []  # _text の各文字の (開始, 終了)
        self._carry = ""

    def feed(self, delta: str, t_start: float, t_end: float) -> list[SpeakerLine]:
        """差分と、それが対応する音声の範囲（秒）を渡し、確定した行を受け取る。"""
        lines: list[SpeakerLine] = []
        text = self._carry + delta
        self._carry = ""
        partial = _PARTIAL_LABEL.search(text)
        if partial:
            self._carry = text[partial.start():]
            text = text[:partial.start()]
        text = _SOUND.sub("", text)

        labels = list(_LABEL.finditer(text))
        spoken = len("".join(_LABEL.sub("", text).split()))
        per_char = (t_end - t_start) / max(1, spoken)
        pos = 0
        clock = t_start
        for label in [*labels, None]:
            piece = text[pos : label.start() if label else len(text)]
            for char in piece:
                start, clock = clock, clock if char.isspace() else clock + per_char
                self._text += char
                self._times.append((start, clock))
            if label:
                if label.group(1) != self._speaker:
                    self._emit(lines, len(self._text))
                    self._speaker = label.group(1)
                pos = label.end()

        ends = [m.end() for m in _SENTENCE_END.finditer(self._text)]
        if ends:
            self._emit(lines, ends[-1])
        if self._text.strip() and self._span(len(self._text)) >= self._max_hold_sec:
            self._emit(lines, len(self._text))
        return lines

    def flush(self) -> list[SpeakerLine]:
        """残りをすべて確定する（音声の終わり・切断時）。"""
        lines: list[SpeakerLine] = []
        self._emit(lines, len(self._text))
        self._carry = ""
        return lines

    def _bounds(self, end: int) -> tuple[float, float]:
        """先頭 ``end`` 文字のうち、空白を除いた範囲の (開始, 終了)。"""
        head = self._text[:end]
        first = len(head) - len(head.lstrip())
        return self._times[first][0], self._times[len(head.rstrip()) - 1][1]

    def _span(self, end: int) -> float:
        """先頭 ``end`` 文字の長さ（秒）。"""
        start, stop = self._bounds(end)
        return stop - start

    def _emit(self, lines: list[SpeakerLine], end: int) -> None:
        """現在の行の先頭 ``end`` 文字を確定し、残りを次の行に持ち越す。"""
        text = _clean(self._text[:end])
        if text:
            lines.append(SpeakerLine(self._speaker, text, *self._bounds(end)))
        self._text, self._times = self._text[end:], self._times[end:]
