from __future__ import annotations

import functools
import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

from .config import AppConfig, normalize_proxy
from .process import popen_kwargs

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
) -> list[str]:
    args = resolve_streamlink(config)
    log_level = "debug" if config.relay.streamlink_verbose else "info"
    args += ["--loglevel", log_level]
    proxy = normalize_proxy(proxy)
    if proxy:
        args += ["--http-proxy", proxy]
    args += ["--hls-live-edge", str(max(1, config.relay.hls_live_edge))]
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
        raise ToolError(message[-800:])
    try:
        data = json.loads(result.stdout)
    except ValueError as error:
        raise ToolError("Streamlink 返回的不是有效 JSON") from error
    streams = data.get("streams")
    if not isinstance(streams, dict):
        return []
    return sorted(streams.keys())


def detect_environment(config: AppConfig) -> dict:
    info: dict = {}
    try:
        info["streamlink"] = " ".join(resolve_streamlink(config))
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
