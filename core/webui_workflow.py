"""
WebUI向けの非同期実行・SRT整形ラッパー層(設計書: 作から計への設計書_WebUIフレームワーク選定と
プロトタイプ方針_20260806.md §5・§6準拠)。

`core/transcription_interface.py` / `core/cli_workflow.py` の既存関数は変更せず、
ここから呼び出すのみに留める(クラス抽象化方針)。
"""

from __future__ import annotations

import queue
import threading
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional

from core.logging import get_logger
from core.progress import ProgressMessage
from core.utils import one_line

if TYPE_CHECKING:
    from core.cli_workflow import InputResolution
    from core.transcription_interface import TranscriptionResult, TranscriptionSegment, UnifiedTranscriber

logger = get_logger(__name__)


class TranscriptionJob:
    """バックグラウンドスレッドで実行中の文字起こしジョブの状態を保持する。"""

    def __init__(self) -> None:
        self.thread: Optional[threading.Thread] = None
        self.progress_queue: "queue.Queue[str]" = queue.Queue()
        self.result: Optional["TranscriptionResult"] = None
        self.error: Optional[BaseException] = None
        self.done: bool = False


def start_transcription_job(
    transcriber: "UnifiedTranscriber",
    audio_path: str,
    on_done: Optional[Callable[[TranscriptionJob], None]] = None,
    **kwargs: Any,
) -> TranscriptionJob:
    """`UnifiedTranscriber.transcribe()` を別スレッドで実行し、進捗をqueue経由で共有する。

    `UnifiedTranscriber.transcribe()` 自体は変更しない(設計書§5)。既存の
    `progress_callback` 引数(`core/transcription_interface.py`)を利用して
    進捗メッセージをqueueへ流し込む。

    `on_done` は文字起こしが終わったあと(成功・失敗とも)、同じスレッドで呼ぶ。保存などの後処理は
    ここで行う。画面の再描画を待つと、タブを閉じたときに結果が失われる(tc-ops #2356)。
    """
    job = TranscriptionJob()

    def _progress_callback(message: str) -> None:
        job.progress_queue.put(message)

    def _run() -> None:
        nonlocal transcriber
        try:
            job.result = transcriber.transcribe(
                audio_path, progress_callback=_progress_callback, **kwargs
            )
        except BaseException as e:  # noqa: BLE001 - ジョブの失敗をUI側へそのまま伝える
            job.error = e
        finally:
            job.done = True
            transcriber = None  # on_done が次の項目を起動する前に、エンジンとモデルの参照を手放す
            if on_done is not None:
                on_done(job)

    thread = threading.Thread(target=_run, daemon=True)
    job.thread = thread
    thread.start()
    return job


class QueueItemState(str, Enum):
    """ジョブキュー項目の状態(予備調査#440・4-1節「ジョブ状態遷移」)。

    `RESOLVING`(tc-ops #440是正3): 投入内容の解決(ダウンロード等)がバックグラウンドスレッドで
    進行中の状態。`_enqueue_job()`はこの状態でキューへ即座に追加してから返るため、`st.foo`
    呼び出し(Streamlitの暗黙のyieldポイント)を経由せず、原理的に中断され得ない
    (tc-ops #440是正2で確定した原因: `RerunException`は`st.foo`呼び出し経由でのみ送出される)。

    `str, Enum`を継承する理由(tc-ops #548是正、2026-09-27): Streamlitが作業ツリーへの
    編集を検知して自動リロードすると、このモジュールが再読込され`QueueItemState`が
    別クラスオブジェクトとして再定義される。プレーンな`Enum`の`__eq__`(および`is`比較)は
    同一性ベースのため、リロード前に生成された`QueueItem.state`(旧クラスのメンバー)と
    リロード後に評価される`QueueItemState.DONE`(新クラスのメンバー)は、値が同じ"done"でも
    一致しなくなる(実運用で「失敗: None」の誤表示として顕在化。ログ・Drive履歴上は
    正常完了していた)。`str, Enum`にすると`__eq__`が文字列値としての比較にフォールバックし
    (`QueueItemState.DONE == "done"`が`True`になる)、モジュール再読込後も一致し続ける。
    この変更と、本ファイル・`webui.py`内の同一性比較(`is`演算子によるQueueItemState
    メンバーとの比較)全箇所を等価比較(`==`)へ置換することはセットで行う
    (`==`への置換だけでは効果がない)。
    """

    RESOLVING = "resolving"
    QUEUED = "queued"
    PROCESSING = "processing"
    DONE = "done"
    FAILED = "failed"


@dataclass
class QueueItem:
    """ジョブキューの1項目。投入内容の解決結果(`resolution`)を各項目が専有することで、
    完了時のクリーンアップ(`_cleanup_temp_file()`)が他項目へ波及しないことを構造的に担保する
    (予備調査#440・4-1節「既存の一時ファイル削除処理への影響」)。

    `resolution`は`RESOLVING`状態の間は`None`(未確定)、解決完了後に設定される
    (tc-ops #440是正3)。"""

    label: str
    settings: Dict[str, Any]
    resolution: Optional["InputResolution"] = None
    item_id: int = 0
    state: QueueItemState = QueueItemState.QUEUED
    job: Optional[TranscriptionJob] = None
    log: List[str] = field(default_factory=list)
    submitted_at: float = field(default_factory=time.time)
    started_at: Optional[float] = None
    finished_at: Optional[float] = None
    output_file: Optional[str] = None
    gdrive_url: Optional[str] = None
    error_message: Optional[str] = None
    warnings: List[str] = field(default_factory=list)  # 保存・アップロード等の警告。画面の再描画で消えないよう項目に残す
    resolve_error: Optional[BaseException] = None
    progress: Optional[float] = None  # 0.0〜1.0。None=進捗率は不明(経過時間のみ表示)
    progress_text: str = ""


# 完了済み一覧に残す件数。超えた分は古いものから外す(結果は output/ と履歴にある)。
MAX_FINISHED_ITEMS = 50


class TranscriptionJobQueue:
    """複数の文字起こしジョブを逐次処理するためのキュー(WebUI用、tc-ops #440)。

    同時実行は1件のみ(GPU/モデルが1インスタンスのみの制約により並列実行は対象外)。
    項目の解決が終わったときと、ジョブが終わったときに `dispatch_next()` を呼ぶことで、次の待機項目を
    起動する。解決スレッド・文字起こしスレッド・画面から同時に呼ばれるため、変更はロックの中で行う。
    状態(`item.state`)は、ほかの項目を書き終えてから最後に変える(画面がロックなしで読むため)。
    """

    def __init__(self) -> None:
        self.items: List[QueueItem] = []
        self._next_id: int = 1
        self._lock = threading.RLock()
        self._last_dispatch_log: Optional[tuple] = None

    def enqueue(self, label: str, resolution: "InputResolution", settings: Dict[str, Any]) -> QueueItem:
        """新規項目を`QUEUED`状態でキュー末尾に追加する(実行中ジョブがあっても追加投入可能)。

        `resolution`が既に確定している場合に使う(既存呼び出し元・既存テストとの後方互換のため
        シグネチャ・挙動を変更しない)。投入時点でダウンロード等が未完了の場合は`enqueue_pending()`
        を使う(tc-ops #440是正3)。"""
        with self._lock:
            item = QueueItem(label=label, resolution=resolution, settings=dict(settings), item_id=self._next_id)
            self._next_id += 1
            logger.info("状態遷移 item_id=%s (新規)->QUEUED label=%s", item.item_id, label)
            self.items.append(item)
        return item

    def enqueue_pending(self, label: str, settings: Dict[str, Any]) -> QueueItem:
        """新規項目を`RESOLVING`状態(`resolution`未確定)でキュー末尾に即座に追加する
        (tc-ops #440是正3)。

        `st.session_state`操作とロガー呼び出しのみで完結し`st.foo`呼び出しを含まないため、
        Streamlitの`RerunException`(`st.foo`呼び出し経由でのみ送出される)による中断を
        原理的に受けない。呼び出し元は本メソッドの直後にダウンロード等をバックグラウンド
        スレッドで開始し、完了時に`resolve_success()`/`resolve_failed()`を呼ぶこと。"""
        with self._lock:
            item = QueueItem(label=label, settings=dict(settings), state=QueueItemState.RESOLVING, item_id=self._next_id)
            self._next_id += 1
            logger.info("状態遷移 item_id=%s (新規)->RESOLVING label=%s", item.item_id, label)
            self.items.append(item)
        return item

    def resolve_success(self, item: QueueItem, resolution: "InputResolution") -> None:
        """`RESOLVING`項目の解決(ダウンロード等)が成功した場合に`QUEUED`へ遷移する(tc-ops #440是正3)。"""
        with self._lock:
            logger.info("状態遷移 item_id=%s RESOLVING->QUEUED label=%s", item.item_id, item.label)
            item.resolution = resolution
            item.progress, item.progress_text = None, ""  # 解決段階の進捗(ダウンロード)を文字起こし段階へ持ち越さない
            item.state = QueueItemState.QUEUED

    def resolve_failed(self, item: QueueItem, error: BaseException) -> None:
        """`RESOLVING`項目の解決(ダウンロード等)が失敗した場合に`FAILED`へ遷移する(tc-ops #440是正3)。

        後続の`RESOLVING`/`QUEUED`項目には影響しない。"""
        with self._lock:
            logger.info("状態遷移 item_id=%s RESOLVING->FAILED error=%s", item.item_id, one_line(error, 1000))
            item.resolve_error = error
            item.error_message = str(error)
            item.finished_at = time.time()
            item.state = QueueItemState.FAILED
            self._trim_finished()

    @property
    def resolving(self) -> List[QueueItem]:
        """投入内容の解決(ダウンロード等)がバックグラウンドで進行中の項目一覧(tc-ops #440是正3)。"""
        return [item for item in self.items if item.state == QueueItemState.RESOLVING]

    @property
    def current(self) -> Optional[QueueItem]:
        for item in self.items:
            if item.state == QueueItemState.PROCESSING:
                return item
        return None

    @property
    def queued(self) -> List[QueueItem]:
        return [item for item in self.items if item.state == QueueItemState.QUEUED]

    @property
    def finished(self) -> List[QueueItem]:
        return [item for item in self.items if item.state in (QueueItemState.DONE, QueueItemState.FAILED)]

    def dispatch_next(self, starter: Callable[["QueueItem"], TranscriptionJob]) -> Optional[QueueItem]:
        """処理中の項目が無ければ、先頭の待機項目を`starter`で起動し`PROCESSING`へ遷移する。

        処理中の項目がある間は何もしない(逐次処理・並列実行対象外)。`starter` は
        `QueueItem` を受け取り `TranscriptionJob` を返す呼び出し可能オブジェクト
        (本番では `start_transcription_job()` をラップしたもの、テストではモック)。
        `starter` が例外を出した項目は `FAILED` にして、次の待機項目へ進む。

        ログは、処理中の項目か待機件数が変わったときだけ出す。
        """
        with self._lock:
            while True:
                current_item = self.current
                pending = self.queued
                snapshot = (current_item.item_id if current_item is not None else None, len(pending))
                if snapshot != self._last_dispatch_log:
                    self._last_dispatch_log = snapshot
                    logger.info("dispatch_next呼び出し current_item_id=%s queued_count=%d", *snapshot)
                if current_item is not None or not pending:
                    return None
                item = pending[0]
                try:
                    item.job = starter(item)
                except Exception as e:  # noqa: BLE001 - 起動できない項目でキュー全体を止めない
                    logger.info("状態遷移 item_id=%s QUEUED->FAILED error=%s", item.item_id, one_line(e, 1000))
                    item.error_message = str(e)
                    item.finished_at = time.time()
                    item.state = QueueItemState.FAILED
                    self._trim_finished()
                    continue
                item.started_at = time.time()
                item.progress, item.progress_text = None, ""
                logger.info("状態遷移 item_id=%s QUEUED->PROCESSING label=%s", item.item_id, item.label)
                item.state = QueueItemState.PROCESSING
                return item

    def mark_done(self, item: QueueItem, *, output_file: Optional[str], gdrive_url: Optional[str]) -> None:
        """処理中項目を完了(`DONE`)へ遷移する。"""
        with self._lock:
            logger.info("状態遷移 item_id=%s PROCESSING->DONE output_file=%s", item.item_id, output_file)
            item.output_file = output_file
            item.gdrive_url = gdrive_url
            item.finished_at = time.time()
            item.state = QueueItemState.DONE
            self._trim_finished()

    def mark_failed(self, item: QueueItem, *, error_message: str) -> None:
        """処理中項目を失敗(`FAILED`)へ遷移する。後続の`QUEUED`項目の起動は妨げない。"""
        with self._lock:
            logger.info("状態遷移 item_id=%s PROCESSING->FAILED error=%s", item.item_id, one_line(error_message, 1000))
            item.error_message = error_message
            item.finished_at = time.time()
            item.state = QueueItemState.FAILED
            self._trim_finished()

    def _trim_finished(self) -> None:
        """完了済みが上限を超えたら、古いものから外す。保存できず本文がメモリにしか無い項目は外さない。"""
        removable = [
            item for item in self.finished
            if not (item.state == QueueItemState.FAILED and item.job is not None and item.job.result is not None)
        ]
        excess = len(self.finished) - MAX_FINISHED_ITEMS
        if excess <= 0:
            return
        drop = {id(item) for item in sorted(removable, key=lambda i: i.finished_at or 0.0)[:excess]}
        # 画面がロックなしで走査するので、要素を消さずにリストを差し替える
        self.items = [item for item in self.items if id(item) not in drop]


# WebUI のサービス(プロセス)で 1 本だけのキュー。ブラウザのセッションごとに持つと、タブを閉じた・
# 再読み込みしたときに見えなくなり、セッションの数だけ GPU の処理が同時に走る(tc-ops #2356)。
# 画面のスクリプトは再実行のたびに作り直されるので、インポートされるこのモジュールに置く。
_SHARED_QUEUE = TranscriptionJobQueue()


def shared_queue() -> TranscriptionJobQueue:
    return _SHARED_QUEUE


def apply_progress(item: QueueItem, message: str) -> bool:
    """進捗率付きメッセージ(`ProgressMessage`)なら項目の進捗表示に反映して`True`を返す。
    通常のメッセージは`False`を返す(呼び出し側がログへ追記する)。進捗は頻繁に届くため、ログには積まない。"""
    if isinstance(message, ProgressMessage):
        item.progress = message.fraction
        item.progress_text = str(message)
        return True
    return False


def format_elapsed(seconds: float) -> str:
    """経過・残り時間を`m:ss`(1時間以上は`h:mm:ss`)で表す。"""
    total = max(int(seconds), 0)
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def estimate_remaining(elapsed: float, fraction: Optional[float]) -> Optional[float]:
    """経過時間と進捗率から残り時間(秒)を見積もる。進捗率が不明、または序盤(3%未満)で当てにならない場合は`None`。"""
    if fraction is None or fraction < 0.03:
        return None
    return elapsed * (1.0 - fraction) / fraction


def drain_progress(job: TranscriptionJob) -> List[str]:
    """キューに溜まった進捗メッセージを全て取り出す(ノンブロッキング)。"""
    messages: List[str] = []
    while True:
        try:
            messages.append(job.progress_queue.get_nowait())
        except queue.Empty:
            break
    return messages


def segments_to_srt(segments: List["TranscriptionSegment"]) -> str:
    """`TranscriptionSegment` のリストをSRT形式の文字列に変換する(設計書§3-4)。

    `include_timestamps=True`(ForcedAligner使用)時のみ意味のある区間が得られる。
    空リストの場合は空文字列を返す。
    """
    if not segments:
        return ""

    def _format_timestamp(seconds: float) -> str:
        seconds = max(0.0, seconds)
        total_ms = round(seconds * 1000)
        hours, rem_ms = divmod(total_ms, 3_600_000)
        minutes, rem_ms = divmod(rem_ms, 60_000)
        secs, ms = divmod(rem_ms, 1000)
        return f"{hours:02d}:{minutes:02d}:{secs:02d},{ms:03d}"

    lines: List[str] = []
    for i, seg in enumerate(segments, start=1):
        lines.append(str(i))
        lines.append(f"{_format_timestamp(seg.start)} --> {_format_timestamp(seg.end)}")
        lines.append(seg.text)
        lines.append("")
    return "\n".join(lines)
