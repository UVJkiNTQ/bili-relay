from __future__ import annotations

import re
import subprocess
import threading
import time
from pathlib import Path
from queue import Queue

from .black_media import ensure_black_media
from .config import (
    AppConfig,
    Source,
    is_black_url,
    platform_for_url,
    validate_push_url,
)
from .http_preview import PreviewHttpServer
from .process import (
    container_args,
    popen_kwargs,
    redact_secrets,
    stream_stderr,
    terminate,
)
from .streamlink_cli import (
    ToolError,
    build_streamlink_args,
    invalidate_ytdlp_hls_cache,
    is_youtube_auth_error,
    is_ytdlp_required,
    mark_ytdlp_required,
    resolve_ffmpeg,
    resolve_youtube_hls_via_ytdlp,
)

STREAM_LINE = re.compile(r"Stream\s+#\d+:\d+.*?:\s*(Video|Audio):\s*([A-Za-z0-9_]+)")
# A run that stayed up this long counts as healthy: the next reconnect starts
# the backoff from retry_min_delay again instead of continuing to escalate.
HEALTHY_RUN_SECONDS = 60.0


class RelayController:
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
        self._fatal = False
        self._video_codec: str | None = None
        self._audio_codec: str | None = None
        self._codec_checked = False
        self._audio_timer_started = False
        self._in_output = False
        self._push_url = config.bilibili.effective_url().strip()
        self._preview_server: PreviewHttpServer | None = None
        self._use_ytdlp_fallback = is_ytdlp_required(source.url)
        self._streamlink_auth_error = False
        self._immediate_retry = False
        self._has_connected = False

    def _emit(self, kind: str, **payload):
        payload["type"] = kind
        payload["session"] = self.session_id
        self.events.put(payload)

    def start(self) -> bool:
        if self._thread is not None and self._thread.is_alive():
            return False
        if not self.source.url.strip():
            self._emit("error", message="源地址为空")
            return False
        if not self._push_url:
            self._emit("error", message="未填写 B 站推流地址")
            return False
        problem = validate_push_url(self._push_url)
        if problem:
            self._emit("error", message=problem)
            return False
        self._stop.clear()
        self._fatal = False
        self._thread = threading.Thread(target=self._supervise, daemon=True)
        self._thread.start()
        return True

    def stop(self):
        self._stop.set()
        self._terminate_all()
        self._stop_preview_server()

    def join(self, timeout: float | None = None):
        if self._thread is not None:
            self._thread.join(timeout)

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def _redact(self, text: str) -> str:
        return redact_secrets(text, self._push_url)

    def _supervise(self):
        attempt = 0
        while not self._stop.is_set() and not self._fatal:
            attempt += 1
            is_reconnect = self._has_connected or attempt > 1
            status = "running" if not is_reconnect else f"reconnecting ({attempt - 1})"
            self._emit("status", text=status)
            run_started = time.monotonic()
            try:
                self._run_once(is_reconnect=is_reconnect)
            except Exception as error:
                self._emit("error", message=str(error))
            if time.monotonic() - run_started >= HEALTHY_RUN_SECONDS:
                attempt = 1
            if self._fatal:
                break
            if self._stop.is_set():
                break
            if self._immediate_retry:
                self._immediate_retry = False
                attempt = max(0, attempt - 1)
                continue
            if not self.config.relay.retry:
                self._emit("error", message="推流已断开，自动重试已关闭")
                break
            delay = min(
                max(1, self.config.relay.retry_max_delay),
                max(1, self.config.relay.retry_min_delay) * (2 ** min(attempt - 1, 5)),
            )
            self._emit("log", line=f"relay 断开，{delay}s 后重试")
            if self._stop.wait(delay):
                break
        self._emit("status", text="error" if self._fatal else "idle")
        self._emit("finished")

    def _run_once(self, *, is_reconnect: bool = False):
        if is_black_url(self.source.url):
            self._run_black_once()
            return
        self._streamlink_auth_error = False
        upstream_url = self.source.url
        upstream_stream = self.source.stream
        used_ytdlp = False
        live_from_start = False
        if (
            self._use_ytdlp_fallback
            and platform_for_url(self.source.url) == "youtube"
        ):
            live_from_start = not is_reconnect
            mode_note = "（从头播放）" if live_from_start else "（断线续推）"
            self._emit("log", line=f"使用 yt-dlp 解析 YouTube 会员流 HLS 地址{mode_note}...")
            try:
                upstream_url = resolve_youtube_hls_via_ytdlp(
                    self.config,
                    self.source.url,
                    self.source.stream,
                    self.cookie_file,
                    self.source.proxy,
                    live_from_start=live_from_start,
                )
            except ToolError as error:
                self._emit("error", message=str(error))
                return
            upstream_stream = "best"
            used_ytdlp = True
            self._emit("log", line="yt-dlp 已获取 YouTube HLS 流地址，转交 Streamlink 拉流")
        try:
            streamlink_args = build_streamlink_args(
                self.config,
                upstream_url,
                upstream_stream,
                self.cookie_file,
                self.source.proxy,
                live_restart=live_from_start,
            )
            ffmpeg = resolve_ffmpeg(self.config)
        except ToolError as error:
            self._fatal = True
            self._emit("error", message=str(error))
            return
        self._video_codec = None
        self._audio_codec = None
        self._codec_checked = False
        self._audio_timer_started = False
        self._in_output = False
        container, target_label = container_args(self._push_url)
        pacing_args = ["-re"] if self.config.relay.realtime_pacing else []
        logged_args = (
            ["<yt-dlp-hls>" if arg == upstream_url else arg for arg in streamlink_args]
            if used_ytdlp
            else streamlink_args
        )
        self._emit("log", line="启动上游: " + self._redact(" ".join(logged_args)))
        self._emit(
            "log",
            line="启动推流: ffmpeg "
            + (" ".join(pacing_args) + " " if pacing_args else "")
            + "-i pipe:0 -c copy "
            + " ".join(container)
            + f" <{target_label}>",
        )
        try:
            preview_server = PreviewHttpServer()
            preview_server.start()
            self._preview_server = preview_server
            self._emit("relay_url", url=preview_server.url)
        except OSError as error:
            preview_server = None
            self._preview_server = None
            self._emit("log", line=f"本地预览服务启动失败：{error}")
            self._emit("relay_url", url=None)
        try:
            upstream = subprocess.Popen(
                streamlink_args,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                **popen_kwargs(),
            )
        except OSError as error:
            self._fatal = True
            self._stop_preview_server()
            self._emit("error", message=f"启动 Streamlink 失败：{error}")
            return
        try:
            encoder = subprocess.Popen(
                [
                    ffmpeg,
                    "-hide_banner",
                    "-nostdin",
                    "-nostats",
                    "-loglevel",
                    "info",
                    *pacing_args,
                    "-fflags",
                    "nobuffer",
                    "-probesize",
                    "1000000",
                    "-analyzeduration",
                    "1500000",
                    "-i",
                    "pipe:0",
                    "-c",
                    "copy",
                    *container,
                    self._push_url,
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                **popen_kwargs(),
            )
        except OSError as error:
            self._fatal = True
            self._emit("error", message=f"启动 ffmpeg 失败：{error}")
            terminate(upstream)
            self._stop_preview_server()
            return
        with self._proc_lock:
            if self._stop.is_set() or self._fatal:
                should_abort = True
            else:
                self._processes = [upstream, encoder]
                should_abort = False
        if should_abort:
            terminate(upstream)
            terminate(encoder)
            self._stop_preview_server()
            return
        upstream_err_thread = threading.Thread(
            target=self._read_stderr,
            args=(upstream, "streamlink"),
            daemon=True,
        )
        upstream_err_thread.start()
        threading.Thread(
            target=self._read_stderr,
            args=(encoder, "ffmpeg"),
            daemon=True,
        ).start()
        threading.Thread(
            target=self._pump,
            args=(upstream, encoder, preview_server),
            daemon=True,
        ).start()
        while not self._stop.is_set() and not self._fatal:
            if encoder.poll() is not None:
                break
            if upstream.poll() is not None:
                if not self._stop.is_set():
                    try:
                        encoder.wait(timeout=4)
                    except subprocess.TimeoutExpired:
                        pass
                break
            self._stop.wait(0.2)
        self._terminate_all()
        upstream_err_thread.join(timeout=1.0)
        if used_ytdlp and not self._stop.is_set() and not self._codec_checked:
            # Cached HLS URL may have expired or been rejected; refresh on next retry.
            invalidate_ytdlp_hls_cache(self.source.url)
        if (
            self._streamlink_auth_error
            and not used_ytdlp
            and not self._stop.is_set()
            and not self._fatal
            and platform_for_url(self.source.url) == "youtube"
        ):
            mark_ytdlp_required(self.source.url)
            self._use_ytdlp_fallback = True
            self._immediate_retry = True
            self._emit(
                "log",
                line="检测到 YouTube 会员/登录限制（Streamlink 插件不支持会员鉴权），自动改用 yt-dlp 解析 HLS...",
            )

    def _run_black_once(self):
        try:
            media = ensure_black_media(self.config)
            ffmpeg = resolve_ffmpeg(self.config)
        except ToolError as error:
            self._fatal = True
            self._emit("error", message=str(error))
            return
        self._video_codec = None
        self._audio_codec = None
        self._codec_checked = False
        self._audio_timer_started = False
        self._in_output = False
        container, target_label = container_args(self._push_url)
        self._emit(
            "log",
            line="启动推流: ffmpeg -re -stream_loop -1 -i <black-1080p.ts> -c copy "
            + " ".join(container)
            + f" <{target_label}>",
        )
        self._emit("relay_url", url=str(media))
        try:
            encoder = subprocess.Popen(
                [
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
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                **popen_kwargs(),
            )
        except OSError as error:
            self._fatal = True
            self._emit("error", message=f"启动 ffmpeg 黑屏推流失败：{error}")
            return
        with self._proc_lock:
            if self._stop.is_set() or self._fatal:
                should_abort = True
            else:
                self._processes = [encoder]
                should_abort = False
        if should_abort:
            terminate(encoder)
            return
        threading.Thread(
            target=self._read_stderr,
            args=(encoder, "ffmpeg"),
            daemon=True,
        ).start()
        while not self._stop.is_set() and not self._fatal:
            if encoder.poll() is not None:
                break
            self._stop.wait(0.2)
        self._terminate_all()

    def _pump(
        self,
        upstream: subprocess.Popen,
        encoder: subprocess.Popen,
        server: PreviewHttpServer | None,
    ):
        source = upstream.stdout
        destination = encoder.stdin
        read_chunk = getattr(source, "read1", source.read) if source is not None else None
        try:
            while not self._stop.is_set() and not self._fatal:
                chunk = read_chunk(65536) if read_chunk is not None else b""
                if not chunk:
                    break
                if server is not None:
                    server.publish(chunk)
                if destination is None:
                    break
                try:
                    destination.write(chunk)
                    destination.flush()
                except (BrokenPipeError, OSError, ValueError):
                    break
        except (OSError, ValueError):
            pass
        finally:
            for stream in (source, destination):
                if stream is None:
                    continue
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
        self._stop_preview_server()

    def _stop_preview_server(self):
        server = self._preview_server
        self._preview_server = None
        if server is not None:
            server.stop()

    def _read_stderr(self, process: subprocess.Popen, name: str):
        def handle_line(text: str):
            self._emit("log", line=f"[{name}] {text}")
            if name == "ffmpeg":
                self._handle_ffmpeg_line(text)
            elif name == "streamlink" and is_youtube_auth_error(text):
                self._streamlink_auth_error = True

        stream_stderr(process, handle_line, push_url=self._push_url)

    def _handle_ffmpeg_line(self, line: str):
        if line.startswith("Output #") or "Output #0" in line:
            self._in_output = True
            self._has_connected = True
            # All input streams are listed before the output section, so a
            # missing audio stream is final by now.
            self._validate_codecs(final=True)
        if self._in_output or "->" in line:
            return
        match = STREAM_LINE.search(line)
        if not match:
            return
        kind, codec = match.group(1), match.group(2).lower()
        if kind == "Video":
            self._video_codec = codec
            self._validate_codecs()
            self._start_audio_timer()
        else:
            self._audio_codec = codec
            self._validate_codecs()

    def _start_audio_timer(self):
        if self._audio_timer_started:
            return
        self._audio_timer_started = True

        def check():
            if self._stop.is_set() or self._audio_codec or not self._video_codec:
                return
            self._emit(
                "log",
                line="ffmpeg 未检测到音频流；B 站通常要求 AAC 音频，请确认上游是否只有视频。",
            )

        timer = threading.Timer(15.0, check)
        timer.daemon = True
        timer.start()

    def _validate_codecs(self, final: bool = False):
        if self._codec_checked or not self._video_codec:
            return
        video_ok = self._video_codec in self.config.relay.allowed_video
        audio_ok = (
            self._audio_codec is None
            or self._audio_codec in self.config.relay.allowed_audio
        )
        if self._audio_codec is None and not final:
            # Wait for the audio stream (or the output section) before
            # reporting success; an incompatible video can fail right away.
            if not video_ok:
                self._codec_checked = True
                self._emit("codec", video=self._video_codec, audio=None, ok=False)
                self._fail_codec()
            return
        self._codec_checked = True
        self._emit(
            "codec",
            video=self._video_codec,
            audio=self._audio_codec,
            ok=video_ok and audio_ok,
        )
        if not (video_ok and audio_ok):
            self._fail_codec()

    def _fail_codec(self):
        if self._fatal:
            return
        self._fatal = True
        self._emit(
            "error",
            message=(
                "上游编码不符合 B 站推流要求："
                f"video={self._video_codec or '?'}, audio={self._audio_codec or '?'}；"
                f"允许 video={','.join(self.config.relay.allowed_video)}，"
                f"audio={','.join(self.config.relay.allowed_audio)}。"
                "本工具不做转码，已停止。"
            ),
        )
        self.stop()
