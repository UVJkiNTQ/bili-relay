from __future__ import annotations

import argparse
import json
import os
import queue
import threading
import time
import tkinter as tk
import urllib.error
import urllib.request
import webbrowser
from dataclasses import asdict
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import TextIO
from urllib.parse import urlparse

from .config import (
    AppConfig,
    Source,
    config_path,
    default_black_source,
    is_black_url,
    load_config_checked,
    normalize_proxy,
    platform_for_url,
    save_config,
    validate_push_url,
)
from .black_filler import BlackFillerController
from .black_media import ensure_black_media
from .cookies import best_cookie, inspect_cookie_file, scan_cookie_dir, validate_cookie
from .preview import PlayerController, PreviewController
from .relay import RelayController
from .streamlink_cli import (
    StreamlinkUpdatePlan,
    ToolError,
    check_streamlink_update,
    clear_streamlink_cache,
    detect_environment,
    list_streams,
    plan_streamlink_update,
    run_streamlink_update,
)

PLATFORM_LABELS = {
    "youtube": "YouTube",
    "nicovideo": "Niconico",
    "black": "黑屏",
    "other": "其他",
}


class SourceDialog(tk.Toplevel):
    def __init__(self, parent: tk.Misc, source: Source, cookie_dir: Path):
        super().__init__(parent)
        self.title("编辑来源")
        self.resizable(False, False)
        self.result: Source | None = None
        self.cookie_dir = cookie_dir
        self.name_var = tk.StringVar(value=source.name)
        self.url_var = tk.StringVar(value=source.url)
        self.stream_var = tk.StringVar(value=source.stream or "best")
        self.cookie_var = tk.StringVar(value=source.cookie_file)
        self.proxy_var = tk.StringVar(value=source.proxy)
        self.platform_var = tk.StringVar(
            value=PLATFORM_LABELS.get(source.platform, source.platform)
        )
        self.url_var.trace_add("write", self._update_platform)
        self._build()
        self.transient(parent)
        self.grab_set()
        self.wait_visibility()
        self.wait_window()

    def _build(self):
        frame = ttk.Frame(self, padding=16)
        frame.grid(row=0, column=0, sticky="nsew")
        frame.columnconfigure(1, weight=1)
        rows = [
            ("名称", ttk.Entry(frame, textvariable=self.name_var, width=52)),
            ("链接", ttk.Entry(frame, textvariable=self.url_var, width=52)),
            ("平台", ttk.Label(frame, textvariable=self.platform_var)),
            ("流", ttk.Entry(frame, textvariable=self.stream_var, width=52)),
        ]
        for index, (label, widget) in enumerate(rows):
            ttk.Label(frame, text=label).grid(row=index, column=0, sticky="w", pady=4)
            widget.grid(row=index, column=1, sticky="ew", pady=4)
        ttk.Label(frame, text="代理").grid(row=4, column=0, sticky="w", pady=4)
        ttk.Entry(frame, textvariable=self.proxy_var, width=44).grid(
            row=4, column=1, sticky="ew", pady=4
        )
        self.proxy_test_button = ttk.Button(frame, text="测试", command=self._test_proxy)
        self.proxy_test_button.grid(row=4, column=2, padx=(6, 0), pady=4)
        ttk.Label(frame, text="Cookie 文件").grid(row=5, column=0, sticky="w", pady=4)
        cookie_row = ttk.Frame(frame)
        cookie_row.grid(row=5, column=1, sticky="ew", pady=4)
        cookie_row.columnconfigure(0, weight=1)
        ttk.Entry(cookie_row, textvariable=self.cookie_var).grid(
            row=0, column=0, sticky="ew"
        )
        ttk.Button(cookie_row, text="选择", command=self._browse_cookie).grid(
            row=0, column=1, padx=(6, 0)
        )
        ttk.Button(cookie_row, text="自动", command=self._auto_cookie).grid(
            row=0, column=2, padx=(6, 0)
        )
        buttons = ttk.Frame(frame)
        buttons.grid(row=6, column=0, columnspan=2, sticky="e", pady=(14, 0))
        ttk.Button(buttons, text="取消", command=self.destroy).grid(
            row=0, column=0, padx=(0, 8)
        )
        ttk.Button(buttons, text="保存", command=self._save).grid(row=0, column=1)

    def _update_platform(self, *_):
        platform = platform_for_url(self.url_var.get())
        self.platform_var.set(PLATFORM_LABELS.get(platform, platform))

    def _browse_cookie(self):
        path = filedialog.askopenfilename(
            parent=self,
            title="选择 Netscape cookies.txt",
            filetypes=[
                ("Cookie 文件", "*.txt *.cookies *.cookie"),
                ("所有文件", "*.*"),
            ],
            initialdir=str(self.cookie_dir) if self.cookie_dir.exists() else None,
        )
        if path:
            self.cookie_var.set(path)

    def _auto_cookie(self):
        platform = platform_for_url(self.url_var.get())
        info = best_cookie(self.cookie_dir, platform)
        if info is None:
            messagebox.showinfo(
                "自动 Cookie", "在 cookie 目录里没有找到匹配的文件。", parent=self
            )
            return
        self.cookie_var.set(str(info.path))

    def _test_proxy(self):
        proxy = normalize_proxy(self.proxy_var.get())
        if not proxy:
            messagebox.showinfo("代理测试", "代理为空，将使用直连。", parent=self)
            return
        parsed = urlparse(self.url_var.get().strip())
        target = (
            f"{parsed.scheme}://{parsed.netloc}/"
            if parsed.scheme and parsed.netloc
            else "https://www.gstatic.com/generate_204"
        )
        results: queue.Queue = queue.Queue()

        def worker():
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({"http": proxy, "https": proxy})
            )
            try:
                with opener.open(target, timeout=10) as response:
                    status = getattr(response, "status", 200)
                results.put((
                    "info",
                    f"通过 {proxy} 连接 {target} 成功（HTTP {status}）。",
                ))
            except urllib.error.HTTPError as error:
                results.put(("info", f"代理已连通，目标返回 HTTP {error.code}。"))
            except Exception as error:
                results.put(("error", f"通过 {proxy} 连接 {target} 失败：\n{error}"))

        def poll():
            if not self.winfo_exists():
                return
            try:
                level, message = results.get_nowait()
            except queue.Empty:
                self.after(100, poll)
                return
            self.proxy_test_button.configure(state="normal")
            show = messagebox.showinfo if level == "info" else messagebox.showerror
            show("代理测试", message, parent=self)

        self.proxy_test_button.configure(state="disabled")
        threading.Thread(target=worker, daemon=True).start()
        self.after(100, poll)

    def _save(self):
        name = self.name_var.get().strip()
        url = self.url_var.get().strip()
        if not name:
            messagebox.showerror("保存失败", "名称不能为空。", parent=self)
            return
        if not url:
            messagebox.showerror("保存失败", "链接不能为空。", parent=self)
            return
        platform = platform_for_url(url)
        self.result = Source(
            name=name,
            url=url,
            platform=platform,
            stream=self.stream_var.get().strip() or "best",
            cookie_file=self.cookie_var.get().strip(),
            proxy=normalize_proxy(self.proxy_var.get()),
        )
        self.destroy()


class SettingsDialog(tk.Toplevel):
    def __init__(self, parent: "RelayApp"):
        super().__init__(parent)
        self.parent = parent
        self.title("设置")
        self.resizable(False, False)
        config = parent.config
        self.vars = {
            "cookie_dir": tk.StringVar(value=config.paths.cookie_dir),
            "streamlink": tk.StringVar(value=config.paths.streamlink),
            "python": tk.StringVar(value=config.paths.python),
            "ffmpeg": tk.StringVar(value=config.paths.ffmpeg),
            "player": tk.StringVar(value=config.paths.player),
            "player_args": tk.StringVar(value=config.paths.player_args),
            "hls_live_edge": tk.StringVar(value=str(config.relay.hls_live_edge)),
            "segment_threads": tk.StringVar(value=str(config.relay.segment_threads)),
            "segment_timeout": tk.StringVar(value=str(config.relay.segment_timeout)),
            "retry_min_delay": tk.StringVar(value=str(config.relay.retry_min_delay)),
            "retry_max_delay": tk.StringVar(value=str(config.relay.retry_max_delay)),
            "allowed_video": tk.StringVar(value=",".join(config.relay.allowed_video)),
            "allowed_audio": tk.StringVar(value=",".join(config.relay.allowed_audio)),
        }
        self.low_latency = tk.BooleanVar(value=config.relay.low_latency)
        self.realtime_pacing = tk.BooleanVar(value=config.relay.realtime_pacing)
        self.retry = tk.BooleanVar(value=config.relay.retry)
        self.verbose = tk.BooleanVar(value=config.relay.streamlink_verbose)
        self.auto_player = tk.BooleanVar(value=config.preview.auto_detect_player)
        self.black_placeholder = tk.BooleanVar(value=config.relay.black_placeholder)
        self.black_preview = tk.BooleanVar(value=config.preview.black_on_switch)
        self._build()
        self.transient(parent)
        self.grab_set()
        self.wait_visibility()
        self.wait_window()

    def _build(self):
        frame = ttk.Frame(self, padding=16)
        frame.grid(row=0, column=0, sticky="nsew")
        frame.columnconfigure(1, weight=1)
        row = 0

        def add_entry(label: str, key: str, browse=None):
            nonlocal row
            ttk.Label(frame, text=label).grid(row=row, column=0, sticky="w", pady=3)
            entry = ttk.Entry(frame, textvariable=self.vars[key], width=58)
            entry.grid(row=row, column=1, sticky="ew", pady=3)
            if browse is not None:
                ttk.Button(frame, text="选择", command=browse).grid(
                    row=row, column=2, padx=(6, 0)
                )
            row += 1
            return entry

        ttk.Label(
            frame,
            text="路径均可留空，运行时自动检测；仅在自动检测失败或需要指定版本时手动覆盖。",
            foreground="#555",
        ).grid(row=row, column=0, columnspan=3, sticky="w", pady=(0, 6))
        row += 1
        add_entry("Cookie 目录", "cookie_dir", self._browse_cookie_dir)
        add_entry("Streamlink 路径（可选）", "streamlink", self._browse_streamlink)
        add_entry("Python 路径（可选）", "python")
        add_entry("ffmpeg 路径（可选）", "ffmpeg", self._browse_ffmpeg)
        self.player_entry = add_entry(
            "本地播放器（可选）", "player", self._browse_player
        )
        ttk.Checkbutton(
            frame,
            text="自动探测播放器（关闭后使用上面的路径）",
            variable=self.auto_player,
            command=self._toggle_player_entry,
        ).grid(row=row, column=0, columnspan=3, sticky="w", pady=3)
        row += 1
        ttk.Label(
            frame,
            text=(
                "播放器优先级：PotPlayer64 → PotPlayer32 → VLC → MPC-BE → MPC-HC → ffplay。\n"
                "自动探测开启：按顺序探测，找到即用；全部未找到时退回手动路径（若有效）。\n"
                "自动探测关闭：只使用手动路径，路径为空或无效则预览报错。"
            ),
            foreground="#555",
            wraplength=620,
            justify="left",
        ).grid(row=row, column=0, columnspan=3, sticky="w", pady=(0, 6))
        row += 1
        add_entry("播放器参数", "player_args")
        add_entry("HLS 分片数", "hls_live_edge")
        add_entry("分片下载线程", "segment_threads")
        add_entry("分片超时秒数", "segment_timeout")
        add_entry("重试最小间隔", "retry_min_delay")
        add_entry("重试最大间隔", "retry_max_delay")
        add_entry("允许视频编码", "allowed_video")
        add_entry("允许音频编码", "allowed_audio")

        ttk.Checkbutton(
            frame,
            text="低延迟模式（hls-segment-stream-data）",
            variable=self.low_latency,
        ).grid(row=row, column=0, columnspan=3, sticky="w", pady=3)
        row += 1
        ttk.Checkbutton(
            frame,
            text="匀速推流（ffmpeg -re，保留缓冲防卡顿/防 B 站空闲断流）",
            variable=self.realtime_pacing,
        ).grid(row=row, column=0, columnspan=3, sticky="w", pady=3)
        row += 1
        ttk.Checkbutton(frame, text="断线自动重试", variable=self.retry).grid(
            row=row, column=0, columnspan=3, sticky="w", pady=3
        )
        row += 1
        ttk.Checkbutton(
            frame, text="输出 Streamlink debug 日志", variable=self.verbose
        ).grid(row=row, column=0, columnspan=3, sticky="w", pady=3)
        row += 1
        ttk.Checkbutton(
            frame,
            text="切换时先向 B 站推黑屏占位（快速，不保证不断流）",
            variable=self.black_placeholder,
        ).grid(row=row, column=0, columnspan=3, sticky="w", pady=3)
        row += 1
        ttk.Checkbutton(
            frame,
            text="切换时本地预览显示黑屏",
            variable=self.black_preview,
        ).grid(row=row, column=0, columnspan=3, sticky="w", pady=3)
        row += 1
        ttk.Label(frame, text=f"配置文件：{config_path(self.parent.portable)}").grid(
            row=row, column=0, columnspan=3, sticky="w", pady=(10, 0)
        )
        row += 1
        buttons = ttk.Frame(frame)
        buttons.grid(row=row, column=0, columnspan=3, sticky="e", pady=(14, 0))
        ttk.Button(buttons, text="取消", command=self.destroy).grid(
            row=0, column=0, padx=(0, 8)
        )
        ttk.Button(buttons, text="保存", command=self._save).grid(row=0, column=1)
        self._toggle_player_entry()

    def _browse_cookie_dir(self):
        path = filedialog.askdirectory(parent=self, title="选择 Cookie 目录")
        if path:
            self.vars["cookie_dir"].set(path)

    def _browse_streamlink(self):
        path = filedialog.askopenfilename(parent=self, title="选择 streamlink")
        if path:
            self.vars["streamlink"].set(path)

    def _browse_ffmpeg(self):
        path = filedialog.askopenfilename(parent=self, title="选择 ffmpeg")
        if path:
            self.vars["ffmpeg"].set(path)

    def _browse_player(self):
        path = filedialog.askopenfilename(
            parent=self,
            title="选择本地播放器（PotPlayer / VLC / MPC / ffplay）",
            filetypes=[("可执行文件", "*.exe"), ("所有文件", "*.*")],
        )
        if path:
            self.vars["player"].set(path)

    def _toggle_player_entry(self):
        state = "disabled" if self.auto_player.get() else "normal"
        self.player_entry.configure(state=state)

    def _save(self):
        config = self.parent.config
        try:
            config.paths.cookie_dir = self.vars["cookie_dir"].get().strip() or "cookies"
            config.paths.streamlink = self.vars["streamlink"].get().strip()
            config.paths.python = self.vars["python"].get().strip()
            config.paths.ffmpeg = self.vars["ffmpeg"].get().strip()
            config.paths.player = self.vars["player"].get().strip()
            config.paths.player_args = self.vars["player_args"].get().strip()
            config.relay.hls_live_edge = max(1, int(self.vars["hls_live_edge"].get()))
            config.relay.segment_threads = max(
                1, int(self.vars["segment_threads"].get())
            )
            config.relay.segment_timeout = max(
                1.0, float(self.vars["segment_timeout"].get())
            )
            config.relay.retry_min_delay = max(
                1, int(self.vars["retry_min_delay"].get())
            )
            config.relay.retry_max_delay = max(
                1, int(self.vars["retry_max_delay"].get())
            )
            config.relay.allowed_video = [
                item.strip().lower()
                for item in self.vars["allowed_video"].get().split(",")
                if item.strip()
            ]
            config.relay.allowed_audio = [
                item.strip().lower()
                for item in self.vars["allowed_audio"].get().split(",")
                if item.strip()
            ]
            config.relay.low_latency = bool(self.low_latency.get())
            config.relay.realtime_pacing = bool(self.realtime_pacing.get())
            config.relay.retry = bool(self.retry.get())
            config.relay.streamlink_verbose = bool(self.verbose.get())
            config.preview.auto_detect_player = bool(self.auto_player.get())
            config.relay.black_placeholder = bool(self.black_placeholder.get())
            config.preview.black_on_switch = bool(self.black_preview.get())
        except ValueError:
            messagebox.showerror("保存失败", "数字字段格式不正确。", parent=self)
            return
        clear_streamlink_cache()
        self.parent.save()
        self.parent.refresh_cookie_status()
        self.destroy()


class RelayApp(tk.Tk):
    def __init__(self, portable: bool = False):
        super().__init__()
        self.portable = portable
        self.config, config_error = load_config_checked(portable)
        self.events: queue.Queue = queue.Queue()
        self.controller: RelayController | None = None
        self.active_source: Source | None = None
        self.pending_switch: Source | None = None
        self.session_id = 0
        self.preview_controller: PreviewController | PlayerController | None = None
        self.preview_session_id = 0
        self.relay_preview_url: str | None = None
        self._active_preview_url: str | None = None
        self.preview_wanted = False
        self.preview_pending_for_relay: Source | None = None
        self.relay_ready = False
        self.black_filler: BlackFillerController | None = None
        self.black_session_id = 0
        self.switch_black_preview = False
        self.switch_black_placeholder = False
        self.source_rows: list[Source] = []
        self._log_file: tuple[str, TextIO] | None = None
        self._listing_streams = False
        self._cookie_scan_in_flight = False
        self._checking_streamlink_update = False
        self._updating_streamlink = False
        self._streamlink_version: str | None = None
        self._latest_streamlink_version: str | None = None
        self._streamlink_has_update = False
        self.title("Bili Relay - 无转码转推")
        self.geometry("1180x760")
        self.minsize(980, 640)
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self._build()
        self._refresh_sources()
        self._refresh_running_state()
        self.refresh_cookie_status()
        self.after(100, self._drain_events)
        self.after(8000, self._tick_cookies)
        self.after(300, self._detect_environment)
        threading.Thread(target=self._prepare_black_media, daemon=True).start()
        if config_error:
            self._append_log(f"[error] {config_error}")
            self.after(200, lambda: messagebox.showwarning("配置文件", config_error, parent=self))

    def _detect_environment(self):
        check_update = not self._checking_streamlink_update
        if check_update:
            self._checking_streamlink_update = True

        def worker():
            info = detect_environment(self.config)
            self.events.put({"type": "env", "info": info})
            if check_update:
                result = check_streamlink_update(
                    self.config, current_version=info.get("streamlink_version")
                )
                self.events.put({"type": "streamlink_update_check", "result": result})

        threading.Thread(target=worker, daemon=True).start()

    def _prepare_black_media(self):
        try:
            path = ensure_black_media(self.config)
            self.events.put({"type": "log", "line": f"黑屏素材就绪：{path}"})
        except ToolError as error:
            self.events.put({"type": "log", "line": f"黑屏素材生成失败：{error}"})

    def _build(self):
        style = ttk.Style(self)
        if "vista" in style.theme_names():
            style.theme_use("vista")
        outer = ttk.Frame(self, padding=10)
        outer.pack(fill="both", expand=True)
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(1, weight=1)
        outer.rowconfigure(3, weight=1)

        target = ttk.LabelFrame(outer, text="B 站推流", padding=8)
        target.grid(row=0, column=0, sticky="ew")
        target.columnconfigure(1, weight=1)
        self.server_var = tk.StringVar(value=self.config.bilibili.server_url)
        self.key_var = tk.StringVar(value=self.config.bilibili.stream_key)
        ttk.Label(target, text="服务器地址").grid(row=0, column=0, sticky="w")
        ttk.Entry(target, textvariable=self.server_var).grid(
            row=0, column=1, columnspan=3, sticky="ew", padx=8
        )
        ttk.Label(target, text="串流密钥").grid(
            row=1, column=0, sticky="w", pady=(6, 0)
        )
        self.key_entry = ttk.Entry(target, textvariable=self.key_var, show="*")
        self.key_entry.grid(row=1, column=1, sticky="ew", padx=8, pady=(6, 0))
        self.show_push = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            target,
            text="显示密钥",
            variable=self.show_push,
            command=self._toggle_push_visibility,
        ).grid(row=1, column=2, sticky="w", pady=(6, 0))
        ttk.Button(target, text="保存", command=self.save).grid(
            row=1, column=3, padx=(8, 0), pady=(6, 0)
        )
        ttk.Label(
            target,
            text="支持 RTMP / RTMPS / SRT；SRT 是 srt:// 低延迟推流，不是 rtmpsrt://。只建议 H.264 + AAC，开始后工具会校验编码。",
        ).grid(row=2, column=0, columnspan=4, sticky="w", pady=(6, 0))

        self.paned = ttk.PanedWindow(outer, orient="horizontal")
        self.paned.grid(row=1, column=0, sticky="nsew", pady=(10, 6))

        left = ttk.LabelFrame(self.paned, text="来源", padding=8)
        left.columnconfigure(0, weight=1)
        left.rowconfigure(0, weight=1)
        self.tree = ttk.Treeview(
            left,
            columns=("name", "platform", "stream", "url"),
            show="headings",
            selectmode="browse",
            height=12,
        )
        for column, title, width in (
            ("name", "名称", 150),
            ("platform", "平台", 80),
            ("stream", "流", 80),
            ("url", "链接", 320),
        ):
            self.tree.heading(column, text=title)
            self.tree.column(column, width=width, anchor="w")
        self.tree.grid(row=0, column=0, sticky="nsew")
        scrollbar = ttk.Scrollbar(left, orient="vertical", command=self.tree.yview)
        scrollbar.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=scrollbar.set)
        self.tree.bind("<<TreeviewSelect>>", self._on_select_source)
        self.tree.bind("<Double-1>", lambda _event: self._edit_source())
        source_buttons = ttk.Frame(left)
        source_buttons.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        ttk.Button(source_buttons, text="添加", command=self._add_source).pack(
            side="left"
        )
        ttk.Button(source_buttons, text="编辑", command=self._edit_source).pack(
            side="left", padx=6
        )
        ttk.Button(source_buttons, text="删除", command=self._delete_source).pack(
            side="left"
        )
        ttk.Button(source_buttons, text="保存来源", command=self._save_sources).pack(
            side="left", padx=6
        )
        source_files = ttk.Frame(left)
        source_files.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        ttk.Button(source_files, text="导入来源", command=self._import_sources).pack(
            side="left"
        )
        ttk.Button(source_files, text="导出来源", command=self._export_sources).pack(
            side="left", padx=6
        )
        ttk.Button(
            source_files, text="添加黑屏流", command=self._add_black_source
        ).pack(side="left")
        self.paned.add(left, weight=3)

        right = ttk.Frame(self.paned)
        right.columnconfigure(0, weight=1)
        right.rowconfigure(2, weight=1)
        detail = ttk.LabelFrame(right, text="当前选择", padding=8)
        detail.grid(row=0, column=0, sticky="ew")
        detail.columnconfigure(1, weight=1)
        self.detail_name = ttk.Label(detail, text="未选择")
        self.detail_name.grid(row=0, column=0, columnspan=2, sticky="w")
        self.detail_url = ttk.Label(detail, text="", foreground="#555")
        self.detail_url.grid(row=1, column=0, columnspan=2, sticky="w", pady=(2, 6))
        ttk.Label(detail, text="Cookie").grid(row=2, column=0, sticky="w")
        self.detail_cookie = ttk.Label(detail, text="自动")
        self.detail_cookie.grid(row=2, column=1, sticky="w")
        ttk.Label(detail, text="流").grid(row=3, column=0, sticky="w", pady=(6, 0))
        self.stream_var = tk.StringVar(value="best")
        self.stream_combo = ttk.Combobox(detail, textvariable=self.stream_var, width=28)
        self.stream_combo.grid(row=3, column=1, sticky="w", pady=(6, 0))
        controls = ttk.Frame(detail)
        controls.grid(row=4, column=0, columnspan=2, sticky="ew", pady=(10, 0))
        self.list_button = ttk.Button(
            controls, text="获取流列表", command=self._list_streams
        )
        self.list_button.pack(side="left")
        self.start_button = ttk.Button(
            controls, text="开始推流", command=self._start_selected
        )
        self.start_button.pack(side="left", padx=6)
        self.switch_button = ttk.Button(
            controls, text="切换到此源", command=self._switch_selected
        )
        self.switch_button.pack(side="left")
        self.stop_button = ttk.Button(controls, text="停止", command=self._stop_relay)
        self.stop_button.pack(side="left", padx=6)
        self.preview_enabled_var = tk.BooleanVar(value=self.config.preview.enabled)
        ttk.Checkbutton(
            controls,
            text="推流时打开预览",
            variable=self.preview_enabled_var,
            command=self.save,
        ).pack(side="left", padx=(12, 0))
        self.preview_button = ttk.Button(
            controls, text="本地预览", command=self._toggle_preview
        )
        self.preview_button.pack(side="left", padx=6)

        cookies = ttk.LabelFrame(right, text="Cookie 自动载入", padding=8)
        cookies.grid(row=1, column=0, sticky="ew", pady=(8, 6))
        cookies.columnconfigure(0, weight=1)
        self.cookie_status = ttk.Label(cookies, text="")
        self.cookie_status.grid(row=0, column=0, sticky="w")
        cookie_buttons = ttk.Frame(cookies)
        cookie_buttons.grid(row=1, column=0, sticky="ew", pady=(6, 0))
        ttk.Button(
            cookie_buttons, text="刷新", command=self.refresh_cookie_status
        ).pack(side="left")
        ttk.Button(cookie_buttons, text="打开目录", command=self._open_cookie_dir).pack(
            side="left", padx=6
        )
        ttk.Button(
            cookie_buttons, text="检测环境", command=self._detect_environment
        ).pack(side="left")
        self.update_streamlink_button = ttk.Button(
            cookie_buttons,
            text="更新 Streamlink",
            command=self._on_update_streamlink,
        )
        self.update_streamlink_button.pack(side="left", padx=(6, 0))
        ttk.Button(cookie_buttons, text="设置", command=self._open_settings).pack(
            side="left", padx=6
        )

        log_frame = ttk.LabelFrame(right, text="日志", padding=6)
        log_frame.grid(row=2, column=0, sticky="nsew")
        log_frame.columnconfigure(0, weight=1)
        log_frame.rowconfigure(0, weight=1)
        self.log_text = tk.Text(log_frame, height=14, wrap="none", state="disabled")
        self.log_text.grid(row=0, column=0, sticky="nsew")
        log_scroll = ttk.Scrollbar(
            log_frame, orient="vertical", command=self.log_text.yview
        )
        log_scroll.grid(row=0, column=1, sticky="ns")
        self.log_text.configure(yscrollcommand=log_scroll.set)
        selection = ttk.Frame(log_frame)
        selection.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        ttk.Button(selection, text="清空日志", command=self._clear_log).pack(
            side="left"
        )
        self.paned.add(right, weight=5)

        status_bar = ttk.Frame(outer)
        status_bar.grid(row=2, column=0, sticky="ew")
        status_bar.columnconfigure(0, weight=1)
        self.status_var = tk.StringVar(value="idle")
        ttk.Label(status_bar, textvariable=self.status_var).grid(
            row=0, column=0, sticky="w"
        )
        self.preview_status_var = tk.StringVar(value="预览: 关闭")
        ttk.Label(status_bar, textvariable=self.preview_status_var).grid(
            row=0, column=1, sticky="e", padx=12
        )
        self.codec_var = tk.StringVar(value="")
        ttk.Label(status_bar, textvariable=self.codec_var).grid(
            row=0, column=2, sticky="e"
        )

    def _toggle_push_visibility(self):
        self.key_entry.configure(show="" if self.show_push.get() else "*")

    def _apply_push_target(self) -> str:
        self.config.bilibili.server_url = self.server_var.get().strip()
        self.config.bilibili.stream_key = self.key_var.get().strip()
        self.config.bilibili.push_url = ""
        return self.config.bilibili.effective_url()

    def save(self):
        self._apply_push_target()
        self.config.preview.enabled = bool(self.preview_enabled_var.get())
        try:
            path = save_config(self.config, self.portable)
            self._append_log(f"配置已保存：{path}")
        except OSError as error:
            messagebox.showerror("保存失败", str(error), parent=self)

    def _log_path(self, day: str | None = None) -> Path:
        logs = config_path(self.portable).parent / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        return logs / f"relay-{day or time.strftime('%Y%m%d')}.log"

    def _close_log_file(self):
        if self._log_file is not None:
            _day, handle = self._log_file
            self._log_file = None
            try:
                handle.close()
            except OSError:
                pass

    def _write_log_lines(self, lines: list[str], now: time.struct_time):
        day = time.strftime("%Y%m%d", now)
        full_stamp = time.strftime("%Y-%m-%d %H:%M:%S", now)
        try:
            if self._log_file is None or self._log_file[0] != day:
                self._close_log_file()
                handle = self._log_path(day).open("a", encoding="utf-8")
                self._log_file = (day, handle)
            else:
                handle = self._log_file[1]
            handle.write("".join(f"{full_stamp} {line}\n" for line in lines))
            handle.flush()
        except OSError:
            self._close_log_file()

    def _append_logs(self, lines: list[str]):
        if not lines:
            return
        now = time.localtime()
        stamp = time.strftime("%H:%M:%S", now)
        self.log_text.configure(state="normal")
        self.log_text.insert("end", "".join(f"{stamp} {line}\n" for line in lines))
        total_lines = int(self.log_text.index("end-1c").split(".")[0])
        if total_lines > 3000:
            self.log_text.delete("1.0", f"{total_lines - 2700}.0")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")
        self._write_log_lines(lines, now)

    def _append_log(self, line: str):
        self._append_logs([line])

    def _clear_log(self):
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")

    def _refresh_sources(self, select_name: str = ""):
        self.source_rows = list(self.config.sources)
        self.tree.delete(*self.tree.get_children())
        for index, source in enumerate(self.source_rows):
            self.tree.insert(
                "",
                "end",
                iid=str(index),
                values=(
                    source.name,
                    PLATFORM_LABELS.get(source.platform, source.platform),
                    source.stream,
                    source.url,
                ),
            )
        target_name = select_name or self.config.last_source
        for index, source in enumerate(self.source_rows):
            if source.name == target_name:
                self.tree.selection_set(str(index))
                self.tree.focus(str(index))
                self._on_select_source()
                return
        if self.source_rows:
            self.tree.selection_set("0")
            self._on_select_source()

    def _selected_index(self) -> int | None:
        selection = self.tree.selection()
        if not selection:
            return None
        try:
            return int(selection[0])
        except ValueError:
            return None

    def _selected_source(self) -> Source | None:
        index = self._selected_index()
        if index is None or index < 0 or index >= len(self.source_rows):
            return None
        return self.source_rows[index]

    def _cookie_display_text(
        self, source: Source, scanned: dict | None = None
    ) -> str:
        if is_black_url(source.url):
            return "不需要（本地黑屏流）"
        info = self._resolve_cookie(source, scanned=scanned)
        return str(info) if info is not None else "未找到（将不使用 cookie）"

    def _on_select_source(self, _event=None, scanned: dict | None = None):
        source = self._selected_source()
        if source is None:
            self.detail_name.configure(text="未选择")
            self.detail_url.configure(text="")
            self.detail_cookie.configure(text="自动")
            return
        self.detail_name.configure(text=source.name)
        self.detail_url.configure(text=source.url)
        if is_black_url(source.url):
            self.stream_combo.configure(values=("1080p",))
            self.stream_var.set(source.stream or "1080p")
        else:
            self.stream_var.set(source.stream or "best")
        self.detail_cookie.configure(
            text=self._cookie_display_text(source, scanned=scanned)
        )

    def _resolve_cookie(
        self, source: Source, scanned: dict | None = None
    ) -> Path | None:
        if is_black_url(source.url):
            return None
        if source.cookie_file.strip():
            path = Path(source.cookie_file.strip())
            if path.exists():
                return path
        if scanned is not None:
            items = scanned.get(source.platform) or []
            return items[0].path if items else None
        info = best_cookie(self.config.cookie_dir(self.portable), source.platform)
        return info.path if info is not None else None

    def _validate_cookie(self, source: Source, cookie_path: Path | None):
        if cookie_path is None:
            if source.platform in ("youtube", "nicovideo"):
                self._append_log(
                    f"{source.name}: 未使用 cookie（公开流可以，会员流需要 cookie）"
                )
            return
        info = inspect_cookie_file(cookie_path)
        if info is None:
            self._append_log(f"{source.name}: cookie 文件无效：{cookie_path}")
            return
        issues = validate_cookie(info, source.platform)
        if issues:
            for issue in issues:
                self._append_log(f"{source.name}: cookie 警告：{issue}")

    def _apply_cookie_scan(
        self, directory: Path, found: dict, resync_source: bool = True
    ):
        parts = []
        for platform in ("youtube", "nicovideo"):
            items = found.get(platform) or []
            if items:
                parts.append(
                    f"{PLATFORM_LABELS[platform]}: {items[0].path.name} ({len(items)})"
                )
            else:
                parts.append(f"{PLATFORM_LABELS[platform]}: 无")
        self.cookie_status.configure(text=f"{directory}  |  " + "  |  ".join(parts))
        if resync_source:
            self._on_select_source(scanned=found)
        else:
            source = self._selected_source()
            if source is not None:
                self.detail_cookie.configure(
                    text=self._cookie_display_text(source, scanned=found)
                )

    def refresh_cookie_status(self, resync_source: bool = True):
        directory = self.config.cookie_dir(self.portable)
        found = scan_cookie_dir(directory)
        self._apply_cookie_scan(directory, found, resync_source=resync_source)

    def _tick_cookies(self):
        if not self._cookie_scan_in_flight:
            self._cookie_scan_in_flight = True
            directory = self.config.cookie_dir(self.portable)

            def worker():
                try:
                    found = scan_cookie_dir(directory)
                except OSError:
                    found = {"youtube": [], "nicovideo": []}
                self.events.put(
                    {"type": "cookie_scan", "directory": directory, "found": found}
                )

            threading.Thread(target=worker, daemon=True).start()
        self.after(8000, self._tick_cookies)

    def _open_cookie_dir(self):
        directory = self.config.cookie_dir(self.portable)
        directory.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            os.startfile(str(directory))

    def _open_settings(self):
        SettingsDialog(self)

    def _add_black_source(self):
        for existing in self.config.sources:
            if is_black_url(existing.url):
                self._refresh_sources(existing.name)
                self._append_log(f"已选中现有黑屏流：{existing.name}")
                return
        source = default_black_source()
        existing_names = {item.name for item in self.config.sources}
        name = source.name
        suffix = 2
        while name in existing_names:
            name = f"{source.name} ({suffix})"
            suffix += 1
        source.name = name
        self.config.sources.append(source)
        self.config.last_source = source.name
        self.save()
        self._refresh_sources(source.name)
        self._append_log(f"已添加黑屏流：{source.name}（{source.url}）")

    def _add_source(self):
        directory = self.config.cookie_dir(self.portable)
        directory.mkdir(parents=True, exist_ok=True)
        dialog = SourceDialog(self, Source(), directory)
        if dialog.result is not None:
            self.config.sources.append(dialog.result)
            self.config.last_source = dialog.result.name
            self.save()
            self._refresh_sources(dialog.result.name)

    def _edit_source(self):
        index = self._selected_index()
        if index is None:
            return
        source = self.config.sources[index]
        dialog = SourceDialog(self, source, self.config.cookie_dir(self.portable))
        if dialog.result is not None:
            self.config.sources[index] = dialog.result
            self.config.last_source = dialog.result.name
            self.save()
            self._refresh_sources(dialog.result.name)

    def _delete_source(self):
        index = self._selected_index()
        if index is None:
            return
        source = self.config.sources[index]
        if not messagebox.askyesno("删除", f"删除来源 {source.name}？", parent=self):
            return
        del self.config.sources[index]
        self.save()
        self._refresh_sources()

    def _save_sources(self):
        self.save()
        path = config_path(self.portable)
        messagebox.showinfo(
            "来源已保存",
            f"已保存 {len(self.config.sources)} 个来源。\n{path}",
            parent=self,
        )

    def _export_sources(self):
        if not self.config.sources:
            messagebox.showinfo("导出来源", "当前没有来源。", parent=self)
            return
        path = filedialog.asksaveasfilename(
            parent=self,
            title="导出来源",
            defaultextension=".json",
            initialfile="sources.json",
            initialdir=str(config_path(self.portable).parent),
            filetypes=[("JSON", "*.json"), ("所有文件", "*.*")],
        )
        if not path:
            return
        payload = {"sources": [asdict(source) for source in self.config.sources]}
        try:
            Path(path).write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except OSError as error:
            messagebox.showerror("导出来源", str(error), parent=self)
            return
        self._append_log(f"已导出来源：{path}")

    def _import_sources(self):
        path = filedialog.askopenfilename(
            parent=self,
            title="导入来源",
            initialdir=str(config_path(self.portable).parent),
            filetypes=[("JSON", "*.json"), ("所有文件", "*.*")],
        )
        if not path:
            return
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as error:
            messagebox.showerror("导入来源", f"读取失败：{error}", parent=self)
            return
        items = data.get("sources") if isinstance(data, dict) else data
        if not isinstance(items, list):
            messagebox.showerror(
                "导入来源", "文件格式不正确，需要来源数组或 sources 字段。", parent=self
            )
            return
        existing = {source.name for source in self.config.sources}
        imported = 0
        for item in items:
            if not isinstance(item, dict):
                continue
            source = Source.from_dict(item)
            if not source.name or not source.url:
                continue
            name = source.name
            suffix = 2
            while name in existing:
                name = f"{source.name} ({suffix})"
                suffix += 1
            source.name = name
            existing.add(name)
            self.config.sources.append(source)
            imported += 1
        if imported:
            self.config.last_source = self.config.sources[-1].name
            self.save()
            self._refresh_sources(self.config.last_source)
        messagebox.showinfo("导入来源", f"导入 {imported} 个来源。", parent=self)

    def _list_streams(self):
        if self._listing_streams:
            return
        source = self._selected_source()
        if source is None:
            return
        if is_black_url(source.url):
            self.stream_combo.configure(values=("1080p",))
            self.stream_var.set("1080p")
            self._append_log(f"{source.name}: 1080p（本地黑屏流，无需远程获取）")
            return
        cookie_path = self._resolve_cookie(source)
        self._listing_streams = True
        self._refresh_running_state()
        self._append_log(f"获取 {source.name} 的流列表...")

        def worker():
            try:
                streams = list_streams(
                    self.config, source.url, cookie_path, source.proxy
                )
                self.events.put(
                    {"type": "streams", "streams": streams, "source": source.name}
                )
            except ToolError as error:
                self.events.put({"type": "streams_error", "message": str(error)})

        threading.Thread(target=worker, daemon=True).start()

    def _start_relay_for(self, source: Source):
        if self.controller is not None and self.controller.is_running():
            self._append_log("已有推流在运行，请先停止或使用切换。")
            return False
        self._stop_black_filler()
        self._stop_preview()
        push_url = self._apply_push_target()
        if not push_url:
            messagebox.showerror(
                "无法开始", "请先填写 B 站服务器地址和串流密钥。", parent=self
            )
            return False
        if self.server_var.get().strip().lower().startswith("rtmpsrt://"):
            self._append_log(
                f"推流协议: rtmpsrt:// 节点已按 {urlparse(push_url).scheme}:// 处理"
            )
        if (
            push_url.lower().startswith("srt://")
            and "streamname=" in push_url
            and "streamid=" not in push_url
        ):
            if not messagebox.askyesno(
                "推流协议不匹配",
                "当前服务器是 srt://，但推流密钥是 RTMP 的 streamname/key 参数，"
                "SRT 不接受这些参数。\n\n"
                "是否自动把服务器地址改成 rtmp://... 继续推流？\n"
                "如果要真正使用 SRT，请取消，并从 B 站复制完整的 "
                "srt://host:port?...streamid=... 地址。",
                parent=self,
            ):
                return False
            server_text = self.server_var.get().strip()
            if server_text.lower().startswith("srt://"):
                self.server_var.set("rtmp://" + server_text[len("srt://") :])
            elif server_text.lower().startswith("rtmpsrt://"):
                self.server_var.set("rtmp://" + server_text[len("rtmpsrt://") :])
            push_url = self._apply_push_target()
        problem = validate_push_url(push_url)
        if problem:
            messagebox.showerror("无法开始", problem, parent=self)
            return False
        source.stream = self.stream_var.get().strip() or source.stream or "best"
        cookie_path = self._resolve_cookie(source)
        self._validate_cookie(source, cookie_path)
        self.save()
        self.session_id += 1
        controller = RelayController(
            self.config, source, cookie_path, self.events, self.session_id
        )
        if not controller.start():
            return False
        self.controller = controller
        self.active_source = source
        self.relay_preview_url = None
        self.relay_ready = False
        self.preview_wanted = bool(self.preview_enabled_var.get())
        self.preview_pending_for_relay = source if self.preview_wanted else None
        if self.preview_wanted:
            self.preview_status_var.set("预览: 等待推流就绪")
        self.config.last_source = source.name
        self._append_log(f"开始推流：{source.name} -> B 站")
        self._refresh_running_state()
        return True

    def _start_preview_for(self, source: Source):
        if self.controller is not None and self.controller.is_running():
            self.preview_wanted = True
            if self.relay_preview_url:
                self._open_relay_preview(
                    self.relay_preview_url, self.active_source or source
                )
            else:
                self.preview_pending_for_relay = source
                self.preview_status_var.set("预览: 等待推流就绪")
            return
        self._stop_preview()
        source.stream = self.stream_var.get().strip() or source.stream or "best"
        cookie_path = self._resolve_cookie(source)
        self.preview_session_id += 1
        controller = PreviewController(
            self.config, source, cookie_path, self.events, self.preview_session_id
        )
        if controller.start():
            self.preview_controller = controller
            self.preview_wanted = True
            self._active_preview_url = None
            self.preview_status_var.set(f"预览: {source.name} 启动中")
            self.preview_button.configure(text="关闭预览")
            self._refresh_update_button()
        else:
            self.preview_controller = None
            self.preview_wanted = False

    def _open_relay_preview(self, url: str, source: Source):
        if not url:
            return
        self._stop_preview(clear_wanted=False)
        self.preview_session_id += 1
        controller = PlayerController(
            self.config, source, url, self.events, self.preview_session_id
        )
        if controller.start():
            self.preview_controller = controller
            self.preview_wanted = True
            self._active_preview_url = url
            self.preview_status_var.set(f"预览: {source.name}（共享推流）")
            self.preview_button.configure(text="关闭预览")
        else:
            self.preview_controller = None
            self.preview_wanted = False
            self._active_preview_url = None

    def _stop_preview(self, clear_wanted: bool = True):
        if self.preview_controller is not None:
            self.preview_controller.stop()
            self.preview_controller = None
        self.preview_session_id += 1
        self.preview_pending_for_relay = None
        self.preview_status_var.set("预览: 关闭")
        self.preview_button.configure(text="本地预览")
        self._active_preview_url = None
        if clear_wanted:
            self.preview_wanted = False
        self._refresh_update_button()

    def _start_black_filler(self):
        if not self.config.relay.black_placeholder:
            return
        if validate_push_url(self.config.bilibili.effective_url().strip()) is not None:
            return
        self._stop_black_filler()
        self.black_session_id += 1
        controller = BlackFillerController(
            self.config, self.events, self.black_session_id
        )
        if controller.start():
            self.black_filler = controller
            self._append_log("切换中：开始向 B 站推黑屏占位")
        else:
            self.black_filler = None

    def _stop_black_filler(self):
        if self.black_filler is not None:
            self.black_filler.stop()
            self.black_filler = None

    def _start_black_preview(self, source: Source):
        if self.relay_ready:
            return
        self._stop_preview(clear_wanted=False)
        self.preview_wanted = True
        self.preview_pending_for_relay = source
        self.preview_status_var.set("预览: 准备黑屏")
        token = self.preview_session_id

        # ensure_black_media may have to render the file (up to ~2 minutes, or
        # wait for the startup render holding its lock); keep the UI responsive.
        def worker():
            try:
                media = ensure_black_media(self.config)
                self.events.put(
                    {"type": "switch_black_media", "token": token, "path": str(media)}
                )
            except ToolError as error:
                self.events.put(
                    {"type": "switch_black_media", "token": token, "error": str(error)}
                )

        threading.Thread(target=worker, daemon=True).start()

    def _open_black_preview(self, event: dict):
        source = self.preview_pending_for_relay
        if (
            event.get("token") != self.preview_session_id
            or self.relay_ready
            or source is None
        ):
            return
        if event.get("error"):
            self._append_log(f"[preview] 黑屏占位生成失败：{event['error']}")
            self.preview_status_var.set("预览: 等待推流就绪")
            return
        self.preview_session_id += 1
        controller = PlayerController(
            self.config, source, event["path"], self.events, self.preview_session_id
        )
        if controller.start():
            self.preview_controller = controller
            self._active_preview_url = None
            self.preview_status_var.set("预览: 切换黑屏")
            self.preview_button.configure(text="关闭预览")
        else:
            self.preview_controller = None
            self.preview_wanted = False

    def _toggle_preview(self):
        if self.preview_controller is not None and self.preview_controller.is_running():
            self._stop_preview()
            return
        source = self.active_source or self._selected_source()
        if source is None:
            messagebox.showinfo("本地预览", "请先选择一个来源。", parent=self)
            return
        self._start_preview_for(source)

    def _start_selected(self):
        source = self._selected_source()
        if source is None:
            messagebox.showinfo("开始推流", "请先选择一个来源。", parent=self)
            return
        self._start_relay_for(source)

    def _stop_relay(self):
        self._stop_black_filler()
        self._stop_preview()
        if self.controller is not None:
            self._append_log("正在停止推流...")
            self.controller.stop()
            self._refresh_running_state()

    def _switch_selected(self):
        source = self._selected_source()
        if source is None:
            messagebox.showinfo("切换", "请先选择一个来源。", parent=self)
            return
        if self.controller is None or not self.controller.is_running():
            self._start_relay_for(source)
            return
        if not messagebox.askyesno(
            "切换来源",
            "无转码切换需要重启 B 站 RTMP 连接，直播会有短暂中断。继续？",
            parent=self,
        ):
            return
        target_is_black = is_black_url(source.url)
        self.switch_black_preview = (
            self.preview_wanted
            and self.config.preview.black_on_switch
            and not target_is_black
        )
        self.switch_black_placeholder = (
            self.config.relay.black_placeholder and not target_is_black
        )
        self.pending_switch = source
        self._append_log(f"准备切换到 {source.name}，等待当前推流退出...")
        self._stop_preview()
        self.controller.stop()

    def _on_update_streamlink(self):
        if self._updating_streamlink:
            return
        relay_running = self.controller is not None and self.controller.is_running()
        preview_running = (
            self.preview_controller is not None and self.preview_controller.is_running()
        )
        if relay_running or preview_running:
            messagebox.showinfo(
                "更新 Streamlink",
                "请先停止当前推流和本地预览后再更新 Streamlink。",
                parent=self,
            )
            return
        self._updating_streamlink = True
        self.update_streamlink_button.configure(text="准备更新...", state="disabled")

        def worker():
            plan = plan_streamlink_update(self.config)
            self.events.put({"type": "streamlink_update_plan", "plan": plan})

        threading.Thread(target=worker, daemon=True).start()

    def _confirm_streamlink_update(self, plan: StreamlinkUpdatePlan):
        version_lines: list[str] = []
        if self._streamlink_version:
            version_lines.append(f"当前版本：{self._streamlink_version}")
        if self._latest_streamlink_version:
            version_lines.append(f"最新版本：{self._latest_streamlink_version}")
        if (
            self._streamlink_version
            and self._latest_streamlink_version
            and not self._streamlink_has_update
        ):
            version_lines.append("当前已是最新版本，仍可重新执行升级检查。")
        details = "\n".join(version_lines)
        body = f"{details}\n\n{plan.summary}" if details else plan.summary
        if plan.command is None:
            self._updating_streamlink = False
            self._refresh_update_button()
            if messagebox.askyesno(
                "更新 Streamlink",
                body + "\n\n是否现在打开官方下载页面？",
                parent=self,
            ):
                webbrowser.open(plan.releases_url)
            return
        command_text = " ".join(plan.command)
        if not messagebox.askyesno(
            "更新 Streamlink",
            f"{body}\n\n将执行命令：\n{command_text}\n\n确认继续？",
            parent=self,
        ):
            self._updating_streamlink = False
            self._refresh_update_button()
            return
        self.update_streamlink_button.configure(text="更新中...", state="disabled")
        self._append_log(f"[update] 开始更新 Streamlink: {command_text}")

        def worker():
            ok, message = run_streamlink_update(
                plan,
                on_line=lambda line: self.events.put(
                    {"type": "log", "line": f"[update] {line}"}
                ),
            )
            self.events.put(
                {"type": "streamlink_update_done", "ok": ok, "message": message}
            )

        threading.Thread(target=worker, daemon=True).start()

    def _refresh_update_button(self):
        if self._updating_streamlink:
            self.update_streamlink_button.configure(text="更新中...", state="disabled")
            return
        relay_running = self.controller is not None and self.controller.is_running()
        preview_running = (
            self.preview_controller is not None and self.preview_controller.is_running()
        )
        label = (
            f"更新 Streamlink ({self._latest_streamlink_version})"
            if self._streamlink_has_update and self._latest_streamlink_version
            else "更新 Streamlink"
        )
        self.update_streamlink_button.configure(
            text=label,
            state="disabled" if (relay_running or preview_running) else "normal",
        )

    def _refresh_running_state(self):
        running = self.controller is not None and self.controller.is_running()
        self.start_button.configure(state="disabled" if running else "normal")
        self.list_button.configure(
            state="disabled" if (running or self._listing_streams) else "normal"
        )
        self.stop_button.configure(state="normal" if running else "disabled")
        self._refresh_update_button()
        if running and self.active_source is not None:
            self.status_var.set(f"running · {self.active_source.name}")
        elif self.status_var.get().startswith("running"):
            self.status_var.set("idle")

    def _event_is_current(self, event: dict) -> bool:
        kind = event.get("type", "")
        session = event.get("session")
        if session is None:
            return True
        if kind.startswith("preview_"):
            return session == self.preview_session_id
        if kind.startswith("black_"):
            return session == self.black_session_id
        return session == self.session_id

    def _drain_events(self):
        processed = 0
        pending_logs: list[str] = []
        hit_limit = False
        try:
            while processed < 200:
                event = self.events.get_nowait()
                processed += 1
                if not self._event_is_current(event):
                    continue
                kind = event.get("type", "")
                if kind == "log":
                    pending_logs.append(event.get("line", ""))
                    continue
                if kind == "preview_log":
                    pending_logs.append(f"[preview] {event.get('line', '')}")
                    continue
                if kind == "black_log":
                    pending_logs.append(event.get("line", ""))
                    continue
                if pending_logs:
                    self._append_logs(pending_logs)
                    pending_logs = []
                self._handle_event(event)
            hit_limit = not self.events.empty()
        except queue.Empty:
            pass
        if pending_logs:
            self._append_logs(pending_logs)
        self.after(10 if hit_limit else 100, self._drain_events)

    def _handle_event(self, event: dict):
        if not self._event_is_current(event):
            return
        kind = event.get("type", "")
        if kind == "log":
            self._append_log(event.get("line", ""))
        elif kind == "cookie_scan":
            self._cookie_scan_in_flight = False
            self._apply_cookie_scan(
                event["directory"], event["found"], resync_source=False
            )
        elif kind == "status":
            text = event.get("text", "")
            if text == "idle":
                self.status_var.set("idle")
            elif text == "error":
                self.status_var.set("error")
            else:
                name = self.active_source.name if self.active_source else ""
                self.status_var.set(f"{text} · {name}" if name else text)
        elif kind == "codec":
            video = event.get("video") or "?"
            audio = event.get("audio") or "?"
            ok = event.get("ok")
            self.codec_var.set(
                f"video={video} audio={audio} {'OK' if ok else '不兼容'}"
            )
            if ok:
                self._append_log(f"编码检查通过：video={video}, audio={audio}")
                self.relay_ready = True
                self._stop_black_filler()
                if (
                    (self.preview_wanted or self.preview_pending_for_relay is not None)
                    and self.relay_preview_url
                    and self._active_preview_url != self.relay_preview_url
                    and self.active_source is not None
                ):
                    self._open_relay_preview(self.relay_preview_url, self.active_source)
                    self.preview_pending_for_relay = None
            else:
                self._append_log(f"编码检查失败：video={video}, audio={audio}")
        elif kind == "error":
            self._append_log(f"[error] {event.get('message', '')}")
        elif kind == "switch_black_media":
            self._open_black_preview(event)
        elif kind == "black_log":
            self._append_log(event.get("line", ""))
        elif kind == "black_error":
            self._append_log(f"[black error] {event.get('message', '')}")
        elif kind == "black_finished":
            self.black_filler = None
        elif kind == "env":
            info = event.get("info") or {}
            if info.get("streamlink"):
                version = info.get("streamlink_version")
                self._streamlink_version = version
                ver_text = f" (v{version})" if version else ""
                self._append_log(
                    f"环境检测: Streamlink = {info['streamlink']}{ver_text}"
                )
            else:
                self._streamlink_version = None
                self._append_log(
                    f"环境检测: {info.get('streamlink_error', '未找到 Streamlink')}"
                )
            if info.get("ffmpeg"):
                self._append_log(f"环境检测: ffmpeg = {info['ffmpeg']}")
            else:
                self._append_log(
                    f"环境检测: {info.get('ffmpeg_error', '未找到 ffmpeg')}"
                )
            if info.get("player"):
                self._append_log(f"环境检测: 播放器 = {info['player']}")
            else:
                self._append_log(
                    f"环境检测: {info.get('player_error', '未找到播放器')}"
                )
        elif kind == "streamlink_update_check":
            self._checking_streamlink_update = False
            result = event.get("result") or {}
            current = result.get("current") or self._streamlink_version
            latest = result.get("latest")
            error = result.get("error")
            if current:
                self._streamlink_version = current
            if latest:
                self._latest_streamlink_version = latest
            self._streamlink_has_update = bool(result.get("has_update"))
            if error:
                self._append_log(f"Streamlink 更新检查跳过：{error}")
            elif self._streamlink_has_update and current and latest:
                self._append_log(
                    f"Streamlink 发现新版本：{current} → {latest}（可点击“更新 Streamlink”升级）"
                )
            elif latest and current:
                self._append_log(f"Streamlink 版本检查：{current}（已是最新）")
            elif latest:
                self._append_log(
                    f"Streamlink 最新版本：{latest}（本地未检测到，可点击“更新 Streamlink”安装）"
                )
            self._refresh_update_button()
        elif kind == "streamlink_update_plan":
            plan = event.get("plan")
            if isinstance(plan, StreamlinkUpdatePlan):
                self._confirm_streamlink_update(plan)
            else:
                self._updating_streamlink = False
                self._refresh_update_button()
        elif kind == "streamlink_update_done":
            self._updating_streamlink = False
            ok = bool(event.get("ok"))
            message = event.get("message") or ""
            if ok:
                self._streamlink_has_update = False
                self._append_log(f"[update] {message}")
                self._refresh_running_state()
                self._detect_environment()
                messagebox.showinfo("更新 Streamlink", message, parent=self)
            else:
                self._append_log(f"[update error] {message}")
                self._refresh_running_state()
                messagebox.showerror("更新 Streamlink", message, parent=self)
        elif kind == "relay_url":
            url = event.get("url")
            self.relay_preview_url = url
            if not url:
                self.preview_pending_for_relay = None
                self.preview_wanted = False
                self.preview_status_var.set("预览: 不可用")
        elif kind == "preview_log":
            self._append_log(f"[preview] {event.get('line', '')}")
        elif kind == "preview_status":
            text = event.get("text", "")
            if self.preview_controller is not None:
                name = self.preview_controller.source.name
                self.preview_status_var.set(f"预览: {name} {text}")
            else:
                self.preview_status_var.set(f"预览: {text}")
        elif kind == "preview_error":
            self._append_log(f"[preview error] {event.get('message', '')}")
        elif kind == "preview_finished":
            self.preview_controller = None
            self.preview_wanted = False
            self.preview_status_var.set("预览: 关闭")
            self.preview_button.configure(text="本地预览")
            self._refresh_update_button()
        elif kind == "streams":
            self._listing_streams = False
            self._refresh_running_state()
            streams = event.get("streams") or []
            if streams:
                self.stream_combo.configure(values=streams)
                self.stream_var.set("best" if "best" in streams else streams[0])
                self._append_log(f"{event.get('source')}: {', '.join(streams)}")
            else:
                self._append_log(f"{event.get('source')}: 没有可用流")
        elif kind == "streams_error":
            self._listing_streams = False
            self._refresh_running_state()
            self._append_log(f"[error] {event.get('message', '')}")
        elif kind == "finished":
            self.controller = None
            self.active_source = None
            self.relay_preview_url = None
            self.relay_ready = False
            if self.pending_switch is not None:
                source = self.pending_switch
                self.pending_switch = None
                self._append_log(f"当前推流已停止，开始切换到 {source.name}")
                if self._start_relay_for(source):
                    if self.switch_black_placeholder:
                        self._start_black_filler()
                    if self.switch_black_preview:
                        self._start_black_preview(source)
                self.switch_black_placeholder = False
                self.switch_black_preview = False
            else:
                self._stop_black_filler()
                self._stop_preview()
                self._refresh_running_state()

    def _on_close(self):
        if self.controller is not None and self.controller.is_running():
            if not messagebox.askyesno(
                "退出", "推流仍在进行，退出会停止推流。继续？", parent=self
            ):
                return
        active_controllers = [
            (self.controller, 5.0),
            (self.preview_controller, 3.0),
            (self.black_filler, 3.0),
        ]
        for controller, _timeout in active_controllers:
            if controller is not None:
                controller.stop()
        for controller, timeout in active_controllers:
            if controller is not None:
                controller.join(timeout)
        self.controller = None
        self.preview_controller = None
        self.black_filler = None
        self._apply_push_target()
        try:
            save_config(self.config, self.portable)
        except OSError:
            pass
        self._close_log_file()
        self.destroy()


def main():
    parser = argparse.ArgumentParser(description="Bili Relay")
    parser.add_argument(
        "--portable", action="store_true", help="使用项目目录下的 config.json"
    )
    args = parser.parse_args()
    app = RelayApp(args.portable)
    app.mainloop()
