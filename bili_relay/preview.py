from __future__ import annotations

import subprocess
import threading
from pathlib import Path
from queue import Queue

from .black_media import ensure_black_media
from .config import AppConfig, Source, is_black_url, platform_for_url
from .http_preview import PreviewHttpServer
from .process import popen_kwargs, stream_stderr, terminate
from .streamlink_cli import (
    ToolError,
    build_player_command,
    build_streamlink_args,
    invalidate_ytdlp_hls_cache,
    is_youtube_auth_error,
    is_ytdlp_required,
    mark_ytdlp_required,
    resolve_youtube_hls_via_ytdlp,
)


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
        self._proc_lock = threading.Lock()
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
        if is_black_url(self.source.url):
            self._run_black_once()
            return
        upstream_url = self.source.url
        upstream_stream = self.source.stream
        used_ytdlp = is_ytdlp_required(self.source.url)
        refreshed_cache = False
        while not self._stop.is_set():
            live_from_start = False
            if used_ytdlp:
                live_from_start = True
                self._emit("log", line="使用 yt-dlp 解析 YouTube 会员流 HLS 地址（从头播放）...")
                try:
                    upstream_url = resolve_youtube_hls_via_ytdlp(
                        self.config,
                        self.source.url,
                        self.source.stream,
                        self.cookie_file,
                        self.source.proxy,
                        live_from_start=True,
                        use_cache=not refreshed_cache,
                    )
                except ToolError as error:
                    self._emit("error", message=str(error))
                    break
                upstream_stream = "best"
                self._emit("log", line="yt-dlp 已获取 YouTube HLS 流地址，开始预览")
            try:
                streamlink_args = build_streamlink_args(
                    self.config,
                    upstream_url,
                    upstream_stream,
                    self.cookie_file,
                    self.source.proxy,
                    live_restart=live_from_start,
                )
            except ToolError as error:
                self._emit("error", message=str(error))
                break
            server = PreviewHttpServer()
            server.start()
            self._server = server
            try:
                player_args = build_player_command(self.config, server.url)
            except ToolError as error:
                server.stop()
                self._server = None
                self._emit("error", message=str(error))
                break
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
                break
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
                break
            with self._proc_lock:
                if self._stop.is_set():
                    should_abort = True
                else:
                    self._processes = [upstream, player]
                    should_abort = False
            if should_abort:
                terminate(upstream)
                terminate(player)
                server.stop()
                self._server = None
                self._emit("finished")
                return
            auth_error = threading.Event()

            def handle_streamlink_line(text: str):
                self._emit("log", line=f"[streamlink] {text}")
                if is_youtube_auth_error(text):
                    auth_error.set()

            upstream_err_thread = threading.Thread(
                target=stream_stderr,
                args=(upstream, handle_streamlink_line),
                daemon=True,
            )
            upstream_err_thread.start()
            player_name = Path(player_args[0]).name
            threading.Thread(
                target=stream_stderr,
                args=(
                    player,
                    lambda text: self._emit("log", line=f"[{player_name}] {text}"),
                ),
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
                    if not self._stop.is_set() and not auth_error.is_set():
                        try:
                            player.wait(timeout=3)
                        except subprocess.TimeoutExpired:
                            pass
                    break
                self._stop.wait(0.2)
            self._terminate_all()
            server.stop()
            self._server = None
            upstream_err_thread.join(timeout=1.0)
            if (
                auth_error.is_set()
                and not used_ytdlp
                and not self._stop.is_set()
                and platform_for_url(self.source.url) == "youtube"
            ):
                mark_ytdlp_required(self.source.url)
                used_ytdlp = True
                self._emit(
                    "log",
                    line="检测到 YouTube 会员/登录限制，自动改用 yt-dlp 解析 HLS...",
                )
                continue
            if used_ytdlp and not self._stop.is_set() and player.poll() is None and not refreshed_cache:
                invalidate_ytdlp_hls_cache(self.source.url)
                refreshed_cache = True
                continue
            break
        self._emit("status", text="idle")
        self._emit("finished")

    def _run_black_once(self):
        try:
            media = ensure_black_media(self.config)
            player_args = build_player_command(self.config, str(media))
        except ToolError as error:
            self._emit("error", message=str(error))
            self._emit("finished")
            return
        self._emit("status", text="running")
        player_name = Path(player_args[0]).name
        self._emit("log", line=f"启动本地预览: {player_name} {media}")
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
        with self._proc_lock:
            if self._stop.is_set():
                should_abort = True
            else:
                self._processes = [player]
                should_abort = False
        if should_abort:
            terminate(player)
            self._emit("finished")
            return
        threading.Thread(
            target=stream_stderr,
            args=(player, lambda text: self._emit("log", line=f"[{player_name}] {text}")),
            daemon=True,
        ).start()
        while not self._stop.is_set() and player.poll() is None:
            self._stop.wait(0.2)
        self._terminate_all()
        self._emit("status", text="idle")
        self._emit("finished")

    def _pump(self, upstream: subprocess.Popen, server: PreviewHttpServer):
        stream = upstream.stdout
        if stream is None:
            return
        read_chunk = getattr(stream, "read1", stream.read)
        try:
            while not self._stop.is_set():
                chunk = read_chunk(65536)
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
        with self._proc_lock:
            processes = list(self._processes)
            self._processes = []
        for process in processes:
            terminate(process)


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
        self._proc_lock = threading.Lock()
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
        self._terminate_all()

    def _terminate_all(self):
        with self._proc_lock:
            processes = list(self._processes)
            self._processes = []
        for process in processes:
            terminate(process)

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
        with self._proc_lock:
            if self._stop.is_set():
                should_abort = True
            else:
                self._processes = [player]
                should_abort = False
        if should_abort:
            terminate(player)
            self._emit("finished")
            return
        player_name = Path(player_args[0]).name
        threading.Thread(
            target=stream_stderr,
            args=(player, lambda text: self._emit("log", line=f"[{player_name}] {text}")),
            daemon=True,
        ).start()
        while not self._stop.is_set() and player.poll() is None:
            self._stop.wait(0.2)
        self._terminate_all()
        self._emit("status", text="idle")
        self._emit("finished")
