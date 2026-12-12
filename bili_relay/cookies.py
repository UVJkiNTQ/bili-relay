from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

COOKIE_SUFFIXES = {"", ".txt", ".cookie", ".cookies"}

YOUTUBE_DOMAINS = ("youtube.com", "youtu.be", "googlevideo.com")
NICONICO_DOMAINS = ("nicovideo.jp", "niconico.com")

YOUTUBE_LOGIN_NAMES = {"SID", "__Secure-3PSID", "LOGIN_INFO"}
NICONICO_LOGIN_NAMES = {"user_session"}


@dataclass
class CookieFile:
    path: Path
    mtime: float
    domains: set[str] = field(default_factory=set)
    names: set[str] = field(default_factory=set)


def parse_netscape(path: Path) -> list[tuple[str, str, str]] | None:
    try:
        text = path.read_text(encoding="utf-8-sig", errors="ignore")
    except OSError:
        return None
    rows: list[tuple[str, str, str]] = []
    for raw in text.splitlines():
        line = raw.strip("\r\n")
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) != 7:
            continue
        domain, _subdomains, _cookie_path, _secure, _expires, name, value = parts
        if not name:
            continue
        rows.append((domain, name, value))
    return rows


def inspect_cookie_file(path: Path) -> CookieFile | None:
    rows = parse_netscape(path)
    if not rows:
        return None
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None
    domains = {domain.lstrip(".").lower() for domain, _name, _value in rows}
    names = {name for _domain, name, _value in rows}
    return CookieFile(path=path, mtime=mtime, domains=domains, names=names)


def detect_platforms(info: CookieFile) -> set[str]:
    platforms: set[str] = set()
    youtube = any(domain.endswith(YOUTUBE_DOMAINS) for domain in info.domains)
    niconico = any(domain.endswith(NICONICO_DOMAINS) for domain in info.domains)
    if youtube and (info.names & YOUTUBE_LOGIN_NAMES):
        platforms.add("youtube")
    if niconico and (info.names & NICONICO_LOGIN_NAMES):
        platforms.add("nicovideo")
    return platforms


def scan_cookie_dir(directory: Path) -> dict[str, list[CookieFile]]:
    found: dict[str, list[CookieFile]] = {"youtube": [], "nicovideo": []}
    if not directory.exists():
        return found
    for path in sorted(directory.rglob("*")):
        if not path.is_file():
            continue
        if path.suffix.lower() not in COOKIE_SUFFIXES:
            continue
        info = inspect_cookie_file(path)
        if info is None:
            continue
        for platform in detect_platforms(info):
            found[platform].append(info)
    for platform in found:
        found[platform].sort(key=lambda item: item.mtime, reverse=True)
    return found


def best_cookie(directory: Path, platform: str) -> CookieFile | None:
    if platform not in ("youtube", "nicovideo"):
        return None
    files = scan_cookie_dir(directory).get(platform) or []
    return files[0] if files else None


def validate_cookie(info: CookieFile, platform: str) -> list[str]:
    issues: list[str] = []
    if platform == "youtube" and not (info.names & YOUTUBE_LOGIN_NAMES):
        issues.append("未找到 YouTube 登录 cookie（SID / __Secure-3PSID / LOGIN_INFO）")
    if platform == "nicovideo" and not (info.names & NICONICO_LOGIN_NAMES):
        issues.append("未找到 Niconico user_session cookie")
    return issues
