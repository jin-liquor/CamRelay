# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置。

产物是 **onedir**（目录形式），不是 onefile。原因：
  * 内置的 ffmpeg.exe / ffprobe.exe 各约 106 MB，onefile 会把它们塞进单文件，
    每次启动都要解压 200+ MB 到临时目录，冷启动要十几秒，磁盘也翻倍。
  * onedir 启动是一瞬间，且 ffmpeg 直接从程序目录取，不占额外临时空间。
交付时把整个 dist/CamRelay 目录压成 zip 即可。

ffmpeg 来源：gyan.dev 的 essentials build（比 full build 小一半多，但 libx264 /
aac / dshow / srt / rtsp / tee 全都在，够用）。
"""
import os
from pathlib import Path

HERE = Path(SPECPATH).resolve()

# 内置的 ffmpeg / ffprobe。构建机上的路径用环境变量覆盖，
# 这样 spec 里不写死任何人的本机路径。
FF_DIR = Path(os.environ.get("CAMRELAY_FF_DIR", HERE / "ffmpeg-bin"))
FFMPEG = FF_DIR / "ffmpeg.exe"
FFPROBE = FF_DIR / "ffprobe.exe"

for exe in (FFMPEG, FFPROBE):
    if not exe.is_file():
        raise SystemExit(
            f"缺少 {exe}。请把 ffmpeg.exe / ffprobe.exe 放到 {FF_DIR}，"
            f"或用 CAMRELAY_FF_DIR 指向它们所在的目录。"
        )

a = Analysis(
    ["main.py"],
    pathex=[str(HERE)],
    binaries=[
        (str(FFMPEG), "bin"),
        (str(FFPROBE), "bin"),
    ],
    datas=[],
    hiddenimports=[
        "psutil",
        "sounddevice",
        "numpy",
        "PyQt5.QtCore",
        "PyQt5.QtGui",
        "PyQt5.QtWidgets",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    # 科学计算 / 绘图 / 测试框架一概不要：本项目只用 numpy + PyQt5 + psutil
    excludes=[
        "matplotlib", "scipy", "pandas", "PIL", "IPython", "jupyter",
        "notebook", "pytest", "setuptools", "pip", "tkinter",
        "PyQt5.QtWebEngineWidgets", "PyQt5.QtWebEngineCore", "PyQt5.QtWebEngine",
        "PyQt5.QtMultimedia", "PyQt5.QtMultimediaWidgets", "PyQt5.QtQml",
        "PyQt5.QtQuick", "PyQt5.QtQuickWidgets", "PyQt5.Qt3DCore",
        "PyQt5.QtBluetooth", "PyQt5.QtDesigner", "PyQt5.QtHelp",
        "PyQt5.QtLocation", "PyQt5.QtNfc", "PyQt5.QtPositioning",
        "PyQt5.QtSerialPort", "PyQt5.QtSql", "PyQt5.QtSvg", "PyQt5.QtTest",
        "PyQt5.QtXml", "PyQt5.QtXmlPatterns", "PyQt5.QtSensors",
        "PyQt5.QtWebSockets", "PyQt5.QtWebChannel",
    ],
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="CamRelay",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(HERE / "app.ico") if (HERE / "app.ico").is_file() else None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="CamRelay",
)
