#!/usr/bin/env python3
"""CamRelay 云端密钥轮换 / ServerKey 生成工具。

为什么需要它
------------
云端一共有 **5 处** 凭证，必须同步修改，漏一处客户端就连不上，而且症状各不相同
（SRT 报 ERROR:PEER、RTSP 报 401、控制服务报 403）。手工改极容易漏：

  1. /opt/mediamtx/mediamtx.yml  authInternalUsers[pub].pass   ← sha256 哈希
  2. /opt/mediamtx/mediamtx.yml  authInternalUsers[view].pass  ← sha256 哈希
  3. /opt/mediamtx/mediamtx.yml  srtPublishPassphrase           ← 明文 AES 口令
  4. /opt/mediamtx/mediamtx.yml  srtReadPassphrase              ← 明文 AES 口令
  5. /etc/systemd/system/camrelay-control.service  CR_VIEW_AUTH / CR_PUB_AUTH ← 明文

本脚本一次改完这 5 处，备份旧文件、重启两个服务、自检端口与接口，
最后打印新凭证和可直接粘贴给客户端的 ServerKey。

用法
----
    sudo python3 /opt/camrelay-control/rotate-keys.py            # 轮换全部密钥
    sudo python3 /opt/camrelay-control/rotate-keys.py --dry-run  # 只看会改什么
    python3 /opt/camrelay-control/rotate-keys.py --show          # 只打印当前凭证与 ServerKey
    sudo python3 /opt/camrelay-control/rotate-keys.py --keep-view  # 保留观看端密码，只换其余
    python3 /opt/camrelay-control/rotate-keys.py --host 1.2.3.4  # 生成 ServerKey 时用指定公网地址

历史明文凭证记录在 /opt/camrelay-control/credentials.json（权限 600），
因为 mediamtx.yml 里存的是 sha256 哈希、无法反推原文。
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import secrets
import shutil
import string
import subprocess
import sys
import time
from pathlib import Path

MTX_YML = Path("/opt/mediamtx/mediamtx.yml")
SVC_UNIT = Path("/etc/systemd/system/camrelay-control.service")
CRED_JSON = Path("/opt/camrelay-control/credentials.json")

# 端口（与 mediamtx.yml / 控制服务保持一致，轮换后不变）
PORTS = dict(srt=8890, rtsp=8554, rtmp=1935, hls=8888, ctrl=8443)

ALNUM = string.ascii_letters + string.digits


def die(msg: str, code: int = 1) -> None:
    print(f"\n[错误] {msg}", file=sys.stderr)
    sys.exit(code)


def info(msg: str) -> None:
    print(f"  {msg}")


# --------------------------------------------------------------------------- #
# 凭证生成
# --------------------------------------------------------------------------- #
def new_password(n: int = 20) -> str:
    """HTTP Basic 用的账号密码：去掉容易看错的字符，避免粘贴出错。"""
    alphabet = "".join(c for c in ALNUM if c not in "0O1lI")
    return "".join(secrets.choice(alphabet) for _ in range(n))


def new_passphrase(n: int = 32) -> str:
    """SRT AES 口令：必须是 32 字符，客户端固定发 pbkeylen=32。"""
    return "".join(secrets.choice(ALNUM) for _ in range(n))


def sha256_hash(pw: str) -> str:
    """MediaMTX 认可的哈希格式：sha256: + base64(sha256(明文))。"""
    return "sha256:" + base64.b64encode(hashlib.sha256(pw.encode()).digest()).decode()


# --------------------------------------------------------------------------- #
# ServerKey 编解码（与客户端 camrelay/credentials.py 完全一致）
# --------------------------------------------------------------------------- #
KEY_PREFIX = "CR1-"


def encode_server_key(d: dict) -> str:
    import zlib

    payload = {
        "v": 1,
        "h": d["host"],
        "s": d["srt_port"],
        "r": d["rtsp_port"],
        "t": d["rtmp_port"],
        "l": d["hls_port"],
        "c": d["ctrl_port"],
        "u": d["pub_user"],
        "p": d["pub_pw"],
        "w": d["view_user"],
        "q": d["view_pw"],
        "a": d["srt_pub_pass"],
        "b": d["srt_read_pass"],
        "n": d.get("name", ""),
    }
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()
    body = base64.b32encode(zlib.compress(raw, 9)).decode().rstrip("=")
    return KEY_PREFIX + "-".join(body[i:i + 8] for i in range(0, len(body), 8))


def decode_server_key(key: str) -> dict:
    import zlib

    s = "".join(key.split())
    body = s[len(KEY_PREFIX):].replace("-", "").upper()
    body += "=" * (-len(body) % 8)
    return json.loads(zlib.decompress(base64.b32decode(body)).decode())


# --------------------------------------------------------------------------- #
# 读取现状
# --------------------------------------------------------------------------- #
def read_unit_env() -> dict:
    """从 systemd 单元里读明文账号（这是唯一存有明文密码的地方）。"""
    env: dict[str, str] = {}
    if not SVC_UNIT.exists():
        return env
    for line in SVC_UNIT.read_text(encoding="utf-8").splitlines():
        m = re.match(r"\s*Environment=(\w+)=(.*)$", line)
        if m:
            env[m.group(1)] = m.group(2).strip()
    return env


def split_auth(value: str, fallback_user: str) -> tuple[str, str]:
    """'view:Pass' → ('view', 'Pass')。"""
    if ":" in value:
        u, _, p = value.partition(":")
        return u, p
    return fallback_user, value


def read_passphrases() -> tuple[str, str]:
    pub = ref = ""
    if MTX_YML.exists():
        txt = MTX_YML.read_text(encoding="utf-8")
        m = re.search(r"^\s*srtPublishPassphrase:\s*(\S+)\s*$", txt, re.M)
        if m:
            pub = m.group(1)
        m = re.search(r"^\s*srtReadPassphrase:\s*(\S+)\s*$", txt, re.M)
        if m:
            ref = m.group(1)
    return pub, ref


def current_creds() -> dict:
    """优先级：credentials.json > systemd 单元明文 > 内置初始值。"""
    env = read_unit_env()
    view_user, view_pw = split_auth(env.get("CR_VIEW_AUTH", "view:CHANGE_ME"), "view")
    pub_user, pub_pw = split_auth(env.get("CR_PUB_AUTH", "pub:CHANGE_ME"), "pub")
    srt_pub, srt_read = read_passphrases()

    cred = {
        "view_user": view_user,
        "view_pw": view_pw,
        "pub_user": pub_user,
        "pub_pw": pub_pw,
        "srt_pub_pass": srt_pub,
        "srt_read_pass": srt_read,
    }
    if CRED_JSON.exists():
        try:
            saved = json.loads(CRED_JSON.read_text(encoding="utf-8"))
            for k in list(cred):
                if saved.get(k):
                    cred[k] = saved[k]
        except Exception as e:  # 记录坏了就退回单元里的值，不阻断
            info(f"提示：{CRED_JSON} 读取失败（{e}），改用 systemd 单元里的明文")
    return cred


def public_host() -> str:
    """取本机公网地址：优先已写进 mediamtx.yml 的 webrtcAdditionalHosts。"""
    if MTX_YML.exists():
        txt = MTX_YML.read_text(encoding="utf-8")
        m = re.search(r"^\s*webrtcAdditionalHosts:\s*\[([^\]]*)\]", txt, re.M)
        if m:
            for part in m.group(1).split(","):
                v = part.strip().strip("'\"")
                if v:
                    return v
    try:
        out = subprocess.run(["hostname", "-I"], capture_output=True, text=True, timeout=5)
        for ip in out.stdout.split():
            if not ip.startswith(("10.", "127.", "172.", "192.168.")):
                return ip
    except Exception:
        pass
    return "127.0.0.1"


# --------------------------------------------------------------------------- #
# 改写配置
# --------------------------------------------------------------------------- #
def rewrite_mediamtx(txt: str, view_pw: str, pub_pw: str,
                     srt_pub: str, srt_read: str) -> tuple[str, list[str]]:
    """按行改，保留注释与缩进；返回 (新内容, 改动说明)。"""
    changes: list[str] = []
    lines = txt.splitlines(keepends=True)
    section = ""          # 当前处于哪个 user 块
    out: list[str] = []
    for line in lines:
        stripped = line.strip()

        m = re.match(r"^\s*-\s*user:\s*(\S+)\s*$", stripped)
        if m:
            section = m.group(1).strip("'\"")
        elif stripped.startswith("permissions:") or re.match(r"^-\s*action:", stripped):
            pass

        if re.match(r"^\s*pass:", line) and section in ("pub", "view"):
            indent = line[: len(line) - len(line.lstrip())]
            newpw = pub_pw if section == "pub" else view_pw
            out.append(f"{indent}pass: {sha256_hash(newpw)}\n")
            changes.append(f"authInternalUsers[{section}].pass → sha256 已更新")
            continue

        if re.match(r"^\s*srtPublishPassphrase:", line):
            indent = line[: len(line) - len(line.lstrip())]
            out.append(f"{indent}srtPublishPassphrase: {srt_pub}\n")
            changes.append("srtPublishPassphrase 已更新")
            continue

        if re.match(r"^\s*srtReadPassphrase:", line):
            indent = line[: len(line) - len(line.lstrip())]
            out.append(f"{indent}srtReadPassphrase: {srt_read}\n")
            changes.append("srtReadPassphrase 已更新")
            continue

        out.append(line)
    return "".join(out), changes


def rewrite_unit(txt: str, view_auth: str, pub_auth: str) -> tuple[str, list[str]]:
    changes: list[str] = []
    out = []
    seen_view = seen_pub = False
    for line in txt.splitlines(keepends=True):
        if re.match(r"^\s*Environment=CR_VIEW_AUTH=", line):
            out.append(f"Environment=CR_VIEW_AUTH={view_auth}\n")
            changes.append("CR_VIEW_AUTH 已更新")
            seen_view = True
            continue
        if re.match(r"^\s*Environment=CR_PUB_AUTH=", line):
            out.append(f"Environment=CR_PUB_AUTH={pub_auth}\n")
            changes.append("CR_PUB_AUTH 已更新")
            seen_pub = True
            continue
        out.append(line)
    extra = []
    if not seen_view:
        extra.append(f"Environment=CR_VIEW_AUTH={view_auth}\n")
        changes.append("CR_VIEW_AUTH 已补写")
    if not seen_pub:
        extra.append(f"Environment=CR_PUB_AUTH={pub_auth}\n")
        changes.append("CR_PUB_AUTH 已补写")
    if extra:
        # 插到第一个 Environment= 之前，没有就插到 ExecStart 之前
        txt2 = "".join(out)
        anchor = re.search(r"^\s*Environment=", txt2, re.M) or re.search(r"^\s*ExecStart=", txt2, re.M)
        pos = anchor.start() if anchor else len(txt2)
        txt2 = txt2[:pos] + "".join(extra) + txt2[pos:]
        return txt2, changes
    return "".join(out), changes


# --------------------------------------------------------------------------- #
# 校验
# --------------------------------------------------------------------------- #
def run(cmd: list[str], check: bool = False) -> tuple[int, str]:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        return p.returncode, (p.stdout + p.stderr).strip()
    except Exception as e:
        if check:
            die(f"命令失败：{' '.join(cmd)}：{e}")
        return 1, str(e)


def http_code(url: str, user: str = "", pw: str = "") -> str:
    cmd = ["curl", "-s", "-o", "/dev/null", "-w", "%{http_code}", "--max-time", "5"]
    if user:
        cmd += ["-u", f"{user}:{pw}"]
    cmd.append(url)
    rc, out = run(cmd)
    return out if rc == 0 else "000"


def self_check(cred: dict) -> bool:
    ok = True
    print("\n[自检]")
    for svc in ("mediamtx", "camrelay-control"):
        rc, out = run(["systemctl", "is-active", svc])
        good = out.strip() == "active"
        ok = ok and good
        info(f"{svc:<18} {'active ✓' if good else 'FAILED ✗ ' + out}")

    rc, out = run(["curl", "-s", "--max-time", "5", "http://127.0.0.1:9997/v3/paths/list"])
    api_ok = '"items"' in out or '"itemCount"' in out
    ok = ok and api_ok
    info(f"MediaMTX API      {'200 ✓' if api_ok else 'FAILED ✗'}")

    hz = http_code(f"http://127.0.0.1:{PORTS['ctrl']}/healthz")
    ok = ok and hz == "200"
    info(f"控制服务 /healthz  {hz} {'✓' if hz == '200' else '✗'}")

    # 鉴权是否真的按新密码生效：旧密码应 401，新密码应 200
    base = f"http://127.0.0.1:{PORTS['ctrl']}/api/v1/state?camcode=SELFCHECK"
    c_old = http_code(base, cred["view_user"], cred.get("_old_view_pw", ""))
    c_new = http_code(base, cred["view_user"], cred["view_pw"])
    if cred.get("_old_view_pw"):
        good = c_old != "200" and c_new == "200"
        ok = ok and good
        info(f"控制服务鉴权      旧密码 {c_old} / 新密码 {c_new} "
             f"{'✓ 已切换' if good else '✗ 未按预期生效'}")
    return ok


# --------------------------------------------------------------------------- #
def print_creds(cred: dict, host: str) -> str:
    key = encode_server_key({
        "host": host,
        "srt_port": PORTS["srt"], "rtsp_port": PORTS["rtsp"],
        "rtmp_port": PORTS["rtmp"], "hls_port": PORTS["hls"],
        "ctrl_port": PORTS["ctrl"],
        "pub_user": cred["pub_user"], "pub_pw": cred["pub_pw"],
        "view_user": cred["view_user"], "view_pw": cred["view_pw"],
        "srt_pub_pass": cred["srt_pub_pass"], "srt_read_pass": cred["srt_read_pass"],
        "name": f"{host}",
    })
    print("\n" + "=" * 72)
    print("当前生效的凭证")
    print("=" * 72)
    print(f"  服务器        {host}")
    print(f"  SRT 推流端口  {PORTS['srt']} (UDP)   RTSP {PORTS['rtsp']}   HLS {PORTS['hls']}   控制 {PORTS['ctrl']}")
    print(f"  推流账号      {cred['pub_user']} / {cred['pub_pw']}")
    print(f"  观看账号      {cred['view_user']} / {cred['view_pw']}")
    print(f"  SRT 推流口令  {cred['srt_pub_pass']}")
    print(f"  SRT 拉流口令  {cred['srt_read_pass']}")
    print("\n客户端「服务器密钥」——点界面右上角「服务器密钥…」整段粘贴：\n")
    print(key)
    print("\n" + "=" * 72)
    # 立刻回解，确认客户端一定能解析
    got = decode_server_key(key)
    if got["p"] != cred["pub_pw"] or got["a"] != cred["srt_pub_pass"]:
        die("ServerKey 往返校验失败，请把上面的报错连同输出一起反馈")
    print(f"（ServerKey 长度 {len(key)} 字符，已往返校验通过）")
    return key


def main() -> int:
    ap = argparse.ArgumentParser(description="CamRelay 云端密钥轮换 / ServerKey 生成")
    ap.add_argument("--dry-run", action="store_true", help="只显示将要做的改动，不落盘不重启")
    ap.add_argument("--show", action="store_true", help="只打印当前凭证与 ServerKey")
    ap.add_argument("--keep-view", action="store_true", help="保留观看端密码，只轮换推流侧与 SRT 口令")
    ap.add_argument("--host", default="", help="生成 ServerKey 时使用的公网地址")
    ap.add_argument("--no-restart", action="store_true", help="改完配置但不重启服务")
    args = ap.parse_args()

    if os.geteuid() != 0 and not args.show and not args.dry_run:
        die("需要 root 权限改配置与重启服务，请用 sudo 运行")

    host = args.host or public_host()
    old = current_creds()

    if args.show:
        print_creds(old, host)
        print("\n提示：--show 只读，不修改任何文件。要换密钥请 sudo 运行本脚本。")
        return 0

    if not MTX_YML.exists():
        die(f"找不到 {MTX_YML}，MediaMTX 没装？")
    if not SVC_UNIT.exists():
        die(f"找不到 {SVC_UNIT}，控制服务没装？")

    new = dict(old)
    new["pub_pw"] = new_password()
    new["srt_pub_pass"] = new_passphrase()
    new["srt_read_pass"] = new_passphrase()
    if not args.keep_view:
        new["view_pw"] = new_password()
    new["_old_view_pw"] = old["view_pw"]

    stamp = time.strftime("%Y%m%d_%H%M%S")
    print(f"\n[1/4] 生成新凭证（时间戳 {stamp}）")
    info(f"推流账号 {old['pub_user']}：密码已更换")
    info(f"观看账号 {old['view_user']}：{'密码保持不变（--keep-view）' if args.keep_view else '密码已更换'}")
    info("SRT 推流/拉流口令：均已更换（32 字符，pbkeylen=32）")

    mtx_txt = MTX_YML.read_text(encoding="utf-8")
    new_mtx, ch1 = rewrite_mediamtx(
        mtx_txt, new["view_pw"], new["pub_pw"], new["srt_pub_pass"], new["srt_read_pass"])
    unit_txt = SVC_UNIT.read_text(encoding="utf-8")
    new_unit, ch2 = rewrite_unit(
        unit_txt,
        f"{new['view_user']}:{new['view_pw']}",
        f"{new['pub_user']}:{new['pub_pw']}")

    print("\n[2/4] 将要修改的配置项")
    for c in ch1 + ch2:
        info(c)
    if len(ch1) != 4:
        die(f"mediamtx.yml 只匹配到 {len(ch1)} 处（应为 4 处），配置格式可能被改过，请人工检查后重试")

    if args.dry_run:
        print("\n--dry-run：以上改动未落盘、未重启服务。")
        return 0

    print("\n[3/4] 备份并写入")
    shutil.copy2(MTX_YML, MTX_YML.with_suffix(f".yml.bak.{stamp}"))
    info(f"备份 {MTX_YML}.bak.{stamp}")
    shutil.copy2(SVC_UNIT, SVC_UNIT.with_suffix(f".service.bak.{stamp}"))
    info(f"备份 {SVC_UNIT}.bak.{stamp}")

    tmp = MTX_YML.with_suffix(".yml.tmp")
    tmp.write_text(new_mtx, encoding="utf-8")
    tmp.replace(MTX_YML)
    info(f"写入 {MTX_YML}")

    tmp2 = SVC_UNIT.with_suffix(".service.tmp")
    tmp2.write_text(new_unit, encoding="utf-8")
    tmp2.replace(SVC_UNIT)
    info(f"写入 {SVC_UNIT}")

    CRED_JSON.parent.mkdir(parents=True, exist_ok=True)
    rec = {k: new[k] for k in ("view_user", "view_pw", "pub_user", "pub_pw",
                               "srt_pub_pass", "srt_read_pass")}
    CRED_JSON.write_text(json.dumps(rec, indent=2, ensure_ascii=False), encoding="utf-8")
    os.chmod(CRED_JSON, 0o600)
    # 归给发起 sudo 的那个用户：否则 `--show`（非 root）读不到，会误报"读取失败"
    uid, gid = os.environ.get("SUDO_UID"), os.environ.get("SUDO_GID")
    if uid and gid:
        try:
            os.chown(CRED_JSON, int(uid), int(gid))
        except OSError:
            pass
    info(f"明文记录 {CRED_JSON}（权限 600，这是唯一能反查明文的地方）")

    print("\n[4/4] 重启服务并自检")
    if args.no_restart:
        info("--no-restart：跳过重启，改动将在下次重启后生效")
    else:
        run(["systemctl", "daemon-reload"])
        rc1, o1 = run(["systemctl", "restart", "mediamtx"])
        info(f"restart mediamtx：{'ok' if rc1 == 0 else o1}")
        rc2, o2 = run(["systemctl", "restart", "camrelay-control"])
        info(f"restart camrelay-control：{'ok' if rc2 == 0 else o2}")
        time.sleep(2.5)
        if not self_check(new):
            print("\n[警告] 自检未全部通过。配置已改，可先看日志：")
            print("  journalctl -u mediamtx -n 50 --no-pager")
            print("  journalctl -u camrelay-control -n 50 --no-pager")
            print(f"  回滚：cp {MTX_YML}.bak.{stamp} {MTX_YML} && "
                  f"cp {SVC_UNIT}.bak.{stamp} {SVC_UNIT} && "
                  "systemctl daemon-reload && systemctl restart mediamtx camrelay-control")
            return 2

    print_creds(new, host)
    print("\n下一步：把上面那段 ServerKey 粘到每台客户端（发送端与观看端都要换）。")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n已取消")
        sys.exit(130)
