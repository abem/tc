"""独立レビューの指摘の是正(tc-ops #2355): 自然な繰り返し・回復中の失敗・空の半分・プレースホルダの時刻。"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from core.qwen3_text import detect_repetition, is_sparse_text, match_fragments_to_alignment
from test_qwen3_repetition_and_sparse import _engine, _transcribe

LOOP = "同じ文がここに続きます。" * 10
SPEECH = "普通の発話です" + "あ" * 200


def _result(text):
    return [SimpleNamespace(text=text, language="Japanese")]


class TestNaturalRepeatsAreKept:
    @pytest.mark.parametrize("duration", [20, 120])
    @pytest.mark.parametrize("text", [
        "はい、はい、はい、わかりました。明日の会議は十時からです。",
        "おはようございます。そう、そう、そう、そうなんです。",
        "Go! Go! Go! We won the game tonight.",
        "No! No! No! Stop.",
        "はい。\nはい。\nはい。",
    ])
    def test_short_audio_text_is_unchanged(self, text, duration):
        engine = _engine([text])
        result = _transcribe(engine, duration)
        assert result.text == engine._format_text_with_breaks(text)
        assert result.metadata["repeated_chunks"] == 0

    @pytest.mark.parametrize("unit,below,above", [("はい、", 13, 14), ("Yes, ", 14, 15)])
    def test_minimum_loop_length(self, unit, below, above):
        assert detect_repetition(unit * below + "以上")[0] is False
        assert detect_repetition(unit * above + "以上")[0] is True

    def test_dotted_numbers_are_not_split(self):
        assert detect_repetition("Version " + "1." * 100 + " is listed.") == (False, None)


class TestFirstLoopPosition:
    def test_longer_cycle_that_starts_earlier_wins(self):
        prefix = "始めです。"
        text = prefix + "あれです。これです。" * 10 + "同じ文が続きます。" * 6
        assert detect_repetition(text) == (True, len(prefix))

    def test_half_width_loop_before_full_width_loop_wins(self):
        prefix = "Opening. "
        text = prefix + "This is the same sentence again. " * 30 + "同じ文が続きます。" * 6
        assert detect_repetition(text) == (True, len(prefix))


class TestRecoveryFailure:
    def test_short_audio_keeps_text_before_the_loop_when_split_fails(self):
        engine = _engine([])
        engine._model.transcribe.side_effect = [_result("正常な発話。" + LOOP), RuntimeError("OOM")]
        result = _transcribe(engine, 120)
        assert result.text == "正常な発話。"
        assert result.metadata["repeated_chunks"] == 1

    def test_short_audio_keeps_text_before_the_loop_when_loading_fails(self):
        engine = _engine(["正常な発話。" + LOOP])
        engine._get_audio_duration = lambda path: 120
        with patch("librosa.load", side_effect=RuntimeError("decode")):
            assert engine.transcribe("dummy.wav").text == "正常な発話。"

    def test_failed_right_half_does_not_leave_partial_ranges(self):
        engine = _engine([])
        engine._model.transcribe.side_effect = [_result(SPEECH + "。" + LOOP), _result(""), RuntimeError("OOM")]
        result = _transcribe(engine, 300)
        assert SPEECH in result.text
        assert result.metadata["sparse_ranges"] == []

    def test_under_40_seconds_is_truncated_without_split(self):
        engine = _engine(["正常な発話です。" + LOOP])
        assert _transcribe(engine, 20).text == "正常な発話です。"
        assert engine._model.transcribe.call_count == 1


class TestEmptyAfterRecovery:
    def test_both_halves_empty(self):
        ranges = _transcribe(_engine([LOOP, "", ""]), 300).metadata["sparse_ranges"]
        assert ranges[0][0] == 0.0 and ranges[-1][1] == 300.0

    def test_empty_right_half_of_second_chunk_uses_its_own_offset(self):
        ranges = _transcribe(_engine([SPEECH, LOOP, SPEECH, ""]), 600).metadata["sparse_ranges"]
        assert len(ranges) == 1
        start, end = ranges[0]
        assert 430 <= start <= 470 and end == 600.0

    def test_recovered_text_is_not_reported(self):
        assert _transcribe(_engine([LOOP, SPEECH, SPEECH]), 300).metadata["sparse_ranges"] == []

    def test_empty_halves_too_short_to_judge_are_reported_as_a_whole(self):
        engine = _engine([LOOP, "", ""])
        engine._split_audio_at_silence = lambda audio, sr: (audio[:25 * sr], audio[25 * sr:])
        assert _transcribe(engine, 50).metadata["sparse_ranges"] == [(0.0, 50.0)]

    def test_placeholder_is_not_counted_as_speech(self):
        assert is_sparse_text("\n[チャンク1前半反復検出のため破棄]\n", 30)


class TestPlaceholderTimestamps:
    ITEMS = [SimpleNamespace(text=c, start_time=300.0 + i, end_time=301.0 + i) for i, c in enumerate("次の発話")]

    @pytest.mark.parametrize("placeholder", ["[チャンク1前半反復検出のため破棄]", "[チャンク1失敗]", "[チャンク12反復検出のため破棄]"])
    def test_placeholder_consumes_no_alignment_items(self, placeholder):
        assert match_fragments_to_alignment([placeholder, "次の発話。"], self.ITEMS) == [(0.0, 0.0), (300.0, 304.0)]

    @pytest.mark.parametrize("halves", [[LOOP, SPEECH], [SPEECH, LOOP]])
    @pytest.mark.parametrize("duration", [120, 300.5])
    def test_aligner_gets_only_the_speech(self, halves, duration):
        engine = _engine([LOOP, *halves])
        engine.config.include_timestamps = True
        seen = []
        engine._align_chunk = lambda audio, text, language, offset_sec: seen.append(text) or list(self.ITEMS)
        result = _transcribe(engine, duration)
        assert [t.strip() for t in seen] == [SPEECH]
        assert result.metadata["timestamps_included"] is True
        assert "反復検出のため破棄" in result.text


class TestShortRepeatInLongAudio:
    """300秒超の音声では、短い繰り返しも従来どおり分割のきっかけにする。ただし本文は削らない。"""

    TEXT = SPEECH + "。はい、はい、はい、わかりました。"

    def test_is_split_as_before(self):
        engine = _engine([self.TEXT, "前半。" + SPEECH, "後半。" + SPEECH])
        result = _transcribe(engine, 300.5)
        assert engine._model.transcribe.call_count == 3
        assert "前半。" in result.text and "後半。" in result.text

    def test_halves_with_the_same_repeat_keep_their_text(self):
        result = _transcribe(_engine([self.TEXT, self.TEXT, self.TEXT]), 300.5)
        assert result.text.count("わかりました。") == 2

    def test_text_is_kept_when_split_fails(self):
        engine = _engine([])
        engine._model.transcribe.side_effect = [_result(self.TEXT), RuntimeError("OOM")]
        result = _transcribe(engine, 300.5)
        assert "わかりました。" in result.text and SPEECH in result.text
        assert result.metadata["failed_chunks"] == 0
