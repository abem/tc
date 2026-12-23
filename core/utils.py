"""
Core utility functions and constants.
Centralized location for shared patterns and helpers.
"""

import re
from pathlib import Path
from typing import Dict, Optional

# URL Patterns
_YOUTUBE_HOST = r'(?:https?://)?(?:(?:www|m|music)\.)?youtube\.com/'
YOUTUBE_URL_PATTERNS = [
    _YOUTUBE_HOST + r'watch\?(?:[^\s#]*&)?v=[\w-]+',
    _YOUTUBE_HOST + r'(?:embed|v|shorts|live)/[\w-]+',
    r'(?:https?://)?youtu\.be/[\w-]+',
]

GDRIVE_URL_PATTERN = re.compile(r"^https://drive\.google\.com/")
GDRIVE_FILE_ID_PATTERN = re.compile(r"/file/(?:u/\d+/)?d/([a-zA-Z0-9_-]+)")
GDRIVE_OPEN_ID_PATTERN = re.compile(r"[?&]id=([a-zA-Z0-9_-]+)")

TWITTER_URL_PATTERNS = [
    r'(?:https?://)?(?:(?:www|mobile)\.)?(?:twitter\.com|x\.com)/\w+/status/\d+',
]


def is_youtube_url(url: str) -> bool:
    """Check if URL is a YouTube URL."""
    for pattern in YOUTUBE_URL_PATTERNS:
        if re.match(pattern, url):
            return True
    return False


def is_twitter_url(url: str) -> bool:
    """Check if URL is an X(旧Twitter) status(動画投稿)URL."""
    for pattern in TWITTER_URL_PATTERNS:
        if re.match(pattern, url):
            return True
    return False


def is_google_drive_url(url: str) -> bool:
    """Check if URL is a Google Drive URL."""
    return bool(GDRIVE_URL_PATTERN.match(url))


def extract_gdrive_file_id(source: str) -> Optional[str]:
    """Extract Google Drive file ID from URL."""
    direct_match = GDRIVE_FILE_ID_PATTERN.search(source)
    if direct_match:
        return direct_match.group(1)
    open_match = GDRIVE_OPEN_ID_PATTERN.search(source)
    if open_match:
        return open_match.group(1)
    return None


def detect_input_type(source: str) -> Dict[str, str]:
    """Detect whether source is YouTube URL, X(Twitter) URL, Google Drive URL, or local file."""
    url = source.strip()  # 貼り付けで前後に付いた空白・改行。ローカルのファイル名の空白は変えない
    if is_youtube_url(url):
        return {"type": "youtube", "source": url}
    if is_twitter_url(url):
        return {"type": "twitter", "source": url}
    if is_google_drive_url(url):
        return {"type": "gdrive", "source": url}
    if Path(source).exists():
        return {"type": "local", "source": source}
    return {"type": "unknown", "source": source}


def load_context_hints(file_path: str) -> str:
    """固有名詞・専門用語のヒントファイルを読み込み、ASRのcontext文字列へ変換する。

    書式: 1行1語彙。空行と'#'始まりの行(コメント)は無視する。
    残った行を', '(カンマ+半角スペース)で結合して1本の文字列にする。

    ファイルが存在しない・内容が空(コメントのみ含む)の場合は""を返す
    (context未設定時と同じ後方互換動作にするため)。
    """
    path = Path(file_path)
    if not path.exists():
        return ""

    hints = [
        line.strip()
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    return ", ".join(hints)


def resolve_device(device: str) -> str:
    """Resolve auto device selection to cuda/cpu."""
    if device != "auto":
        return device

    try:
        import torch
        return "cuda" if torch.cuda.is_available() else "cpu"
    except ImportError:
        return "cpu"


DEFAULT_AUDIO_DURATION_SEC = 600.0  # 長さを取得できないときの既定値(10 分)


def get_audio_duration(audio_path: str, fallback_sec: float = DEFAULT_AUDIO_DURATION_SEC) -> float:
    """音声ファイルの長さ(秒)を返す。

    soundfile でヘッダから読み、失敗したら librosa(audioread 経由で mp4/m4a 等も扱える)、
    それも失敗したら `fallback_sec` を返す。例外は呼び出し元へ出さない。
    """
    try:
        import soundfile as sf

        return float(sf.info(audio_path).duration)
    except Exception:
        pass
    try:
        import librosa

        return float(librosa.get_duration(path=audio_path))
    except Exception:
        return fallback_sec


MAX_UPLOAD_FILENAME_LENGTH = 200
MAX_UPLOAD_FILENAME_BYTES = 240  # UTF-8でのバイト上限(多くのFSは255。同名回避の接尾辞の余裕を残す)
DEFAULT_UPLOAD_FILENAME = "upload"


def sanitize_upload_filename(name: object, default: str = DEFAULT_UPLOAD_FILENAME) -> str:
    """アップロードされたファイル名を、区切り文字を含まない単一のファイル名にする。

    クライアントが送るファイル名(Streamlitの`UploadedFile.name`はそのまま通す)に`../`や
    `/`・`\\`が含まれていても、保存先ディレクトリの外へ書き込めないようにする。ディレクトリ部分は
    捨て、末尾の要素だけを使う。制御文字(NUL・改行を含む)は除く。空・`.`・`..`になる場合は
    `default`を返す。長すぎる名前は拡張子を残して切り詰める。
    """
    if not isinstance(name, str):
        return default
    base = name.replace("\\", "/").rsplit("/", 1)[-1]
    base = "".join(ch for ch in base if ord(ch) >= 32 and ord(ch) != 127).strip()
    if base in ("", ".", ".."):
        return default
    if len(base) > MAX_UPLOAD_FILENAME_LENGTH:
        stem, dot, ext = base.rpartition(".")
        if dot and 0 < len(ext) <= 20:
            base = stem[: MAX_UPLOAD_FILENAME_LENGTH - len(ext) - 1] + "." + ext
        else:
            base = base[:MAX_UPLOAD_FILENAME_LENGTH]
    return _fit_filename_bytes(base)


def _fit_filename_bytes(name: str, max_bytes: int = MAX_UPLOAD_FILENAME_BYTES) -> str:
    """ファイル名をUTF-8で`max_bytes`バイト以内にする(拡張子は残し、文字の途中では切らない)。

    ファイルシステムの上限は文字数ではなくバイト数(多くは255)。日本語は1文字3バイトなので、
    文字数の上限だけでは`OSError: File name too long`になる。
    """
    if len(name.encode("utf-8")) <= max_bytes:
        return name
    stem, dot, ext = name.rpartition(".")
    if not (dot and 0 < len(ext.encode("utf-8")) <= 20):
        stem, ext = name, ""
    suffix = f".{ext}" if ext else ""
    budget = max_bytes - len(suffix.encode("utf-8"))
    fitted = stem.encode("utf-8")[:budget].decode("utf-8", errors="ignore")
    return (fitted or "file") + suffix


# 制御文字に加え、改行や見た目の偽装に使える文字も対象にする:
# C1制御(U+0080-9F。U+0085=NEL、U+009B=CSI)、行/段落区切り(U+2028/2029)、ゼロ幅・方向記号(U+200B-200F)、
# bidi埋め込み・上書き(U+202A-202E)、bidi分離(U+2066-2069)、BOM/ゼロ幅非改行(U+FEFF)。
_CONTROL_CHARS_RE = re.compile("[\x00-\x1f\x7f-\x9f\u200b-\u200f\u2028-\u202e\u2066-\u2069\ufeff]")


def one_line(value: object, limit: int = 200) -> str:
    """ログや一覧表示に出すための、1 行の文字列にする。

    クライアント由来の文字列(アップロード名・URL)に改行や制御文字が含まれていると、ログに偽の行を
    紛れ込ませたり、端末の制御シーケンスを送り込んだりできる。制御文字は`\\n`・`\\x1b`のように
    見える形のエスケープにし(情報は残す)、`limit`文字を超える分は`…`で切り詰める。
    """
    text = _CONTROL_CHARS_RE.sub(lambda m: m.group().encode("unicode_escape").decode("ascii"), str(value))
    if len(text) > limit:
        text = text[: max(limit - 1, 0)] + "…"
    return text


def safe_console_text(value: object, limit: int = 500) -> str:
    """Rich のコンソールへ外部由来の文字列を出すための安全化。

    `one_line` で1行化したうえで、Rich の Markup(`[red]`・`[/x]`)を文字として表示させる
    (`[/x]` のような不正な閉じタグは `MarkupError` で処理を落とす)。
    """
    from rich.markup import escape

    return escape(one_line(value, limit))


# Markdownで意味を持つ記号(リンク・装飾・HTML・表・`:red[..]`・数式)。`%`や`/`など無関係な記号は触らない。
_MARKDOWN_PUNCTUATION_RE = re.compile(r"([\\`*_{}\[\]()<>~|#$&:!])")
# 行頭で箇条書き・番号付きリストになる書き出し(`- x`・`+ x`・`1. x`)
_MARKDOWN_LEAD_RE = re.compile(r"^(?:([-+])|(\d+)([.)]))")
_DRIVE_URL_RE = re.compile(r"https://(?:drive|docs)\.google\.com/[A-Za-z0-9_\-/?=&%.#]+")


def markdown_safe(value: object, limit: int = 500) -> str:
    """Streamlit(`st.warning`・`st.write`・`st.caption`等はMarkdownとして描画する)へ外部由来の文字列を出すための安全化。

    1行化し、Markdownで意味を持つ記号をバックスラッシュでエスケープして、リンク・装飾・`:red[..]`・HTMLを
    ただの文字として表示させる。内容は残る(見た目は同じ)。
    """
    text = _MARKDOWN_PUNCTUATION_RE.sub(r"\\\1", one_line(value, limit))
    return _MARKDOWN_LEAD_RE.sub(lambda m: f"\\{m.group(1)}" if m.group(1) else f"{m.group(2)}\\{m.group(3)}", text)


def markdown_link(url: object) -> str:
    """Google Drive の URL だけクリックできるリンクにし、それ以外は文字として表示する。"""
    text = str(url)
    if _DRIVE_URL_RE.fullmatch(text):
        return f"[{markdown_safe(text, 1000)}]({text})"
    return markdown_safe(text)
