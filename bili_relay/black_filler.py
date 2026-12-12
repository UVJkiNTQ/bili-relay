from __future__ import annotations

import re
import subprocess
import threading
from queue import Queue

from .black_media import ensure_black_media
from .config import AppConfig, validate_push_url
from .process import popen_kwargs, terminate
from .streamlink_cli import ToolError, resolve_ffmpeg

SECRET_QUERY = re.compile(
    r"(key|streamname|streamid|token|sign|sig|expires)=[^&\s'\"]+",
    re.IGNORECASE,
)


class BlackFillerController:
    def __init__(self, config: AppConfig, events: Queue, session_id: int = 0):
        self.config = config
        self.events = events
        self.session_id = session_id
        self._push_url = config.bilibili.effective_url().strip()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._process: subprocess.Popen | None = None

    def _emit(self, kind: str, **payload):
        payload["type"] = f"black_{kind}"
        payload["session"] = self.session_id
        self.events.put(payload)

    def _redact(self, text: str) -> str:
        if self._push_url:
            text = text.replace(self._push_url, "<bilibili-rtmp>")
        return SECRET_QUERY.sub(lambda match: f"{match.group(1)}=***", text)

    def start(self) -> bool:
        if self._thread is not None and self._thread.is_alive():
            return False
        problem = validate_push_url(self._push_url)
        if problem:
            self._emit("error", message=problem)
            return False
        self._stop.clear()
        self._thread = threading.Thread(target=self._run_once, daemon=True)
        self._thread.start()
        return True

    def stop(self):
        self._stop.set()
        process = self._process
        self._process = None
        if process is not None:
            terminate(process)

    def join(self, timeout: float | None = None):
        if self._thread is not None:
            self._thread.join(timeout)

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def _run_once(self):
        try:
            media = ensure_black_media(self.config)
            ffmpeg = resolve_ffmpeg(self.config)
        except ToolError as error:
            self._emit("error", message=str(error))
            self._emit("finished")
            return
        if self._stop.is_set():
            self._emit("finished")
            return
        is_srt = self._push_url.lower().startswith("srt://")
        container = (
            ["-f", "mpegts"]
            if is_srt
            else ["-f", "flv", "-flvflags", "no_duration_filesize"]
        )
        command = [
            ffmpeg,
            "-hide_banner",
            "-nostdin",
            "-nostats",
            "-loglevel",
            "info",
            "-re",
            "-stream_loop",
            "-1",
            "-i",
            str(media),
            "-c",
            "copy",
            *container,
            self._push_url,
        ]
        self._emit("status", text="running")
        self._emit("log", line="启动黑屏占位推流")
        try:
            process = subprocess.Popen(
                command,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                **popen_kwargs(),
            )
        except OSError as error:
            self._emit("error", message=f"启动黑屏占位失败：{error}")
            self._emit("finished")
            return
        self._process = process
        threading.Thread(target=self._read_stderr, args=(process,), daemon=True).start()
        while not self._stop.is_set() and process.poll() is None:
            self._stop.wait(0.2)
        self._process = None
        terminate(process)
        self._emit("status", text="idle")
        self._emit("finished")

    def _read_stderr(self, process: subprocess.Popen):
        stream = process.stderr
        if stream is None:
            return
        while True:
            try:
                line = stream.readline()
            except (OSError, ValueError):
                break
            if not line:
                break
            text = self._redact(line.decode("utf-8", errors="replace").rstrip())
            if text:
                self._emit("log", line=f"[black] {text}")
        try:
            stream.close()
        except OSError:
            pass
