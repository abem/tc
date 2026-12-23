#!/usr/bin/env -S uv run python3
"""
Transcribe Audio - モダンなCLI音声文字起こしツール
"""

import argparse
import sys
from typing import Any, Dict, Optional

# 警告抑制を統一設定(suppress_warnings.py は import 時に自動で全抑制を実行)
import suppress_warnings  # noqa: F401

# Rich UI
from rich.console import Console
from rich.prompt import Prompt

# プロジェクトモジュール
from core.cli_common import (
    detect_input_type,
    resolve_device,
)
from core.cli_workflow import (
    cleanup_input_audio,
    finalize_transcription,
    resolve_input_audio,
)
from core.config import UnifiedConfig, TranscriptionConfig
from core.logging import setup_logging
from core.paths import OUTPUT_DIR
from core.progress import throttled
from core.qwen3_text import format_time_ranges
from core.transcription_interface import UnifiedTranscriber
from core.utils import load_context_hints, safe_console_text
from handlers.youtube import YtDlpNotFoundError

console = Console(width=200, soft_wrap=True)

class TranscribeLoader:
    """かっこいいローダークラス"""
    
    def __init__(self):
        self.config_loaded = False
        self.logger = None
        
    def show_banner(self):
        """アプリケーションバナー表示"""
        console.print("Transcribe Audio - AI音声文字起こしツール")
    
    def detect_input_type(self, input_path: str) -> Dict[str, Any]:
        """入力タイプを自動検出"""
        detected = detect_input_type(input_path)
        input_type = detected["type"]
        source = detected["source"]

        return {"type": input_type, "source": source}
    
    def select_profile(self, profile_num: Optional[str] = None) -> Dict[str, Any]:
        """プロファイル選択(--profile で指定可、未指定ならデフォルト1)"""
        device = resolve_device("auto")
        
        profiles = {
            "1": {
                "name": "🇯🇵 日本語 (高速)",
                "language": "ja",
                "model": "kotoba-tech/kotoba-whisper-v2.2",
                "device": device
            },
            "3": {
                "name": "🇺🇸 English (Fast)",
                "language": "en",
                "model": "openai/whisper-large-v3",
                "device": device
            },
            "5": {
                "name": "🏆 日本語 (最高精度・Qwen3-ASR)",
                "language": "ja",
                "model": "Qwen/Qwen3-ASR-1.7B",
                "device": device
            },
            "6": {
                "name": "⚙️  カスタム設定",
                "custom": True
            }
        }
        
        # --profile で指定された場合はそのプロファイル、未指定ならデフォルト1
        selected_key = profile_num if profile_num and profile_num in profiles else "1"
        selected = profiles[selected_key]
        if selected.get("custom"):
            return self.custom_settings()
        
        return selected
    
    def custom_settings(self) -> Dict[str, Any]:
        """カスタム設定"""
        console.print("\n[bold cyan]カスタム設定[/bold cyan]")
        
        language = Prompt.ask("言語", choices=["ja", "en"], default="ja")
        
        # 言語に応じたモデル選択
        if language == "ja":
            model_choices = {
                "1": "Qwen/Qwen3-ASR-1.7B (推奨・最高精度)",
                "2": "kotoba-tech/kotoba-whisper-v2.2",
                "3": "openai/whisper-large-v3",
                "4": "openai/whisper-medium"
            }
        else:
            model_choices = {
                "1": "Qwen/Qwen3-ASR-1.7B (推奨・最高精度)",
                "2": "openai/whisper-large-v3",
                "3": "openai/whisper-medium",
                "4": "openai/whisper-base"
            }
        
        console.print("\n利用可能なモデル:")
        for k, v in model_choices.items():
            console.print(f"  {k}: {v}")
        
        model_choice = Prompt.ask("モデル選択", choices=list(model_choices.keys()), default="1")
        model = model_choices[model_choice].split(" ")[0]
        
        device = Prompt.ask("デバイス", choices=["auto", "cuda", "cpu"], default="auto")

        settings = {
            "language": language,
            "model": model,
            "device": device,
        }

        return settings
    
    def process_with_progress(self, input_info: Dict[str, Any], settings: Dict[str, Any], folder_id=None):
        """シンプルな処理"""
        resolution = resolve_input_audio(
            input_info["source"],
            OUTPUT_DIR,
            ensure_yt_dlp=True,
            on_status=throttled(lambda message: console.print(safe_console_text(message))),
        )
        try:
            if resolution.source_type == "youtube" and resolution.metadata:
                console.print(f"ダウンロード完了: {safe_console_text(resolution.metadata.get('title', 'unknown'))}")
            elif resolution.source_type == "gdrive":
                console.print("ダウンロード完了")

            # 文字起こし設定
            # device解決結果をsettingsへ書き戻す(save_results()経由でrecord_transcription_history()に
            # 渡る際、未解決の"auto"のまま記録されるのを防ぐため。査sa指摘是正)。
            settings["device"] = resolve_device(settings["device"])
            transcription_config = TranscriptionConfig(
                model=settings["model"],
                language=settings["language"],
                device=settings["device"],
                context=load_context_hints(
                    UnifiedConfig.get("whisper", "context_file", default="config/context_hints.txt")
                ),
            )

            # 文字起こし実行
            console.print("音声文字起こし実行中...")
            transcriber = UnifiedTranscriber(transcription_config)

            result = transcriber.transcribe(resolution.local_audio_path)
        except BaseException as e:
            # 文字起こしの失敗・中断でも一時音声を削除する(D5)。成功後の削除は save_results() 内の
            # finalize_transcription が行う。
            if isinstance(e, Exception):
                console.print(f"エラー: {safe_console_text(e)}")
            warning = cleanup_input_audio(resolution)
            if warning:
                console.print(f"警告: {safe_console_text(warning)}")
            raise

        # チャンク失敗があれば警告表示(長音声分割時に一部欠落の可能性)
        failed = (result.metadata or {}).get("failed_chunks", 0)
        if failed:
            console.print(f"⚠️  警告: {failed}個のチャンクが失敗し、該当区間に[チャンクN失敗]プレースホルダが挿入されました")

        # 反復ループ検出があれば警告表示
        repeated = (result.metadata or {}).get("repeated_chunks", 0)
        if repeated:
            console.print(f"⚠️  警告: {repeated}個のチャンクで反復ループを検出しました(分割しても解消しなかった部分は、削除または[チャンクN反復検出のため破棄]に置き換えています)")

        # 無音か取りこぼしかは判別できないため、確認を促す(tc-ops #2355)
        sparse_ranges = (result.metadata or {}).get("sparse_ranges")
        if sparse_ranges:
            console.print(f"⚠️  警告: 文字起こしがほぼ空の区間があります(無音または取りこぼし): {format_time_ranges(sparse_ranges)}")

        # 結果保存・アップロード・履歴記録・一時ファイル削除
        self.save_results(result, resolution, settings, folder_id=folder_id)

    def save_results(self, result, resolution, settings, folder_id=None):
        """結果保存(保存・アップロード・履歴記録・一時ファイル削除は finalize_transcription、D4/D5)。"""

        def on_saved(output_file):
            console.print("文字起こし完了")
            console.print(f"ローカル保存先: {safe_console_text(output_file)}")

        outcome = finalize_transcription(
            result=result,
            resolution=resolution,
            output_dir=OUTPUT_DIR,
            settings=settings,
            folder_id=folder_id,
            on_saved=on_saved,
            on_uploading=lambda: console.print("Google Driveにアップロード中..."),
        )

        if outcome.upload_error is not None:
            console.print(f"Google Driveアップロードエラー: {safe_console_text(outcome.upload_error)}")
        elif outcome.upload_attempted:
            if outcome.gdrive_url:
                console.print("Google Drive URL:")
                console.print(safe_console_text(outcome.gdrive_url))
            else:
                console.print("Google Driveアップロードに失敗")
        if outcome.history_error is not None:
            console.print(f"変換履歴の記録に失敗しました: {safe_console_text(outcome.history_error)}")
        if outcome.cleanup_warning:
            console.print(f"警告: {safe_console_text(outcome.cleanup_warning)}")

    def run(self):
        """メイン実行"""
        self.show_banner()
        
        # 設定読み込み
        try:
            UnifiedConfig.load("config/config.yaml")
            console.print("設定ファイルを読み込みました")
        except Exception as e:
            console.print(f"設定ファイルエラー: {safe_console_text(e)}")
            return 1
        
        # 引数パース
        parser = argparse.ArgumentParser(description="AI音声文字起こしツール")
        parser.add_argument("input", nargs="?", help="音声ファイル、YouTube URL、またはGoogle Drive URL")
        parser.add_argument("--profile", "-p", help="プロファイル番号を直接指定")
        parser.add_argument("--language", "-l", choices=["ja", "en"], help="言語")
        parser.add_argument("--folder-id", help="アップロード先Google DriveフォルダID（省略時は元ファイルと同じフォルダ）")
        
        args = parser.parse_args()
        
        # 入力取得
        if args.input:
            input_source = args.input
        else:
            # 設定ファイルからデフォルトURLを自動使用
            try:
                default_url = UnifiedConfig.get('gdrive', 'url')
                if default_url:
                    console.print(f"設定ファイルのURLを使用: {safe_console_text(default_url)}")
                    input_source = default_url
                else:
                    input_source = Prompt.ask("\n🎵 音声ソースを入力してください (URL/ファイルパス)")
            except Exception:
                input_source = Prompt.ask("\n🎵 音声ソースを入力してください (URL/ファイルパス)")
        
        # 入力タイプ検出
        input_info = self.detect_input_type(input_source)
        
        if input_info["type"] == "unknown":
            console.print(f"エラー: 入力を認識できません: {safe_console_text(input_source)}")
            return 1
        
        # 入力タイプ表示
        type_names = {
            "youtube": "YouTube",
            "twitter": "X(Twitter)",
            "gdrive": "Google Drive",
            "local": "ローカルファイル"
        }
        console.print(f"入力タイプ: {type_names[input_info['type']]}")
        
        # プロファイル選択（引数で指定されていない場合）
        if args.profile:
            settings = self.select_profile(args.profile)
        else:
            settings = self.select_profile()
        
        # 引数で上書き
        if args.language:
            settings["language"] = args.language


        # 設定表示（確認なし）
        console.print(
            f"音声文字起こしを開始 (言語: {safe_console_text(settings.get('language', '?'))}, "
            f"デバイス: {safe_console_text(settings['device'])})"
        )

        # フォルダID決定: 引数 > config.yaml
        folder_id = None
        if args.folder_id:
            folder_id = args.folder_id
        else:
            try:
                folder_id = UnifiedConfig.get('gdrive', 'upload_folder_id')
            except Exception:
                pass

        # 処理実行
        try:
            self.process_with_progress(input_info, settings, folder_id=folder_id)
        except YtDlpNotFoundError as e:
            # yt-dlp 未導入は利用者向けの対処(uv sync)を案内して終了する(D6)。トレースバックは出さない。
            console.print(f"エラー: {safe_console_text(e)}")
            return 1
        
        console.print("すべての処理が完了しました")
        return 0

def main():
    """エントリーポイント"""
    setup_logging()
    loader = TranscribeLoader()
    sys.exit(loader.run())

if __name__ == "__main__":
    main()
