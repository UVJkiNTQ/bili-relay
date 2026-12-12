# Bili Relay

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

GitHub: [UVJkiNTQ/bili-relay](https://github.com/UVJkiNTQ/bili-relay) · [Releases](https://github.com/UVJkiNTQ/bili-relay/releases)

把 YouTube / Niconico 的直播**不重新编码**转推到 B 站直播的桌面工具。核心链路：

```text
Streamlink 拉流 ──TS/FLV 原始数据──> ffmpeg -c copy ──RTMP/FLV──> B 站直播
```

工具只做解封装/封装转换，不触碰视频和音频编码。代价是：切换来源时 B 站 RTMP 连接会短暂重建，不能做到 OBS 那种无缝切换。

## 推流协议

B 站直播中心提供两种推流地址：

- RTMP/RTMPS：`rtmp://` 或 `rtmps://`，工具用 `-f flv` 封装。
- SRT：`srt://`，低延迟协议，工具用 `-f mpegts` 封装。

`rtmpsrt://` 不是 FFmpeg 原生 scheme。B 站 SRT 协议节点在 API 里通常是 `srt://host:port` + `streamid` 参数；但有些节点会显示成 `rtmpsrt://live-push.bilivideo.com/live-bvc/`，本工具做了兼容映射：

- 带端口或带 `streamid=`：映射为 `srt://...`
- 不带端口且是 RTMP 的 `streamname/key` 查询：映射为 `rtmp://...`

GUI 的“服务器地址”可以直接填 `rtmpsrt://...`、`rtmp://...` 或 `srt://...`；启动日志会显示实际按哪种协议发送。FFmpeg 本身仍然不认识 `rtmpsrt://`，这是工具层的别名处理。

OBS 能“直接用”这类节点，是因为 OBS 的 RTMP 输出（librtmp）遇到不认识的 scheme 时往往会按 RTMP 处理，并不是 OBS 真的实现了 `rtmpsrt` 协议；本机扫描 OBS 安装目录也没有 `rtmpsrt` 字符串。本工具对无端口、RTMP 查询参数的节点做同样的 `rtmp://` 映射，所以行为与 OBS 一致。真正要走 SRT 低延迟，请使用 B 站 SRT 协议条目里的 `srt://host:port?...streamid=...`。

## 1. B 站接受什么编码

按 B 站直播 RTMP 推流的实际情况：

| 编码 | 是否可用于 B 站 RTMP 推流 |
| --- | --- |
| H.264 / AVC | 是，推荐 |
| AAC | 是，音频推荐 |
| VP9 | 否 |
| AV1 | 否 |
| HEVC / H.265 | 不要依赖，部分场景/白名单不可靠 |

所以“不转码”路线的前提是**上游必须是 H.264 + AAC**。本工具会在 ffmpeg 启动后解析输入流，发现 `video != h264` 或 `audio != aac` 就立即停止，不会偷偷转码，也不会把 VP9/AV1 推给 B 站。

实测（Streamlink 8.6.3，YouTube 直播）：

```text
Stream #0:1: Video: h264 (Main), yuv420p, 1920x1080, 30 fps
Stream #0:0: Audio: aac (LC), 44100 Hz, stereo
```

Streamlink 的 YouTube 插件只把 H.264 的 adaptive itag 映射成可选流，直播 HLS 通常也是 H.264/AAC，所以默认 `best` 一般可用。Niconico 的 HLS 同样是 H.264/AAC。即便如此，最终仍以 ffmpeg 的输入探测结果为准。

如果某个源只有 VP9/AV1，需要换源或换工具（例如 yt-dlp 用 `-f "bv*[vcodec^=avc1]+ba[acodec^=mp4a]"` 选 AVC），或者接受转码。本项目不实现转码。

## 2. 功能

- 多来源管理：添加/编辑/删除 YouTube、Niconico 链接；每个来源可单独设置 HTTP/HTTPS 代理。
- 流列表探测：通过 `streamlink --json` 列出可用分辨率。
- 多流切换：选中另一个来源后“切换到此源”，先停旧推流再起新推流。
- Cookie 自动载入：扫描 cookie 目录里的 Netscape 格式文件，按域名自动匹配 YouTube / Niconico，也可给单个来源指定文件。
- 编码守卫：只允许 `h264` + `aac`（可配置），不符合就停止。
- 本地预览：可调用 PotPlayer / VLC / MPC / ffplay，边转推边看；**推流时预览共享同一路拉流**（不再开第二条上游连接），关掉预览不影响推流。只有单独预览、没有推流时才会自己拉流。
- 切换黑屏：可选在切源时向 B 站推一段黑屏占位，并让本地预览显示黑屏，缩短观众看到的旧画面/断流时间。快速占位仍会重建 RTMP，不能保证完全不断流。
- 断线重试：ffmpeg/streamlink 退出后按指数退避重连，可关闭。
- 密钥脱敏：日志里不出现 B 站推流 key，RTMP 地址以 `<bilibili-rtmp>` 代替。
- 日志：GUI 实时日志 + 按天写入 `logs/relay-YYYYMMDD.log`。

## 3. 运行要求

- Windows 10/11，Python 3.11+（含 tkinter）
- `ffmpeg` 在 PATH 中，或在设置里填写路径
- 本地预览需要一个播放器：PotPlayer / VLC / MPC-HC / MPC-BE / ffplay 任选；可在设置里勾选“自动探测播放器”，也可以关闭探测后手动指定路径和额外参数
- Streamlink 8.x，满足任意一种即可，程序运行时自动检测，不需要提前填路径：
  - `streamlink` 在 PATH 中
  - 当前运行的 Python 已安装 `streamlink`
  - `py -3` / `python` / `python3` 中任意一个已安装 `streamlink`
  - OBS 插件自带的 Python：`C:\ProgramData\obs-studio\plugins\obs-streamlink\data\Python312\python.exe`

### 路径自动检测

运行时按以下顺序检测：

1. 设置里手动填写的 Streamlink 路径（可选覆盖）
2. PATH 中的 `streamlink`
3. 设置里手动填写的 Python（可选覆盖）
4. 当前程序使用的 `sys.executable`
5. `py -3`
6. PATH 中的 `python` / `python3`
7. OBS 插件自带 Python

ffmpeg 和本地播放器也同样自动检测；设置里的 Python / Streamlink / ffmpeg / 播放器路径都只是**可选覆盖**，留空即可。主界面的“检测环境”会打印实际检测结果。

## 4. 快速开始

```powershell
cd D:\Documents\GitHub\bili-relay

# 可选：安装 Streamlink 到当前 Python
python -m pip install streamlink

# 推荐便携模式：配置和 cookie 都放在项目目录
python -m bili_relay --portable
```

非便携模式配置在 `%APPDATA%\bili-relay\config.json`，cookie 目录默认是 `%APPDATA%\bili-relay\cookies`。

使用步骤：

1. 填两段：B 站直播中心的“服务器地址”填到 GUI 的“服务器地址”，“串流密钥”填到“串流密钥”。RTMP 用 `rtmp://`，SRT 用 `srt://`。如果把完整推流地址整段粘进“服务器地址”也能用。
2. “添加”来源，填名称和 YouTube/Niconico 链接，流默认 `best`。来源会自动保存到配置文件；也可以点“保存来源”立即写入，或用“导出来源 / 导入来源”在 JSON 文件之间迁移。
3. 需要会员/登录内容时，把 Netscape 格式的 `cookies.txt` 放进 cookie 目录，点“刷新”。
4. 选中来源，先“获取流列表”确认有流，再“开始推流”。
5. 需要本地画面时勾选“推流时打开预览”，或点“本地预览”单独开播放器窗口；预览失败不影响推流。设置里“本地播放器”可指定 PotPlayer/VLC/MPC 路径，“播放器参数”可填额外参数（例如 VLC 的 `--network-caching=800`）。
6. 切源时选中新来源，点“切换到此源”。会有短暂断流，然后自动重连 B 站。

## 4.1 本地播放器优先级

设置里有“自动探测播放器”勾选框：

- 勾选（默认）：按以下顺序探测，找到第一个可用的就用它：
  1. PotPlayer64（`PotPlayerMini64.exe` 的常见安装路径）
  2. PotPlayer32（`PotPlayerMini.exe`）
  3. VLC（`vlc.exe`）
  4. MPC-BE（`mpc-be64.exe`）
  5. MPC-HC（`mpc-hc64.exe`，含 K-Lite 路径）
  6. ffplay（PATH）
- 如果以上全部没找到，而“本地播放器”路径有效，则回退到手动路径；否则预览报错。
- 取消勾选：完全不自动探测，只使用“本地播放器”路径；路径为空或无效时预览报错。

手动路径始终保存在 `paths.player`；自动探测开关保存在 `preview.auto_detect_player`。

## 5. Cookie 自动载入

cookie 目录支持 `*.txt`、`*.cookie`、`*.cookies` 和无后缀文件，格式必须是 Netscape HTTP Cookie File（浏览器导出插件、curl、yt-dlp 都用这个格式）。

- YouTube：至少包含 `SID` 或 `__Secure-3PSID` / `LOGIN_INFO`，域名 `.youtube.com`。
- Niconico：至少包含 `user_session`，域名 `.nicovideo.jp`。
- 同一平台有多个文件时，取修改时间最新的一个。
- 单个来源可以手动指定 cookie 文件，优先于自动匹配。
- 会员内容必须用**有会员权限的那个账号/浏览器配置**导出 cookie；导出后重启源才会生效。

关于 YouTube 会员回放：Streamlink 的 YouTube 插件只支持直播，会员限定 VOD/回放会拿不到流。Niconico 的 timeshift/VOD 由 nicolive 插件支持。

## 5.1 来源代理

每个来源有独立的 `proxy` 字段，编辑来源时填写，例如：

```text
http://127.0.0.1:7890
```

程序会把它传给 Streamlink 的单个 `--http-proxy`（同一代理同时用于 HTTP/HTTPS，避免新版 Streamlink 的 `--https-proxy` 弃用警告），只影响该来源的上游拉流；B 站推流不走这个代理。可以简写 `127.0.0.1:7890`，程序会自动补 `http://`。留空则使用系统/路由器分流。Cookie 文件和代理可以同时使用。

如果 Niconico/YouTube 直连正常，不要给它配代理；代理节点不稳定时会出现 segment 重试、websocket 断线、ffmpeg muxer EOF 等连锁错误。

## 5.2 切换黑屏

两个独立开关（设置里）：

- **切换时先向 B 站推黑屏占位**：切源时先启动一个黑屏/静音占位推到 B 站，等新源编码就绪后再停掉占位、切到新源。
- **切换时本地预览显示黑屏**：切源时本地播放器先打开生成的 60 秒黑屏文件，等新推流就绪后再换成新源。

限制：

- 这是“快速黑屏占位”，不是常驻输出：B 站 RTMP 仍会重建，观众端可能有短暂断流/重连，不能保证完全无缝。
- 黑屏占位使用单独的 1920x1080 H.264/AAC 编码（仅占位），不改变正式推流的 `-c copy`。
- 如果要真正保持同一条 RTMP 连接，需要把输出端改成常驻媒体管线，并在不同分辨率/编码的源之间处理参数变化；这不在当前实现范围内。

## 6. 多流切换的限制

“无转码 + 多流切换”有两个硬限制：

1. 切换来源必须重建 B 站 RTMP 连接。不同来源的分辨率、SPS/PPS、码率不同，无法把一个编码流的参数原地换成另一个。
2. 不同源的编码参数不一致时，ffmpeg `-c copy` 无法把它们拼成一个连续流。只有参数完全一致才可能用 concat，且仍可能在关键帧处出现花屏/卡顿。

所以本工具的实现是：一次只有一个 active 推流；切源 = 停旧进程 + 起新进程。B 站通常允许用同一推流地址重连，但会有几秒中断。

如果需要“观众端完全无感”的切换，只能：
- 用 OBS 做转码输出（违背不转码目标），或
- 所有来源都转成同一套固定编码后再切，或
- 使用带转码/合成的媒体服务器。

## 7. 故障排查

- `找不到 Streamlink`：在“设置”里填 `streamlink.exe` 路径，或填一个已安装 streamlink 的 `python.exe`。OBS 自带 Python 一般可直接使用。
- `找不到 ffmpeg`：安装 ffmpeg 并加入 PATH，或在设置里指定。
- `上游编码不符合 B 站推流要求`：源不是 H.264/AAC。换分辨率/源，或改用 yt-dlp 选 AVC；本项目不转码。
- B 站提示推流失败：检查推流地址/key 是否过期、是否被其他程序占用、账号是否开通直播。
- ffmpeg 报 `Query string option 'streamname' does not exist`：把 `srt://` 和 RTMP 的 `streamname/key` 参数混用了。SRT 需要 `srt://host:port?...streamid=...`；当前这组推流码通常改成 `rtmp://...` 即可。GUI 检测到这种情况会提示是否自动切换为 RTMP。
- YouTube 报 `UNPLAYABLE` / `videoDetails not found`：cookie 失效、账号无权限、代理/IP 风控，或该内容不是直播。
- Niconico 报 `Failed to get wss_api_url`：链接已结束/需要 timeshift，或账号没有该直播/回放权限。
- Niconico `.key` 403：常见于同一账号/IP 并发多个播放会话。新版推流时预览共享同一上游，不会再额外开一条 Niconico 会话；如果仍出现，关掉浏览器/其它播放器里的同一路直播再重试。
- 代理报 `Connection aborted / ConnectionResetError 10054 / IncompleteRead / websocket lost`：通常是代理节点或分流规则不稳定。先用来源编辑窗口的“测试”按钮验证；如果直连正常，把该来源的代理留空。不要给同一个来源同时叠加系统代理、路由器分流和这里的代理。

## 8. 安全

- B 站推流 key 等同推流密码，不要提交到 Git。`config.json` 已在 `.gitignore` 中忽略。
- cookie 文件等同登录态，`cookies/*.txt` 已忽略；不要外发。
- 配置里 `bilibili.server_url` 是服务器地址，`bilibili.stream_key` 是串流密钥；日志会对完整推流地址和 `key=`/`streamname=` 等参数脱敏，但请仍自行检查分享内容。

## 9. 项目结构

```text
bili_relay/
  config.py          配置模型、便携/用户目录
  cookies.py         Netscape cookie 解析、平台识别
  streamlink_cli.py  streamlink 命令解析、流列表
  relay.py           streamlink | ffmpeg 进程管理、编码校验、重试
  gui.py             tkinter GUI
docs/design.md       设计说明
config.example.json  配置示例
cookies/             cookie 放置目录
```

更多设计细节见 [docs/design.md](docs/design.md)。

## License

MIT © 2026 UVJkiNTQ
