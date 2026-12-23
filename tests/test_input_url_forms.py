"""受け付ける URL の形式と、Drive ダウンロードの後始末。"""

import glob
import tempfile
from unittest.mock import MagicMock

import pytest

from core import cli_workflow
from core.cli_workflow import record_transcription_history, resolve_input_audio
from core.utils import detect_input_type, extract_gdrive_file_id
from handlers.gdrive import GDriveClient

ID = "1AbCdEfGhIjKlMnOpQrStUvWxYz012345"


@pytest.mark.parametrize("url", [
    f"https://drive.google.com/file/d/{ID}/view?usp=drive_link",
    f"https://drive.google.com/file/u/0/d/{ID}/view",
    f"https://drive.google.com/open?id={ID}",
    f"https://drive.google.com/uc?id={ID}&export=download",
    ID,
])
def test_drive_download_uses_the_file_id(url):
    client = GDriveClient()
    client.download_file = MagicMock()
    path = client.download(url)
    path.unlink()
    assert client.download_file.call_args.args[0] == ID


def test_drive_folder_url_is_rejected_clearly():
    client = GDriveClient()
    client.download_file = MagicMock()
    with pytest.raises(ValueError, match="ファイル"):
        client.download("https://drive.google.com/drive/folders/abc")
    client.download_file.assert_not_called()


def test_failed_drive_download_leaves_no_temp_file(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    client = GDriveClient()
    client.download_file = MagicMock(side_effect=RuntimeError("network"))
    with pytest.raises(RuntimeError):
        client.download(ID)
    assert glob.glob(str(tmp_path / "*")) == []


@pytest.mark.parametrize("url,kind", [
    ("https://www.youtube.com/live/abcdefghijk", "youtube"),
    ("https://m.youtube.com/watch?v=abcdefghijk", "youtube"),
    ("https://music.youtube.com/watch?v=abcdefghijk", "youtube"),
    ("https://www.youtube.com/watch?app=desktop&v=abcdefghijk", "youtube"),
    ("https://mobile.x.com/a/status/1", "twitter"),
    ("https://evil.example/youtube.com/watch?v=abcdefghijk", "unknown"),
    ("https://notyoutube.com/watch?v=abcdefghijk", "unknown"),
])
def test_url_kinds(url, kind):
    assert detect_input_type(url)["type"] == kind
    assert detect_input_type(f"  {url}\n")["type"] == kind


def test_surrounding_spaces_are_removed_before_download(monkeypatch):
    import handlers.gdrive as gdrive

    client = MagicMock()
    monkeypatch.setattr(gdrive, "GDriveClient", lambda: client)
    url = f"https://drive.google.com/file/d/{ID}/view"
    resolution = resolve_input_audio(f" {url} ", "out")
    client.download.assert_called_once_with(url)
    assert resolution.original_source == url
    assert extract_gdrive_file_id(url) == ID


def test_local_file_name_with_spaces_is_untouched(tmp_path):
    path = tmp_path / "音声 .wav "
    path.write_bytes(b"x")
    assert detect_input_type(str(path)) == {"type": "local", "source": str(path)}


def test_sparse_ranges_are_kept_in_history_notes(tmp_path):
    import sqlite3
    from types import SimpleNamespace

    result = SimpleNamespace(metadata={"sparse_ranges": [(0.0, 300.0)]}, model_name="m", language="ja", text="x",
                             duration=300.0, processing_time=1.0)
    db = tmp_path / "h.db"
    record_transcription_history(
        result=result, resolution=cli_workflow.InputResolution("local", "a", "a", False, None, None),
        output_file=tmp_path / "x.txt", settings={}, db_path=db,
    )
    assert "0:00:00〜0:05:00" in sqlite3.connect(db).execute("select notes from transcription_history").fetchone()[0]
