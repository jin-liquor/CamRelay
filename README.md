# CamRelay · 摄像头远程录制与直播

一台电脑带摄像头 → 本地连续录制 → 通过云端中转 → 另一台电脑实时观看，
并且**观看端能远程把发送端叫醒**（哪怕发送端在内网、家里没人）。

---

## 目录

- [1. 它能做什么](#1-它能做什么)
- [2. 快速上手](#2-快速上手)
- [3. 界面说明](#3-界面说明)
- [4. 流量与存储](#4-流量与存储)
- [5. 录制与清理](#5-录制与清理)
- [6. 远程唤醒原理](#6-远程唤醒原理)
- [7. 从源码运行](#7-从源码运行)
- [8. 打包成 exe](#8-打包成-exe)
- [9. 云端部署](#9-云端部署)
- [10. 密钥轮换](#10-密钥轮换)
- [11. 故障排查](#11-故障排查)
- [12. 工程结构](#12-工程结构)

---

## 1. 它能做什么

| 功能 | 说明 |
|---|---|
| **本地录制** | 摄像头 + 麦克风 720p30，按小时切段（TS 格式，断电也不丢整段），后台自动转成 MP4 |
| **实时直播** | 同时推一路到云端，观看端 300–500ms 延迟看到画面 |
| **三种开播方式** | ①手动点「开始录制」 ②到时间自动开（可设星期几、时段、指定日期） ③观看端远程叫醒 |
| **加密传输** | SRT 协议层 AES-256（`pbkeylen=32`）+ 推/拉两套独立账号 |
| **自动清理** | 录像保留 N 天（默认 3 天）自动删，磁盘低于阈值也会清 |
| **流量可控** | 上传码率 5 档可选（600/800/900/1200/1500 kbps），无人观看时云端**零出流** |

设计原则：**录像只留在本机，不上云**。云端只做转发，不转码、不存盘，所以 1 核 1 G 也能跑。

---

## 2. 快速上手

### 2.1 需要什么

- Windows 10/11 x64
- 一个 UVC 摄像头（USB 摄像头、笔记本内置摄像头都行），最好带麦克风
- 一台有公网 IP 的服务器（部署见[第 9 节](#9-云端部署)）
- 一条 **服务器密钥**（ServerKey，`CR1-XXXX-…` 开头，由服务器管理员给）

### 2.2 首次配置（发送端与观看端都要做）

1. 启动 `CamRelay.exe`
2. 点右上角 **「服务器密钥…」** → 整段粘贴 ServerKey → 确定
   - 顶部红字「未配置服务器」消失即成功
   - ServerKey 里已经包含主机、端口、账号、密码、SRT 口令，不用逐项填
   - 粘贴后用 Windows DPAPI 加密保存在 `%APPDATA%\CamRelay\config.dat`，明文不落地
3. 点 **「刷新设备」**，选好摄像头和麦克风（默认会自动挑物理摄像头，跳过虚拟声卡）
4. **发送端**：点「随机生成」拿到一个 **CamCode**（8 位，如 `K7M2-9QXA`），点「复制」发给对方
5. **观看端**：在「接收端 · 观看」页填同一个 CamCode

> CamCode 只是寻址用的短码，不是密码。真正的安全来自 ServerKey 里的账号密码与 SRT 口令。

### 2.3 三种开播方式

**A. 手动** —— 发送端点「▶ 开始录制」。适合随时要看的情况。

**B. 定时** —— 「定时规则」页新建规则：
- 勾选星期几（默认工作日）
- 设起止时间，可加多条时段（如 `09:00-12:00` 和 `14:00-18:00`）
- 跨零点也行（`22:00-02:00` 会正确理解成当天到次日）
- 也可填「指定日期」如 `2026-12-25`，此时忽略星期设置
- 勾「该时段同时推流直播」决定这个时段要不要上云

**C. 远程唤醒** —— 观看端点「📡 请求对方开播」，填时长（默认 30 分钟）。
- 发送端必须：填了服务器密钥、有 CamCode、勾选「允许观看端远程触发直播」、程序在运行
- 发送端可以设「单场直播上限」（1–180 分钟，默认 30），到时自动停
- 观看端会看到对方状态：`空闲 / 正在采集 / 直播中 / 已失联`

---

## 3. 界面说明

```
┌──────────────────────────────────────────────────────────────┐
│ CamRelay v0.1.0              [未配置服务器 ————  服务器密钥…] │
├──────────────────────────────────────────────────────────────┤
│ 发送端·录制推流 │ 接收端·观看 │ 定时规则 │ 录像回放          │
├──────────────────────────────────────────────────────────────┤
│ 视频源   摄像头 [1080P USB Camera ▾]      [刷新设备]         │
│          麦克风 [麦克风 (USB Camera-Audio) ▾] ☑录制声音      │
│ 录制     分辨率[1280x720▾] 帧率[30▾]                         │
│          画质(CRF)[23]  分段时长[60 分钟]                    │
│          保存目录 [C:\Users\…\recordings]  [选择…]           │
│ 推流     ☑ 录制同时推流到云端                                │
│          上传码率 [900 kbps（推荐，≈420 MB/时）▾]            │
│          本机 CAM 编码 [K7M2-9QXA] [随机生成] [复制]         │
│ [▶开始录制] [■停止]  空闲                                    │
│ ☑ 按「定时规则」自动开始/停止                                │
│ 远程唤醒  ☑ 允许观看端远程触发直播                           │
│          单场上限[30 分钟] ☑到时自动停止                     │
│ 磁盘 43.9/237.4 GB 可用   本目录录像：7 个文件，0.16 GB      │
├──────────────────────────────────────────────────────────────┤
│ [日志区]                                                      │
└──────────────────────────────────────────────────────────────┘
```

**「接收端 · 观看」页**：

| 控件 | 说明 |
|---|---|
| CamCode | 填对方给的 8 位码 |
| 播放协议 | **RTSP（推荐·稳定）** / SRT（低延迟·加密） / HLS（最抗丢包） |
| 预览分辨率 | 540p（流畅，推荐） / 720p（与原画一致） / 360p（最省） |
| ▶ 观看 / ■ 停止 | 开始/停止播放 |
| 📡 请求对方开播 | 远程叫醒发送端，右边填分钟数 |
| 对方状态 | 实时显示对方在不在直播 |

**「录像回放」页**：列出本地所有 MP4，双击播放，可删。

**「定时规则」页**顶部还有「存储策略」：保留天数 `0` 表示永不自动删。

### 3.1 聊天室（多设备同房间）

一台设备一路流，房间里看到的是**所有人各自那一路**，不做服务端合流。

| 控件 | 说明 |
|---|---|
| 房间码 | 自己那间房的 6 位码，点「复制房间码」发给别人 |
| 刷新房间码 | 换一个新码，旧码立即作废（防止别人乱进） |
| 加入房间 | 填对方的 6 位码就进对方的房间 |
| 开启推流 | **默认不推**。勾上才开始把摄像头推上去 |
| 成员 / 设置 / 全局静音 | 折叠成员列表、展开设置、一键静音 |

几条和直觉有关的行为，先知道能少踩坑：

- **进聊天室不会自动推流**。必须手动勾「开启推流」，房间里别人才看得到你。
  这样不会一开页面就偷偷用你的带宽。
- **切走页面会自动停推流**，切回来也不会自动恢复 —— 同样是不偷偷跑。
  拉流则相反：离开自动停、回来自动重连，不用手动点。
- **自己的那一路也会在宫格显示**，但永远静音（否则自己的声音会绕回来变成回声）。
- 宫格里**最多同时解码 4 路**（`MAX_DECODE_PLAYERS`）。人多了超出的格子显示
  「未订阅」，点开放大才会切过去。
- 格子右上角显示 `30 fps` 或 `30 fps · 丢 12 帧`。**一直涨丢帧 = 网络问题**
  （换 RTSP/TCP、查带宽）；**fps 低但不丢帧 = 本机解码跟不上**（缩小预览分辨率）。

---

## 4. 流量与存储

### 4.1 云端流量 = 上传码率（不是录像大小）

云端出流码率**等于**推流码率（MediaMTX 纯转发不转码），所以省流量就是调低「上传码率」：

| 上传码率 | 云端流量/小时 | 每天 8 小时 × 30 天 | 画质 |
|---|---|---|---|
| 600 kbps | ≈ 290 MB | ≈ 68 GB | 略软，能看清人脸 |
| 800 kbps | ≈ 380 MB | ≈ 89 GB | 均衡 |
| **900 kbps（默认）** | **≈ 420 MB** | **≈ 98 GB** | 推荐，实景干净 |
| 1200 kbps | ≈ 555 MB | ≈ 130 GB | 清晰优先 |
| 1500 kbps | ≈ 685 MB | ≈ 160 GB | 高码率 |

实测校核（推 900k 拉 20 秒）：云端 `inboundBytes` 增量 2535141 字节 = **1011 kbps**，
`outboundBytes` 增量 2453151 字节 = **978 kbps** —— 进出基本一致，验证「只转发不转码」。

**没人看的时候不产生出流**：实测空闲 30 秒后 `outbound = 0 bytes`，只占推流那一点入流量。

> 用固定带宽计费的机器（如 5 Mbps）比按流量计费划算得多。按流量算，一天 8 小时直播
> 一个月接近 100 GB，成本可能比带宽包月贵。

### 4.2 本地录像

| 画质 | 实景 720p30 体积 |
|---|---|
| CRF 23（默认） | 约 500 MB – 1.2 GB / 小时 |
| CRF 26 | 约 400 – 900 MB / 小时 |
| CRF 28 | 约 300 – 700 MB / 小时 |

保留 3 天、每天录 8 小时 ≈ 12–29 GB。**录像只在这台机器上，不上云。**

> 分辨率/帧率/CRF 只影响本地录像，**不影响云端流量**。云端流量只看「上传码率」。

---

## 5. 录制与清理

**分段策略**：按「分段时长」（默认 60 分钟）+ 整点对齐切段，容器是 **TS**。
选 TS 不是随便定的：实测强杀 ffmpeg 后 TS 分段依然完整可播（`Duration 00:00:08.06`），
而 MP4 崩溃后 moov 索引丢失，整段报废。

**自动转 MP4**：每段录完后台无损重封装成 MP4（`-c copy`，7 秒素材 0.08 秒完成），
TS 删掉。转封装不动视频流参数，只是让文件能直接用播放器打开。

**自动清理**：每次转封装后检查
1. 超过「保留天数」的文件删掉（`0` = 不删）
2. 磁盘可用低于阈值时，从最旧的开始删

> 正在写的 TS 不会被误删（30 秒内的文件跳过）。

---

### 5.1 最小化到托盘

点标题栏的关闭按钮时，默认**不退出**，而是缩到通知区域（托盘）：

* 录制、推流、远程唤醒继续运行；
* 双击托盘图标恢复窗口；右键菜单有「开始录制 / 停止录制 / 退出」；
* 真正退出走托盘菜单的「退出」——退出时会先把录制正常收尾（1-3 秒），
  保证 ffmpeg 自己释放摄像头，注册表里不会留下「还在用相机」的陈旧记录；
* 界面窗口会立刻消失，收尾在背后完成，所以看起来是秒关；
* 不喜欢这个行为就在左侧栏取消勾选「最小化到托盘」，那时关闭按钮就是退出。

实现：`MainWindow.changeEvent` 里拦最小化、`closeEvent` 里拦关闭 → `hide()`；
托盘图标由 `QSystemTrayIcon` 管理，`main.py` 里 `setQuitOnLastWindowClosed(False)`
让隐藏窗口不等于退出。退出兜底还会调一次 `camwho.kill_our_ffmpeg()`。

### 5.2 解除摄像头占用（安全模式）

「视频源」卡片右上角「解除占用」会列出当前占着摄像头的程序，分两类：

| 类别 | 例子 | 默认勾选 |
|---|---|---|
| 本程序遗留的 ffmpeg | 上次被强杀留下的孤儿进程 | 是 |
| 专用相机程序 | Windows 相机、设置里的相机预览、OBS、YouCam | 是 |
| 其他在用相机的程序 | QQ、微信、浏览器、会议软件 | **否**，需自己确认 |

安全约束（`camwho.py`，改代码别动这几条）：

1. 只结束**用户逐个勾选**的进程，从不按名字批量杀；
2. `release_pids()` 动手前再复核：`_PROTECTED`（smss/csrss/winlogon/explorer/
   svchost/lsass…）一律跳过；不属于当前用户（含 SYSTEM）的跳过；本程序自己的
   PID 与正在录制的 ffmpeg 跳过；
3. 先 `terminate()` 等 2 秒，赖着不走才 `kill()`；
4. 结束后复查：仍被占用就把 `camwho.describe()` 的结论写进日志，不反复尝试。

**判定「谁占着」的依据**：注册表
`HKCU\…\CapabilityAccessManager\ConsentStore\webcam(\NonPackaged)` 里每个应用
的 `LastUsedTimeStart/Stop`，`Stop == 0` 就是还在占；再按进程表核对进程是否真
活着（进程被强杀时 Stop 不会回写，会留下陈旧记录，这种情况会提示「进程已退出，
实际没占用」而不是骗你去关程序）。

---

## 6. 远程唤醒原理

发送端通常在家里的内网，观看端连不进去。所以反过来：**让发送端主动去云端问「有人找我吗」**。

```
观看端                云端控制服务(8443)              发送端
  │  POST /trigger  ────────▶│                          │
  │                          │ 记下一条命令              │
  │                          │◀──── GET /poll (长轮询20s)│ 每 20 秒问一次
  │                          │──── 返回 start ─────────▶│
  │                          │                          │ 开始录制+推流
  │                          │◀──── POST /ack starting ─│
  │                          │◀──── POST /ack live ─────│ 每 30 秒心跳
  │  GET /state ────────────▶│                          │
  │◀─── phase=live ──────────│                          │
  │  自动开始播放，去 MediaMTX 拉流 ───────────────────▶│
```

关键细节（都是踩过的坑）：

- **命令取走即消费**：`/poll` 拿到命令后立刻从队列删除，防止重复开播
- **状态会过期**：发送端回报 `live` 后如果崩溃/断电，云端 90 秒没收到心跳就把状态降级成
  `error（摄像头已失联）`，否则观看端会一直以为在直播、去拉不存在的流、404 刷屏
- **心跳**：发送端在远程会话期间每 30 秒 ack 一次，维持 `live`
- **对方停止 → 观看端自动收手**：观看端发现状态变成非 live 会自己停掉播放器

---

## 7. 从源码运行

```bash
git clone <this-repo> CamRelay && cd CamRelay

# 依赖（Python 3.10+，建议 3.13）
pip install PyQt5 numpy psutil sounddevice

# 还需要 ffmpeg（见下）
python main.py
```

**ffmpeg 从哪来**（按查找顺序）：

1. 环境变量 `CAMRELAY_FFMPEG` / `CAMRELAY_FFPROBE`
2. 打包后的 `sys._MEIPASS/bin/`
3. 本目录 `bin/`（把 `ffmpeg.exe`、`ffprobe.exe` 放这里）
4. 系统 `PATH`
5. WinGet 安装的 Gyan.FFmpeg
6. `C:\ffmpeg\bin`

> **必须用 ffmpeg 8.x，不要用 9.x。** 实测 9.1 的 DirectShow 有回归：设备列表把视频
> 标成 `(none)`（8.x 是 `(video)`），而且根本打不开摄像头，报
> `Unable to BindToObject`。8.1.2 essentials build 大小 106 MB，功能足够
> （libx264 / aac / rtmp / srt / tee / dshow 都在）。

Windows 下直接双击 `start.bat`（无控制台窗口）或 `start-debug.bat`（保留窗口看日志）。

---

## 8. 打包成 exe

```bash
# 建议用干净虚拟环境，否则 anaconda 的 MKL 会让包从 340MB 涨到 1GB
python -m venv /tmp/pyclean
/tmp/pyclean/Scripts/pip install numpy PyQt5==5.15.11 psutil sounddevice pyinstaller \
  -i https://pypi.tuna.tsinghua.edu.cn/simple
/tmp/pyclean/Scripts/python.exe -m PyInstaller --noconfirm --clean CamRelay.spec
```

产物：`dist/CamRelay/`（约 323 MB，其中 `_internal/bin/` 里两个 ffmpeg 占 211 MB）。

spec 关键点：
- **onedir 不是 onefile**：200 MB+ 的 ffmpeg 每次启动都解压太慢
- `binaries` 把 `ffmpeg-bin/ffmpeg.exe`、`ffprobe.exe` 放进 `_internal/bin/`
- `excludes` 排掉 PyQt5 的 WebEngine/Multimedia/Sql/Svg 等用不到的模块
- 图标 `app.ico`

> **如果打包后摄像头列表是空的，先排查目录的完整性级别。** 某些目录（例如被某些工具
> 打过标签的工作目录）会带上 Low 完整性级别（`icacls 目录` 显示
> `Mandatory Label\Low Mandatory Level`），低完整性进程无法访问 DirectShow 的 COM 设备，
> 此时 ffmpeg 一律报 `Unable to BindToObject`，而设备管理器里一切正常。
> 把程序复制到普通目录（如 `D:\CamRelay\`）运行即可确认是不是这个原因。

---

## 9. 云端部署

需要一台有公网 IP 的 Linux 服务器（实测 2 核 4 G 绰绰有余，1 核 1 G 也够）。
详细运维手册见 [`cloud/SERVER.md`](cloud/SERVER.md)，这里只列要点。

### 9.1 装 MediaMTX

```bash
sudo mkdir -p /opt/mediamtx && cd /tmp
wget https://github.com/bluenviron/mediamtx/releases/download/v1.22.0/mediamtx_v1.22.0_linux_amd64.tar.gz
tar -xzf mediamtx_v1.22.0_linux_amd64.tar.gz
sudo install -m 0755 mediamtx /opt/mediamtx/mediamtx
sudo cp mediamtx.yml /opt/mediamtx/mediamtx.yml      # 用本仓库 cloud/mediamtx.yml
```

### 9.2 装控制服务

```bash
sudo mkdir -p /opt/camrelay-control
sudo install -m 0644 cloud/server.py        /opt/camrelay-control/server.py
sudo install -m 0755 cloud/rotate-keys.py   /opt/camrelay-control/rotate-keys.py
```

`server.py` **只用 Python 标准库**，服务器没有 pip 也能跑（很多云主机确实没有）。

### 9.3 systemd

两个服务单元模板见 `cloud/SERVER.md` 第 10 节，直接复制即可。要点：
`Restart=always`、`User=ubuntu`（非 root）、`NoNewPrivileges=true`、`PrivateTmp=true`。

### 9.4 防火墙

```bash
sudo ufw allow 8890/udp     # SRT 推流 ← 必须是 UDP
sudo ufw allow 8554/tcp     # RTSP 拉流
sudo ufw allow 8888/tcp     # HLS
sudo ufw allow 8889/tcp     # WebRTC
sudo ufw allow 8443/tcp     # 控制服务
```

**还要在云厂商控制台的安全组里放行同样的端口。** 两层都要开，
只改 ufw 不改安全组 = 外网连不上（这是最容易卡住的一步）。
SRT 是 UDP，安全组里选成 TCP 的话完全不生效。

### 9.5 生成 ServerKey

```bash
python3 /opt/camrelay-control/rotate-keys.py --show
```

把输出的 `CR1-…` 那一段发给客户端用。

---

## 10. 密钥轮换

云端有 **5 处**凭证必须同步，手工改几乎必漏，所以提供了脚本：

```bash
sudo python3 /opt/camrelay-control/rotate-keys.py            # 全部轮换
sudo python3 /opt/camrelay-control/rotate-keys.py --dry-run   # 只预览
sudo python3 /opt/camrelay-control/rotate-keys.py --keep-view # 保留观看密码
python3 /opt/camrelay-control/rotate-keys.py --show           # 只读查询
```

脚本会：生成新随机凭证 → 备份配置 → 改 5 处 → 重启两个服务 →
自检（服务 active / API 200 / healthz 200 / **旧密码 401、新密码 200**）→
打印新凭证与 ServerKey。自检失败会打印回滚命令。

轮换之后**每台客户端都要换新的 ServerKey**（发送端 + 观看端都是）。

---

## 11. 故障排查

| 现象 | 原因与处理 |
|---|---|
| **摄像头列表是空的** | ① 摄像头被别的程序占用（Windows 上 UVC 是独占设备）：点「视频源 → 解除占用」，它会告诉你是谁占着（见 5.2）② 用了 ffmpeg 9.x（有 dshow 回归），换回 8.x ③ 程序在带 Low 完整性标签的目录下运行（见第 8 节） |
| **日志反复「摄像头被占用，N 秒后重连」** | 日志里 `[camera]` 开头那两行就是占用者。点「视频源 → 解除占用」按提示处理；程序启动时也会自动清理自己遗留的 ffmpeg |
| **「未配置服务器」红字不消失** | ServerKey 粘贴不完整（必须以 `CR1-` 开头，整段无换行） |
| **观看端没画面，日志 404** | 发送端没在推流。看发送端是否在「录制中（含推流）」；或 CamCode 填错了 |
| **观看端日志 78 秒后自动停止重连** | 正常行为：连续 6 次连不上就放弃，避免一直刷屏。等对方开播后重新点「▶ 观看」 |
| **画面有马赛克/绿块** | 播放协议选成了 SRT。UDP 没有背压，客户端读得慢就丢包花屏。**换成 RTSP** |
| **帧率显示 30 但看着一顿一顿** | 已修复。旧版本音视频交织时 ffmpeg 会攒 16 帧再一起发。现在推流端用 `-use_wallclock_as_timestamps 1` + `-copyts`，播放端有节拍器（`PacedBuffer`）重排 |
| **推流日志 `Connection to srt://… failed`** | 服务器 8890 没开，或安全组配成了 TCP（应为 UDP） |
| **推流日志 `ERROR:PEER`** | SRT 口令不匹配。重新从服务器取 ServerKey |
| **拉流 `401 Unauthorized`** | 观看账号密码不对，ServerKey 过期了（服务器轮换过密钥） |
| **远程唤醒报 403** | 角色不对：观看端必须用 `view` 那对账号 |
| **软件闪退（无任何提示）** | 看 `%LOCALAPPDATA%\CamRelay\logs\crash.log`，以及 Windows 事件查看器 → 应用程序日志里的 `Application Error` |
| **关窗后进程还在** | 正常：勾了「最小化到托盘」时关闭＝隐藏。要退出用托盘右键「退出」，或取消勾选 |
| **磁盘越用越满** | 检查「存储策略」里的保留天数；或手动清 `recordings` 目录 |

---

## 12. 工程结构

```
CamRelay/
├── main.py                  入口：主题、崩溃日志、启动清理遗留 ffmpeg
├── CamRelay.spec            PyInstaller 打包配置
├── app.ico                  图标
├── start.bat / start-debug.bat
├── camrelay/
│   ├── __init__.py          版本号
│   ├── credentials.py       ServerKey 编解码 + Windows DPAPI 加密存储 + AppConfig
│   ├── ffmpeg_util.py       ffmpeg/ffprobe 定位（含打包路径）+ 版本探测
│   ├── recorder.py          录制推流：双路编码 + tee（本地 TS 分段 / 云端 SRT）
│   ├── player.py            播放：ffprobe 探尺寸 + rawvideo 管道 + PacedBuffer 节拍器
│   ├── storage.py           分段索引、TS→MP4 重封装、按天/磁盘水位清理
│   ├── scheduler.py         定时规则引擎（星期/时段/指定日期/跨零点）
│   ├── schedule_ui.py       定时规则页
│   ├── control.py           控制服务客户端（trigger/stop/poll/ack/state + 长轮询线程）
│   ├── video_widget.py      numpy RGB → QImage 渲染（保命引用防野指针）
│   ├── cleanup.py           启动时清理自己遗留的 ffmpeg 进程
│   ├── room_client.py       聊天室 HTTP 客户端（纯 Python，不依赖 Qt，可单测）
│   ├── room_view.py         聊天室页：房间/成员的默认房间码、宫格、每路录制
│   └── gui.py               主窗口 + 发送端/接收端/回放页
├── cloud/
│   ├── mediamtx.yml         云端 MediaMTX 配置模板
│   ├── server.py            控制服务（纯标准库）
│   ├── rooms.py             房间管理：名册/token/推流检测/持久化
│   ├── rotate-keys.py       密钥轮换 / ServerKey 生成
│   └── SERVER.md            服务器运维手册
└── tests/
    ├── test_scheduler.py    时段边界、跨零点、指定日期、JSON 往返
    ├── test_rooms.py        房间接口：创建/加入/满员/token/推流检测/落盘失败
    ├── test_room_client.py  客户端解析与错误码映射
    ├── test_room_view.py    房间页离屏构造、录制生命周期
    ├── test_storage_archive.py  归档三态：ok / skipped / failed
    └── test_rotate_keys.py  哈希格式、配置改写、ServerKey 互操作
```

### 技术要点（改代码前值得知道）

**为什么必须双路编码**
本地要画质（CRF 23，500 MB–1.2 GB/时），云上要省流量（900 kbps，≈420 MB/时），
一个编码器满足不了两个目标。所以同一个输入做两路编码 + 两个 tee 输出。
实测双路编码 CPU 峰值 234%，反而**低于**单路 CRF 26 的 281%（第二路 ultrafast 便宜）。

**tee 的两个致命坑**
1. 每个 tee **必须**再挂一个 `[f=null:onfail=ignore]-` 兜底 slave，
   否则推流端点一挂就报 `All tee outputs failed`，整个进程退出带走本地录制
2. tee 里的路径/URL **必须转义冒号**（`E\:/path/x.ts`、`srt\://host:port`），
   否则 ffmpeg 从第一个 `:` 截断，产物落到奇怪的地方

**为什么用 TS 不用 MP4**
强杀进程后 TS 分段仍然完整可播；MP4 的 moov 索引在文件尾，崩溃就整段报废。

**为什么播放默认 RTSP 而不是 SRT**
SRT 是 UDP，没有背压。客户端解码/管道读得慢时 ffmpeg 内部缓冲填满就开始丢包，
参考帧一丢就出马赛克绿块。实测同一路流 SRT 拉 16 fps / RTSP-TCP 拉 25.5 fps。

**解码开销的大头不在解码本身（换弱机器卡顿的真正原因）**
用 720p30 一路流分段实测，按 CPU 从多到少排：

| 做法 | 相对开销 |
|---|---|
| 解码 + 缩放 + 转 RGB24（默认路径） | 100% |
| 只解码、不缩放不转色彩 | ~18% |
| 只收包不解码 | ~0% |

也就是说 **80% 的 CPU 花在缩放和 yuv→rgb 转换上**，解码只占小头。
所以「换台核少的机器就卡」优先要降的是 **分辨率、帧率、并发路数**，
而不是折腾解码器。宫格缩略图默认 `480x270 / 15fps` 就是这个道理。

**硬件解码不一定更快，所以不能无脑开**
实测同一路流（数值为 CPU 秒）：

| 后端 | 相对软解 |
|---|---|
| d3d11va | 有时 -15%，有时 +125%（不稳定） |
| dxva2 | +89% |
| cuda | +81% |

原因：硬解出来的帧在显存里，我们要的是内存里的 RGB，得 `hwdownload` 拉回来
再转换，这笔拷贝常常盖过硬解省下的那点开销。所以现在的策略是：

1. 起播**先用软解**，保证首帧 1.3 秒内出来，不等探测；
2. 后台线程做 A/B 实测（软解 vs 各硬解后端，多次采样取最小值抵消噪声）；
3. 只有**比软解省 15% 以上**才采用，否则保持软解。

结论写进 `ffmpeg_util.detect_hwaccel()`。换机器不用改配置，它会自己重新测。

**跨线程绝不能碰 Qt 控件**
`Player`、`Recorder`、长轮询线程的回调都跑在后台线程，直接改 QWidget 会触发
`Qt5Core.dll` 的 `0xC0000005` 访问违例，进程无 traceback 直接消失。
所有回调一律经 `pyqtSignal` 投递回主线程。

---

## 许可

私有项目，未授权不得分发。
