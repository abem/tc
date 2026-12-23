"""画面の再描画に頼らず、保存・次のジョブの開始まで進むことの検証。"""

import threading
import time
from types import SimpleNamespace

import pytest
from conftest import redirect_output

import webui
from core import cli_workflow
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


def test_two_sessions_do_not_transcribe_at_the_same_time(env):
    FakeTranscriber.delay = 0.1
    queues = [TranscriptionJobQueue() for _ in range(3)]
    items = [q.enqueue("x", _resolution(), SETTINGS) for q in queues]

    for q in queues:
        webui._dispatch_next_job(q)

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
