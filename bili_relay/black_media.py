from __future__ import annotations

import os
import subprocess
import tempfile
import threading
from pathlib import Path

from .config import AppConfig
from .process import popen_kwargs
from .streamlink_cli import ToolError, resolve_ffmpeg

_LOCK = threading.Lock()


def black_media_path() -> Path:
    return Path(tempfile.gettempdir()) / "bili-relay-black-1080p.ts"


def ensure_black_media(config: AppConfig) -> Path:
    with _LOCK:
        return _ensure_black_media(config)


def _ensure_black_media(config: AppConfig) -> Path:
    path = black_media_path()
    try:
        if path.is_file() and path.stat().st_size > 10000:
            return path
    except OSError:
        pass
    ffmpeg = resolve_ffmpeg(config)
    # Render to a temporary file and rename on success, so an interrupted run
    # never leaves a truncated file that the size check above would accept.
    partial = path.with_name(f"{path.name}.{os.getpid()}.partial")
    command = [
        ffmpeg,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        "color=c=black:s=1920x1080:r=30",
        "-f",
        "lavfi",
        "-i",
        "anullsrc=channel_layout=stereo:sample_rate=44100",
        "-t",
        "60",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-tune",
        "zerolatency",
        "-pix_fmt",
        "yuv420p",
        "-g",
        "30",
        "-b:v",
        "2500k",
        "-c:a",
        "aac",
        "-b:a",
        "96k",
        "-f",
        "mpegts",
        str(partial),
    ]
    try:
        result = subprocess.run(
            command,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=120,
            **popen_kwargs(),
        )
        if result.returncode != 0 or not partial.is_file():
            message = result.stderr.decode("utf-8", "replace").strip()
            raise ToolError(f"生成黑屏占位视频失败：{message[-500:]}")
        os.replace(partial, path)
    except (OSError, subprocess.SubprocessError) as error:
        raise ToolError(f"生成黑屏占位视频失败：{error}") from error
    finally:
        try:
            partial.unlink(missing_ok=True)
        except OSError:
            pass
    return path
