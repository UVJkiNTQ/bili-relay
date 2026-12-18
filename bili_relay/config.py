from __future__ import annotations

import json
import os
import sys
import time
from dataclasses import MISSING, asdict, dataclass, field, fields
from pathlib import Path
from urllib.parse import urlparse

APP_NAME = "bili-relay"
BLACK_SOURCE_URL = "black://1080p"


def is_black_url(url: str) -> bool:
    return url.strip().lower().startswith("black://")


def app_root() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def config_dir() -> Path:
    if os.name == "nt":
        base = os.environ.get("APPDATA") or str(Path.home())
        return Path(base) / APP_NAME
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / APP_NAME


def config_path(portable: bool = False) -> Path:
    if portable:
        return app_root() / "config.json"
    return config_dir() / "config.json"


def normalize_proxy(proxy: str) -> str:
    text = proxy.strip()
    if not text:
        return ""
    if "://" not in text:
        text = "http://" + text
    return text


def platform_for_url(url: str) -> str:
    if is_black_url(url):
        return "black"
    try:
        host = urlparse(url).netloc.lower()
    except ValueError:
        return "other"
    if "youtube.com" in host or "youtu.be" in host:
        return "youtube"
    if "nicovideo.jp" in host:
        return "nicovideo"
    return "other"


def _coerce(value, default):
    """Coerce a JSON value to the type of the field default; None means default."""
    if value is None:
        return default
    if isinstance(default, bool):
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on")
        return bool(value)
    if isinstance(default, (int, float)) and not isinstance(value, bool):
        try:
            return type(default)(value)
        except (TypeError, ValueError):
            return default
    if isinstance(default, str):
        return value if isinstance(value, str) else str(value)
    return value


def _values(cls, data):
    if not isinstance(data, dict):
        data = {}
    values = {}
    for item in fields(cls):
        if item.name not in data:
            continue
        value = data[item.name]
        if item.default is not MISSING:
            value = _coerce(value, item.default)
        elif value is None:
            continue
        values[item.name] = value
    return values


@dataclass
class Source:
    name: str = ""
    url: str = ""
    platform: str = "auto"
    stream: str = "best"
    cookie_file: str = ""
    proxy: str = ""

    @classmethod
    def from_dict(cls, data):
        values = _values(cls, data)
        source = cls(**values)
        source.proxy = normalize_proxy(source.proxy)
        if source.platform in ("", "auto") or is_black_url(source.url):
            source.platform = platform_for_url(source.url)
        return source


def default_black_source() -> Source:
    return Source(
        name="黑屏流",
        url=BLACK_SOURCE_URL,
        platform="black",
        stream="1080p",
    )


@dataclass
class BilibiliTarget:
    server_url: str = ""
    stream_key: str = ""
    push_url: str = ""

    @classmethod
    def from_dict(cls, data):
        target = cls(**_values(cls, data))
        if not target.server_url and not target.stream_key and target.push_url:
            target.server_url, target.stream_key = split_push_url(target.push_url)
            target.push_url = ""
        return target

    def effective_url(self) -> str:
        server = self.server_url.strip()
        key = self.stream_key.strip()
        if not server:
            return canonical_push_url(self.push_url)
        if key:
            key = key[1:] if key.startswith("?") else key
            if server.endswith("?") or server.endswith("&"):
                server = server + key
            elif "?" in server:
                server = server + "&" + key
            else:
                server = server + "?" + key
        return canonical_push_url(server)


def split_push_url(url: str) -> tuple[str, str]:
    text = url.strip()
    if "?" in text:
        server, key = text.split("?", 1)
        return server, key
    return text, ""


def canonical_push_url(url: str) -> str:
    text = url.strip()
    if not text.lower().startswith("rtmpsrt://"):
        return text
    rest = text[len("rtmpsrt://") :]
    try:
        parsed = urlparse(text)
        has_port = parsed.port is not None
        query = parsed.query
    except ValueError:
        has_port = False
        query = ""
    if has_port or "streamid=" in query:
        return "srt://" + rest
    return "rtmp://" + rest


def validate_push_url(url: str) -> str | None:
    url = canonical_push_url(url)
    try:
        parsed = urlparse(url)
        scheme = parsed.scheme.lower()
    except ValueError:
        return "推流地址格式无效。"
    if scheme not in ("rtmp", "rtmps", "srt"):
        return "推流地址应以 rtmp://、rtmps:// 或 srt:// 开头。"
    if scheme != "srt":
        return None
    try:
        port = parsed.port
    except ValueError:
        return "SRT 地址端口无效。"
    if port is None:
        return (
            "SRT 地址缺少端口。SRT 格式应为 srt://host:port?...；"
            "如果这是 B 站的 RTMP 推流地址，请把服务器地址改成 rtmp://。"
        )
    query = parsed.query
    if "streamname=" in query and "streamid=" not in query:
        return (
            "这个 SRT 地址里是 RTMP 的 streamname/key 参数，SRT 需要 streamid。\n"
            "当前这组推流码可以直接把服务器地址改成 rtmp://... 使用；"
            "如果要走 SRT，请从 B 站直播中心复制完整的 srt://host:port?...streamid=... 地址。"
        )
    return None


@dataclass
class Paths:
    streamlink: str = ""
    python: str = ""
    ffmpeg: str = ""
    player: str = ""
    player_args: str = ""
    cookie_dir: str = "cookies"

    @classmethod
    def from_dict(cls, data):
        data = dict(data or {})
        if not data.get("player") and data.get("ffplay"):
            data["player"] = data["ffplay"]
        return cls(**_values(cls, data))


@dataclass
class RelayOptions:
    hls_live_edge: int = 3
    segment_threads: int = 4
    segment_timeout: float = 10.0
    low_latency: bool = True
    realtime_pacing: bool = True
    retry: bool = True
    retry_min_delay: int = 3
    retry_max_delay: int = 30
    allowed_video: list[str] = field(default_factory=lambda: ["h264"])
    allowed_audio: list[str] = field(default_factory=lambda: ["aac"])
    streamlink_verbose: bool = False
    black_placeholder: bool = True

    @classmethod
    def from_dict(cls, data):
        values = _values(cls, data)
        for key in ("allowed_video", "allowed_audio"):
            value = values.get(key)
            if isinstance(value, str):
                values[key] = [
                    item.strip().lower() for item in value.split(",") if item.strip()
                ]
            elif isinstance(value, list):
                values[key] = [
                    str(item).strip().lower() for item in value if str(item).strip()
                ]
            elif key in values:
                values.pop(key)
        return cls(**values)


@dataclass
class PreviewOptions:
    enabled: bool = False
    auto_detect_player: bool = True
    black_on_switch: bool = True

    @classmethod
    def from_dict(cls, data):
        return cls(**_values(cls, data))


@dataclass
class AppConfig:
    bilibili: BilibiliTarget = field(default_factory=BilibiliTarget)
    paths: Paths = field(default_factory=Paths)
    relay: RelayOptions = field(default_factory=RelayOptions)
    preview: PreviewOptions = field(default_factory=PreviewOptions)
    sources: list[Source] = field(default_factory=list)
    last_source: str = ""

    @classmethod
    def from_dict(cls, data):
        if not isinstance(data, dict):
            data = {}
        config = cls()
        config.bilibili = BilibiliTarget.from_dict(data.get("bilibili"))
        config.paths = Paths.from_dict(data.get("paths"))
        config.relay = RelayOptions.from_dict(data.get("relay"))
        config.preview = PreviewOptions.from_dict(data.get("preview"))
        config.sources = [
            Source.from_dict(item)
            for item in (data.get("sources") or [])
            if isinstance(item, dict)
        ]
        config.last_source = str(data.get("last_source") or "")
        return config

    def cookie_dir(self, portable: bool = False) -> Path:
        path = Path(self.paths.cookie_dir or "cookies")
        if not path.is_absolute():
            path = config_path(portable).parent / path
        return path


def load_config_checked(portable: bool = False) -> tuple[AppConfig, str | None]:
    """Load the config; on failure back up the unreadable file and report why.

    The backup keeps a later save of the default config from destroying the
    user's stream key and sources.
    """
    path = config_path(portable)
    if not path.exists():
        return AppConfig(), None
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return AppConfig.from_dict(data), None
    except (OSError, ValueError, TypeError, AttributeError) as error:
        backup = path.with_name(f"{path.name}.bad-{time.strftime('%Y%m%d-%H%M%S')}")
        try:
            path.replace(backup)
        except OSError as backup_error:
            return AppConfig(), (
                f"配置文件读取失败（{error}），且无法备份（{backup_error}）。"
                f"保存前请手动备份：{path}"
            )
        return AppConfig(), f"配置文件读取失败（{error}），已备份为：{backup}"


def load_config(portable: bool = False) -> AppConfig:
    return load_config_checked(portable)[0]


def save_config(config: AppConfig, portable: bool = False) -> Path:
    path = config_path(portable)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(asdict(config), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    temporary.replace(path)
    return path
