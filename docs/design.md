# Bili Relay 设计说明

## 1. 目标与非目标

目标：

- 从 YouTube / Niconico 拉取直播，**不重新编码**，转推到 B 站直播 RTMP。
- 支持多个来源配置和切换。
- 桌面 GUI，操作路径尽量短。
- 自动发现并载入 Netscape 格式的 cookie 文件。
- 对上游编码做守卫：B 站不接受 VP9/AV1，发现不符合要求立即停止。

非目标：

- 不做转码。需要转码时请用 OBS 或独立 ffmpeg 转码管线。
- 不做多路同时推流到同一个 B 站房间。
- 不做“观众无感”的跨源无缝切换。
- 不内置浏览器 cookie 导出；只负责读取已经导出的 Netscape 文件。

## 2. 链路

```text
+-------------+      stdout(TS)      +----------------------+      RTMP/FLV      +--------+
| Streamlink  | -------------------> | ffmpeg -c copy       | -----------------> | B 站   |
|  (拉流)     |      stderr(log)     | (remux，不解码)      |      stderr(log)   | 直播   |
+-------------+                      +----------------------+                    +--------+
       ^                                      ^
       | --http-cookies-file                  | 输入流编码探测
       |                                      |
  cookie 目录 / 单源指定                 h264 + aac 守卫
```

Streamlink 负责插件解析、cookie、HLS/DASH 拉取、Niconico websocket permit；它的 `-O/--stdout` 输出 MPEG-TS 到管道（`--ringbuffer-size 32M`）。ffmpeg 默认以 `-re` 匀速从 `pipe:0` 读取并 `-c copy` 转封装推到 B 站，确保 `hls_live_edge` 预取的分片真正留在环形缓冲中吸收上游抖动，避免突发吞完缓冲后长时间无数据导致卡顿或 RTMP 空闲断流。

B 站输出协议：

- `rtmp://` / `rtmps://`：`-c copy -f flv -flvflags no_duration_filesize`
- `srt://`：`-c copy -f mpegts`（SRT 承载 MPEG-TS，低延迟）

`rtmpsrt://` 不是 FFmpeg 原生 scheme。`canonical_push_url()` 做兼容映射：带端口或 `streamid=` 时转成 `srt://`，否则转成 `rtmp://`。GUI 的服务器地址/串流密钥两段式拼接对两种协议都适用。

OBS 的自定义 RTMP 输出使用 librtmp，遇到未知 scheme 时可能按 RTMP 继续解析，因此看起来支持 `rtmpsrt://`；本工具在交给 ffmpeg 前显式做同样的映射。OBS 安装目录中也没有 `rtmpsrt` 字符串，说明它不是 OBS 的独立协议实现。

选择管道而不是让 ffmpeg 直接读 m3u8 的原因：

- Niconico 的 HLS 需要 Streamlink 的 websocket 会话和动态 cookie，直接给 ffmpeg 一个 m3u8 URL 不一定能播。
- 统一由 Streamlink 处理鉴权、cookie、分片线程、直播边缘。
- ffmpeg 只负责 remux 和 RTMP 输出，职责清晰。

## 3. 编码策略

### 3.1 B 站 RTMP 推流

B 站直播 RTMP 实际接受：

- 视频：H.264 / AVC
- 音频：AAC

VP9、AV1 不接受；HEVC 不要作为默认依赖。因此无转码路线的唯一稳定组合是 H.264 + AAC。

### 3.2 上游选择

Streamlink 的 YouTube 插件：

- adaptive 流只映射 H.264 itag（137/299/264/308/266/315/138/302/135/133/160）。
- 直播通常走 HLS，HLS 变体一般是 H.264/AAC。
- 默认 `best` 实测为 H.264 Main + AAC LC。

Niconico：

- nicolive 插件从 websocket 拿 HLS 地址，编码为 H.264/AAC。

即使上游工具当前表现正确，也不能假设永远如此。因此运行时必须校验：

```text
ffmpeg stderr:
  Stream #0:1[0x100]: Video: h264 (Main), yuv420p, 1920x1080, 30 fps
  Stream #0:0[0x101]: Audio: aac (LC), 44100 Hz, stereo
```

`relay.py` 只解析 `Input #0` 段、忽略带 `->` 的输出映射行，取第一个 Video/Audio 编码。校验规则：

```text
video in allowed_video  and  audio in allowed_audio
默认 allowed_video = ["h264"]
默认 allowed_audio = ["aac"]
```

不符合就设置 fatal，停止两个进程，并提示“本工具不做转码”。这样不会出现把 VP9 推给 B 站、平台侧黑屏或直接拒绝的情况。

### 3.3 如果上游只有 VP9/AV1

可选方案：

1. 换源/换清晰度，优先选 H.264 的 rendition。
2. 用 yt-dlp 的格式筛选：
   ```text
   -f "bv*[vcodec^=avc1]+ba[acodec^=mp4a]"
   ```
3. 接受转码（本项目不实现）。

## 4. 多流切换

### 4.1 采用方案：停旧起新

一次只有一个 active relay。切换流程：

```text
用户选择新来源
  -> 确认“会有短暂中断”
  -> stop 当前 streamlink/ffmpeg
  -> 等待进程退出
  -> 用同一 B 站服务器地址 + 串流密钥启动新来源
```

优点：

- 实现简单，不引入媒体服务器。
- 每个来源独立解析/cookie，互不影响。
- 仍然完全不转码。

代价：

- B 站 RTMP 需要重连，观众端有几秒中断。
- B 站可能把重连视为一次新的推流会话，取决于平台策略。

### 4.2 为什么不能无缝

无转码切换要求前后两个流的编码参数完全一致，至少包括：

- 分辨率、帧率、像素格式
- H.264 profile/level、SPS/PPS
- 时间基、关键帧间隔
- 音频采样率、声道、AAC profile

不同 YouTube/Niconico 来源几乎不可能同时满足。即使参数一致，也需要在关键帧处拼接，仍可能出现时间戳跳变和花屏。

要无缝只能：

- 转码到统一参数（OBS x264/NVENC 或 ffmpeg 转码）。
- 使用支持多输入切换并统一编码的媒体服务器。
- 让所有来源本身就是同一套编码参数（不现实）。

## 5. Cookie 模型

### 5.1 格式

使用 Netscape HTTP Cookie File：

```text
domain  subdomains  path  secure  expires  name  value
```

Streamlink CLI 原生支持 `--http-cookies-file PATH`，会按 domain/path/secure 精确发送，比把所有 cookie 塞进一个字符串更安全。

### 5.2 自动匹配

`cookies.py`：

- 扫描 cookie 目录下 `*.txt`、`*.cookie`、`*.cookies` 和无后缀文件。
- 解析 7 列，收集 domains 和 names。
- YouTube：域名包含 youtube.com/youtu.be/googlevideo.com，且存在 `SID` / `__Secure-3PSID` / `LOGIN_INFO`。
- Niconico：域名包含 nicovideo.jp，且存在 `user_session`。
- 同平台取 mtime 最新的文件。
- 单源手动指定的 cookie 文件优先。

### 5.3 使用边界

- YouTube 会员直播：需要会员账号导出的 cookie。由于 Streamlink YouTube 插件调用 InnerTube 时未附带登录 `SAPISIDHASH` 鉴权头，遇到 `UNPLAYABLE / members-only` 限制时，工具会自动回退调用本机 `yt-dlp`（配合 `node`/`deno`/`bun` JS 运行时）解析出 H.264/AAC 的 HLS `m3u8` 地址，再交由 Streamlink 拉流推给 ffmpeg。
- YouTube 会员 VOD/回放：Streamlink YouTube 插件不支持，表现为 `UNPLAYABLE` 或空流。需要 yt-dlp 等工具。
- Niconico 会员直播/timeshift：nicolive 插件支持，cookie 中 `user_session` 是关键。
- 浏览器导出的 cookie 可能绑定 UA/地区；必要时配合代理使用。

## 5.4 运行环境检测

`detect_environment()` 在 GUI 启动时后台执行，也可由“检测环境”按钮触发。Streamlink 解析顺序：

1. `paths.streamlink` 显式覆盖
2. PATH 中的 `streamlink`
3. `paths.python` 显式覆盖（要求已安装 streamlink）
4. 当前 `sys.executable`
5. `py -3`
6. PATH 中的 `python` / `python3`
7. OBS 插件自带 Python

ffmpeg 走 `paths.ffmpeg` → PATH；播放器走优先级探测。检测结果直接写入日志，设置里的路径字段只是覆盖，不是必填项。

环境检测同时读取本地 `streamlink --version` 并在后台查询 PyPI 最新版本，发现更新时在日志提示并在「更新 Streamlink」按钮上标出目标版本。点击按钮后经用户确认执行更新：优先在当前可写 Python 环境运行 `pip install --upgrade streamlink`；若当前是无 `pip` 的 OBS 插件自带运行时，则在系统 Python 中安装/升级最新版（不修改 OBS 插件目录），完成后清理检测缓存并自动优先使用新版；无 `pip` 环境时回退到 `winget` 或打开官方发布页。

## 6. 进程与线程模型

`RelayController`：

```text
start()
  -> supervisor thread
       -> loop:
            _run_once()
              spawn streamlink (stdout PIPE, stderr PIPE)
              spawn ffmpeg (stdin = streamlink.stdout, stderr PIPE)
              reader threads: stderr -> sanitize -> event queue
              monitor: wait ffmpeg; if streamlink dies, wait/kill ffmpeg
              terminate both
            if fatal: break
            if stop: break
            if retry: backoff and loop
            else: break
       -> emit finished
stop()
  -> set stop event
  -> taskkill /T /F both PIDs (Windows) or terminate (POSIX)
```

事件通过 `queue.Queue` 回到 Tk 主线程，GUI 用 `after(100)` 轮询。所有 Tk 控件更新都在主线程。

关键点：

- `CREATE_NO_WINDOW` 避免 ffmpeg/streamlink 弹黑框。
- 进程树终止用 `taskkill /F /T`，避免子进程残留。
- 日志在入队前脱敏：替换完整推流 URL，正则替换 `key|streamname|token|sign|sig|expires` 参数。
- 编码校验在 ffmpeg stderr 读取线程里完成，失败时设置 fatal 并 stop，supervisor 不再重试。

### 6.1 本地预览

预览优先**复用推流的上游**。RelayController 在拉流时启动本地 HTTP 服务，并把同一份 TS 同时写给 ffmpeg 和播放器：

```text
Streamlink（唯一一路）──TS──> RelayController pump ──> ffmpeg ──> B 站
                                        │
                                        └──> PreviewHttpServer
                                                  │
                                  PotPlayer / VLC / MPC / ffplay
```

- 推流时勾选/点击预览不会再开第二条 Streamlink 连接，避免 Niconico 同账号/IP 多会话导致 HLS key 403，也避免带宽翻倍。
- 关闭播放器只停止播放器，不影响推流。
- 预览解码/渲染失败不影响推流。
- 单独预览、没有推流时，PreviewController 才会自己拉一路 Streamlink，并通过本地 HTTP 服务给播放器。

为什么不用 `streamlink | ffplay -`：PotPlayer/VLC/MPC 不能可靠地从 stdin 读实时 TS。改为 Streamlink 输出到 Python 内存，再通过本地 HTTP 以 `video/mp2t` 流式提供给播放器；VLC/PotPlayer/MPC 都能直接打开 HTTP URL，且多个播放器可以同时连接。

为什么把 TS 写两份而不是 ffmpeg tee：预览播放器关闭时不会破坏 ffmpeg 的输入管道；预览服务的队列满时只丢弃该播放器，不影响推流。

播放器选择优先级：

1. `preview.auto_detect_player = true`（默认）：
   1. 探测 PotPlayer64（PotPlayerMini64.exe 常见路径）
   2. 探测 PotPlayer32（PotPlayerMini.exe）
   3. 探测 VLC
   4. 探测 MPC-BE
   5. 探测 MPC-HC（含 K-Lite 路径）
   6. 探测 ffplay（PATH）
   7. 全部未找到时，若 `paths.player` 有效则回退到手动路径
   8. 仍未找到则报错
2. `preview.auto_detect_player = false`：只使用 `paths.player`；为空或无效直接报错。

`paths.player_args` 支持额外参数；VLC 会自动追加 `--no-one-instance`，确保停止预览时能结束我们启动的进程。播放器启动参数为 `[player, *args, http_url]`。

切换黑屏：

- 快速 B 站占位：`BlackFillerController` 用 `-re -stream_loop -1` 循环一个 60 秒、1920x1080 的黑屏 TS 推到 B 站；新 RelayController 发出编码就绪事件后停止占位。占位和正式推流是两条独立 RTMP 连接，仍可能有短暂断流。
- 可切换黑屏流：支持内置 `black://1080p` 来源（可通过界面「添加黑屏流」一键加入来源列表），直接由 `ffmpeg -re -stream_loop -1` 循环推送同一份 1080p H.264 + AAC 黑屏素材，不依赖 Streamlink/网络/Cookie，可像普通来源一样执行「开始推流」「切换到此源」「本地预览」（切到黑屏流时自动跳过临时占位，避免多余重连）。
- 本地预览黑屏：切源时用 PlayerController 打开同一个黑屏 TS 文件；新推流编码就绪后切到共享 HTTP 流。
- 黑屏 TS 由 `black_media.py` 首次使用时用 ffmpeg lavfi 生成并缓存到临时目录。
- 这两个功能是快速占位，不是常驻输出；跨分辨率/编码切换仍可能花屏或重连。

每个来源的 `proxy` 归一化后只传给 Streamlink 的 `--http-proxy`（新版 Streamlink 已弃用单独的 `--https-proxy`），只用于上游，不影响 B 站推流。没有 scheme 的 `host:port` 会自动补 `http://`。

GUI：

- “推流时打开预览”勾选后，开始推流会在拿到本地预览 URL 后自动打开播放器（共享推流）。
- “本地预览”按钮在推流中会打开共享地址；没有推流时则单独拉流预览。
- 用户在推流中关闭播放器后，`preview_wanted` 置为 false，推流重试不会自动重新弹窗；需要时再点预览。
- 预览状态显示在底部状态栏。

## 7. GUI

使用 tkinter/ttk，零第三方依赖。

布局：

```text
+--------------------------------------------------------------+
| 服务器地址 [rtmp://live-push.bilivideo.com/live-bvc/       ] |
| 串流密钥   [************************] [显示密钥] [保存]      |
+---------------------------+----------------------------------+
| 来源列表                  | 当前选择                         |
| name | platform | stream  | 名称 / 链接 / cookie / 流选择    |
| ...                       | [获取流列表][开始][切换][停止]   |
| [添加][编辑][删除]        +----------------------------------+
|                           | Cookie 自动载入 / 状态            |
|                           +----------------------------------+
|                           | 日志                             |
+---------------------------+----------------------------------+
| status / codec                                               |
+--------------------------------------------------------------+
```

交互：

- 双击来源编辑；添加/编辑/删除后自动保存。
- “保存来源”立即写配置，“导出来源 / 导入来源”用 JSON 在机器之间迁移；导入时重名会自动加后缀。
- “获取流列表”在线程里跑 `streamlink --json URL`，结果填进下拉框。
- “开始推流”创建新的 `RelayController`，session id 递增。
- “切换到此源”设置 pending，停止当前；收到当前 session 的 `finished` 后启动新来源。
- stale session 的事件被丢弃，避免旧进程的 `finished` 清掉新 controller。
- 关闭窗口时确认，停止并 join。

## 8. 配置

默认路径：

- 非便携：`%APPDATA%\bili-relay\config.json`
- 便携：项目根目录 `config.json`

结构示例见 `config.example.json`。敏感字段：

- `bilibili.server_url` + `bilibili.stream_key`：服务器地址和串流密钥；`stream_key` 包含推流 key，文件权限自行保护。旧版 `bilibili.push_url` 仍可读取，加载时会自动拆成两段。
- `sources[].cookie_file`：路径，不是 cookie 内容。
- `preview.enabled`：是否在开始推流时自动打开本地预览。
- `preview.auto_detect_player`：是否按优先级自动探测播放器；关闭后只用手动路径。
- `preview.black_on_switch`：切源时本地预览是否显示黑屏。
- `relay.black_placeholder`：切源时是否向 B 站推黑屏占位。
- `paths.streamlink` / `paths.python` / `paths.ffmpeg` / `paths.player`：全部是可选覆盖；留空时运行时自动检测。
- `paths.player_args`：额外播放器参数，例如 `--network-caching=800`。
- `sources[].proxy`：该来源单独使用的代理 URL，同时用于 Streamlink 的 HTTP/HTTPS 代理。

## 9. 失败处理

| 失败 | 行为 |
| --- | --- |
| 找不到 streamlink/ffmpeg | fatal，提示设置路径 |
| 上游 URL 过期/无流 | streamlink 退出，按配置重试 |
| B 站 RTMP 断开 | ffmpeg 退出，按指数退避重试 |
| 上游编码不是 h264/aac | fatal，停止，不重试、不转码 |
| SRT 地址带 RTMP 的 streamname/key | 启动前校验拦截，提示改用 rtmp:// 或正确的 srt://...streamid=... |
| cookie 缺失 | 警告；公开流可继续，会员流会失败 |
| 用户切源 | 主动 stop，不触发重试，finished 后启动新源 |
| 重复启动 | controller 运行中时拒绝；切换走 pending 流程 |

重试间隔：`min(retry_max_delay, retry_min_delay * 2^(attempt-1))`。单次运行持续 ≥ 60 秒视为健康，`attempt` 重置，下次断线从 `retry_min_delay` 重新开始退避。

## 10. 安全

- 不在日志中输出完整推流 URL 和推流 key。
- 不在日志中输出 cookie 内容。
- `config.json`、`cookies/*.txt` 加入 `.gitignore`。
- 串流密钥输入框默认掩码显示，服务器地址正常显示。
- 建议只在可信本机运行；不要把这个 GUI 暴露到网络。

## 11. 后续可扩展

- yt-dlp 后端：解决 YouTube 会员 VOD、PO token、AVC 强制选择。
- 多 B 站目标：一台机器同时推多个房间，需要每个目标独立 controller。
- 自动轮换：按时间/健康度在来源间切换。
- 预探测：在启动 ffmpeg 前用 `streamlink --stream-url` + `ffprobe` 检查编码。
- 转码选项：明确标记“会转码”，作为 `-c copy` 不可用时的兜底。
- 媒体服务器模式：本地 RTMP ingest + 统一转码，实现无缝切换（与不转码目标冲突）。
- 日志轮转和更细的健康指标（码率、丢帧、重连次数）。

## 12. 本机验证记录

- Streamlink 8.6.3（OBS 插件自带 Python 运行时）。
- YouTube 公开直播 `best`：`h264 (Main)` + `aac (LC)`，1080p30。
- `streamlink -O ... best | ffmpeg -i pipe:0 -c copy -f flv ...` 管道可用。
- `streamlink --json URL` 返回 `streams` 字典，可用于 GUI 流列表。
- Netscape cookie 解析、平台识别、ffmpeg 编码解析、密钥脱敏均已自测。
