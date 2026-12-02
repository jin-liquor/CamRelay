"""本地离线验证 rotate-keys.py 的改写逻辑（不改真机、不联网）。"""
import importlib.util
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent / "cloud"
spec = importlib.util.spec_from_file_location("rk", HERE / "rotate-keys.py")
rk = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rk)

MTX = """logLevel: info
api: yes
apiAddress: 127.0.0.1:9997
authMethod: internal
authInternalUsers:
  # 推流账号
  - user: pub
    pass: sha256:PLACEHOLDER_PUB_HASH
    ips: []
    permissions:
      - action: publish
  # 拉流账号
  - user: view
    pass: sha256:PLACEHOLDER_VIEW_HASH
    ips: []
    permissions:
      - action: read
      - action: playback
  - user: any
    pass:
    ips: ['127.0.0.1', '::1']
    permissions:
      - action: api
webrtcAdditionalHosts: [203.0.113.9]
pathDefaults:
  record: no
  srtPublishPassphrase: OLDPASSPHRASEpub00000000000000000
  srtReadPassphrase: OLDPASSPHRASEread0000000000000000
paths:
  all_others:
"""

UNIT = """[Service]
User=ubuntu
Environment=CR_LISTEN=0.0.0.0:8443
Environment=CR_STATE=/opt/camrelay-control/state.json
Environment=CR_VIEW_AUTH=view:OldViewPass
Environment=CR_PUB_AUTH=pub:OldPubPass
ExecStart=/usr/bin/python3 /opt/camrelay-control/server.py
"""

fails = []


def check(name, cond, extra=""):
    print(f"  {'PASS' if cond else 'FAIL'} {name}{('  ' + extra) if extra and not cond else ''}")
    if not cond:
        fails.append(name)


print("[1] 密码/口令生成")
p1, p2 = rk.new_password(), rk.new_password()
check("密码长度 20", len(p1) == 20, str(len(p1)))
check("密码两次不同", p1 != p2)
check("密码不含易混字符", not any(c in p1 for c in "0O1lI"), p1)
pp = rk.new_passphrase()
check("SRT 口令长度 32", len(pp) == 32, str(len(pp)))
check("SRT 口令纯字母数字", pp.isalnum() and pp.isascii())

print("\n[2] sha256 哈希与 MediaMTX 现有值一致")
check("推流密码 sha256 格式匹配",
      rk.sha256_hash("OldPubPass") == "sha256:" + rk.base64.b64encode(rk.hashlib.sha256(b"OldPubPass").digest()).decode())
check("观看密码 sha256 格式匹配",
      rk.sha256_hash("OldViewPass") == "sha256:" + rk.base64.b64encode(rk.hashlib.sha256(b"OldViewPass").digest()).decode())

print("\n[3] mediamtx.yml 改写")
new_mtx, ch = rk.rewrite_mediamtx(MTX, "NEWVIEWpw", "NEWPUBpw", "A" * 32, "B" * 32)
check("改动 4 处", len(ch) == 4, str(ch))
check("pub pass 已换", rk.sha256_hash("NEWPUBpw") in new_mtx)
check("view pass 已换", rk.sha256_hash("NEWVIEWpw") in new_mtx)
check("旧哈希已消失", "OLDPASSPHRASE" not in new_mtx and rk.sha256_hash("OldPubPass") not in new_mtx)
check("srtPublishPassphrase 已换", "srtPublishPassphrase: " + "A" * 32 in new_mtx)
check("srtReadPassphrase 已换", "srtReadPassphrase: " + "B" * 32 in new_mtx)
check("any 的 pass 未被改坏", new_mtx.count("    pass:\n") == 1, repr(new_mtx[new_mtx.find("- user: any"):][:120]))
check("注释保留", "# 推流账号" in new_mtx and "# 拉流账号" in new_mtx)
check("其他配置未动", "webrtcAdditionalHosts: [203.0.113.9]" in new_mtx and "record: no" in new_mtx)
check("权限块未动", new_mtx.count("- action: read") == 1 and new_mtx.count("- action: publish") == 1)

print("\n[4] systemd 单元改写")
new_unit, ch2 = rk.rewrite_unit(UNIT, "view:NEWVIEWpw", "pub:NEWPUBpw")
check("改动 2 处", len(ch2) == 2, str(ch2))
check("CR_VIEW_AUTH 已换", "Environment=CR_VIEW_AUTH=view:NEWVIEWpw" in new_unit)
check("CR_PUB_AUTH 已换", "Environment=CR_PUB_AUTH=pub:NEWPUBpw" in new_unit)
check("其他 Env 未动", "Environment=CR_LISTEN=0.0.0.0:8443" in new_unit)

print("\n[5] 缺失项自动补写")
unit2 = UNIT.replace("Environment=CR_PUB_AUTH=pub:OldPubPass\n", "")
new_unit2, ch3 = rk.rewrite_unit(unit2, "view:x", "pub:y")
check("识别需补写", any("补写" in c for c in ch3), str(ch3))
check("补写后存在", "Environment=CR_PUB_AUTH=pub:y" in new_unit2)

print("\n[6] ServerKey 编解码往返")
d = dict(host="203.0.113.9", srt_port=8890, rtsp_port=8554, rtmp_port=1935,
         hls_port=8888, ctrl_port=8443, pub_user="pub", pub_pw="PUBpw12345678901234",
         view_user="view", view_pw="VIEWpw1234567890123", srt_pub_pass="P" * 32,
         srt_read_pass="R" * 32, name="203.0.113.9")
key = rk.encode_server_key(d)
back = rk.decode_server_key(key)
check("前缀 CR1-", key.startswith("CR1-"))
check("往返 host", back["h"] == "203.0.113.9")
check("往返 pub_pw", back["p"] == "PUBpw12345678901234")
check("往返 view_pw", back["q"] == "VIEWpw1234567890123")
check("往返 srt 口令", back["a"] == "P" * 32 and back["b"] == "R" * 32)
check("往返端口", (back["s"], back["r"], back["t"], back["l"], back["c"]) == (8890, 8554, 1935, 8888, 8443))

print("\n[7] 与客户端 credentials.py 互操作")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from camrelay.credentials import decode_server_key as cli_decode
cc = cli_decode(key)
check("客户端能解服务器生成的 key", cc.host == "203.0.113.9" and cc.pub_pw == "PUBpw12345678901234")
check("客户端解出 srt 口令", cc.srt_pub_pass == "P" * 32)
check("客户端解出 ctrl_port", cc.ctrl_port == 8443)

print("\n[8] public_host 容错")
txt = "webrtcAdditionalHosts: [1.2.3.4]\n"
import re as _re
m = _re.search(r"^\s*webrtcAdditionalHosts:\s*\[([^\]]*)\]", txt, _re.M)
check("能从配置抠出公网 IP", m and m.group(1).strip() == "1.2.3.4")

print("\n" + ("ALL PASS" if not fails else f"FAILED: {fails}"))
sys.exit(1 if fails else 0)
