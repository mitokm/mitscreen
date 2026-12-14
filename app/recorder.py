"""Screen recording through ffmpeg (gdigrab)."""

from __future__ import annotations

import os
import re
import tempfile
import time
import shutil
import sys
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QProcess, QRect, Qt, QTimer, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QWidget

from .config import Settings
from .recframe import RecordingFrame
from .loopback import Loopback


def find_ffmpeg() -> str | None:
    # bundled copies first: next to the exe (installer layout) or in the
    # PyInstaller bundle, then PATH, then the classic fixed locations
    bundled: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        bundled.append(Path(meipass) / "ffmpeg.exe")
    bundled.append(Path(sys.executable).resolve().parent / "ffmpeg.exe")
    bundled.append(Path(__file__).resolve().parent.parent / "ffmpeg.exe")
    for path in bundled:
        if path.is_file():
            return str(path)
    candidate = shutil.which("ffmpeg")
    if candidate:
        return candidate
    for path in (r"C:\ffmpeg\bin\ffmpeg.exe", r"C:\Program Files\ffmpeg\bin\ffmpeg.exe"):
        if os.path.isfile(path):
            return path
    return None


class StopBar(QWidget):
    """Small always-on-top controller shown while recording."""

    stop_clicked = Signal()
    pause_clicked = Signal()

    def __init__(self):
        super().__init__(None, Qt.WindowType.FramelessWindowHint
                         | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.Tool)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(
            """
            StopBar { background: rgba(20,22,27,0.96); border: 1px solid #3b4049; border-radius: 10px; }
            QLabel { color: #e8eaee; font-size: 13px; }
            QPushButton { background: #dc2626; color: white; border: none; border-radius: 7px;
                          padding: 6px 14px; font-weight: 600; }
            QPushButton:hover { background: #ef4444; }
            """
        )
        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 8, 10, 8)
        layout.setSpacing(10)
        self.dot = QLabel("●")
        self.dot.setStyleSheet("color: #ef4444; font-size: 15px;")
        self.time_label = QLabel("00:00")
        self.hint = QLabel("đang quay")
        self.hint.setStyleSheet("color: #9aa3b2; font-size: 12px;")
        button = QPushButton("Dừng")
        button.clicked.connect(self.stop_clicked.emit)
        layout.addWidget(self.dot)
        layout.addWidget(self.time_label)
        layout.addWidget(self.hint)
        self.pause = QPushButton("Tạm dừng")
        self.pause.clicked.connect(self.pause_clicked.emit)
        layout.addWidget(self.pause)
        self.stop = button
        layout.addWidget(button)
        self.adjustSize()
        self._blink = False
        self._timer = QTimer(self)
        self._timer.setInterval(600)
        self._timer.timeout.connect(self._toggle_dot)
        self._timer.start()

    def _toggle_dot(self) -> None:
        self._blink = not self._blink
        self.dot.setStyleSheet(
            "color: %s; font-size: 15px;" % ("#ef4444" if self._blink else "#7f1d1d"))

    def set_status(self, status: str) -> None:
        paused = status == "tạm dừng"
        self.hint.setText(status)
        self.pause.setText("Tiếp tục" if paused else "Tạm dừng")
        self.pause.setEnabled(status in ("đang quay", "tạm dừng"))
        self.stop.setEnabled(status != "đang lưu")
        self.adjustSize()

    def set_elapsed(self, seconds: int) -> None:
        self.time_label.setText(f"{seconds // 60:02d}:{seconds % 60:02d}")


class Recorder(QProcess):
    """Thin wrapper around an ffmpeg gdigrab capture."""

    stopped = Signal(Path)
    failure = Signal(str)

    def __init__(self, settings: Settings, parent=None):
        super().__init__(parent)
        self.settings = settings
        self._output: Path | None = None
        self._bar: StopBar | None = None
        self._frame: RecordingFrame | None = None
        self._timer = QTimer(self)
        self._timer.setInterval(200)
        self._timer.timeout.connect(self._tick)
        self._timeout = QTimer(self)
        self._timeout.setSingleShot(True)
        self._timeout.timeout.connect(self.kill)
        self._elapsed = 0.0
        self._started = None
        self._phase = ""
        self._save_requested = False
        self._temp = None
        self._loopback = None
        self._log = b""
        self._video_origin = None
        self.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        self.finished.connect(self._on_finished)
        self.readyReadStandardOutput.connect(self._drain)

    @property
    def active(self) -> bool:
        return self._output is not None

    def start_recording(self, rect: QRect) -> bool:
        if self.active:
            return False
        self._ffmpeg = find_ffmpeg()
        if not self._ffmpeg:
            self.failure.emit("Không tìm thấy ffmpeg. Cài ffmpeg hoặc đặt ffmpeg.exe vào PATH.")
            return False

        width = rect.width() - (rect.width() % 2)
        height = rect.height() - (rect.height() % 2)
        if width < 16 or height < 16:
            self.failure.emit("Vùng quay quá nhỏ.")
            return False

        directory = self.settings.save_path
        try:
            directory.mkdir(parents=True, exist_ok=True)
            self._temp = Path(tempfile.mkdtemp(prefix=".mitscreen-", dir=directory))
        except OSError as exc:
            self.failure.emit(str(exc))
            return False
        self._output = directory / (f"rec-{datetime.now():%Y%m%d-%H%M%S-%f}.mp4")
        self._elapsed = 0.0
        self._save_requested = False
        self._segments = []
        self._fps = self.settings.record_fps
        self._system_audio = self.settings.record_system_audio
        self._video_args = [
            "-f", "gdigrab",
            "-draw_mouse", "1" if self.settings.show_cursor_in_recordings else "0",
            "-framerate", str(self._fps),
            "-offset_x", str(rect.x()), "-offset_y", str(rect.y()),
            "-video_size", f"{width}x{height}", "-i", "desktop",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", str(self.settings.record_crf),
            "-pix_fmt", "yuv420p", "-r", str(self._fps),
        ]
        if not self._start_segment():
            return False
        self._timer.start()
        self._show_frame(QRect(rect.x(), rect.y(), width, height))
        self._show_bar(rect)
        return True

    def _run(self, phase: str, args: list[str], loglevel="error") -> bool:
        self._phase = phase
        self._log = b""
        self.start(self._ffmpeg, ["-hide_banner", "-loglevel", loglevel, "-y", *args])
        if self.waitForStarted(4000):
            return True
        self._finish("Không khởi động được FFmpeg.")
        return False

    def _start_segment(self) -> bool:
        index = len(self._segments)
        self._video = self._temp / f"video-{index}.mp4"
        self._wav = self._temp / f"audio-{index}.wav"
        self._video_origin = None
        self._frame_count = 0
        if self._system_audio:
            try:
                self._loopback = Loopback(self._wav)
            except Exception as exc:
                self._finish(f"Không mở được tiếng hệ thống WASAPI. Kiểm tra thiết bị phát "
                             f"hoặc tắt thu tiếng hệ thống trong Cài đặt.\n{exc}")
                return False
        if not self._run("capture", ["-nostats", "-progress", "pipe:1",
                                     *self._video_args, str(self._video)], "info"):
            return False
        self._started = time.monotonic()
        if self._bar is not None:
            self._bar.set_status("đang quay")
        return True

    def _show_frame(self, rect: QRect) -> None:
        """Red border around the recorded area (drawn outside it)."""
        frame = RecordingFrame()
        frame.show_for(rect)
        self._frame = frame

    def _show_bar(self, rect: QRect) -> None:
        bar = StopBar()
        bar.stop_clicked.connect(self.stop_recording)
        bar.pause_clicked.connect(self.toggle_pause)
        bar.adjustSize()
        screen = QGuiApplication.screenAt(rect.center()) or QGuiApplication.primaryScreen()
        geometry = screen.availableGeometry() if screen else rect
        x = min(max(geometry.left() + 12, rect.right() - bar.width() - 12),
                geometry.right() - bar.width() - 12)
        below = rect.bottom() + 10
        above = rect.top() - bar.height() - 10
        if below + bar.height() < geometry.bottom():
            y = below
        elif above > geometry.top():
            y = above
        else:
            y = geometry.bottom() - bar.height() - 12
        bar.move(int(x), int(y))
        bar.show()
        bar.raise_()
        self._bar = bar

    def toggle_pause(self) -> None:
        if self._phase == "capture":
            self._end_segment("đang tạm dừng")
        elif self._phase == "paused":
            self._start_segment()

    def stop_recording(self) -> None:
        if not self.active or self._save_requested:
            return
        self._save_requested = True
        self._bar.set_status("đang lưu")
        if self._phase == "capture":
            self._end_segment("đang lưu")
        elif self._phase == "paused":
            self._save()

    def _end_segment(self, status: str) -> None:
        self._phase = "closing"
        self._freeze_clock()
        self._bar.set_status(status)
        # gdigrab must finish writing its MP4 index before we open the segment.
        self.write(b"q")
        self.closeWriteChannel()
        self._timeout.start(7000)
        try:
            self._close_audio()
        except OSError as exc:
            self._finish(str(exc))

    def _close_audio(self) -> None:
        if self._loopback is not None:
            loopback, self._loopback = self._loopback, None
            loopback.close()
            self._audio_origin = loopback.origin
            if loopback.error:
                raise loopback.error

    def _freeze_clock(self) -> None:
        if self._started is not None:
            self._elapsed += time.monotonic() - self._started
            self._started = None
        self._tick()

    def _tick(self) -> None:
        if self._bar is not None:
            active = time.monotonic() - self._started if self._started is not None else 0
            self._bar.set_elapsed(int(self._elapsed + active))

    def _drain(self) -> None:
        data = bytes(self.readAllStandardOutput())
        log = self._log + data
        if self._phase in ("capture", "closing"):
            frames = re.findall(rb"(?m)^frame=\s*(\d+)\r?$", log)
            if frames:
                self._frame_count = int(frames[-1])
            if self._video_origin is None:
                match = re.search(rb"Duration: N/A, start: (\d+\.\d+),", log)
                if match:
                    self._video_origin = float(match[1])
        self._log = log[-4096:]

    def _on_finished(self, exit_code: int, _status) -> None:
        if not self.active:
            return
        self._drain()
        self._timeout.stop()
        if exit_code != 0 or self._phase == "capture":
            log = self._log.decode("utf-8", "replace").strip()
            self._finish(log[-600:] or f"FFmpeg kết thúc với mã {exit_code}.")
        elif self._phase == "closing":
            if not self._frame_count:
                self._segment_ready(None)
            elif self._system_audio:
                self._mux_segment()
            else:
                self._segment_ready(self._video)
        elif self._phase == "mux":
            self._segment_ready(self._muxed)
        elif self._phase == "save":
            try:
                (self._temp / "final.mp4").rename(self._output)
            except OSError as exc:
                self._finish(str(exc))
            else:
                self._finish()

    def _mux_segment(self) -> None:
        self._muxed = self._temp / f"segment-{len(self._segments)}.mkv"
        if self._audio_origin is None:
            audio = ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
            filters = ""
        elif self._video_origin is None:
            self._finish("Không đọc được mốc thời gian gdigrab để đồng bộ tiếng.")
            return
        else:
            offset = self._audio_origin - self._video_origin
            audio = ["-i", str(self._wav)]
            filters = (f"adelay={round(offset * 1000)}:all=1," if offset >= 0 else
                       f"atrim=start={-offset:.6f},asetpts=PTS-STARTPTS,")
        duration = self._frame_count / self._fps
        self._run("mux", [
            "-i", str(self._video), *audio, "-map", "0:v:0", "-map", "1:a:0",
            "-c:v", "copy", "-af", filters + f"apad,atrim=duration={duration:.9f}",
            "-c:a", "pcm_s16le", "-ar", "48000", "-ac", "2", str(self._muxed),
        ])

    def _segment_ready(self, path: Path | None) -> None:
        if path is not None:
            self._segments.append((path, self._frame_count / self._fps))
        if self._save_requested:
            self._save()
        else:
            self._phase = "paused"
            self._bar.set_status("tạm dừng")

    def _save(self) -> None:
        if not self._segments:
            self._finish("Chưa ghi được khung hình nào.")
            return
        listing = self._temp / "segments.txt"
        try:
            listing.write_text("".join(f"file '{p.name}'\nduration {duration:.9f}\n"
                                       for p, duration in self._segments), encoding="ascii")
        except OSError as exc:
            self._finish(str(exc))
            return
        self._run("save", [
            "-f", "concat", "-i", str(listing), "-c:v", "copy",
            *(["-c:a", "aac", "-af", "aresample=async=1000:first_pts=0"]
              if self._system_audio else []),
            "-movflags", "+faststart", str(self._temp / "final.mp4"),
        ])

    def _finish(self, error: str | None = None) -> None:
        output = self._output
        self._output = None
        self._started = None
        self._phase = ""
        self._timer.stop()
        self._timeout.stop()
        if self.state() != QProcess.ProcessState.NotRunning:
            self.kill()
            self.waitForFinished(2000)
        try:
            self._close_audio()
        except OSError as exc:
            error = error or str(exc)
        for window in (self._bar, self._frame):
            if window is not None:
                window.close()
                window.deleteLater()
        self._bar = self._frame = None
        if error:
            self.failure.emit(f"{error}\nTệp tạm (nếu có): {self._temp}")
        else:
            shutil.rmtree(self._temp, ignore_errors=True)
            self.stopped.emit(output)
        self._temp = None
