"""SpeakerLineAssembler（差分テキスト → 話者ごとの行）と表示形式の検証。"""
from fm_radio_station.asr_core.results import format_speaker_text
from fm_radio_station.asr_core.speaker_text import SpeakerLineAssembler


def _run(*deltas, chunk=3.0, **kw):
    a = SpeakerLineAssembler(**kw)
    lines = []
    for i, d in enumerate(deltas):
        lines += a.feed(d, i * chunk, (i + 1) * chunk)
    lines += a.flush()
    return [(line.speaker, line.text) for line in lines]


def test_format_speaker_text():
    assert format_speaker_text("0", "おはよう") == "話者0：おはよう"
    assert format_speaker_text(None, "おはよう") == "おはよう"


def test_speaker_change_within_one_delta():
    assert _run("Speaker 0: おはよう Speaker 1: はい、どうも") == [("0", "おはよう"), ("1", "はい、どうも")]


def test_continuation_without_label_keeps_speaker():
    assert _run("Speaker 2: 今日は", " いい天気です。", " そうですね。") == [
        ("2", "今日はいい天気です。"),
        ("2", "そうですね。"),
    ]


def test_label_split_across_deltas():
    for cut in range(1, len("Speaker 1:")):
        label = "Speaker 1:"
        assert _run("Speaker 0: はい。" + label[:cut], label[cut:] + "いいえ。") == [
            ("0", "はい。"), ("1", "いいえ。")
        ], cut


def test_repeated_label_of_same_speaker_does_not_break_the_line():
    assert _run("Speaker 0: 今日は", " Speaker 0: いい天気です。") == [("0", "今日はいい天気です。")]


def test_text_without_any_label():
    assert _run("こんにちは。") == [(None, "こんにちは。")]


def test_long_text_without_sentence_end_is_emitted():
    a = SpeakerLineAssembler(max_hold_sec=5.5)
    assert a.feed("Speaker 0: あ", 0.0, 3.0) == []
    (line,) = a.feed("い", 3.0, 6.0)
    assert (line.speaker, line.text, line.t_start, line.t_end) == ("0", "あい", 0.0, 6.0)
    assert a.flush() == []


def test_times_follow_the_line():
    a = SpeakerLineAssembler()
    assert a.feed("Speaker 0: 今日は", 0.0, 3.0) == []
    (first,) = a.feed("晴れ。明日は", 3.0, 6.0)
    assert (first.text, first.t_start, first.t_end) == ("今日は晴れ。", 0.0, 4.5)
    (second,) = a.feed("雨。", 6.0, 9.0)
    assert (second.text, second.t_start, second.t_end) == ("明日は雨。", 4.5, 9.0)


def test_speakers_in_one_delta_do_not_overlap_in_time():
    lines = SpeakerLineAssembler().feed("Speaker 0: はい。 Speaker 1: いいえ。", 3.0, 6.0)
    assert [(x.speaker, x.text) for x in lines] == [("0", "はい。"), ("1", "いいえ。")]
    assert 3.0 <= lines[0].t_start < lines[0].t_end <= lines[1].t_start < lines[1].t_end <= 6.0 + 1e-9


def test_spaces_are_kept_for_english_only():
    assert _run("Speaker 0: I like", " Tokyo FM です ね。") == [("0", "I like Tokyo FM ですね。")]


def test_empty_and_blank_deltas():
    assert _run("", "  ", "Speaker 0:", "") == []


def test_sound_tags_are_not_shown():
    assert _run("Speaker 1: はい。 [Noise] ", "Speaker 0: ええ、[Human ", "Sounds]そうです。") == [
        ("1", "はい。"), ("0", "ええ、そうです。")
    ]
    assert _run("Speaker 1: [Music]", " [Music]") == []
