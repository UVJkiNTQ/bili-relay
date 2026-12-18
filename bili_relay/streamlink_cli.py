from __future__ import annotations

import functools
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .config import AppConfig, normalize_proxy, platform_for_url
from .process import popen_kwargs, redact_secrets, terminate

PYPI_STREAMLINK_URL = "https://pypi.org/pypi/streamlink/json"
STREAMLINK_RELEASES_URL = "https://github.com/streamlink/streamlink/releases/latest"
VERSION_PATTERN = re.compile(r"\b(\d+(?:\.\d+)+)\b")
HEIGHT_STREAM_PATTERN = re.compile(r"^(\d{3,4})p", re.IGNORECASE)
EXPIRE_SEGMENT_PATTERN = re.compile(r"(?:/expire/|[?&]expire=)(\d{9,12})")
YOUTUBE_AUTH_ERROR_MARKERS = (
    "members-only",
    "join this channel",
    "login_required",
    "sign in to confirm",
    "unplayable:",
)
_YTDLP_CACHE_LOCK = threading.Lock()
_YTDLP_HLS_CACHE: dict[tuple[str, str, str, str, bool], tuple[str, float]] = {}
_YTDLP_REQUIRED_URLS: set[str] = set()
_YTDLP_MAX_CACHE_TTL = 1800.0
_YTDLP_DEFAULT_CACHE_TTL = 600.0

OBS_BUNDLED_PYTHON = Path(
    r"C:\ProgramData\obs-studio\plugins\obs-streamlink\data\Python312\python.exe"
)

PLAYER_CANDIDATES = (
    r"%ProgramFiles%\DAUM\PotPlayer\PotPlayerMini64.exe",
    r"%ProgramFiles%\PotPlayer\PotPlayerMini64.exe",
    r"%ProgramFiles(x86)%\DAUM\PotPlayer\PotPlayerMini64.exe",
    r"%ProgramFiles(x86)%\PotPlayer\PotPlayerMini64.exe",
    r"%ProgramFiles(x86)%\DAUM\PotPlayer\PotPlayerMini.exe",
    r"%ProgramFiles(x86)%\PotPlayer\PotPlayerMini.exe",
    r"%ProgramFiles%\VideoLAN\VLC\vlc.exe",
    r"%ProgramFiles(x86)%\VideoLAN\VLC\vlc.exe",
    r"%ProgramFiles%\MPC-BE x64\mpc-be64.exe",
    r"%ProgramFiles%\MPC-HC\mpc-hc64.exe",
    r"%ProgramFiles%\K-Lite Codec Pack\MPC-HC64\mpc-hc64.exe",
)

PLAYER_COMMANDS = (
    "PotPlayerMini64",
    "PotPlayerMini",
    "vlc",
    "mpc-be64",
    "mpc-hc64",
    "ffplay",
)


class ToolError(RuntimeError):
    pass


@functools.lru_cache(maxsize=16)
def _python_has_streamlink(command: tuple[str, ...]) -> bool:
    if not command:
        return False
    try:
        result = subprocess.run(
            [*command, "-c", "import streamlink"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=15,
            **popen_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


@functools.lru_cache(maxsize=16)
def _python_has_pip(command: tuple[str, ...]) -> bool:
    if not command:
        return False
    try:
        result = subprocess.run(
            [*command, "-m", "pip", "--version"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=15,
            **popen_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


@functools.lru_cache(maxsize=16)
def _python_has_ytdlp(command: tuple[str, ...]) -> bool:
    if not command:
        return False
    try:
        result = subprocess.run(
            [*command, "-c", "import yt_dlp"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=15,
            **popen_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def clear_streamlink_cache() -> None:
    _python_has_streamlink.cache_clear()
    _python_has_pip.cache_clear()
    _python_has_ytdlp.cache_clear()


def _python_candidates(config: AppConfig) -> list[list[str]]:
    candidates: list[list[str]] = []
    configured = config.paths.python.strip()
    if configured:
        candidates.append([configured])
    if not getattr(sys, "frozen", False):
        candidates.append([sys.executable])
    for name in ("py", "python", "python3"):
        executable = shutil.which(name)
        if not executable:
            continue
        candidates.append([executable, "-3"] if name == "py" else [executable])
    if OBS_BUNDLED_PYTHON.exists():
        candidates.append([str(OBS_BUNDLED_PYTHON)])
    seen = set()
    unique = []
    for candidate in candidates:
        key = tuple(candidate)
        if not candidate[0] or key in seen:
            continue
        seen.add(key)
        unique.append(candidate)
    return unique


def _usable_command(command: str) -> bool:
    if not command:
        return False
    path = Path(command)
    if path.is_file():
        return True
    return shutil.which(command) is not None


def resolve_streamlink(config: AppConfig) -> list[str]:
    configured = config.paths.streamlink.strip()
    if configured:
        if not _usable_command(configured):
            raise ToolError(f"找不到 Streamlink 可执行文件：{configured}")
        return [configured]
    executable = shutil.which("streamlink")
    if executable:
        return [executable]
    for command in _python_candidates(config):
        if _python_has_streamlink(tuple(command)):
            return [*command, "-m", "streamlink"]
    raise ToolError(
        "自动检测未找到 Streamlink。请安装 streamlink，或在设置里填写 "
        "streamlink / Python 路径作为覆盖。"
    )


def resolve_ffmpeg(config: AppConfig) -> str:
    configured = config.paths.ffmpeg.strip()
    if configured:
        if not _usable_command(configured):
            raise ToolError(f"找不到 ffmpeg：{configured}")
        return configured
    executable = shutil.which("ffmpeg")
    if executable:
        return executable
    raise ToolError("找不到 ffmpeg。请安装 ffmpeg 并加入 PATH，或在设置里填写路径。")


def detect_player() -> str | None:
    for candidate in PLAYER_CANDIDATES:
        path = Path(os.path.expandvars(candidate))
        if path.is_file():
            return str(path)
    for command in PLAYER_COMMANDS:
        executable = shutil.which(command)
        if executable:
            return executable
    return None


def resolve_player(config: AppConfig) -> str:
    configured = config.paths.player.strip()
    if config.preview.auto_detect_player:
        detected = detect_player()
        if detected:
            return detected
        if configured and _usable_command(configured):
            return configured
        raise ToolError(
            "自动探测没有找到播放器。请安装 PotPlayer / VLC / MPC，"
            "或关闭自动探测并手动填写本地播放器路径。"
        )
    if configured:
        if not _usable_command(configured):
            raise ToolError(f"找不到本地播放器：{configured}")
        return configured
    raise ToolError("自动探测已关闭，但未填写本地播放器路径。")


def build_player_command(config: AppConfig, url: str) -> list[str]:
    player = resolve_player(config)
    args: list[str] = []
    if config.paths.player_args.strip():
        try:
            args = [
                part.strip('"')
                for part in shlex.split(config.paths.player_args, posix=False)
                if part.strip()
            ]
        except ValueError:
            args = []
    if "vlc" in Path(player).name.lower() and "--no-one-instance" not in args:
        args.append("--no-one-instance")
    return [player, *args, url]


def build_streamlink_args(
    config: AppConfig,
    url: str,
    stream: str,
    cookie_file: Path | None,
    proxy: str = "",
    *,
    live_restart: bool = False,
) -> list[str]:
    args = list(resolve_streamlink(config))
    log_level = "debug" if config.relay.streamlink_verbose else "info"
    args += ["--loglevel", log_level]
    proxy = normalize_proxy(proxy)
    if proxy:
        args += ["--http-proxy", proxy]
    args += ["--hls-live-edge", str(max(1, config.relay.hls_live_edge))]
    if live_restart:
        args += ["--hls-live-restart"]
    args += ["--ringbuffer-size", "32M"]
    args += ["--stream-segment-threads", str(max(1, config.relay.segment_threads))]
    args += ["--stream-segment-timeout", str(max(1.0, config.relay.segment_timeout))]
    args += ["--stream-segment-attempts", "3"]
    args += ["--retry-open", "3"]
    if config.relay.low_latency:
        args += [
            "--hls-segment-stream-data",
            "--hls-playlist-reload-time",
            "segment",
        ]
    if cookie_file is not None:
        args += ["--http-cookies-file", str(cookie_file)]
    args += ["-O", url, stream or "best"]
    return args


def is_youtube_auth_error(text: str) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in YOUTUBE_AUTH_ERROR_MARKERS)


def resolve_ytdlp(config: AppConfig) -> list[str]:
    executable = shutil.which("yt-dlp")
    if executable:
        return [executable]
    for command in _python_candidates(config):
        if _python_has_ytdlp(tuple(command)):
            return [*command, "-m", "yt_dlp"]
    raise ToolError(
        "YouTube 会员/登录限制流需要 yt-dlp 辅助解析，但未找到 yt-dlp。"
        "请安装 yt-dlp 并加入 PATH。"
    )


def detect_js_runtime() -> str | None:
    for runtime in ("deno", "node", "bun"):
        if shutil.which(runtime):
            return runtime
    return None


def _ytdlp_format_selector(stream: str) -> str:
    label = (stream or "best").strip().lower()
    if label == "worst":
        return "worst[protocol*=m3u8][vcodec^=avc1]/worst[protocol*=m3u8]/worst"
    match = HEIGHT_STREAM_PATTERN.match(label)
    if match:
        height = match.group(1)
        return (
            f"best[height<={height}][protocol*=m3u8][vcodec^=avc1]/"
            f"best[height<={height}][protocol*=m3u8]/"
            "best[protocol*=m3u8][vcodec^=avc1]/best[protocol*=m3u8]/best"
        )
    return "best[protocol*=m3u8][vcodec^=avc1]/best[protocol*=m3u8]/best"


def _build_ytdlp_base_args(
    config: AppConfig,
    cookie_file: Path | None = None,
    proxy: str = "",
) -> list[str]:
    args = list(resolve_ytdlp(config))
    args += ["--no-playlist", "--no-warnings"]
    if cookie_file is not None:
        args += ["--cookies", str(cookie_file)]
    proxy = normalize_proxy(proxy)
    if proxy:
        args += ["--proxy", proxy]
    runtime = detect_js_runtime()
    if runtime:
        args += ["--js-runtimes", runtime, "--remote-components", "ejs:github"]
    return args


def mark_ytdlp_required(url: str) -> None:
    key = url.strip()
    if not key:
        return
    with _YTDLP_CACHE_LOCK:
        _YTDLP_REQUIRED_URLS.add(key)


def is_ytdlp_required(url: str) -> bool:
    key = url.strip()
    if not key:
        return False
    with _YTDLP_CACHE_LOCK:
        return key in _YTDLP_REQUIRED_URLS


def invalidate_ytdlp_hls_cache(url: str | None = None) -> None:
    with _YTDLP_CACHE_LOCK:
        if url is None:
            _YTDLP_HLS_CACHE.clear()
            return
        key_url = url.strip()
        for cache_key in [k for k in _YTDLP_HLS_CACHE if k[0] == key_url]:
            _YTDLP_HLS_CACHE.pop(cache_key, None)


def _hls_cache_expiry(hls_url: str, now: float) -> float:
    match = EXPIRE_SEGMENT_PATTERN.search(hls_url)
    if match:
        try:
            expire_ts = float(int(match.group(1)))
            if expire_ts > now + 180.0:
                return min(now + _YTDLP_MAX_CACHE_TTL, expire_ts - 120.0)
        except ValueError:
            pass
    return now + _YTDLP_DEFAULT_CACHE_TTL


def resolve_youtube_hls_via_ytdlp(
    config: AppConfig,
    url: str,
    stream: str = "best",
    cookie_file: Path | None = None,
    proxy: str = "",
    timeout: float = 60.0,
    *,
    live_from_start: bool = False,
    use_cache: bool = True,
) -> str:
    norm_url = url.strip()
    norm_stream = (stream or "best").strip()
    norm_cookie = str(cookie_file) if cookie_file is not None else ""
    norm_proxy = normalize_proxy(proxy)
    cache_key = (norm_url, norm_stream, norm_cookie, norm_proxy, bool(live_from_start))
    now = time.time()
    if use_cache:
        with _YTDLP_CACHE_LOCK:
            cached = _YTDLP_HLS_CACHE.get(cache_key)
            if cached is not None and cached[1] > now:
                return cached[0]
            if cached is not None:
                _YTDLP_HLS_CACHE.pop(cache_key, None)
    args = _build_ytdlp_base_args(config, cookie_file, proxy)
    if live_from_start:
        args += ["--live-from-start"]
    args += ["-f", _ytdlp_format_selector(stream), "-g", url]
    try:
        result = subprocess.run(
            args,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            **popen_kwargs(),
        )
    except subprocess.TimeoutExpired as error:
        raise ToolError("yt-dlp 解析 YouTube 会员流超时") from error
    except OSError as error:
        raise ToolError(f"启动 yt-dlp 失败：{error}") from error
    if result.returncode != 0:
        message = (result.stderr or result.stdout or "yt-dlp 执行失败").strip()
        raise ToolError(f"yt-dlp 解析失败：{redact_secrets(message)[-600:]}")
    for line in result.stdout.splitlines():
        candidate = line.strip()
        if candidate.startswith(("http://", "https://")):
            with _YTDLP_CACHE_LOCK:
                if len(_YTDLP_HLS_CACHE) >= 32:
                    _YTDLP_HLS_CACHE.clear()
                _YTDLP_HLS_CACHE[cache_key] = (
                    candidate,
                    _hls_cache_expiry(candidate, time.time()),
                )
            return candidate
    raise ToolError("yt-dlp 未返回可用的 HLS 流地址")


def list_youtube_streams_via_ytdlp(
    config: AppConfig,
    url: str,
    cookie_file: Path | None = None,
    proxy: str = "",
    timeout: float = 60.0,
) -> list[str]:
    args = _build_ytdlp_base_args(config, cookie_file, proxy)
    args += ["-J", url]
    try:
        result = subprocess.run(
            args,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            **popen_kwargs(),
        )
    except subprocess.TimeoutExpired as error:
        raise ToolError("yt-dlp 获取流列表超时") from error
    except OSError as error:
        raise ToolError(f"启动 yt-dlp 失败：{error}") from error
    if result.returncode != 0:
        message = (result.stderr or result.stdout or "yt-dlp 执行失败").strip()
        raise ToolError(f"yt-dlp 获取流列表失败：{redact_secrets(message)[-600:]}")
    try:
        data = json.loads(result.stdout)
    except ValueError as error:
        raise ToolError("yt-dlp 返回的不是有效 JSON") from error
    heights: set[int] = set()
    for fmt in data.get("formats") or []:
        if not isinstance(fmt, dict):
            continue
        protocol = str(fmt.get("protocol") or "").lower()
        vcodec = str(fmt.get("vcodec") or "").lower()
        height = fmt.get("height")
        if "m3u8" in protocol and isinstance(height, int) and height > 0:
            if not vcodec or vcodec.startswith("avc1") or vcodec == "none":
                heights.add(height)
    names = [f"{height}p" for height in sorted(heights)]
    if names:
        names.append("best")
    return names


def list_streams(
    config: AppConfig,
    url: str,
    cookie_file: Path | None = None,
    proxy: str = "",
    timeout: float = 90.0,
) -> list[str]:
    args = resolve_streamlink(config)
    args += ["--loglevel", "error"]
    proxy = normalize_proxy(proxy)
    if proxy:
        args += ["--http-proxy", proxy]
    if cookie_file is not None:
        args += ["--http-cookies-file", str(cookie_file)]
    args += ["--json", url]
    try:
        result = subprocess.run(
            args,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            **popen_kwargs(),
        )
    except subprocess.TimeoutExpired as error:
        raise ToolError("获取流列表超时") from error
    except OSError as error:
        raise ToolError(str(error)) from error
    if result.returncode != 0:
        message = (result.stderr or result.stdout or "streamlink 执行失败").strip()
        if platform_for_url(url) == "youtube" and is_youtube_auth_error(message):
            return list_youtube_streams_via_ytdlp(
                config, url, cookie_file=cookie_file, proxy=proxy
            )
        raise ToolError(message[-800:])
    try:
        data = json.loads(result.stdout)
    except ValueError as error:
        raise ToolError("Streamlink 返回的不是有效 JSON") from error
    streams = data.get("streams")
    if not isinstance(streams, dict):
        if platform_for_url(url) == "youtube" and is_youtube_auth_error(
            str(data.get("error") or "")
        ):
            return list_youtube_streams_via_ytdlp(
                config, url, cookie_file=cookie_file, proxy=proxy
            )
        return []
    return sorted(streams.keys())


def parse_version(text: str | None) -> tuple[int, ...] | None:
    if not text:
        return None
    match = VERSION_PATTERN.search(text)
    if not match:
        return None
    return tuple(int(part) for part in match.group(1).split("."))


def is_newer_version(latest: str | None, current: str | None) -> bool:
    latest_parts = parse_version(latest)
    current_parts = parse_version(current)
    if latest_parts is None or current_parts is None:
        return False
    length = max(len(latest_parts), len(current_parts))
    padded_latest = latest_parts + (0,) * (length - len(latest_parts))
    padded_current = current_parts + (0,) * (length - len(current_parts))
    return padded_latest > padded_current


def get_streamlink_version(
    command: list[str], timeout: float = 15.0
) -> str | None:
    if not command:
        return None
    try:
        result = subprocess.run(
            [*command, "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            **popen_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    output = (result.stdout or result.stderr or "").strip()
    match = VERSION_PATTERN.search(output)
    return match.group(1) if match else None


def fetch_latest_streamlink_version(
    proxy: str = "", timeout: float = 6.0
) -> tuple[str | None, str | None]:
    proxy = normalize_proxy(proxy)
    handlers = (
        [urllib.request.ProxyHandler({"http": proxy, "https": proxy})]
        if proxy
        else []
    )
    opener = urllib.request.build_opener(*handlers)
    request = urllib.request.Request(
        PYPI_STREAMLINK_URL,
        headers={"User-Agent": "bili-relay"},
    )
    try:
        with opener.open(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8", errors="replace"))
    except (OSError, ValueError, urllib.error.URLError) as error:
        return None, str(error)
    version = (payload.get("info") or {}).get("version")
    if not isinstance(version, str) or not version.strip():
        return None, "PyPI 返回数据缺少版本号"
    return version.strip(), None


def check_streamlink_update(
    config: AppConfig,
    current_version: str | None = None,
    proxy: str = "",
    timeout: float = 6.0,
) -> dict:
    current = current_version
    if current is None:
        try:
            current = get_streamlink_version(resolve_streamlink(config))
        except ToolError:
            current = None
    latest, error = fetch_latest_streamlink_version(proxy=proxy, timeout=timeout)
    return {
        "current": current,
        "latest": latest,
        "has_update": is_newer_version(latest, current),
        "error": error,
    }


@dataclass
class StreamlinkUpdatePlan:
    kind: str
    command: list[str] | None
    summary: str
    releases_url: str = STREAMLINK_RELEASES_URL


def _is_obs_bundled_python(command: list[str]) -> bool:
    if not command:
        return False
    try:
        return Path(command[0]).resolve() == OBS_BUNDLED_PYTHON.resolve()
    except OSError:
        return os.path.normcase(command[0]) == os.path.normcase(str(OBS_BUNDLED_PYTHON))


def _python_for_streamlink_exe(executable: str) -> list[str] | None:
    resolved = executable if Path(executable).is_file() else shutil.which(executable)
    if not resolved:
        return None
    exe_path = Path(resolved).resolve()
    parent = exe_path.parent
    candidates = [
        parent.parent / "python.exe",
        parent / "python.exe",
        parent.parent / "bin" / "python3",
        parent / "python3",
        parent / "python",
    ]
    for candidate in candidates:
        if candidate.is_file() and _python_has_pip((str(candidate),)):
            return [str(candidate)]
    return None


def _find_pip_python(config: AppConfig) -> list[str] | None:
    for candidate in _python_candidates(config):
        if _is_obs_bundled_python(candidate):
            continue
        if _python_has_pip(tuple(candidate)):
            return candidate
    return None


def plan_streamlink_update(config: AppConfig) -> StreamlinkUpdatePlan:
    configured_exe = config.paths.streamlink.strip()
    try:
        current = resolve_streamlink(config)
    except ToolError:
        current = None

    if current and len(current) >= 3 and current[-2:] == ["-m", "streamlink"]:
        python_cmd = current[:-2]
        if not _is_obs_bundled_python(python_cmd) and _python_has_pip(tuple(python_cmd)):
            return StreamlinkUpdatePlan(
                kind="pip",
                command=[*python_cmd, "-m", "pip", "install", "--upgrade", "streamlink"],
                summary=f"将在当前 Python 环境（{' '.join(python_cmd)}）中升级 streamlink。",
            )
    elif current and len(current) == 1:
        sibling_python = _python_for_streamlink_exe(current[0])
        if sibling_python is not None:
            return StreamlinkUpdatePlan(
                kind="pip",
                command=[
                    *sibling_python,
                    "-m",
                    "pip",
                    "install",
                    "--upgrade",
                    "streamlink",
                ],
                summary=(
                    f"将通过对应 Python 环境（{' '.join(sibling_python)}）"
                    "执行 pip 升级 streamlink。"
                ),
            )

    is_obs = bool(
        current
        and len(current) >= 3
        and current[-2:] == ["-m", "streamlink"]
        and _is_obs_bundled_python(current[:-2])
    )
    if not configured_exe:
        alt_python = _find_pip_python(config)
        if alt_python is not None:
            if is_obs:
                summary = (
                    "当前使用的是 OBS 插件自带 Python（无 pip，且不宜直接修改）。\n"
                    f"将在系统 Python（{' '.join(alt_python)}）中安装/升级最新版 streamlink；"
                    "完成后本工具会自动优先使用该版本，不影响 OBS 插件。"
                )
            elif current is None:
                summary = (
                    f"将在系统 Python（{' '.join(alt_python)}）中安装最新版 streamlink。"
                )
            else:
                summary = (
                    f"当前 Streamlink（{' '.join(current)}）不支持直接用 pip 升级。\n"
                    f"将在系统 Python（{' '.join(alt_python)}）中安装/升级最新版 streamlink。"
                )
            return StreamlinkUpdatePlan(
                kind="pip_alt",
                command=[*alt_python, "-m", "pip", "install", "--upgrade", "streamlink"],
                summary=summary,
            )

    winget = shutil.which("winget") if os.name == "nt" else None
    if winget:
        action = "install" if current is None else "upgrade"
        return StreamlinkUpdatePlan(
            kind="winget",
            command=[
                winget,
                action,
                "--id",
                "Streamlink.Streamlink",
                "-e",
                "--accept-package-agreements",
                "--accept-source-agreements",
            ],
            summary=f"将通过 winget {action} 更新 Streamlink（Streamlink.Streamlink）。",
        )

    return StreamlinkUpdatePlan(
        kind="manual",
        command=None,
        summary="未找到可用的 pip 或 winget 更新方式，将打开 Streamlink 官方发布页供手动下载更新。",
    )


def run_streamlink_update(
    plan: StreamlinkUpdatePlan,
    on_line: Callable[[str], None] | None = None,
    timeout: float = 300.0,
) -> tuple[bool, str]:
    if not plan.command:
        return False, "当前更新方案需要手动下载安装。"
    try:
        process = subprocess.Popen(
            plan.command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            **popen_kwargs(),
        )
    except OSError as error:
        return False, f"启动更新命令失败：{error}"

    timed_out = threading.Event()

    def on_timeout():
        timed_out.set()
        terminate(process)

    timer = threading.Timer(timeout, on_timeout)
    timer.daemon = True
    timer.start()
    last_lines: list[str] = []
    try:
        stream = process.stdout
        if stream is not None:
            try:
                while True:
                    line = stream.readline()
                    if not line:
                        break
                    text = redact_secrets(line.decode("utf-8", errors="replace").rstrip())
                    if not text:
                        continue
                    last_lines.append(text)
                    if len(last_lines) > 20:
                        del last_lines[:-20]
                    if on_line is not None:
                        on_line(text)
            finally:
                try:
                    stream.close()
                except OSError:
                    pass
        returncode = process.wait()
    finally:
        timer.cancel()
        clear_streamlink_cache()

    if timed_out.is_set():
        return False, f"更新超时（>{int(timeout)}s）"
    if returncode != 0:
        detail = last_lines[-1] if last_lines else f"退出码 {returncode}"
        return False, f"更新失败（退出码 {returncode}）：{detail}"
    return True, "Streamlink 更新完成"


def detect_environment(config: AppConfig) -> dict:
    info: dict = {}
    try:
        streamlink_cmd = resolve_streamlink(config)
        info["streamlink"] = " ".join(streamlink_cmd)
        version = get_streamlink_version(streamlink_cmd)
        if version:
            info["streamlink_version"] = version
    except ToolError as error:
        info["streamlink_error"] = str(error)
    try:
        info["ffmpeg"] = resolve_ffmpeg(config)
    except ToolError as error:
        info["ffmpeg_error"] = str(error)
    try:
        info["player"] = resolve_player(config)
    except ToolError as error:
        info["player_error"] = str(error)
    return info
