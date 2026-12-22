"""Finding ffmpeg, probing videos and piping raw frames through it."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import threading
from dataclasses import dataclass
from functools import lru_cache

import numpy as np

from .common import YTBackupError

_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0


def find_ffmpeg(hint: str = "") -> str:
    """Explicit path, YTBACKUP_FFMPEG, the imageio-ffmpeg package, then PATH."""
    if hint:
        if os.path.isfile(hint):
            return hint
        raise YTBackupError(f"ffmpeg was not found at {hint}")
    env = os.environ.get("YTBACKUP_FFMPEG", "")
    if env and os.path.isfile(env):
        return env
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except (ImportError, RuntimeError):
        pass
    found = shutil.which("ffmpeg")
    if found:
        return found
    raise YTBackupError("ffmpeg was not found. Install the packages in requirements.txt or put ffmpeg on the PATH.")


def run(ffmpeg: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([ffmpeg, "-hide_banner", *args], stdin=subprocess.DEVNULL, capture_output=True,
                          creationflags=_NO_WINDOW)


@lru_cache(maxsize=None)
def major_version(ffmpeg: str) -> int:
    m = re.search(rb"ffmpeg version n?(\d+)", subprocess.run(
        [ffmpeg, "-version"], capture_output=True, creationflags=_NO_WINDOW).stdout)
    return int(m.group(1)) if m else 99  # nightly builds have no plain number


@lru_cache(maxsize=None)
def has_encoder(ffmpeg: str, name: str, try_it: bool = False) -> bool:
    """`try_it` runs a tiny encode: GPU encoders are listed even without a GPU."""
    if f" {name} ".encode() not in run(ffmpeg, "-encoders").stdout:
        return False
    return not try_it or run(ffmpeg, "-v", "error", "-f", "lavfi", "-i", "color=gray:s=1280x720:r=30",
                             "-frames:v", "3", "-pix_fmt", "yuv420p", "-c:v", name, "-f", "null", "-").returncode == 0


def gpu_decoder(ffmpeg: str, path: str) -> str:
    """A hardware decoder proven to work on this video, or ''."""
    for device in ("cuda", "d3d11va", "d3d12va", "dxva2", "videotoolbox", "vaapi"):
        r = run(ffmpeg, "-v", "error", "-hwaccel", device, "-i", path, "-map", "0:v:0", "-frames:v", "4",
                "-f", "rawvideo", "-pix_fmt", "gray", "-")
        if r.returncode == 0 and r.stdout and not r.stderr:
            return device
    return ""


@dataclass
class Probe:
    width: int
    height: int
    fps: float
    duration: float
    comment: str


def probe(ffmpeg: str, path: str) -> Probe:
    if not os.path.isfile(path):
        raise YTBackupError("The video file does not exist.")
    text = run(ffmpeg, "-i", path).stderr.decode("utf-8", "replace")
    video = re.search(r"Stream #.*Video:.*", text)
    size = re.search(r"[ ,](\d{2,5})x(\d{2,5})[ ,\[]", video.group(0) + " ") if video else None
    if not video or not size:
        raise YTBackupError("This file is not a video that ffmpeg can read.")
    fps = re.search(r"([\d.]+) fps", video.group(0))
    length = re.search(r"Duration: (\d+):(\d+):([\d.]+)", text)
    # long values are wrapped as lines with an empty key
    comment = re.search(r"^ +comment +: (.*(?:\r?\n +: .*)*)", text, re.M | re.I)
    return Probe(int(size.group(1)), int(size.group(2)), float(fps.group(1)) if fps else 25.0,
                 int(length.group(1)) * 3600 + int(length.group(2)) * 60 + float(length.group(3)) if length else 0.0,
                 re.sub(r"\r?\n +: ", "", comment.group(1)).strip() if comment else "")


def codec_args(codec: str, crf: int) -> list[str]:
    q = str(crf)
    # psychovisual tuning is off for the YouTube profiles: it only costs bits here
    known = {
        "h264_nvenc": ["-c:v", "h264_nvenc", "-preset", "p4", "-rc", "constqp", "-qp", q],
        "h264_qsv": ["-c:v", "h264_qsv", "-preset", "medium", "-q:v", q],
        "h264_amf": ["-c:v", "h264_amf", "-rc", "cqp", "-qp_i", q, "-qp_p", q],
        "x264": ["-c:v", "libx264", "-preset", "medium", "-x264-params", "psy=0:aq-mode=0", "-crf", q],
        "av1_small": ["-c:v", "libaom-av1", "-cpu-used", "8", "-row-mt", "1", "-tiles", "2x2", "-b:v", "0",
                      "-aom-params", "tune-content=screen:enable-palette=1", "-crf", q],
        "av1": ["-c:v", "libaom-av1", "-crf", q, "-cpu-used", "4", "-row-mt", "1", "-tiles", "4x2"],
        "av1_hw": ["-c:v", "av1_nvenc", "-cq", q, "-b:v", "0", "-usage", "transcoding"],
    }
    return known.get(codec) or ["-c:v", "libx264", "-preset", codec, "-tune", "stillimage", "-crf", q]


class _Process:
    """ffmpeg with its error output collected in the background."""

    def __init__(self, ffmpeg: str, args: list[str], **pipes) -> None:
        self.proc = subprocess.Popen([ffmpeg, "-hide_banner", "-loglevel", "error", *args], stderr=subprocess.PIPE,
                                     creationflags=_NO_WINDOW, bufsize=0, **pipes)
        self._errors = bytearray()
        self._thread = threading.Thread(target=self._collect, daemon=True)
        self._thread.start()

    def _collect(self) -> None:
        while chunk := self.proc.stderr.read(4096):
            self._errors += chunk
            del self._errors[:-4000]

    def error_text(self) -> str:
        self._thread.join(timeout=5)
        lines = self._errors.decode("utf-8", "replace").strip().splitlines()
        return " | ".join(lines[-3:]) or f"exit code {self.proc.returncode}"

    def kill(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait()
        self._thread.join(timeout=5)
        for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            if stream:
                try:
                    stream.close()
                except OSError:
                    pass


class VideoWriter(_Process):
    def __init__(self, ffmpeg: str, path: str, width: int, height: int, fps: int, codec: str, crf: int,
                 comment: str, title: str, color: bool = False) -> None:
        super().__init__(ffmpeg, [
            "-y", "-f", "rawvideo", "-pixel_format", "yuv420p" if color else "gray",
            "-video_size", f"{width}x{height}", "-framerate", str(fps), "-i", "pipe:0", "-an", "-sn", "-dn",
            *codec_args(codec, crf), "-pix_fmt", "yuv420p", "-movflags", "+faststart", "-threads", "0",
            "-metadata", "comment=" + comment, "-metadata", "title=" + title, path], stdin=subprocess.PIPE)

    def write(self, frames: np.ndarray) -> None:
        view = memoryview(np.ascontiguousarray(frames)).cast("B")
        try:
            while view:
                view = view[self.proc.stdin.write(view):]
        except OSError as e:
            self.proc.wait()
            raise YTBackupError("ffmpeg stopped: " + self.error_text()) from e

    def close(self) -> None:
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        if self.proc.wait():
            raise YTBackupError("ffmpeg failed: " + self.error_text())


class VideoReader(_Process):
    def __init__(self, ffmpeg: str, path: str, device: str = "", color: bool = False,
                 scale: tuple[int, int] | None = None) -> None:
        args = ["-nostdin"]
        if device:
            args += ["-hwaccel", device]
        args += ["-i", path, "-map", "0:v:0", "-an", "-sn", "-dn"]
        if scale:
            args += ["-vf", f"scale={scale[0]}:{scale[1]}:flags=area"]
        sync = ["-fps_mode", "passthrough"] if major_version(ffmpeg) >= 5 else ["-vsync", "0"]
        super().__init__(ffmpeg, args + ["-f", "rawvideo", "-pix_fmt", "yuv420p" if color else "gray", *sync,
                                         "-threads", "0", "pipe:1"], stdin=subprocess.DEVNULL,
                         stdout=subprocess.PIPE)

    def readinto(self, buffer: np.ndarray) -> int:
        """Fills the buffer as far as the stream goes; returns the byte count."""
        view = memoryview(buffer).cast("B")
        got = 0
        while got < len(view):
            n = self.proc.stdout.readinto(view[got:])
            if not n:
                break
            got += n
        return got
