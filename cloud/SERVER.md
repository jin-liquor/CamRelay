# CamRelay 云端服务器运维手册

> 这份文档写在**服务器本机** `/opt/camrelay-control/SERVER.md`。
> 仓库里的这一份是**脱敏模板**：所有 IP、密码、口令都是占位符。
> 服务器上那份由 `rotate-keys.py` 所在机器实际填写（真实值见 `/opt/camrelay-control/credentials.json`）。
>
> 换机器、迁移、或者若干个月后回来看，照这份文档就能把环境重建起来。

---

## 1. 一句话架构

摄像头那台电脑（发送端）把画面编码后**加密推到云端**，云端 MediaMTX 只做转发、**不转码不落盘**，
观看端从云端拉流；另外跑一个小控制服务，让观看端能**远程叫醒**发送端开播。

```
发送端 PC ──SRT(8890/udp, AES-256)──▶ ┌──────────────────────┐
  · 本地录 TS→MP4                      │ 云服务器 SERVER_IP │
  · 双路编码（本地 CRF 23 / 上传 900k）│  MediaMTX  :8554/1935 │
                                       │            :8888/8889 │
观看端 PC ◀──RTSP(8554/tcp)──────────── │            :8890     │
         ◀──HLS(8888/tcp 兜底)         │  control   :8443     │
         ◀──(WebRTC 8189 浏览器备用)    └──────────────────────┘
观看端 ──HTTP(8443)──▶ 控制服务 ──长轮询──▶ 发送端（内网也能被叫醒）
```

关键设计取舍（含理由，别轻易改）：

| 决策 | 理由 |
|---|---|
| 录制只在发送端本地，云端 `record: no` | 云端存视频要磁盘、要带宽回传，而且用户要求「录像不上云」。云端纯转发 CPU 仅 3% |
| 播放默认 **RTSP/TCP** 而不是 SRT | 实测同一路 720p30 流：SRT 拉只有 16 fps（UDP 无背压，客户端读慢就丢包花屏），RTSP/TCP 有反压能到 25.5 fps 且零解码错误 |
| 推流用 **SRT + AES-256 口令** | SRT 抗抖动、可穿透 NAT，且支持协议层加密；RTMP 不加密 |
| 观看端叫醒发送端走**发送端长轮询** | 摄像头机通常在内网/NAT 后，观看端根本连不进去 |
| MediaMTX API 只监听 `127.0.0.1:9997` | 不对外暴露管理面，需要时用 SSH 隧道 |

---

## 2. 机器与系统

| 项目 | 值 |
|---|---|
| 公网 IP | `SERVER_IP` |
| 内网 IP | `<内网IP>`（eth0） |
| 系统 | Ubuntu 24.04.4 LTS，kernel 6.8.0-124-generic，x86_64 |
| CPU / 内存 | 4 核 / 3723 MB（实际可用约 1.7 GB） |
| 磁盘 | `/` 40 GB，已用 25 GB，剩 14 GB（66%） |
| SSH 用户 | `<部署用户>`（**root 密码登录建议禁用**），该用户有 sudo |
| SSH 指纹 | `<SSH host key 指纹，首次连接时确认>` |

> ⚠️ 这台机器上还跑着别的东西（1panel 面板 :8090、rustdesk、docker、frp、mihomo 代理等）。
> **本项目的两个服务只占约 73 MB 内存、CPU < 4%**，与它们不冲突；但内存本来就不宽裕，
> 加新服务前先 `free -m` 看一眼。

---

## 3. 部署位置

| 路径 | 内容 |
|---|---|
| `/opt/mediamtx/mediamtx` | MediaMTX 主程序（v1.22.0，57 MB 静态二进制） |
| `/opt/mediamtx/mediamtx.yml` | 主配置（**鉴权哈希与 SRT 口令在这里**） |
| `/opt/mediamtx/mediamtx.yml.bak.<时间戳>` | 每次轮换密钥自动备份 |
| `/opt/camrelay-control/server.py` | 控制服务（纯标准库，无第三方依赖） |
| `/opt/camrelay-control/rooms.py` | 房间管理模块（必须与 server.py 同目录） |
| `/opt/camrelay-control/rotate-keys.py` | **密钥轮换 / ServerKey 生成脚本** |
| `/opt/camrelay-control/credentials.json` | **当前明文凭证**（权限 600，唯一能反查明文的地方） |
| `/opt/camrelay-control/state.json` | 运行时控制状态（哪个 CamCode 在直播），可安全删除 |
| `/opt/camrelay-control/rooms.json` | 聊天室运行状态；删除会清空房间和成员 |
| `/etc/systemd/system/mediamtx.service` | 流媒体服务单元 |
| `/etc/systemd/system/camrelay-control.service` | 控制服务单元（**明文账号密码在这里的 Environment=**） |
| `journalctl -u mediamtx` / `-u camrelay-control` | 日志（都走 journald，不落文件） |

---

## 4. 服务与端口

### systemd 服务

```bash
systemctl status mediamtx camrelay-control     # 看状态
systemctl restart mediamtx camrelay-control    # 重启
systemctl stop mediamtx camrelay-control       # 停止
journalctl -u mediamtx -n 100 --no-pager -f    # 跟踪日志
```

两个服务都是 `Restart=always`，`RestartSec=3`，被 kill 后 5 秒内自动拉起（实测过）。

### 端口清单

| 端口 | 协议 | 用途 | 是否对公网 |
|---|---|---|---|
| 8890 | **UDP** | SRT 收流（发送端推上来） | ✅ 必须 |
| 8554 | TCP | RTSP 拉流（**客户端默认播放协议**） | ✅ 必须 |
| 8888 | TCP | HLS 拉流（浏览器兜底） | ✅ 建议 |
| 8889 | TCP | WebRTC 信令（浏览器观看页面） | ✅ 可选 |
| 8189 | UDP+TCP | WebRTC 媒体（ICE） | ✅ 可选 |
| 1935 | TCP | RTMP 推流（保留，客户端当前不用） | ⬜ 可不放 |
| 8443 | TCP | 控制服务（远程唤醒） | ✅ 必须（要远程触发就得开） |
| 9997 | TCP | MediaMTX API | ❌ **只监听 127.0.0.1** |

> **易错点**：SRT 是 **UDP**。安全组/防火墙里配成 TCP:8890 是完全不生效的——
> 曾经排查过一次「端口明明放了却连不上」，就是因为这里选成了 TCP。

### 两层防火墙，都要放行

1. **云厂商安全组**（腾讯云控制台）——不在机器上，`ufw` 改不了它
2. **本机 ufw**：

```bash
sudo ufw status numbered        # 应该能看到 14~21 号规则是本项目
sudo ufw allow 8890/udp comment 'mediamtx srt'
sudo ufw allow 8554/tcp comment 'mediamtx rtsp'
sudo ufw allow 8888/tcp comment 'mediamtx hls'
sudo ufw allow 8889/tcp comment 'mediamtx webrtc http'
sudo ufw allow 1935/tcp comment 'mediamtx rtmp'
sudo ufw allow 8189/udp comment 'mediamtx webrtc udp'
sudo ufw allow 8189/tcp comment 'mediamtx webrtc tcp'
sudo ufw allow 8443/tcp comment 'camrelay control api'
```

> 机器上还有一条第三方 iptables 链 `YJ-FIREWALL-INPUT`（1panel 类插件，230 条规则，
> 只针对 22 端口封禁爆破 IP），与本项目无关，**不要动它**。

---

## 5. 聊天室（房间服务）

聊天室复用 MediaMTX 做媒体面，`rooms.py` 只维护"谁在哪个房间、各自订阅哪条流"。
**一设备一路**：每个成员的推流路径就是 `live/<stream_path>`，房间不合并流。

### 5.1 拉流协议用 RTSP/TCP，不要用 SRT

`CR_READ_PROTOCOL=rtsp+tcp` 是聊天室的默认拉流协议，**别改回 srt**：

| 协议 | 实测表现 |
|---|---|
| SRT（UDP） | 720p30 只能拉到 16fps；丢包直接表现为花屏 |
| RTSP/TCP | 同一条流 25-28fps；TCP 有反压，不丢包不花屏 |

SRT 在上行推流侧是好的（抗丢包、带加密），但作为**下行拉流**吞吐不够，
缓冲区一溢出就丢包花屏。这是客户端"花屏"最常见的原因。

### 5.2 "在线 / 未推流"是怎么判的

`rooms.py` 的 `_members_view()` 每次都会问一次 MediaMTX 管理 API：

```bash
curl -s -u 'any:' 'http://127.0.0.1:9997/v3/paths/get/live/<path>'
```

- `online: true` → 成员标记为 `streaming: true`，**这时才下发 `read_url`**
- 查不到（404 `path not found`）→ `streaming: false`，`read_url` 给空串

**为什么必须这样判**：只看成员填了 `stream_path` 是不够的 —— 人不在推流时
地址依然拼得出来，客户端拿到就会拿着一个必然失败的地址反复重连、把日志刷满。
现在没推流就不给地址，客户端根本没有可连的东西。

> API 查不到时函数返回 `False`（异常/超时都算），所以 MediaMTX 挂了也不会
> 让房间接口报错，只是所有人都显示"未推流"。

### 5.3 房间状态文件

`rooms.json` 存房间、成员、token 和过期时间。**删掉等于清空所有房间**，
每个人下次进聊天室会重新建自己的默认房间。

---

## 6. 密钥体系（最重要的一节）

### 5.1 一共有 5 处凭证，必须同步

| # | 位置 | 存的是什么 | 用途 |
|---|---|---|---|
| 1 | `mediamtx.yml` → `authInternalUsers[pub].pass` | `sha256:base64(...)` 哈希 | 推流账号 |
| 2 | `mediamtx.yml` → `authInternalUsers[view].pass` | `sha256:base64(...)` 哈希 | 观看账号 |
| 3 | `mediamtx.yml` → `srtPublishPassphrase` | 32 字符明文 | SRT 推流 AES-256 口令 |
| 4 | `mediamtx.yml` → `srtReadPassphrase` | 32 字符明文 | SRT 拉流 AES-256 口令 |
| 5 | `camrelay-control.service` → `CR_VIEW_AUTH` / `CR_PUB_AUTH` | `用户名:明文密码` | 控制服务 HTTP Basic |

**手工改这 5 处几乎必漏**，症状还各不相同：漏第 3/4 处 → SRT 报 `ERROR:PEER`；
漏第 1/2 处 → RTSP 报 `401 Unauthorized`；漏第 5 处 → 远程唤醒报 `403 wrong role`。

### 5.2 用脚本轮换（推荐）

```bash
sudo python3 /opt/camrelay-control/rotate-keys.py            # 全部轮换
sudo python3 /opt/camrelay-control/rotate-keys.py --dry-run   # 先看会改什么
sudo python3 /opt/camrelay-control/rotate-keys.py --keep-view # 保留观看密码，只换推流侧
python3 /opt/camrelay-control/rotate-keys.py --show           # 只读：打印当前凭证 + ServerKey
python3 /opt/camrelay-control/rotate-keys.py --host 1.2.3.4   # 指定公网地址生成 ServerKey
```

脚本做的事：生成新随机凭证 → 备份两份配置 → 改写 5 处 → 写 `credentials.json`(600) →
`daemon-reload` + 重启两个服务 → 自检（服务 active / API 200 / healthz 200 / **旧密码必须 401、新密码 200**）→
打印新凭证和**可直接粘贴给客户端的 ServerKey**。

自检不通过时会打印回滚命令，别急着手工改。

### 5.3 ServerKey 是什么

一段 `CR1-XXXX-XXXX-…` 字符串，里面 zlib 压缩 + base32 编码了：
`主机、5 个端口、推流账号密码、观看账号密码、SRT 两个口令`。
客户端粘贴一次，用 Windows DPAPI 加密保存在 `%APPDATA%\CamRelay\config.dat`，之后不再明文落地。

**发送端和观看端都要更新**——一次轮换意味着所有客户端都得换 key。

### 5.4 当前凭证在哪查

**不要在这份文档里抄凭证**——它会立刻过期。权威来源只有两个：

```bash
# 推荐：一条命令打印当前全部凭证 + 可直接粘贴的 ServerKey
python3 /opt/camrelay-control/rotate-keys.py --show

# 或者直接看明文记录
sudo cat /opt/camrelay-control/credentials.json
```

`--show` 是只读的，不需要 sudo。它优先读 `credentials.json`（权限 600，
属主是执行轮换的那个用户），读不到就退回 `systemd` 单元里的明文。

> 注意：`systemctl show camrelay-control -p Environment` 普通用户也能看到控制服务的
> 明文账号密码（systemd 的 Environment= 不是秘密存储）。要更严格就用
> `EnvironmentFile=` 指向一个 600 的文件，或者只依赖 `credentials.json`。

## 7. 密钥轮换后的验证（别只信自检）

```bash
# 1) 服务在跑
systemctl is-active mediamtx camrelay-control

# 2) 有人推流时能看到 path
curl -s http://127.0.0.1:9997/v3/paths/list | head -c 400

# 3) 控制服务活着（无需鉴权）
curl -s http://127.0.0.1:8443/healthz

# 4) 鉴权是按新密码生效的：旧密码应 401
curl -s -o /dev/null -w '%{http_code}\n' -u 'view:<旧观看密码>' \
  'http://127.0.0.1:8443/api/v1/state?camcode=TEST'
```

真实链路验证（在任意一台装了 ffmpeg 的机器上，用新 ServerKey 解出来的 URL）：

```bash
# 推：合成画面推到云端
ffmpeg -re -f lavfi -i testsrc2=size=1280x720:rate=30 \
  -f lavfi -i sine=frequency=440 \
  -c:v libx264 -preset ultrafast -tune zerolatency -b:v 900k -g 30 \
  -c:a aac -b:a 64k -t 30 -f mpegts \
  'srt://SERVER_IP:8890?mode=caller&pkt_size=1316&streamid=publish:live/TESTCAM1:pub:<推流密码>&passphrase=<推流口令>&pbkeylen=32'

# 拉：RTSP（注意是 TCP）
ffmpeg -rtsp_transport tcp -i 'rtsp://view:<观看密码>@SERVER_IP:8554/live/TESTCAM1' -t 8 -c copy -y out.flv

# 反向验证加密生效：用旧口令推，必须失败（Error opening output files: I/O error）
```

---

## 8. 日常运维

```bash
# 谁在推流 / 那条流在线
curl -s http://127.0.0.1:9997/v3/paths/list | python3 -m json.tool | head -40

# 某一路到底有没有人在推（聊天室的"在线/未推流"就是靠这个判的）
curl -s -u 'any:' 'http://127.0.0.1:9997/v3/paths/get/live/<path>'
# 在推 -> {"name":"live/xxx","online":true,...}
# 没推 -> {"status":"error","error":"path not found"}   ← 404 是正常的

# 某个 CamCode 的远程唤醒状态
curl -s -u 'view:<观看密码>' 'http://127.0.0.1:8443/api/v1/state?camcode=A2B3C4D5'

# 资源占用（正常情况下 mediamtx CPU < 5%，控制服务 0%）
ps -o pid,pcpu,pmem,rss,etime,cmd -p "$(pgrep -d, -f mediamtx)"

# 端口监听
ss -tlnp | grep -E '8443|8554|8888|8889|1935|9997'
ss -ulnp | grep -E '8890|8189'

# 磁盘（录制不落这里，正常不该涨）
df -h /
```

### 改了 cloud/*.py 之后怎么重启（**必须清 pycache**）

```bash
sudo rm -rf /opt/camrelay-control/__pycache__
sudo systemctl restart camrelay-control
systemctl is-active camrelay-control
```

> **踩过的坑**：只 `restart` 不清 `__pycache__`，Python 可能继续加载旧字节码，
> 表现是「代码明明改了、行为完全没变」。排查聊天室推流检测时在这上面浪费过一轮，
> 一度误判成逻辑错误。**凡是改了 `cloud/` 下的 .py，一律先清缓存再重启。**


### 升级 MediaMTX

```bash
sudo systemctl stop mediamtx
cd /tmp && wget https://github.com/bluenviron/mediamtx/releases/download/v1.22.0/mediamtx_v1.22.0_linux_amd64.tar.gz
sudo cp /opt/mediamtx/mediamtx /opt/mediamtx/mediamtx.old
sudo tar -xzf mediamtx_v1.22.0_linux_amd64.tar.gz -C /tmp
sudo install -m 0755 /tmp/mediamtx /opt/mediamtx/mediamtx
sudo systemctl start mediamtx && journalctl -u mediamtx -n 30 --no-pager
```

> 这台机器 `curl` 从 GitHub 下载会被截断（拿到 3.4 MB 就断），**要么用 wget 重试，
> 要么本地下好再 `scp`**。之前就是本地下的。

### 迁移到新服务器

1. 新机器装好，`sudo mkdir -p /opt/mediamtx /opt/camrelay-control`
2. 拷这 6 个文件过去：`mediamtx`、`mediamtx.yml`、`server.py`、`rotate-keys.py`、两个 `.service`
3. `mediamtx.yml` 里 `webrtcAdditionalHosts` 改成新公网 IP
4. `systemctl daemon-reload && systemctl enable --now mediamtx camrelay-control`
5. 新机器安全组 + ufw 放行第 4 节的端口
6. `python3 rotate-keys.py --show` 生成新 ServerKey 发给客户端
7. 旧的 SRT 端口是 UDP，别忘了安全组里也选 UDP

---

## 9. 故障排查

| 现象 | 原因 / 处理 |
|---|---|
| 发送端日志 `Connection to srt://... failed: I/O error` | 安全组把 8890 配成了 TCP（应为 **UDP**）；或 ufw 没放行；或 mediamtx 没起 |
| 推流日志 `ERROR:PEER` 或服务端 `closed: passphrase not provided by client` | SRT 口令不一致：客户端 ServerKey 里的 `srt_pub_pass` 与 `mediamtx.yml` 的 `srtPublishPassphrase` 不同 |
| 拉流 `method DESCRIBE failed: 401` | 观看账号密码不对（`ViewKey` 类）或该路径没有推流 |
| 拉流 `method DESCRIBE failed: 404` | 该 CamCode 没人推流。注意 path 是 **小写**（`A2B3C4D5` → `live/a2b3c4d5`） |
| 观看端画面有马赛克/绿块 | 客户端没走 RTSP/TCP。UDP（SRT）无背压会丢包。确认客户端「播放协议」选 RTSP |
| 浏览器 WebRTC 连不上 | `webrtcAdditionalHosts` 里没写公网 IP，或 UDP 8189 没放行 |
| 远程唤醒报 403 `wrong role` | 客户端用的账号角色不对（观看端必须带 `CR_VIEW_AUTH` 那对） |
| 云端一直显示「正在采集」但没画面 | 发送端崩了没回报。服务端有 90 秒 `live_timeout` 兜底会降级成 error；也可 `systemctl restart camrelay-control` |
| `systemctl` 起不来 | `journalctl -u mediamtx -n 50 --no-pager`，常见是 yml 缩进被改坏（YAML 只认空格） |

---

## 10. 安全现状与建议

已经做到的：
- 推流/拉流两套账号，权限分离（`pub` 只能 publish，`view` 只能 read+playback）
- SRT 协议层 AES-256 加密（`pbkeylen=32`）
- MediaMTX API 只监听 127.0.0.1
- 服务以 `ubuntu` 非 root 运行，`NoNewPrivileges=true`、`PrivateTmp=true`
- 控制服务三个接口按角色校验，错角色 403、无凭证 401

建议后续（当前未做）：
- 8443 目前是 **HTTP 明文**。如果控制命令要跨公网传输敏感信息，建议前置 nginx 加 TLS 或改用 frp/ssh 隧道
- 控制服务的明文账号密码写在 systemd 的 `Environment=` 里，`systemctl show -p Environment`
  对普通用户可读。想收紧就改成 `EnvironmentFile=/etc/camrelay-control.env`（600, root）
- HLS(8888) 与 WebRTC(8889) 对公网开放但都要求鉴权，浏览器场景需要 Basic Auth，可考虑关闭
- 定期 `rotate-keys.py` 轮换；人员变动时务必换
- `journalctl --vacuum-time=7d` 定期清日志，磁盘只有 14 GB 余量

---

## 11. 快速重建清单（应急）

```bash
# 1. 二进制
sudo mkdir -p /opt/mediamtx /opt/camrelay-control
#   mediamtx → /opt/mediamtx/mediamtx (chmod +x)
#   mediamtx.yml / server.py / rooms.py / rotate-keys.py → 对应目录

# 2. 服务
sudo tee /etc/systemd/system/mediamtx.service >/dev/null <<'EOF'
[Unit]
Description=MediaMTX streaming relay
After=network-online.target
Wants=network-online.target
[Service]
Type=simple
User=ubuntu
Group=ubuntu
WorkingDirectory=/opt/mediamtx
ExecStart=/opt/mediamtx/mediamtx /opt/mediamtx/mediamtx.yml
Restart=always
RestartSec=3
LimitNOFILE=65536
NoNewPrivileges=true
PrivateTmp=true
[Install]
WantedBy=multi-user.target
EOF

sudo tee /etc/systemd/system/camrelay-control.service >/dev/null <<'EOF'
[Unit]
Description=CamRelay Control Service (remote trigger for camera live)
After=network-online.target
Wants=network-online.target
[Service]
Type=simple
User=ubuntu
Group=ubuntu
WorkingDirectory=/opt/camrelay-control
Environment=CR_LISTEN=0.0.0.0:8443
Environment=CR_STATE=/opt/camrelay-control/state.json
Environment=CR_ROOM_STATE=/opt/camrelay-control/rooms.json
Environment=CR_READ_PROTOCOL=rtsp+tcp
Environment=CR_VIEW_AUTH=view:<观看密码>
Environment=CR_PUB_AUTH=pub:<推流密码>
Environment=CR_DEFAULT_MIN=30
Environment=CR_MAX_MIN=180
ExecStart=/usr/bin/python3 /opt/camrelay-control/server.py
Restart=always
RestartSec=3
NoNewPrivileges=true
PrivateTmp=true
LimitNOFILE=4096
[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now mediamtx camrelay-control

# 3. 防火墙（安全组另行在云控制台配）
for p in 8554 8888 8889 1935 8443; do sudo ufw allow $p/tcp; done
sudo ufw allow 8890/udp && sudo ufw allow 8189/udp && sudo ufw allow 8189/tcp

# 4. 校验
systemctl is-active mediamtx camrelay-control
python3 /opt/camrelay-control/rotate-keys.py --show
```
