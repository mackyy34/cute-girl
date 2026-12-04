import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import yt_dlp
from yt_dlp.utils import DownloadCancelled
from mutagen.easyid3 import EasyID3
from mutagen.id3 import APIC, ID3, error as ID3Error
from mutagen.mp4 import MP4, MP4Cover
from PySide6.QtCore import Qt, QThread, QTimer, Signal
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

# --------------------------------------------------
# SETTINGS
# --------------------------------------------------

APP_DIR = Path(os.getenv("APPDATA", str(Path.home()))) / "Downly"
SETTINGS_FILE = APP_DIR / "settings.json"

FFMPEG_DIRS = [
    Path(r"D:\ytdlp_downloader\ffmpeg\bin"),
    Path(r"D:\ytdlp_downloader\ffmpeg-9.1-essentials_build\bin"),
    Path(r"D:\ffmpeg\bin"),
]

MP4_REMUX_VIDEO_CODECS = {"h264", "avc1", "hevc", "h265"}
MP4_REMUX_AUDIO_CODECS = {"aac", "mp3"}
MP3_BITRATES = ["128k", "192k", "320k"]
FORMATS = ["MP4", "MP3"]
QUALITIES = ["240p", "360p", "480p", "720p", "1080p", "1440p", "2160p", "Maximum"]
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


class DownloadCancelledError(DownloadCancelled):
    """Raised on cancel. Subclasses yt-dlp's DownloadCancelled so ignoreerrors does not swallow it."""


def load_settings():
    try:
        data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_settings(data):
    APP_DIR.mkdir(parents=True, exist_ok=True)
    current = load_settings()
    current.update(data)
    SETTINGS_FILE.write_text(json.dumps(current, indent=2), encoding="utf-8")


def setting_choice(key, choices, fallback):
    value = load_settings().get(key)
    return value if value in choices else fallback


def find_program(name):
    configured_dir = load_settings().get("ffmpeg_dir")
    search_dirs = []
    if configured_dir:
        search_dirs.append(Path(configured_dir))
    search_dirs.extend(FFMPEG_DIRS)

    for folder in search_dirs:
        for candidate in (folder / f"{name}.exe", folder / name):
            if candidate.is_file():
                return str(candidate)

    return shutil.which(name)


def default_folder():
    folder = load_settings().get("folder")
    if folder and Path(folder).is_dir():
        return folder
    return str(Path.home() / "Downloads")


def resource_path(relative_name):
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        base_dir = Path(sys._MEIPASS)
    else:
        base_dir = Path(__file__).resolve().parent
    return str(base_dir / relative_name)


def looks_like_playlist_url(url):
    try:
        parsed = urlparse(url)
        query = parse_qs(parsed.query)
        if query.get("list"):
            return True
        path = parsed.path.lower()
        if "/playlist" in path or "/sets/" in path:
            return True
    except Exception:
        pass
    return False


def is_video_in_playlist_url(url):
    """True for links like watch?v=X&list=Y or youtu.be/X?list=Y (one video opened inside a playlist)."""
    try:
        parsed = urlparse(url)
        query = parse_qs(parsed.query)
        if not query.get("list"):
            return False
        return bool(query.get("v")) or parsed.netloc.lower().endswith("youtu.be")
    except Exception:
        return False


def unique_destination(folder, filename):
    """Choose a new name; never intentionally overwrite an existing file."""
    folder = Path(folder)
    candidate = folder / filename
    number = 1
    while candidate.exists():
        candidate = folder / f"{Path(filename).stem} ({number}){Path(filename).suffix}"
        number += 1
    return candidate


def safe_title_from_source(source):
    # Work files are named "<index>___<id>___<title>"; the title itself may contain "___".
    stem = source.stem.split("___", 2)[-1]

    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", stem).strip(" .")
    if not stem:
        stem = "download"
    if stem.upper().split(".")[0] in {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }:
        stem = "_" + stem
    return stem[:150]


def _join(value):
    if isinstance(value, list):
        return ", ".join(str(x).strip() for x in value if x)
    return str(value or "").strip()


def build_metadata_dict(info, fallback_title):
    info = info if isinstance(info, dict) else {}

    title = info.get("track") or info.get("title") or fallback_title
    artist = _join(
        info.get("artists")
        or info.get("artist")
        or info.get("uploader")
        or info.get("channel")
    )
    album = info.get("album") or info.get("playlist_title") or ""

    release_year = info.get("release_year")
    upload_date = str(info.get("upload_date") or "").strip()
    if release_year:
        date = str(release_year).strip()
    elif len(upload_date) >= 4 and upload_date[:4].isdigit():
        date = upload_date[:4]
    else:
        date = ""

    return {
        "title": _join(title),
        "artist": artist,
        "album": _join(album),
        "date": date,
        "genre": _join(info.get("genres") or info.get("genre")),
    }


def apply_mutagen_metadata(file_path, metadata, cover_jpg=None):
    path = Path(file_path)
    meta = metadata or {}
    ext = path.suffix.lower()

    title = (meta.get("title") or "").strip()
    artist = (meta.get("artist") or "").strip()
    album = (meta.get("album") or "").strip()
    date = (meta.get("date") or "").strip()
    genre = (meta.get("genre") or "").strip()

    cover_bytes = None
    if cover_jpg and Path(cover_jpg).is_file() and Path(cover_jpg).stat().st_size > 0:
        cover_bytes = Path(cover_jpg).read_bytes()

    if ext == ".mp3":
        try:
            audio = EasyID3(str(path))
        except ID3Error:
            ID3().save(str(path))
            audio = EasyID3(str(path))

        if title:
            audio["title"] = [title]
        if artist:
            audio["artist"] = [artist]
        if album:
            audio["album"] = [album]
        if date:
            audio["date"] = [date]
        if genre:
            audio["genre"] = [genre]
        audio.save(v2_version=3)

        if cover_bytes:
            id3 = ID3(str(path))
            id3.delall("APIC")
            id3.add(
                APIC(
                    encoding=3,
                    mime="image/jpeg",
                    type=3,
                    desc="Cover",
                    data=cover_bytes,
                )
            )
            id3.save(v2_version=3)

    elif ext == ".mp4":
        video = MP4(str(path))
        if title:
            video["\xa9nam"] = [title]
        if artist:
            video["\xa9ART"] = [artist]
        if album:
            video["\xa9alb"] = [album]
        if date:
            video["\xa9day"] = [date]
        if genre:
            video["\xa9gen"] = [genre]
        if cover_bytes:
            video["covr"] = [MP4Cover(cover_bytes, imageformat=MP4Cover.FORMAT_JPEG)]
        video.save()


# --------------------------------------------------
# POPUP DIALOG (used for success and failure)
# --------------------------------------------------


class MessageDialog(QDialog):
    def __init__(
        self,
        parent,
        text,
        title="Download complete",
        badge_text="DOWNLOAD COMPLETED",
        badge_color="#38c878",
    ):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumWidth(460)
        self.setMaximumWidth(640)
        self._text = text

        self.setStyleSheet("""
            QDialog {
                background-color: #171717;
                color: #eeeeee;
                font-family: Segoe UI;
                font-size: 14px;
            }
            QLabel#badge {
                font-size: 11px;
                font-weight: bold;
                letter-spacing: 1px;
            }
            QPlainTextEdit {
                background-color: #202020;
                color: #dddddd;
                border: 1px solid #3a3a3a;
                border-radius: 8px;
                padding: 8px;
                font-family: Consolas, Segoe UI;
                font-size: 12px;
            }
            QPushButton {
                background-color: #d6b45c;
                color: #171717;
                border: none;
                border-radius: 8px;
                padding: 9px 18px;
                font-weight: bold;
            }
            QPushButton:hover {
                background-color: #e6c878;
            }
            QPushButton#secondary {
                background-color: #2b2b2b;
                color: #eeeeee;
                border: 1px solid #444444;
            }
            QPushButton#secondary:hover {
                background-color: #363636;
            }
        """)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(12)

        badge = QLabel(badge_text)
        badge.setObjectName("badge")
        badge.setStyleSheet(f"color: {badge_color};")
        layout.addWidget(badge)

        text_area = QPlainTextEdit()
        text_area.setPlainText(text)
        text_area.setReadOnly(True)
        text_area.setMinimumHeight(130)
        text_area.setMaximumHeight(260)
        layout.addWidget(text_area)

        btn_row = QHBoxLayout()
        btn_row.addStretch()

        self.copy_btn = QPushButton("Copy")
        self.copy_btn.setObjectName("secondary")
        self.copy_btn.clicked.connect(self._copy_text)
        btn_row.addWidget(self.copy_btn)

        ok_btn = QPushButton("OK")
        ok_btn.clicked.connect(self.accept)
        btn_row.addWidget(ok_btn)

        layout.addLayout(btn_row)

    def _copy_text(self):
        QApplication.clipboard().setText(self._text)
        self.copy_btn.setText("Copied")


# --------------------------------------------------
# FFMPEG / FFPROBE
# --------------------------------------------------


def _terminate_process(proc):
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        proc.kill()
    except Exception:
        pass


def run_ffmpeg(
    arguments,
    ffmpeg_path=None,
    cancel_check=None,
    on_tick=None,
    active_proc_holder=None,
    timeout_sec=None,
):
    ffmpeg = ffmpeg_path or find_program("ffmpeg")
    if not ffmpeg:
        raise RuntimeError(
            "FFmpeg was not found. Add it to PATH, update FFMPEG_DIRS, or set ffmpeg_dir in settings.json."
        )

    if cancel_check and cancel_check():
        raise DownloadCancelledError("Download cancelled.")

    cmd = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-y",
        "-progress",
        "pipe:1",
        "-nostats",
        *[str(arg) for arg in arguments],
    ]

    creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    process = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=creationflags,
    )

    if active_proc_holder is not None:
        active_proc_holder["proc"] = process

    stderr_lines = []

    def _drain_stderr():
        if process.stderr:
            for line in process.stderr:
                stderr_lines.append(line)

    err_thread = threading.Thread(target=_drain_stderr, daemon=True)
    err_thread.start()

    start_time = time.monotonic()
    last_tick = 0.0

    try:
        while process.poll() is None:
            if cancel_check and cancel_check():
                _terminate_process(process)
                raise DownloadCancelledError("Download cancelled.")

            # No limit for real encodes (long videos are fine; the user has Cancel).
            if timeout_sec and time.monotonic() - start_time > timeout_sec:
                _terminate_process(process)
                raise RuntimeError("FFmpeg timed out during media processing.")

            if process.stdout:
                line = process.stdout.readline()
                if line:
                    now = time.monotonic()
                    if on_tick and (now - last_tick) >= 0.25:
                        last_tick = now
                        on_tick(line.strip())
                    continue

            time.sleep(0.05)
    finally:
        if active_proc_holder is not None and active_proc_holder.get("proc") is process:
            active_proc_holder["proc"] = None

    err_thread.join(timeout=2)

    if cancel_check and cancel_check():
        raise DownloadCancelledError("Download cancelled.")

    if process.returncode != 0:
        detail = "".join(stderr_lines).strip() or "FFmpeg processing failed."
        raise RuntimeError(detail[-3000:])


def inspect_media(filename, ffprobe_path=None):
    ffprobe = ffprobe_path or find_program("ffprobe")
    if not ffprobe:
        raise RuntimeError("FFprobe was not found.")

    creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    result = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-show_entries",
            "stream=codec_type,codec_name,pix_fmt",
            "-of",
            "json",
            str(filename),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        creationflags=creationflags,
    )
    if result.returncode != 0:
        return []

    try:
        return json.loads(result.stdout).get("streams", [])
    except json.JSONDecodeError:
        return []


def is_real_video_stream(stream):
    return stream.get("codec_type") == "video" and stream.get("codec_name") not in {
        "mjpeg",
        "png",
        "bmp",
    }


def has_streams(path, *, video=False, audio=False, ffprobe_path=None):
    if not path.is_file() or path.stat().st_size == 0:
        return False
    streams = inspect_media(path, ffprobe_path=ffprobe_path)
    video_ok = not video or any(is_real_video_stream(s) for s in streams)
    audio_ok = not audio or any(s.get("codec_type") == "audio" for s in streams)
    return video_ok and audio_ok


def can_remux_to_mp4(streams):
    video_streams = [s for s in streams if is_real_video_stream(s)]
    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]
    if not video_streams or not audio_streams:
        return False

    v_codec = (video_streams[0].get("codec_name") or "").lower()
    a_codec = (audio_streams[0].get("codec_name") or "").lower()
    pix_fmt = (video_streams[0].get("pix_fmt") or "").lower()

    return (
        v_codec in MP4_REMUX_VIDEO_CODECS
        and a_codec in MP4_REMUX_AUDIO_CODECS
        and pix_fmt in {"", "yuv420p"}
    )


def prepare_jpeg_cover(thumbnail, jpg, ffmpeg_path, cancel_check=None, active_proc_holder=None):
    if not thumbnail or not thumbnail.is_file():
        return None

    if thumbnail.suffix.lower() in {".jpg", ".jpeg"} and thumbnail.stat().st_size > 0:
        shutil.copy2(thumbnail, jpg)
        return jpg if jpg.is_file() else None

    run_ffmpeg(
        ["-i", thumbnail, "-frames:v", "1", "-q:v", "3", jpg],
        ffmpeg_path=ffmpeg_path,
        cancel_check=cancel_check,
        active_proc_holder=active_proc_holder,
        timeout_sec=60,
    )
    return jpg if jpg.is_file() and jpg.stat().st_size > 0 else None


def build_mp4_output(
    source,
    output,
    jpg,
    status,
    item_prefix,
    ffmpeg_path,
    ffprobe_path,
    cancel_check=None,
    active_proc_holder=None,
    metadata=None,
):
    streams = inspect_media(source, ffprobe_path=ffprobe_path)
    if not any(is_real_video_stream(s) for s in streams):
        raise RuntimeError(f"No video stream found in {source.name}.")
    if not any(s.get("codec_type") == "audio" for s in streams):
        raise RuntimeError(f"No audio stream found in {source.name}.")

    title = safe_title_from_source(source)
    common = dict(
        ffmpeg_path=ffmpeg_path,
        cancel_check=cancel_check,
        active_proc_holder=active_proc_holder,
    )

    def _on_tick(progress_line):
        if progress_line.startswith("out_time="):
            val = progress_line.split("=", 1)[1].split(".")[0]
            if val and val != "N/A":
                status.emit(f"{item_prefix}Encoding MP4 ({val}): {title}")

    # Cover art is added by mutagen afterwards, so FFmpeg only handles audio/video.
    remuxed = False
    if can_remux_to_mp4(streams):
        status.emit(f"{item_prefix}Fast remuxing MP4: {title}")
        try:
            run_ffmpeg(
                ["-i", source, "-map", "0:v:0", "-map", "0:a:0", "-c", "copy",
                 "-map_metadata", "0", "-movflags", "+faststart", output],
                **common,
            )
            remuxed = has_streams(output, video=True, audio=True, ffprobe_path=ffprobe_path)
        except DownloadCancelledError:
            output.unlink(missing_ok=True)
            raise
        except Exception:
            remuxed = False
        if not remuxed:
            output.unlink(missing_ok=True)

    if not remuxed:
        status.emit(f"{item_prefix}Encoding MP4 (fast preset): {title}")
        run_ffmpeg(
            ["-i", source, "-map", "0:v:0", "-map", "0:a:0",
             "-c:v", "libx264", "-preset", "fast", "-crf", "20", "-pix_fmt", "yuv420p",
             "-c:a", "aac", "-b:a", "256k",
             "-map_metadata", "0", "-movflags", "+faststart", output],
            on_tick=_on_tick,
            **common,
        )
        if not has_streams(output, video=True, audio=True, ffprobe_path=ffprobe_path):
            raise RuntimeError("Converted MP4 is missing valid video or audio streams.")

    apply_mutagen_metadata(output, metadata, cover_jpg=jpg)
    return output


def build_mp3_output(
    source,
    output,
    jpg,
    bitrate,
    status,
    item_prefix,
    ffmpeg_path,
    ffprobe_path,
    cancel_check=None,
    active_proc_holder=None,
    metadata=None,
):
    title = safe_title_from_source(source)

    def _on_tick(progress_line):
        if progress_line.startswith("out_time="):
            val = progress_line.split("=", 1)[1].split(".")[0]
            if val and val != "N/A":
                status.emit(f"{item_prefix}Encoding MP3 {bitrate} ({val}): {title}")

    run_ffmpeg(
        ["-i", source, "-map", "0:a:0", "-c:a", "libmp3lame", "-b:a", bitrate,
         "-map_metadata", "0", "-id3v2_version", "3", output],
        ffmpeg_path=ffmpeg_path,
        cancel_check=cancel_check,
        on_tick=_on_tick,
        active_proc_holder=active_proc_holder,
    )

    if not output.is_file() or output.stat().st_size == 0:
        raise RuntimeError(f"MP3 conversion failed for {title}.")
    streams = inspect_media(output, ffprobe_path=ffprobe_path)
    if not any(
        s.get("codec_type") == "audio" and s.get("codec_name") == "mp3"
        for s in streams
    ):
        raise RuntimeError(f"MP3 verification failed for {title}.")

    apply_mutagen_metadata(output, metadata, cover_jpg=jpg)
    return output


# --------------------------------------------------
# URL CHECKER
# --------------------------------------------------


class URLChecker(QThread):
    result = Signal(str, bool, bool, int, str)

    def __init__(self, url):
        super().__init__()
        self.url = url

    def run(self):
        try:
            options = {
                "quiet": True,
                "no_warnings": True,
                "noplaylist": False,
                "extract_flat": "in_playlist",
                "skip_download": True,
                "socket_timeout": 12,
                "retries": 1,
            }
            with yt_dlp.YoutubeDL(options) as ydl:
                info = ydl.extract_info(self.url, download=False)

            if not info:
                raise RuntimeError("No video or playlist information was returned.")

            is_playlist = info.get("_type") == "playlist" or "entries" in info
            entries = info.get("entries")
            count = 0
            if is_playlist:
                if isinstance(entries, list):
                    count = len(entries)
                elif info.get("playlist_count"):
                    count = int(info["playlist_count"])

            self.result.emit(self.url, True, is_playlist, count, "Link is available")
        except Exception as error:
            self.result.emit(self.url, False, False, 0, str(error))


# --------------------------------------------------
# DOWNLOAD WORKER
# --------------------------------------------------


class YtdlpErrorLogger:
    """Collects yt-dlp errors (private/deleted items etc.) so they can be shown to the user."""

    def __init__(self):
        self.errors = []

    def debug(self, msg):
        pass

    def info(self, msg):
        pass

    def warning(self, msg):
        pass

    def error(self, msg):
        text = ANSI_RE.sub("", str(msg)).strip()
        if text and text not in self.errors:
            self.errors.append(text)


class DownloadWorker(QThread):
    progress = Signal(int)
    status = Signal(str)
    speed = Signal(str)
    completed = Signal(str)
    failed = Signal(str)
    cancelled = Signal()

    UI_INTERVAL_SEC = 0.15
    MAX_REPORTED_ERRORS = 20

    def __init__(
        self,
        url,
        folder,
        file_type,
        quality,
        bitrate="320k",
        start_index=None,
        end_index=None,
        is_playlist=False,
    ):
        super().__init__()
        self.url = url
        self.folder = Path(folder)
        self.file_type = file_type
        self.quality = quality
        self.bitrate = bitrate if bitrate in MP3_BITRATES else "320k"
        self.start_index = start_index
        self.end_index = end_index
        self.is_playlist = is_playlist
        self._cancel_requested = False
        self._active_proc = {"proc": None}
        self._current_item_label = ""
        self._playlist_total = 0
        self._downloaded_items = set()
        self._last_ui_emit = 0.0
        self._last_progress = -1
        self._last_status = ""
        self._last_speed = ""
        self._logger = YtdlpErrorLogger()

    def request_cancel(self):
        # Called from the UI thread: signal only, never block. The worker thread waits for the process.
        self._cancel_requested = True
        proc = self._active_proc.get("proc")
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass

    def is_cancelled(self):
        return self._cancel_requested

    def _check_cancelled(self):
        if self._cancel_requested:
            raise DownloadCancelledError("Download cancelled.")

    def _emit_throttled(self, pct=None, status_text=None, speed_text=None, force=False):
        now = time.monotonic()
        if not force and (now - self._last_ui_emit) < self.UI_INTERVAL_SEC:
            return
        self._last_ui_emit = now

        if pct is not None and pct != self._last_progress:
            self._last_progress = pct
            self.progress.emit(pct)

        if status_text is not None and status_text != self._last_status:
            self._last_status = status_text
            self.status.emit(status_text)

        if speed_text is not None and speed_text != self._last_speed:
            self._last_speed = speed_text
            self.speed.emit(speed_text)

    @staticmethod
    def _format_speed(bytes_per_sec):
        if not bytes_per_sec or bytes_per_sec <= 0:
            return None
        mib_s = bytes_per_sec / (1024.0 * 1024.0)
        if mib_s >= 1.0:
            return f"Speed: {mib_s:.2f} MiB/s"
        return f"Speed: {bytes_per_sec / 1024.0:.1f} KiB/s"

    def _format_item_prefix(self, data):
        info = data.get("info_dict") or {}
        title = str(info.get("title") or info.get("track") or "").strip()
        index = info.get("playlist_index") or info.get("playlist_autonumber")
        total = self._playlist_total or info.get("playlist_count") or info.get("n_entries")

        if index and total:
            counter = f"Item {index}/{total}"
        elif index:
            counter = f"Item {index}"
        else:
            counter = ""

        if counter and title:
            return f"{counter}: {title} - "
        if counter:
            return f"{counter} - "
        if title:
            return f"{title} - "
        return ""

    def progress_hook(self, data):
        self._check_cancelled()

        info = data.get("info_dict") or {}
        raw_index = info.get("playlist_index") or info.get("playlist_autonumber")
        total = info.get("playlist_count") or info.get("n_entries")
        if self.is_playlist and total and not self._playlist_total:
            s_idx = (self.start_index - 1) if self.start_index else 0
            e_idx = min(self.end_index or int(total), int(total))
            self._playlist_total = max(0, e_idx - s_idx)

        prefix = self._format_item_prefix(data)
        if prefix:
            self._current_item_label = prefix

        count_prefix = ""
        if self.is_playlist:
            if self._playlist_total > 0:
                count_prefix = f"[{len(self._downloaded_items)}/{self._playlist_total} downloaded] "
            elif self._downloaded_items:
                count_prefix = f"[{len(self._downloaded_items)} downloaded] "

        status_state = data.get("status")
        if status_state == "downloading":
            total_bytes = data.get("total_bytes") or data.get("total_bytes_estimate")
            downloaded = data.get("downloaded_bytes", 0)
            pct = min(int(downloaded / total_bytes * 65), 65) if total_bytes else None

            speed_formatted = self._format_speed(data.get("speed"))
            if not speed_formatted and data.get("_speed_str"):
                cleaned_speed = ANSI_RE.sub("", str(data["_speed_str"])).strip()
                if cleaned_speed and cleaned_speed.upper() != "N/A":
                    speed_formatted = f"Speed: {cleaned_speed}"

            eta = ANSI_RE.sub("", str(data.get("_eta_str") or "")).strip()
            eta_part = f"  ETA: {eta}" if eta and eta.upper() != "N/A" else ""
            status_msg = f"{count_prefix}{self._current_item_label}Downloading...{eta_part}"

            self._emit_throttled(pct=pct, status_text=status_msg, speed_text=speed_formatted)

        elif status_state == "finished":
            item_key = info.get("id") or raw_index or info.get("title") or len(self._downloaded_items)
            self._downloaded_items.add(item_key)
            if self.is_playlist:
                done = len(self._downloaded_items)
                counter = f"{done}/{self._playlist_total}" if self._playlist_total > 0 else str(done)
                status_msg = f"[{counter} downloaded] {self._current_item_label}Preparing media..."
            else:
                status_msg = f"{self._current_item_label}Download received. Preparing media..."

            self._emit_throttled(pct=65, status_text=status_msg, force=True)

    @staticmethod
    def extract_video_id(path):
        parts = path.stem.split("___")
        return parts[1] if len(parts) >= 3 else None

    @staticmethod
    def media_files(work_dir, want_video, ffprobe_path):
        excluded_ext = {
            ".jpg", ".jpeg", ".png", ".webp", ".gif", ".json", ".description",
            ".part", ".ytdl", ".vtt", ".srt", ".ass", ".lrc", ".txt", ".temp",
        }

        found = []
        for path in work_dir.iterdir():
            if not path.is_file():
                continue
            if path.name.startswith(("processed_", "cover_")):
                continue
            if path.suffix.lower() in excluded_ext:
                continue
            if has_streams(path, video=want_video, audio=True, ffprobe_path=ffprobe_path):
                found.append(path)

        return sorted(found, key=lambda p: p.name.lower())

    @staticmethod
    def _find_sidecar(work_dir, video_id, extensions):
        if not video_id:
            return None
        for path in sorted(work_dir.iterdir(), key=lambda p: p.name.lower()):
            if path.is_file() and path.suffix.lower() in extensions and f"___{video_id}___" in path.name:
                return path
        return None

    @classmethod
    def find_thumbnail(cls, work_dir, video_id):
        return cls._find_sidecar(work_dir, video_id, {".jpg", ".jpeg", ".webp", ".png"})

    @classmethod
    def find_info_dict(cls, work_dir, video_id, root_info):
        path = cls._find_sidecar(work_dir, video_id, {".json"})
        if path:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
            except Exception:
                pass

        if isinstance(root_info, dict):
            entries = root_info.get("entries")
            if isinstance(entries, list) and video_id:
                for entry in entries:
                    if isinstance(entry, dict) and str(entry.get("id") or "") == str(video_id):
                        return entry
            if "entries" not in root_info:
                return root_info

        return {}

    def download_options(self, work_dir, ffmpeg_path):
        options = {
            "outtmpl": str(work_dir / "%(playlist_index|0)05d___%(id)s___%(title).140s.%(ext)s"),
            "noplaylist": not self.is_playlist,
            "ignoreerrors": True,
            "quiet": True,
            "no_warnings": True,
            "logger": self._logger,
            "overwrites": False,
            "retries": 5,
            "fragment_retries": 5,
            "file_access_retries": 3,
            "socket_timeout": 15,
            "concurrent_fragment_downloads": 2,
            "http_chunk_size": 1048576,
            "progress_hooks": [self.progress_hook],
            "writethumbnail": True,
            "writeinfojson": True,
            "windowsfilenames": True,
        }

        if self.file_type == "MP3":
            options["format"] = "bestaudio[ext=m4a]/bestaudio/best"
        else:
            # Resolution first, then prefer H.264/AAC (MP4-friendly, fast remux).
            # Ranking codec first would cap YouTube at 1080p, where H.264 stops.
            res = "res" if self.quality == "Maximum" else f"res:{int(self.quality[:-1])}"
            options["format"] = "bv*+ba/b"
            options["format_sort"] = [res, "vcodec:h264", "acodec:aac"]

        proxy = load_settings().get("proxy")
        if isinstance(proxy, str) and proxy.strip():
            options["proxy"] = proxy.strip()

        if self.is_playlist and (self.start_index is not None or self.end_index is not None):
            start_str = str(self.start_index) if self.start_index is not None else "1"
            end_str = str(self.end_index) if self.end_index is not None else ""
            options["playlist_items"] = f"{start_str}:{end_str}"

        if ffmpeg_path:
            options["ffmpeg_location"] = str(Path(ffmpeg_path).parent)
        return options

    def _prepare_jpeg_cover(self, source, index, work_dir, ffmpeg_path):
        thumbnail = self.find_thumbnail(work_dir, self.extract_video_id(source))
        if not thumbnail:
            return None

        jpg = work_dir / f"cover_{index:05d}.jpg"
        try:
            prepared = prepare_jpeg_cover(
                thumbnail,
                jpg,
                ffmpeg_path=ffmpeg_path,
                cancel_check=self.is_cancelled,
                active_proc_holder=self._active_proc,
            )
            if prepared:
                return prepared
        except DownloadCancelledError:
            jpg.unlink(missing_ok=True)
            raise
        except Exception:
            pass
        jpg.unlink(missing_ok=True)
        return None

    def process_one(self, source, index, total, work_dir, final_files, ffmpeg_path, ffprobe_path, metadata=None):
        self._check_cancelled()

        title = safe_title_from_source(source)
        item_prefix = f"Item {index}/{total}: {title} - "
        setting = self.bitrate if self.file_type == "MP3" else self.quality
        self._emit_throttled(status_text=f"{item_prefix}Processing ({setting})...", force=True)

        jpg = self._prepare_jpeg_cover(source, index, work_dir, ffmpeg_path=ffmpeg_path)
        self._check_cancelled()

        ext = ".mp3" if self.file_type == "MP3" else ".mp4"
        output = work_dir / f"processed_{index:05d}{ext}"
        common = dict(
            status=self.status,
            item_prefix=item_prefix,
            ffmpeg_path=ffmpeg_path,
            ffprobe_path=ffprobe_path,
            cancel_check=self.is_cancelled,
            active_proc_holder=self._active_proc,
            metadata=metadata,
        )

        try:
            if self.file_type == "MP3":
                build_mp3_output(source, output, jpg, self.bitrate, **common)
            else:
                build_mp4_output(source, output, jpg, **common)
            self._check_cancelled()
            final_path = unique_destination(self.folder, f"{title}{ext}")
            output.replace(final_path)
            final_files.append(final_path)
        finally:
            if jpg:
                jpg.unlink(missing_ok=True)

    def _ytdlp_error_report(self):
        errors = self._logger.errors
        if not errors:
            return ""
        shown = errors[: self.MAX_REPORTED_ERRORS]
        more = len(errors) - len(shown)
        text = "\n\nSkipped by the downloader:\n" + "\n".join(shown)
        if more > 0:
            text += f"\n...and {more} more."
        return text

    def run(self):
        work_dir = None
        keep_work_dir = False
        was_cancelled = False

        try:
            self._check_cancelled()
            self.folder.mkdir(parents=True, exist_ok=True)

            ffmpeg_path = find_program("ffmpeg")
            ffprobe_path = find_program("ffprobe")
            if not ffmpeg_path or not ffprobe_path:
                raise RuntimeError(
                    "FFmpeg and FFprobe are required. Add them to PATH, update FFMPEG_DIRS, or set ffmpeg_dir in settings.json."
                )

            work_dir = Path(tempfile.mkdtemp(prefix=".downly-work-", dir=str(self.folder)))

            self._emit_throttled(status_text="Reading video or playlist...", force=True)
            options = self.download_options(work_dir, ffmpeg_path=ffmpeg_path)

            try:
                with yt_dlp.YoutubeDL(options) as downloader:
                    info = downloader.extract_info(self.url, download=True)
            except DownloadCancelled:
                raise DownloadCancelledError("Download cancelled.")
            except Exception as yt_err:
                if self._cancel_requested:
                    raise DownloadCancelledError("Download cancelled.") from yt_err
                raise

            self._check_cancelled()

            if not info:
                raise RuntimeError("yt-dlp did not return video information." + self._ytdlp_error_report())

            want_video = self.file_type == "MP4"
            sources = self.media_files(work_dir, want_video, ffprobe_path=ffprobe_path)

            if not sources:
                files = ", ".join(p.name for p in work_dir.iterdir()) or "(empty)"
                raise RuntimeError(
                    "No downloaded media file was detected.\n"
                    f"Files found in temporary folder: {files}"
                    + self._ytdlp_error_report()
                )

            total = len(sources)
            self._emit_throttled(
                pct=70,
                status_text=f"Downloaded {total} item(s). Processing...",
                speed_text="Speed: --",
                force=True,
            )

            final_files = []
            errors = []

            for index, source in enumerate(sources, start=1):
                self._check_cancelled()
                try:
                    video_id = self.extract_video_id(source)
                    item_info = self.find_info_dict(work_dir, video_id, info)
                    metadata = build_metadata_dict(item_info, safe_title_from_source(source))
                    self.process_one(
                        source,
                        index,
                        total,
                        work_dir,
                        final_files,
                        ffmpeg_path=ffmpeg_path,
                        ffprobe_path=ffprobe_path,
                        metadata=metadata,
                    )
                except DownloadCancelledError:
                    raise
                except Exception as error:
                    if self._cancel_requested:
                        raise DownloadCancelledError("Download cancelled.") from error
                    errors.append(f"{safe_title_from_source(source)}: {error}")

                self._emit_throttled(pct=70 + int(index / total * 30), force=True)

            self._check_cancelled()

            if not final_files:
                details = "\n\n".join(errors) if errors else "No files were processed."
                raise RuntimeError(
                    f"All {total} downloaded item(s) failed during processing.\n\n{details}"
                )

            heading = "Downloaded {} item(s) from playlist" if self.is_playlist else "Completed {} output file(s)"
            summary = heading.format(len(final_files)) + ":\n\n" + "\n".join(str(p) for p in final_files)

            # _playlist_total is already the number of items in the requested range.
            if self.is_playlist and self._playlist_total and len(final_files) < self._playlist_total:
                summary += (
                    f"\n\nNote: requested {self._playlist_total} item(s), "
                    f"saved {len(final_files)}."
                )

            if errors:
                summary += "\n\nSome items could not be processed:\n" + "\n".join(errors)

            summary += self._ytdlp_error_report()

            self._emit_throttled(
                pct=100,
                status_text=(
                    f"Download completed ({len(final_files)} item(s))."
                    if self.is_playlist
                    else "Download completed."
                ),
                speed_text="Speed: --",
                force=True,
            )
            self.completed.emit(summary)

        except DownloadCancelledError:
            was_cancelled = True
            self._emit_throttled(
                pct=0,
                status_text="Cancelled. Partial files cleaned up.",
                speed_text="Speed: --",
                force=True,
            )
            self.cancelled.emit()

        except Exception as error:
            message = str(error)
            if work_dir and work_dir.exists():
                keep_work_dir = True
                message += f"\n\nTemporary files were kept here:\n{work_dir}"
            self.failed.emit(message)

        finally:
            if work_dir and work_dir.exists() and (was_cancelled or not keep_work_dir):
                shutil.rmtree(work_dir, ignore_errors=True)


# --------------------------------------------------
# MAIN WINDOW
# --------------------------------------------------


class Downly(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Downly")
        icon_path = resource_path("icon.ico")
        if Path(icon_path).is_file():
            app_icon = QIcon(icon_path)
            self.setWindowIcon(app_icon)
            QApplication.instance().setWindowIcon(app_icon)
        self.setMinimumSize(650, 800)

        self.folder = default_folder()
        self.checker = None
        self.worker = None
        self.is_playlist_url = False

        self.setup_style()
        self.build_ui()
        self.format_changed(self.format_box.currentText())
        self.refresh_playlist_ui()

        self.check_timer = QTimer(self)
        self.check_timer.setSingleShot(True)
        self.check_timer.timeout.connect(self.check_url)

    def setup_style(self):
        self.setStyleSheet("""
            QMainWindow, QWidget {
                background-color: #171717;
                color: #eeeeee;
                font-family: Segoe UI;
                font-size: 14px;
            }
            QLabel#heading {
                color: #d6b45c;
                font-size: 34px;
                font-weight: bold;
            }
            QLabel#subtitle { color: #999999; font-size: 13px; }
            QLineEdit, QComboBox {
                background: #242424;
                border: 1px solid #444444;
                border-radius: 8px;
                padding: 11px;
                color: white;
            }
            QLineEdit:focus, QComboBox:focus { border: 1px solid #d6b45c; }
            QCheckBox { color: #dddddd; spacing: 8px; }
            QPushButton {
                background: #d6b45c;
                color: #171717;
                border: none;
                border-radius: 8px;
                padding: 12px;
                font-weight: bold;
            }
            QPushButton:hover { background: #e6c878; }
            QPushButton:disabled { background: #555555; color: #aaaaaa; }
            QPushButton#secondary {
                background: #303030;
                color: white;
                border: 1px solid #484848;
            }
            QPushButton#danger {
                background: #a83838;
                color: white;
            }
            QPushButton#danger:hover {
                background: #c24242;
            }
            QProgressBar {
                background: #292929;
                border: none;
                border-radius: 6px;
                height: 15px;
                text-align: center;
            }
            QProgressBar::chunk {
                background: #d6b45c;
                border-radius: 6px;
            }
        """)

    def build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)

        layout = QVBoxLayout(central)
        layout.setContentsMargins(40, 30, 40, 30)
        layout.setSpacing(15)

        heading = QLabel("DOWNLY")
        heading.setObjectName("heading")
        heading.setAlignment(Qt.AlignCenter)
        layout.addWidget(heading)

        subtitle = QLabel("Simple video and audio downloader")
        subtitle.setObjectName("subtitle")
        subtitle.setAlignment(Qt.AlignCenter)
        layout.addWidget(subtitle)

        layout.addSpacing(8)
        layout.addWidget(QLabel("Video or playlist URL"))

        url_row = QHBoxLayout()
        self.url_input = QLineEdit()
        self.url_input.setPlaceholderText("Paste a video or playlist link...")
        self.url_input.textChanged.connect(self.url_changed)
        url_row.addWidget(self.url_input)

        self.indicator = QLabel("●")
        self.indicator.setFixedWidth(25)
        self.indicator.setAlignment(Qt.AlignCenter)
        self.indicator.setStyleSheet("color: #888888; font-size: 22px;")
        url_row.addWidget(self.indicator)
        layout.addLayout(url_row)

        self.url_message = QLabel("Paste a URL to check availability")
        self.url_message.setStyleSheet("color: #888888;")
        layout.addWidget(self.url_message)

        self.whole_playlist_box = QCheckBox("Download the whole playlist (not just this video)")
        self.whole_playlist_box.toggled.connect(self.refresh_playlist_ui)
        layout.addWidget(self.whole_playlist_box)

        self.range_label = QLabel("Playlist range (optional)")
        layout.addWidget(self.range_label)

        range_row = QHBoxLayout()
        self.start_input = QLineEdit()
        self.start_input.setPlaceholderText("From # (e.g. 1)")
        range_row.addWidget(self.start_input)

        self.end_input = QLineEdit()
        self.end_input.setPlaceholderText("To # (optional)")
        range_row.addWidget(self.end_input)
        layout.addLayout(range_row)

        layout.addWidget(QLabel("Format"))
        self.format_box = QComboBox()
        self.format_box.addItems(FORMATS)
        self.format_box.setCurrentText(setting_choice("format", FORMATS, "MP4"))
        self.format_box.currentTextChanged.connect(self.format_changed)
        layout.addWidget(self.format_box)

        self.quality_label = QLabel("Video quality")
        layout.addWidget(self.quality_label)

        self.quality_box = QComboBox()
        self.quality_box.addItems(QUALITIES)
        self.quality_box.setCurrentText(setting_choice("quality", QUALITIES, "Maximum"))
        self.quality_box.currentTextChanged.connect(lambda v: save_settings({"quality": v}))
        layout.addWidget(self.quality_box)

        self.bitrate_label = QLabel("MP3 bitrate")
        layout.addWidget(self.bitrate_label)

        self.bitrate_box = QComboBox()
        self.bitrate_box.addItems(MP3_BITRATES)
        self.bitrate_box.setCurrentText(setting_choice("mp3_bitrate", MP3_BITRATES, "320k"))
        self.bitrate_box.currentTextChanged.connect(lambda v: save_settings({"mp3_bitrate": v}))
        layout.addWidget(self.bitrate_box)

        layout.addWidget(QLabel("Save location"))
        folder_row = QHBoxLayout()

        self.folder_input = QLineEdit(self.folder)
        self.folder_input.setReadOnly(True)
        folder_row.addWidget(self.folder_input)

        change_button = QPushButton("Change")
        change_button.setObjectName("secondary")
        change_button.clicked.connect(self.choose_folder)
        folder_row.addWidget(change_button)
        layout.addLayout(folder_row)

        action_row = QHBoxLayout()
        self.download_button = QPushButton("DOWNLOAD")
        self.download_button.setMinimumHeight(48)
        self.download_button.clicked.connect(self.start_download)
        action_row.addWidget(self.download_button)

        self.cancel_button = QPushButton("CANCEL")
        self.cancel_button.setObjectName("danger")
        self.cancel_button.setMinimumHeight(48)
        self.cancel_button.setVisible(False)
        self.cancel_button.clicked.connect(self.cancel_download)
        action_row.addWidget(self.cancel_button)
        layout.addLayout(action_row)

        self.progress_bar = QProgressBar()
        self.progress_bar.setValue(0)
        layout.addWidget(self.progress_bar)

        self.status_label = QLabel("Ready")
        self.status_label.setAlignment(Qt.AlignCenter)
        self.status_label.setWordWrap(True)
        self.status_label.setStyleSheet("color: #aaaaaa;")
        layout.addWidget(self.status_label)

        self.speed_label = QLabel("Speed: --")
        self.speed_label.setAlignment(Qt.AlignCenter)
        self.speed_label.setStyleSheet("color: #d6b45c; font-size: 12px;")
        layout.addWidget(self.speed_label)

        layout.addStretch()

        footer = QLabel("DOWNLY  •  DOWNLOAD WITH EASE")
        footer.setAlignment(Qt.AlignCenter)
        footer.setStyleSheet("color: #666666; font-size: 11px;")
        layout.addWidget(footer)

    # ----------------------------------------------
    # PLAYLIST UI
    # ----------------------------------------------

    def effective_playlist(self, url):
        """A plain playlist link is a playlist; a video-inside-playlist link only if the box is ticked."""
        if not (self.is_playlist_url or looks_like_playlist_url(url)):
            return False
        if is_video_in_playlist_url(url):
            return self.whole_playlist_box.isChecked()
        return True

    def refresh_playlist_ui(self):
        url = self.url_input.text().strip()
        mixed = bool(url) and is_video_in_playlist_url(url)
        self.whole_playlist_box.setVisible(mixed)
        if not mixed and self.whole_playlist_box.isChecked():
            self.whole_playlist_box.setChecked(False)  # re-enters via toggled; harmless

        show_range = bool(url) and self.effective_playlist(url)
        self.range_label.setVisible(show_range)
        self.start_input.setVisible(show_range)
        self.end_input.setVisible(show_range)
        if not show_range:
            self.start_input.clear()
            self.end_input.clear()

    # ----------------------------------------------
    # URL CHECKING
    # ----------------------------------------------

    def set_indicator(self, state, message):
        colors = {
            "neutral": "#888888",
            "checking": "#d6b45c",
            "valid": "#38c878",
            "invalid": "#ed5b5b",
        }
        symbols = {
            "neutral": "●",
            "checking": "●",
            "valid": "✓",
            "invalid": "✕",
        }

        self.indicator.setText(symbols[state])
        self.indicator.setStyleSheet(f"color: {colors[state]}; font-size: 22px;")
        self.url_message.setText(message)
        self.url_message.setStyleSheet(f"color: {colors[state]};")

    def url_changed(self):
        self.check_timer.stop()
        if self.worker and self.worker.isRunning():
            return

        url = self.url_input.text().strip()
        if not url or not url.startswith(("https://", "http://")):
            self.is_playlist_url = False
            self.refresh_playlist_ui()
            if url:
                self.set_indicator("invalid", "Enter a valid URL")
            else:
                self.set_indicator("neutral", "Paste a URL to check availability")
            return

        self.is_playlist_url = looks_like_playlist_url(url)
        self.refresh_playlist_ui()

        self.set_indicator("checking", "Checking video or playlist...")
        self.check_timer.start(1500)

    def check_url(self):
        if self.worker and self.worker.isRunning():
            return

        url = self.url_input.text().strip()
        if not url:
            return

        if self.checker and self.checker.isRunning():
            self.check_timer.start(800)
            return

        checker = URLChecker(url)
        self.checker = checker
        checker.result.connect(self.url_check_finished)
        checker.finished.connect(checker.deleteLater)
        checker.finished.connect(lambda c=checker: self._clear_checker(c))
        checker.start()

    def _clear_checker(self, checker):
        if self.checker is checker:
            self.checker = None

    def url_check_finished(self, url, available, is_playlist, count, _message):
        if url != self.url_input.text().strip():
            return

        if not available:
            self.is_playlist_url = False
            self.refresh_playlist_ui()
            self.set_indicator("invalid", "✕ Link could not be verified")
            return

        self.is_playlist_url = is_playlist
        self.refresh_playlist_ui()
        suffix = f" ({count} videos)" if count > 0 else ""
        if is_playlist and is_video_in_playlist_url(url):
            self.set_indicator("valid", f"✓ Video is available — part of a playlist{suffix}")
        elif is_playlist:
            self.set_indicator("valid", f"✓ Playlist is available{suffix}")
        else:
            self.set_indicator("valid", "✓ Video link is available")

    # ----------------------------------------------
    # FORMAT AND FOLDER
    # ----------------------------------------------

    def format_changed(self, value):
        is_mp4 = value == "MP4"
        self.quality_label.setVisible(is_mp4)
        self.quality_box.setVisible(is_mp4)
        self.bitrate_label.setVisible(not is_mp4)
        self.bitrate_box.setVisible(not is_mp4)
        if value in FORMATS:
            save_settings({"format": value})

    def choose_folder(self):
        selected = QFileDialog.getExistingDirectory(self, "Choose download folder", self.folder)
        if selected:
            self.folder = selected
            self.folder_input.setText(selected)
            save_settings({"folder": selected})

    # ----------------------------------------------
    # DOWNLOAD & CANCEL
    # ----------------------------------------------

    def _parse_range(self, is_playlist):
        if not is_playlist:
            return None, None

        start_text = self.start_input.text().strip()
        end_text = self.end_input.text().strip()
        start_val = None
        end_val = None

        if start_text:
            if not start_text.isdigit() or int(start_text) < 1:
                raise ValueError("Playlist 'From #' must be a positive whole number.")
            start_val = int(start_text)

        if end_text:
            if not end_text.isdigit() or int(end_text) < 1:
                raise ValueError("Playlist 'To #' must be a positive whole number.")
            end_val = int(end_text)

        if start_val is not None and end_val is not None and start_val > end_val:
            raise ValueError("Playlist 'From #' cannot be greater than 'To #'.")

        return start_val, end_val

    def start_download(self):
        self.check_timer.stop()
        url = self.url_input.text().strip()

        if not url:
            self.status_label.setText("Please enter a video or playlist URL.")
            return

        if not url.startswith(("http://", "https://")):
            self.status_label.setText("Please enter a valid HTTP or HTTPS URL.")
            return

        if self.worker and self.worker.isRunning():
            return

        is_playlist = self.effective_playlist(url)

        try:
            start_idx, end_idx = self._parse_range(is_playlist)
        except ValueError as err:
            self.status_label.setText(str(err))
            return

        self.download_button.setVisible(False)
        self.cancel_button.setVisible(True)
        self.cancel_button.setEnabled(True)
        self.progress_bar.setValue(0)
        self.speed_label.setText("Speed: --")

        worker = DownloadWorker(
            url,
            self.folder,
            self.format_box.currentText(),
            self.quality_box.currentText(),
            self.bitrate_box.currentText(),
            start_index=start_idx,
            end_index=end_idx,
            is_playlist=is_playlist,
        )
        self.worker = worker

        worker.progress.connect(self.progress_bar.setValue)
        worker.status.connect(self.status_label.setText)
        worker.speed.connect(self.speed_label.setText)
        worker.completed.connect(self.download_completed)
        worker.failed.connect(self.download_failed)
        worker.cancelled.connect(self.download_cancelled)
        worker.finished.connect(self.download_finished)
        worker.finished.connect(worker.deleteLater)
        worker.finished.connect(lambda w=worker: self._clear_worker(w))
        worker.start()

    def cancel_download(self):
        if self.worker and self.worker.isRunning():
            self.cancel_button.setEnabled(False)
            self.status_label.setText("Cancelling and cleaning up files...")
            self.worker.request_cancel()

    def _clear_worker(self, worker):
        if self.worker is worker:
            self.worker = None

    def download_completed(self, summary):
        self.progress_bar.setValue(100)
        self.speed_label.setText("Speed: --")
        MessageDialog(self, summary).exec()

    def download_cancelled(self):
        self.progress_bar.setValue(0)
        self.speed_label.setText("Speed: --")

    def download_failed(self, error):
        self.speed_label.setText("Speed: --")
        first_line = error.splitlines()[0] if error else "Download failed"
        self.status_label.setText(f"Error: {first_line}")
        MessageDialog(
            self,
            error or "Download failed.",
            title="Download failed",
            badge_text="DOWNLOAD FAILED",
            badge_color="#ed5b5b",
        ).exec()

    def download_finished(self):
        self.cancel_button.setVisible(False)
        self.download_button.setVisible(True)
        self.download_button.setEnabled(True)
        self.download_button.setText("DOWNLOAD")

    def closeEvent(self, event):
        if self.worker and self.worker.isRunning():
            self.status_label.setText("Click CANCEL or wait for the download to finish before closing.")
            event.ignore()
            return

        if self.checker and self.checker.isRunning():
            self.status_label.setText("Please wait for the link check to finish.")
            event.ignore()
            return

        event.accept()


# --------------------------------------------------
# START APPLICATION
# --------------------------------------------------

if __name__ == "__main__":
    app = QApplication(sys.argv)
    window = Downly()
    window.show()
    sys.exit(app.exec())
