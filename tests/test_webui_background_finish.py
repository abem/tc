"""画面の再描画に頼らず、保存・次のジョブの開始まで進むことの検証。"""

from unittest.mock import MagicMock
import gc
import threading
import time
import weakref
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import redirect_output

import webui
from core import cli_workflow, webui_workflow
from core.cli_workflow import InputResolution
from core.transcription_interface import TranscriptionResult
from core.webui_workflow import QueueItemState, TranscriptionJobQueue

SETTINGS = {"model": "m", "language": "ja", "device": "cpu", "include_timestamps": False, "context": ""}


def _wait(condition, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        if condition():
            return
        time.sleep(0.01)
    raise AssertionError("timeout")


def _resolution(path="a.wav", source_type="local", metadata=None):
    return InputResolution(source_type, "orig", str(path), False, metadata, None)


class FakeTranscriber:
    running = 0
    peak = 0
    error = None
    delay = 0.0
    guard = threading.Lock()

    def __init__(self, config):
        pass

    def transcribe(self, audio_path, progress_callback=None):
        cls = FakeTranscriber
        with cls.guard:
            cls.running += 1
            cls.peak = max(cls.peak, cls.running)
        time.sleep(cls.delay)
        with cls.guard:
            cls.running -= 1
        if cls.error:
            raise cls.error
        return TranscriptionResult(text=f"text of {audio_path}", segments=[], language="ja", duration=1.0,
                                   processing_time=0.1, model_name="m", metadata={})


@pytest.fixture
def env(tmp_path, monkeypatch):
    redirect_output(monkeypatch, tmp_path)
    FakeTranscriber.running = FakeTranscriber.peak = 0
    FakeTranscriber.error, FakeTranscriber.delay = None, 0.0
    monkeypatch.setattr(webui, "UnifiedTranscriber", FakeTranscriber)
    history = []
    monkeypatch.setattr(cli_workflow, "record_transcription_history", lambda **kw: history.append(kw))

    def no_ui(*a, **k):
        raise AssertionError("背景スレッドから画面を操作した")

    for name in ("warning", "error", "write"):
        monkeypatch.setattr(webui.st, name, no_ui)
    return SimpleNamespace(tmp=tmp_path, history=history)


def test_all_queued_jobs_are_saved_after_a_single_dispatch(env):
    queue = TranscriptionJobQueue()
    items = [queue.enqueue(n, _resolution(n), SETTINGS) for n in ("a.wav", "b.wav")]

    webui._dispatch_next_job(queue)  # この後、画面は一度も再描画されない

    _wait(lambda: all(i.state == QueueItemState.DONE for i in items))
    assert len(env.history) == 2
    saved = [open(kw["output_file"], encoding="utf-8").read() for kw in env.history]
    assert saved == ["text of a.wav", "text of b.wav"]


def test_job_starts_when_download_finishes_without_rerender(env, monkeypatch):
    queue = TranscriptionJobQueue()
    item = queue.enqueue_pending("x", SETTINGS)
    monkeypatch.setattr(webui, "_resolve_input", lambda *a: _resolution())

    webui._start_resolution_job(queue, item, {}, env.tmp, "token")

    _wait(lambda: item.state == QueueItemState.DONE)
    assert len(env.history) == 1


def test_failed_job_is_marked_and_next_one_runs(env):
    FakeTranscriber.error = RuntimeError("CUDA error")
    queue = TranscriptionJobQueue()
    items = [queue.enqueue(n, _resolution(n), SETTINGS) for n in "ab"]

    webui._dispatch_next_job(queue)

    _wait(lambda: all(i.state == QueueItemState.FAILED for i in items))
    assert items[0].error_message == "CUDA error"


def test_save_failure_is_reported_and_text_is_kept(env):
    (env.tmp / "output").write_text("ディレクトリではない")
    queue = TranscriptionJobQueue()
    items = [queue.enqueue(n, _resolution(n), SETTINGS) for n in "ab"]

    webui._dispatch_next_job(queue)

    _wait(lambda: all(i.state == QueueItemState.FAILED for i in items))
    assert "保存" in items[0].error_message
    assert items[0].job.result.text == "text of a"


def test_sessions_share_one_queue_and_do_not_transcribe_at_the_same_time(env, monkeypatch):
    FakeTranscriber.delay = 0.1
    monkeypatch.setattr(webui_workflow, "_SHARED_QUEUE", TranscriptionJobQueue())
    items = []

    for _ in range(3):  # ブラウザのセッション 3 つ(タブ・再読み込み)
        monkeypatch.setattr(webui.st, "session_state", {})
        queue = webui._get_queue()
        items.append(queue.enqueue("x", _resolution(), SETTINGS))
        webui._dispatch_next_job(queue)

    assert queue.items == items

    _wait(lambda: all(i.state == QueueItemState.DONE for i in items))
    assert FakeTranscriber.peak == 1


def test_concurrent_dispatch_starts_an_item_once(env):
    FakeTranscriber.delay = 0.05
    queue = TranscriptionJobQueue()
    item = queue.enqueue("x", _resolution(), SETTINGS)
    threads = [threading.Thread(target=webui._dispatch_next_job, args=(queue,)) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]

    _wait(lambda: item.state == QueueItemState.DONE)
    time.sleep(0.1)
    assert len(env.history) == 1


@pytest.mark.parametrize("source_type,upload", [
    ("youtube", lambda **kw: None),
    ("gdrive", lambda **kw: (_ for _ in ()).throw(RuntimeError("quota"))),
])
def test_upload_failure_stays_on_the_item(env, monkeypatch, source_type, upload):
    monkeypatch.setattr(cli_workflow, "upload_transcription_result", upload)
    monkeypatch.setattr(cli_workflow, "cleanup_input_audio", lambda r: None)
    queue = TranscriptionJobQueue()
    item = queue.enqueue("x", _resolution(source_type=source_type), SETTINGS)

    webui._dispatch_next_job(queue)

    _wait(lambda: item.state == QueueItemState.DONE)
    assert len(item.warnings) == 1
    assert "アップロード" in item.warnings[0]


def test_dispatch_is_logged_only_when_the_queue_changes(caplog):
    queue = TranscriptionJobQueue()
    with caplog.at_level("INFO"):
        for _ in range(5):
            queue.dispatch_next(lambda item: None)
    assert sum("dispatch_next" in r.message for r in caplog.records) == 1


def test_results_finished_in_the_same_second_do_not_overwrite_each_other(env, monkeypatch):
    monkeypatch.setattr(cli_workflow, "build_output_file", lambda d: d / "20260101_000000_transcription.txt")

    paths = [cli_workflow.save_transcription_text(SimpleNamespace(text=t, metadata={}, segments=[]), env.tmp / "out")
             for t in ("one", "two", "three")]

    assert [p.name for p in paths] == [
        "20260101_000000_transcription.txt",
        "20260101_000000_transcription_2.txt",
        "20260101_000000_transcription_3.txt",
    ]
    assert [p.read_text(encoding="utf-8") for p in paths] == ["one", "two", "three"]


def test_item_that_cannot_start_does_not_stall_the_queue(env, monkeypatch):
    def factory(config):
        if config.model == "broken":
            raise ValueError("unknown model")
        return FakeTranscriber(config)

    monkeypatch.setattr(webui, "UnifiedTranscriber", factory)
    queue = TranscriptionJobQueue()
    broken = queue.enqueue("a", _resolution(), dict(SETTINGS, model="broken"))
    ok = queue.enqueue("b", _resolution(), SETTINGS)

    webui._dispatch_next_job(queue)

    _wait(lambda: ok.state == QueueItemState.DONE)
    assert broken.state == QueueItemState.FAILED
    assert broken.error_message == "unknown model"


def test_warnings_and_unsaved_text_are_rendered():
    from streamlit.testing.v1 import AppTest

    queue = TranscriptionJobQueue()
    item = queue.enqueue("x", _resolution(), SETTINGS)
    queue.dispatch_next(lambda i: SimpleNamespace(
        done=True, error=None, result=SimpleNamespace(text="残った本文"), progress_queue=None))
    item.warnings.append("アップロードに失敗しました")
    queue.mark_failed(item, error_message="結果の保存に失敗しました")

    at = AppTest.from_file(str(Path(__file__).resolve().parents[1] / "webui.py"), default_timeout=30)
    at.session_state["job_queue"] = queue
    at.run()

    assert not at.exception
    assert any("警告あり" in e.label for e in at.expander)
    assert any(w.value == "アップロードに失敗しました" for w in at.warning)
    assert any(t.value == "残った本文" for t in at.text_area)


def test_finished_items_are_capped_but_unsaved_text_is_kept(monkeypatch):
    from core import webui_workflow

    monkeypatch.setattr(webui_workflow, "MAX_FINISHED_ITEMS", 2)
    queue = webui_workflow.TranscriptionJobQueue()
    unsaved = queue.enqueue("unsaved", None, {})
    unsaved.job = MagicMock(result=MagicMock())
    queue.mark_failed(unsaved, error_message="保存に失敗")
    done = []
    for n in range(3):
        item = queue.enqueue(f"done{n}", None, {})
        queue.mark_done(item, output_file=None, gdrive_url=None)
        done.append(item)
    waiting = queue.enqueue("waiting", None, {})

    assert queue.finished == [unsaved, done[2]]
    assert queue.queued == [waiting]


def test_failed_job_releases_the_model_before_the_next_one_starts(env, monkeypatch):
    """例外の traceback 経由で、失敗した項目がモデル(VRAM)を掴み続けない。"""
    models = []
    alive_at_next_start = []

    class Model:
        pass

    class FailingTranscriber:
        def __init__(self, config):
            gc.collect()
            alive_at_next_start.extend(ref() for ref in models if ref() is not None)
            self.model = Model()
            models.append(weakref.ref(self.model))

        def transcribe(self, audio_path, progress_callback=None):
            raise RuntimeError("CUDA out of memory")

    monkeypatch.setattr(webui, "UnifiedTranscriber", FailingTranscriber)
    queue = TranscriptionJobQueue()
    items = [queue.enqueue(n, _resolution(n), SETTINGS) for n in "ab"]

    webui._dispatch_next_job(queue)

    _wait(lambda: all(i.state == QueueItemState.FAILED for i in items))
    for item in items:
        item.job.thread.join(timeout=5)
    gc.collect()
    assert alive_at_next_start == []
    assert [ref() for ref in models] == [None, None]
    assert [i.error_message for i in items] == ["CUDA out of memory"] * 2
