from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Callable

SECRET_QUERY = re.compile(
    r"(key|streamname|streamid|token|sign|sig|expires)=[^&\s'\"]+",
    re.IGNORECASE,
)
PROXY_CREDENTIALS = re.compile(r"(https?://)[^@\s/]+@", re.IGNORECASE)


def redact_secrets(text: str, push_url: str = "") -> str:
    if push_url:
        text = text.replace(push_url, "<bilibili-rtmp>")
    text = PROXY_CREDENTIALS.sub(r"\1***@", text)
    return SECRET_QUERY.sub(lambda match: f"{match.group(1)}=***", text)


def container_args(push_url: str) -> tuple[list[str], str]:
    if push_url.lower().startswith("srt://"):
        return ["-f", "mpegts"], "bilibili-srt"
    return ["-f", "flv", "-flvflags", "no_duration_filesize"], "bilibili-rtmp"


def stream_stderr(
    process: subprocess.Popen,
    on_line: Callable[[str], None],
    *,
    push_url: str = "",
) -> None:
    stream = process.stderr
    if stream is None:
        return
    try:
        while True:
            try:
                line = stream.readline()
            except (OSError, ValueError):
                break
            if not line:
                break
            text = line.decode("utf-8", errors="replace").rstrip()
            if not text:
                continue
            on_line(redact_secrets(text, push_url))
    finally:
        try:
            stream.close()
        except OSError:
            pass


def popen_kwargs(show_window: bool = False) -> dict:
    options: dict = {}
    if os.name == "nt":
        options["creationflags"] = subprocess.CREATE_NO_WINDOW
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = 1 if show_window else 0
        options["startupinfo"] = startupinfo
    else:
        options["start_new_session"] = True
    return options


def terminate(process: subprocess.Popen | None, timeout: float = 3.0):
    if process is None or process.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW,
                timeout=10,
            )
        else:
            process.terminate()
    except (OSError, subprocess.SubprocessError):
        try:
            process.kill()
        except OSError:
            pass
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            process.kill()
        except OSError:
            pass
