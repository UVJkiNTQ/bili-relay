from __future__ import annotations

import subprocess
import threading
from pathlib import Path
from queue import Queue

from .config import AppConfig, Source
from .http_preview import PreviewHttpServer
from .process import popen_kwargs, terminate
from .streamlink_cli import ToolError, build_player_command, build_streamlink_args


class PreviewController:
    def __init__(
        self,
        config: AppConfig,
        source: Source,
        cookie_file: Path | None,
        events: Queue,
        session_id: int = 0,
    ):
        self.config = config
        self.source = source
        self.cookie_file = cookie_file
        self.events = events
        self.session_id = session_id
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._processes: list[subprocess.Popen] = []
        self._server: PreviewHttpServer | None = None

    def _emit(self, kind: str, **payload):
        payload["type"] = f"preview_{kind}"
        payload["session"] = self.session_id
        self.events.put(payload)

    def start(self) -> bool:
        if self._thread is not None and self._thread.is_alive():
            return False
        if not self.source.url.strip():
            self._emit("error", message="源地址为空")
            return False
        self._stop.clear()
        self._thread = threading.Thread(target=self._run_once, daemon=True)
        self._thread.start()
        return True

    def stop(self):
        self._stop.set()
        self._terminate_all()
        if self._server is not None:
            self._server.stop()
            self._server = None

    def join(self, timeout: float | None = None):
        if self._thread is not None:
            self._thread.join(timeout)

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def _run_once(self):
        try:
            streamlink_args = build_streamlink_args(
                self.config,
                self.source.url,
                self.source.stream,
                self.cookie_file,
                self.source.proxy,
            )
        except ToolError as error:
            self._emit("error", message=str(error))
            self._emit("finished")
            return
        server = PreviewHttpServer()
        server.start()
        self._server = server
        try:
            player_args = build_player_command(self.config, server.url)
        except ToolError as error:
            server.stop()
            self._server = None
            self._emit("error", message=str(error))
            self._emit("finished")
            return
        title = self.source.name or "Preview"
        self._emit("status", text="running")
        self._emit(
            "log",
            line=f"启动本地预览: streamlink * | {Path(player_args[0]).name} {server.url}",
        )
        try:
            upstream = subprocess.Popen(
                streamlink_args,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                **popen_kwargs(),
            )
        except OSError as error:
            server.stop()
            self._server = None
            self._emit("error", message=f"启动 Streamlink 失败：{error}")
            self._emit("finished")
            return
        try:
            player = subprocess.Popen(
                player_args,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                **popen_kwargs(show_window=True),
            )
        except OSError as error:
            terminate(upstream)
            server.stop()
            self._server = None
            self._emit("error", message=f"启动播放器失败：{error}")
            self._emit("finished")
            return
        self._processes = [upstream, player]
        if self._stop.is_set():
            self._terminate_all()
            server.stop()
            self._server = None
            self._emit("finished")
            return
        threading.Thread(
            target=self._read_stderr,
            args=(upstream, "streamlink"),
            daemon=True,
        ).start()
        threading.Thread(
            target=self._read_stderr,
            args=(player, Path(player_args[0]).name),
            daemon=True,
        ).start()
        threading.Thread(
            target=self._pump,
            args=(upstream, server),
            daemon=True,
        ).start()
        while not self._stop.is_set():
            if player.poll() is not None:
                break
            if upstream.poll() is not None:
                try:
                    player.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    pass
                break
            self._stop.wait(0.2)
        self._terminate_all()
        server.stop()
        self._server = None
        self._emit("status", text="idle")
        self._emit("finished")

    def _pump(self, upstream: subprocess.Popen, server: PreviewHttpServer):
        stream = upstream.stdout
        if stream is None:
            return
        try:
            while not self._stop.is_set():
                chunk = stream.read(65536)
                if not chunk:
                    break
                server.publish(chunk)
        except (OSError, ValueError):
            pass
        finally:
            try:
                stream.close()
            except OSError:
                pass

    def _terminate_all(self):
        for process in list(self._processes):
            terminate(process)
        self._processes = []

    def _read_stderr(self, process: subprocess.Popen, name: str):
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
            text = line.decode("utf-8", errors="replace").rstrip()
            if text:
                self._emit("log", line=f"[{name}] {text}")
        try:
            stream.close()
        except OSError:
            pass


class PlayerController:
    def __init__(
        self,
        config: AppConfig,
        source: Source,
        url: str,
        events: Queue,
        session_id: int = 0,
    ):
        self.config = config
        self.source = source
        self.url = url
        self.events = events
        self.session_id = session_id
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._processes: list[subprocess.Popen] = []

    def _emit(self, kind: str, **payload):
        payload["type"] = f"preview_{kind}"
        payload["session"] = self.session_id
        self.events.put(payload)

    def start(self) -> bool:
        if self._thread is not None and self._thread.is_alive():
            return False
        if not self.url.strip():
            self._emit("error", message="预览地址为空")
            return False
        self._stop.clear()
        self._thread = threading.Thread(target=self._run_once, daemon=True)
        self._thread.start()
        return True

    def stop(self):
        self._stop.set()
        for process in list(self._processes):
            terminate(process)
        self._processes = []

    def join(self, timeout: float | None = None):
        if self._thread is not None:
            self._thread.join(timeout)

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def _run_once(self):
        try:
            player_args = build_player_command(self.config, self.url)
        except ToolError as error:
            self._emit("error", message=str(error))
            self._emit("finished")
            return
        self._emit("status", text="running")
        self._emit("log", line=f"打开本地预览: {Path(player_args[0]).name} {self.url}")
        try:
            player = subprocess.Popen(
                player_args,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                **popen_kwargs(show_window=True),
            )
        except OSError as error:
            self._emit("error", message=f"启动播放器失败：{error}")
            self._emit("finished")
            return
        self._processes = [player]
        if self._stop.is_set():
            terminate(player)
            self._processes = []
            self._emit("finished")
            return
        threading.Thread(
            target=self._read_stderr,
            args=(player, Path(player_args[0]).name),
            daemon=True,
        ).start()
        while not self._stop.is_set() and player.poll() is None:
            self._stop.wait(0.2)
        terminate(player)
        self._processes = []
        self._emit("status", text="idle")
        self._emit("finished")

    def _read_stderr(self, process: subprocess.Popen, name: str):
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
            text = line.decode("utf-8", errors="replace").rstrip()
            if text:
                self._emit("log", line=f"[{name}] {text}")
        try:
            stream.close()
        except OSError:
            pass
