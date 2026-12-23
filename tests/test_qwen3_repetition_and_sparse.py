"""反復検出の半角句読点対応・短音声の反復検査・ほぼ空の区間の警告(tc-ops #2355)。"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from core.config import TranscriptionConfig
from core.qwen3_text import detect_repetition, format_time_ranges, is_sparse_text
from core.transcription_interface import Qwen3ASREngine

SR = 16000


def _engine(texts):
    engine = Qwen3ASREngine(TranscriptionConfig(model="Qwen/Qwen3-ASR-1.7B", language="ja", device="cpu"))
    engine._model = MagicMock()
    engine._model.transcribe.side_effect = [[SimpleNamespace(text=t, language="Japanese")] for t in texts]
    engine._load_model = lambda: None
    engine.validate_audio_file = lambda path: None
    return engine


def _transcribe(engine, duration):
    engine._get_audio_duration = lambda path: duration
    with patch("librosa.load", return_value=(np.zeros(int(duration * SR), dtype=np.float32), SR)):
        return engine.transcribe("dummy.wav")


class TestHalfWidthPunctuation:
    @pytest.mark.parametrize("unit", ["This is the same sentence. ", "and the same thing again, "])
    def test_detects_english_loop(self, unit):
        assert detect_repetition(unit * 20) == (True, 0)

    def test_detects_two_sentence_cycle_and_reports_position(self):
        prefix = "Here is the normal opening. "
        text = prefix + "It's gonna take some time. We don't know what happens. " * 10
        found, position = detect_repetition(text)
        assert found
        assert text[:position].strip() == prefix.strip()

    def test_detects_english_loop_after_japanese_text(self):
        prefix = "最初は普通の発話です。"
        found, position = detect_repetition(prefix + "I'm going to go ahead. " * 30)
        assert found
        assert position == len(prefix)

    @pytest.mark.parametrize("text", [
        "Yeah, yeah, yeah, yeah, that makes sense.",
        "No. No. No. I did not say that.",
        "It was very, very, very, very good.",
        "Versions 1.1.1.1.1.1.1.1.1.1.1.1.1.1.1.1.1.1.1.1.1.1.1.1.1.1.1.1.1.1.1 are listed.",
    ])
    def test_natural_english_repeats_are_not_flagged(self, text):
        assert detect_repetition(text) == (False, None)

    def test_position_is_not_shifted_by_blank_fragments(self):
        prefix = "普通の発話。 "
        text = prefix + "。 " + "同じ文です。" * 10
        _, position = detect_repetition(text)
        assert text[position:].startswith("同じ文です。")


class TestShortAudio:
    def test_loop_is_split_and_recovered(self):
        engine = _engine(["同じ文です。" * 10, "前半の発話です。", "後半の発話です。"])
        result = _transcribe(engine, 120)
        assert result.metadata["repeated_chunks"] == 1
        assert "同じ文です" not in result.text
        assert "前半の発話です。" in result.text and "後半の発話です。" in result.text

    def test_normal_text_calls_model_once_with_path(self):
        engine = _engine(["正常な発話です。" + "内容" * 30])
        result = _transcribe(engine, 120)
        engine._model.transcribe.assert_called_once()
        assert engine._model.transcribe.call_args.kwargs["audio"] == "dummy.wav"
        assert result.metadata["repeated_chunks"] == 0
        assert result.metadata["sparse_ranges"] == []


class TestSparseRanges:
    @pytest.mark.parametrize("text,duration,expected", [
        ("", 300, True), ("はい。", 300, True), ("あ" * 200, 300, False),
        ("", 20, False), ("", 30, True),
    ])
    def test_is_sparse_text(self, text, duration, expected):
        assert is_sparse_text(text, duration) is expected

    def test_adjacent_ranges_are_merged_in_display(self):
        assert format_time_ranges([(0, 300), (300, 600), (3600, 3988)]) == "0:00:00〜0:10:00、1:00:00〜1:06:28"

    def test_long_audio_reports_empty_chunks(self):
        engine = _engine(["", "", "普通の発話。" + "あ" * 200])
        result = _transcribe(engine, 900)
        assert result.metadata["sparse_ranges"] == [(0.0, 300.0), (300.0, 600.0)]

    def test_no_model_result_is_reported(self):
        engine = _engine([])
        engine._model.transcribe.side_effect = [[], [SimpleNamespace(text="あ" * 200, language="Japanese")]]
        assert _transcribe(engine, 600).metadata["sparse_ranges"] == [(0.0, 300.0)]

    def test_failed_chunk_is_not_reported_as_sparse(self):
        engine = _engine([])
        engine._model.transcribe.side_effect = [RuntimeError("x"), [SimpleNamespace(text="あ" * 200, language="Japanese")]]
        result = _transcribe(engine, 600)
        assert result.metadata["failed_chunks"] == 1
        assert result.metadata["sparse_ranges"] == []

    def test_short_audio_with_no_text_is_reported(self):
        assert _transcribe(_engine([""]), 299).metadata["sparse_ranges"] == [(0.0, 299)]
