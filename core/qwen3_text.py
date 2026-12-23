"""
Qwen3-ASR エンジンのテキスト整形・解析(純粋関数)。

反復ループ検出、ほぼ空の区間の判定、文節改行、ForcedAligner 出力との対応付け、言語名変換。
Qwen3ASREngine から利用する。
"""

import re
import unicodedata
from typing import List, Optional, Sequence, Tuple

__all__ = [
    "core_char_count",
    "strip_placeholders",
    "match_fragments_to_alignment",
    "detect_repetition",
    "has_short_repeat",
    "is_sparse_text",
    "format_time_ranges",
    "format_text_with_breaks",
    "language_name_to_code",
]


# 失敗・反復で本文を置き換えた目印(core.qwen3_chunking が挿入する)。発話ではない。
_PLACEHOLDER = re.compile(r"\[チャンク\d+(?:前半|後半)?(?:失敗|反復検出のため破棄)\]")


def strip_placeholders(text: str) -> str:
    """[チャンクN失敗] 等の目印を除き、発話の文字起こしだけを返す。"""
    return _PLACEHOLDER.sub("", text)


def core_char_count(text: str) -> int:
    """句読点等を除いた実質文字数。ForcedAlignerは句読点を除去した実質
    文字/単語単位でトークン化するため、フラグメントとアライナー出力の
    対応付け(_match_fragments_to_alignment)の消費量算出に使う。
    """

    count = 0
    for ch in text:
        if ch == "'":
            count += 1
            continue
        category = unicodedata.category(ch)
        if category.startswith("L") or category.startswith("N"):
            count += 1
    return count


def match_fragments_to_alignment(fragments, align_items):
    """文節フラグメント列(_format_text_with_breaksと同じ区切り)を
    ForcedAlignerの出力アイテム列に近似的に対応付け、各フラグメントの
    (start_time, end_time)のリストを返す。

    ForcedAlignerは句読点を除いた実質文字/単語単位でトークン化するため、
    各フラグメントの実質文字数ぶんアイテムを順に消費し、先頭アイテムの
    start_timeと消費末尾アイテムのend_timeを区間として採用する。厳密な
    1対1対応の保証はない近似処理(音声位置の目安として十分な精度)。
    """
    results = []
    idx = 0
    n = len(align_items)
    for frag in fragments:
        # 目印は発話ではないため、アイテムを消費しない。
        target = core_char_count(strip_placeholders(frag))
        if target == 0 or idx >= n:
            prev_end = results[-1][1] if results else 0.0
            results.append((prev_end, prev_end))
            continue
        start_idx = idx
        consumed = 0
        while idx < n and consumed < target:
            consumed += len(align_items[idx].text)
            idx += 1
        end_idx = max(idx - 1, start_idx)
        results.append((align_items[start_idx].start_time, align_items[end_idx].end_time))
    return results


# 全角句読点と !? での区切り(従来の規則)。
_FRAGMENT_BOUNDARY = r'(?<=[。、！？!?])'
# 上に加え、空白が続く半角の . , でも区切る(「3.5」「1,000」は区切らない)。
_FRAGMENT_BOUNDARY_WITH_HALF_WIDTH = _FRAGMENT_BOUNDARY + r'|(?<=[.,])(?=\s)'
# 反復とみなす最小の合計文字数。「はい、はい、はい、」や "yeah, yeah, yeah," のような自然な
# 繰り返しを反復ループと誤認すると、以降の正常な発話まで失われるため、下限を設ける。
# 実際のループは数百文字以上続く。英語は1語が長いため、半角の区切りでは下限を上げる。
_MIN_LOOP_CHARS = 40
_MIN_HALF_WIDTH_LOOP_CHARS = 60


def _split_fragments(text: str, boundary: str) -> List[Tuple[int, str]]:
    """(文字位置, 前後の空白を除いた断片)のリスト。空白だけの断片は除く。"""
    fragments = []
    position = 0
    for piece in re.split(boundary, text):
        stripped = piece.strip()
        if stripped:
            fragments.append((position + piece.index(stripped), stripped))
        position += len(piece)
    return fragments


def _find_repetition(
    fragments: List[Tuple[int, str]], max_cycle: int, min_repeats: int, min_chars: int
) -> Optional[int]:
    """同一の断片列が min_repeats 回以上、合計 min_chars 文字以上続く最も前の位置を返す。

    短い周期を優先して返すと、それより前にある長い周期のループが切り詰め後も残るため、
    全周期を調べて最小の位置を採る。
    """
    texts = [fragment for _, fragment in fragments]
    n = len(texts)
    first = n
    for cycle in range(1, max_cycle + 1):
        if n < cycle * min_repeats:
            break
        for i in range(0, min(first, n - cycle * min_repeats + 1)):
            unit = texts[i:i + cycle]
            repeats = 1
            while texts[i + repeats * cycle:i + (repeats + 1) * cycle] == unit:
                repeats += 1
            if repeats >= min_repeats and repeats * sum(map(len, unit)) >= min_chars:
                first = i
                break
    return fragments[first][0] if first < n else None


def detect_repetition(text: str, max_cycle: int = 40, min_repeats: int = 3) -> Tuple[bool, Optional[int]]:
    """句読点区切りの文節列に、同一の文節シーケンス(長さ1〜max_cycle)が
    min_repeats回以上連続して繰り返される箇所がないかを検出する。

    ASRの反復ループ(実障害: 「アジェンツは、ツールコールの高品質と正確さを
    必要とするため...」という1文が単語単位の改行を伴い70回以上連続反復)を
    検知するための軽量ヒューリスティック。正規表現の後方参照
    (`(.+)\\1{2,}`)はバックトラック爆発のリスクがあるため使わず、
    文節リストに対する固定長スライド窓比較で実装する。

    全角句読点と !? での区切りと、半角の . , も加えた区切り(英文の反復ループ対策、
    tc-ops #2355)の両方で調べ、前にある方の位置を返す。

    戻り値: (反復を検出したか, 反復が開始する文字インデックス[検出時のみ、
    テキスト先頭からの文字オフセット。未検出時はNone])。呼び出し元は
    `text[:pos]`で反復開始前の正常テキストのみを残せる。
    """
    positions = []
    for boundary, min_chars in (
        (_FRAGMENT_BOUNDARY, _MIN_LOOP_CHARS),
        (_FRAGMENT_BOUNDARY_WITH_HALF_WIDTH, _MIN_HALF_WIDTH_LOOP_CHARS),
    ):
        position = _find_repetition(_split_fragments(text, boundary), max_cycle, min_repeats, min_chars)
        if position is not None:
            positions.append(position)
    return (True, min(positions)) if positions else (False, None)


def has_short_repeat(text: str, max_cycle: int = 40, min_repeats: int = 3) -> bool:
    """長さを問わず、同じ文節列が min_repeats 回以上続く箇所があるか。

    「はい、はい、はい、」のような自然な発話も該当するため、本文の削除には使わない。
    """
    fragments = _split_fragments(text, _FRAGMENT_BOUNDARY)
    return _find_repetition(fragments, max_cycle, min_repeats, 0) is not None


# ほぼ空とみなす基準。日本語の会話は 1 分あたり 150〜300 文字程度のため、6 文字/分を下回る
# 区間は、無音か取りこぼしのどちらか。短い端数は判定しない。
_SPARSE_CHARS_PER_SEC = 0.1
_SPARSE_MIN_DURATION_SEC = 30


def is_sparse_text(text: str, duration_sec: float) -> bool:
    """音声の長さに対して文字起こしがほぼ空か(tc-ops #2355)。"""
    if duration_sec < _SPARSE_MIN_DURATION_SEC:
        return False
    return core_char_count(strip_placeholders(text)) < duration_sec * _SPARSE_CHARS_PER_SEC


def format_time_ranges(ranges: Sequence[Tuple[float, float]]) -> str:
    """(開始秒, 終了秒)の列を、隣り合う区間をまとめて「0:00:00〜0:10:00、…」と表示する。"""
    merged: List[List[float]] = []
    for start, end in ranges:
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])

    def clock(seconds: float) -> str:
        total = int(seconds)
        return f"{total // 3600}:{total % 3600 // 60:02d}:{total % 60:02d}"

    return "、".join(f"{clock(start)}〜{clock(end)}" for start, end in merged)


def format_text_with_breaks(text: str) -> str:
    """テキストを文節区切りで改行する。

    句点(。)・読点(、)・感嘆符(！/!)・疑問符(？/?) の後に改行を入れる。
    タイムスタンプは付与しない(実時間の精度に確証がないため誤解を避ける)。
    """

    # 文節区切り文字で分割(区切り文字も保持)
    sentences = re.split(r'(?<=[。、！？!?])', text)
    sentences = [s.strip() for s in sentences if s.strip()]

    if not sentences:
        return text.strip()

    return "\n".join(sentences)


def language_name_to_code(name: Optional[str]) -> str:
    """'Japanese' -> 'ja' のように言語名をコードに変換。"""
    mapping = {"japanese": "ja", "english": "en"}
    return mapping.get((name or "").lower(), name or "ja")
