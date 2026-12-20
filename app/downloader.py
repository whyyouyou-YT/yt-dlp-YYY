import queue
import re
import sys
import tempfile
import threading
import traceback
from datetime import datetime
from pathlib import Path

import yt_dlp
from yt_dlp.utils import DownloadCancelled as _YtDlpDownloadCancelled

from app.settings import app_data_dir

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# Pythonのtempfileはtempdir解決に失敗すると最終フォールバックとしてカレント
# ディレクトリを使う。Inno Setupのショートカットは既定でWorkingDir未指定のため、
# インストール先(Program Files配下、管理者権限が必要)がカレントディレクトリに
# なり、そこへの一時ファイル書き込みがPermissionErrorになる不具合があった。
# yt-dlp内部の一時ファイル書き込み全般に影響するため、確実に書き込み可能な
# %APPDATA%配下をプロセス全体のtempfile既定値として明示的に固定する。
_TMP_DIR = app_data_dir() / "tmp"
_TMP_DIR.mkdir(parents=True, exist_ok=True)
tempfile.tempdir = str(_TMP_DIR)

KIND_THUMBNAIL_ONLY = "サムネイルのみ"
KIND_OPTIONS = ["映像+音声", "映像のみ", "音声のみ", KIND_THUMBNAIL_ONLY]
# サムネイルはYouTubeだと既定でwebpのため、扱いやすいjpgへ同梱ffmpegで変換する
THUMBNAIL_FORMAT = "jpg"
QUALITY_OPTIONS = ["最高品質", "1080p", "720p", "480p"]
VIDEO_CONTAINER_OPTIONS = ["mp4", "mkv"]
AUDIO_CONTAINER_OPTIONS = ["mp3", "wav", "m4a"]

_HEIGHT_BY_QUALITY = {"1080p": 1080, "720p": 720, "480p": 480}

# yt-dlp 2026.8 以降、YouTube の署名解読・n チャレンジ解決には外部 JS ランタイムが必要。
# 既定では deno しか自動検出されないため、利用者の環境にありうるものを広く有効化する
# （どれも見つからない場合でも既定クライアントなら通常はダウンロード可能）。
JS_RUNTIMES = {"deno": {}, "node": {}, "bun": {}, "quickjs": {}}

# 403 等で失敗したときに順に切り替える YouTube クライアント。
# None = yt-dlp の既定（visionos 等）。以降は画質が下がる可能性のある保険。
PLAYER_CLIENT_FALLBACKS = [None, "web_embedded", "android"]

# クライアントを変えれば成功しうるエラーの目印
_RETRYABLE_MARKERS = (
    "http error 403",
    "http error 429",
    "unable to download video data",
    "requested format is not available",
    "sign in to confirm",
    "the page needs to be reloaded",
    "failed to extract any player response",
    "please report this issue",
)

# 保存名の末尾に付いていたら取り除く拡張子（拡張子は出力時に付け直すため）。
# タイトル末尾の「Ver.2」のような一般語は対象にしない。
EXTENSION_WORDS = frozenset(
    {"mp4", "mkv", "webm", "mp3", "m4a", "wav", "opus", "ogg", "flac", "aac", "jpg", "jpeg", "png", "webp"}
)
DEFAULT_NAME_TEMPLATE = "%(title)s"
_FORBIDDEN_NAME_CHARS = '\\/:*?"<>|'


def _strip_trailing_ext(base: str) -> str:
    """末尾の %(ext)s と固定リストの拡張子を、末尾が変わらなくなるまで取り除く。"""
    while True:
        before = base
        if base.endswith("%(ext)s"):
            base = base[: -len("%(ext)s")].rstrip().rstrip(".").rstrip()
        dot = base.rfind(".")
        if dot > 0 and base[dot + 1:].lower() in EXTENSION_WORDS:
            base = base[:dot].rstrip()
        if base == before:
            return base


def build_output_template(name: str | None, is_playlist: bool = False) -> str:
    """保存名（利用者の入力、または取得したタイトル）からファイル名のテンプレートを作る。

    戻り値は保存先フォルダの直下に付ける葉の部分（例: "曲名.%(ext)s"）。
    空欄・空白だけのときは既定の "%(title)s"。拡張子は後から付けるため、末尾の
    "%(ext)s" と固定リストの拡張子は取り除く。Windowsで使えない文字は "_" に置換する。
    "%(項目)s" の形はyt-dlpのテンプレートとして残し（要件どおり）、それ以外の "%" は
    "%%" にして文字として出す。プレイリストで保存名を指定したときは、動画ごとに別の
    名前になるよう項目番号を付ける（既定の "%(title)s" のときは不要）。
    """
    base = _strip_trailing_ext((name or "").strip())
    if not base:
        base = DEFAULT_NAME_TEMPLATE
    for ch in _FORBIDDEN_NAME_CHARS:
        base = base.replace(ch, "_")
    base = re.sub(r"%(?!\()", "%%", base)
    if is_playlist and base != DEFAULT_NAME_TEMPLATE:
        base = base + "_%(playlist_index)s"
    return base + ".%(ext)s"


class DownloadCancelled(_YtDlpDownloadCancelled):
    """yt_dlp.utils.DownloadCancelledのサブクラスにする必要がある。

    素のExceptionのままだと、プレイリストダウンロード時(ignoreerrors=True)に
    yt-dlp内部の_handle_extraction_exceptionsがこの例外をyt_dlp自身のDownloadCancelled
    と別物として扱い、ignoreerrorsにより握りつぶしてしまう。その結果キャンセルボタンを
    押しても現在のエントリだけがエラー扱いになり、次のプレイリストエントリの処理が
    継続してしまう（キャンセルが効かない）。
    """


def get_ffmpeg_dir() -> Path:
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS) / "ffmpeg"
    return PROJECT_ROOT / "vendor" / "ffmpeg"


def error_log_path() -> Path:
    return app_data_dir() / "logs" / "error.log"


def log_error(context: str, exc: BaseException) -> None:
    """例外をユーザーデータ領域のログファイルに追記する（失敗しても本処理は止めない）。"""
    try:
        path = error_log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"\n===== {datetime.now():%Y-%m-%d %H:%M:%S} | {context} =====\n")
            f.write("".join(traceback.format_exception(type(exc), exc, exc.__traceback__)))
    except OSError:
        pass


def is_retryable_error(exc: BaseException) -> bool:
    message = str(exc).lower()
    return any(marker in message for marker in _RETRYABLE_MARKERS)


def is_audio_only(kind: str) -> bool:
    return kind == "音声のみ"


def is_thumbnail_only(kind: str) -> bool:
    return kind == KIND_THUMBNAIL_ONLY


def container_options_for_kind(kind: str) -> list:
    if is_thumbnail_only(kind):
        return [THUMBNAIL_FORMAT]
    return AUDIO_CONTAINER_OPTIONS if is_audio_only(kind) else VIDEO_CONTAINER_OPTIONS


def build_format_and_postprocessors(kind: str, quality: str, container: str):
    if is_thumbnail_only(kind):
        return None, [], None

    if is_audio_only(kind):
        format_str = "bestaudio/best"
        postprocessors = [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": container,
                "preferredquality": "192",
            }
        ]
        return format_str, postprocessors, None

    height = _HEIGHT_BY_QUALITY.get(quality)

    if kind == "映像のみ":
        format_str = f"bestvideo[height<={height}]" if height else "bestvideo"
        postprocessors = [{"key": "FFmpegVideoConvertor", "preferedformat": container}]
        return format_str, postprocessors, None

    if height:
        format_str = f"bestvideo[height<={height}]+bestaudio/best[height<={height}]"
    else:
        format_str = "bestvideo+bestaudio/best"
    return format_str, [], container


def common_opts(player_client=None) -> dict:
    """全 yt-dlp 呼び出しで共通に使うオプション。"""
    opts = {
        "ffmpeg_location": str(get_ffmpeg_dir()),
        "js_runtimes": dict(JS_RUNTIMES),
        "cachedir": str(app_data_dir() / "cache"),
        "quiet": True,
        "no_warnings": True,
    }
    if player_client:
        opts["extractor_args"] = {"youtube": {"player_client": [player_client]}}
    return opts


def _normalize_progress(d: dict) -> dict:
    status = d.get("status")
    info = d.get("info_dict") or {}
    total = d.get("total_bytes") or d.get("total_bytes_estimate")
    downloaded = d.get("downloaded_bytes")
    percent = None
    if total and downloaded is not None:
        percent = downloaded / total * 100
    return {
        "status": status,
        "percent": percent,
        "speed": d.get("speed"),
        "eta": d.get("eta"),
        "title": info.get("title") or d.get("filename"),
        "filename": d.get("filename"),
    }


class Downloader:
    def __init__(self, progress_queue: "queue.Queue"):
        self.progress_queue = progress_queue
        self._cancel_event = threading.Event()

    def cancel(self):
        self._cancel_event.set()

    def reset_cancel(self):
        self._cancel_event.clear()

    def probe(self, url: str) -> dict:
        opts = common_opts()
        opts.update(
            {
                "skip_download": True,
                "extract_flat": "in_playlist",
            }
        )
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
        is_playlist = bool(info.get("entries"))
        return {
            "is_playlist": is_playlist,
            "title": info.get("title") or "video",
            "entry_count": len(info.get("entries") or []) if is_playlist else 1,
        }

    def _progress_hook(self, d: dict):
        if self._cancel_event.is_set():
            raise DownloadCancelled("ユーザーによりキャンセルされました")
        self.progress_queue.put(("progress", _normalize_progress(d)))

    def _build_download_opts(
        self, url_output, kind, quality, container, is_playlist, player_client, save_thumbnail=False
    ):
        format_str, postprocessors, merge_format = build_format_and_postprocessors(kind, quality, container)
        thumbnail_only = is_thumbnail_only(kind)

        opts = common_opts(player_client)
        opts.update(
            {
                "outtmpl": url_output,
                "postprocessors": postprocessors,
                "progress_hooks": [self._progress_hook],
                "noplaylist": not is_playlist,
                "ignoreerrors": is_playlist,
            }
        )
        if format_str:
            opts["format"] = format_str
        if merge_format:
            opts["merge_output_format"] = merge_format
        if thumbnail_only or save_thumbnail:
            opts["writethumbnail"] = True
            opts["postprocessors"] = list(postprocessors) + [
                {"key": "FFmpegThumbnailsConvertor", "format": THUMBNAIL_FORMAT, "when": "before_dl"}
            ]
        if thumbnail_only:
            opts["skip_download"] = True
        return opts

    def download(
        self,
        url: str,
        output_dir: str,
        kind: str,
        quality: str,
        container: str,
        is_playlist: bool,
        save_thumbnail: bool = False,
        name_template: str | None = None,
    ):
        self.reset_cancel()

        leaf = build_output_template(name_template, is_playlist)
        if is_playlist:
            outtmpl = str(Path(output_dir) / "%(playlist_title)s" / leaf)
        else:
            outtmpl = str(Path(output_dir) / leaf)

        last_error = None
        for attempt, player_client in enumerate(PLAYER_CLIENT_FALLBACKS):
            if self._cancel_event.is_set():
                self.progress_queue.put(("cancelled", None))
                return

            opts = self._build_download_opts(
                outtmpl, kind, quality, container, is_playlist, player_client, save_thumbnail
            )
            try:
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(url, download=True)
                self.progress_queue.put(("done", self._collect_output_files(info)))
                return
            except DownloadCancelled:
                self.progress_queue.put(("cancelled", None))
                return
            except Exception as exc:  # yt-dlp can raise various error types
                last_error = exc
                label = player_client or "既定"
                log_error(f"download(client={label})", exc)

                has_next = attempt < len(PLAYER_CLIENT_FALLBACKS) - 1
                if has_next and is_retryable_error(exc):
                    next_label = PLAYER_CLIENT_FALLBACKS[attempt + 1] or "既定"
                    self.progress_queue.put(
                        ("status", f"取得に失敗したため別方式({next_label})で再試行しています…")
                    )
                    continue
                break

        self.progress_queue.put(("error", self._format_error(last_error)))

    @staticmethod
    def _format_error(exc) -> str:
        if exc is None:
            return "不明なエラーが発生しました"
        message = str(exc)
        if "403" in message:
            message = (
                "YouTube側にアクセスを拒否されました（403）。"
                "yt-dlpの更新で解消する場合があります"
            )
        return f"{message}\n詳細ログ: {error_log_path()}"

    @staticmethod
    def _collect_output_files(info: dict) -> list:
        if not info:
            return []
        entries = info.get("entries")
        entries = entries if entries is not None else [info]
        files = []
        for entry in entries:
            if not entry:
                continue
            for requested in entry.get("requested_downloads") or []:
                filepath = requested.get("filepath")
                if filepath and Path(filepath).exists():
                    files.append(filepath)
            # 保存されたサムネイルは書き出した1枚にだけfilepathが付く(変換後のjpgのパス)
            for thumb in entry.get("thumbnails") or []:
                filepath = thumb.get("filepath")
                if filepath and Path(filepath).exists() and filepath not in files:
                    files.append(filepath)
        return files
