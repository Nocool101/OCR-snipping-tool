# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置：把工具打成单文件 exe（dist/screenshot-ocr.exe）。

用 build.ps1 运行；也可手动：
    python -m PyInstaller --noconfirm --clean packaging/screenshot-ocr.spec
"""

import sys
from pathlib import Path

ROOT = Path(SPECPATH).parent
ICON = ROOT / "assets" / "app.ico"

# 版本号只有一处来源：ocr_tool/__init__.py 里的 __version__。
sys.path.insert(0, str(ROOT))
from ocr_tool import __version__  # noqa: E402

from PyInstaller.utils.win32.versioninfo import (  # noqa: E402
    FixedFileInfo,
    StringFileInfo,
    StringStruct,
    StringTable,
    VarFileInfo,
    VarStruct,
    VSVersionInfo,
)


def _win_version(version: str) -> VSVersionInfo:
    """把 __version__ 变成 Windows 文件属性里的版本信息。"""
    numbers = [int(part) for part in version.split(".")]
    numbers += [0] * (4 - len(numbers))
    parts = tuple(numbers[:4])
    return VSVersionInfo(
        ffi=FixedFileInfo(
            filevers=parts,
            prodvers=parts,
            mask=0x3F,
            flags=0x0,
            OS=0x40004,
            fileType=0x1,
            subtype=0x0,
            date=(0, 0),
        ),
        kids=[
            StringFileInfo(
                [
                    StringTable(
                        "080404b0",
                        [
                            StringStruct("CompanyName", "screenshot-ocr"),
                            StringStruct("FileDescription", "截图识别"),
                            StringStruct("FileVersion", version),
                            StringStruct("InternalName", "screenshot-ocr"),
                            StringStruct("OriginalFilename", "screenshot-ocr.exe"),
                            StringStruct("ProductName", "截图识别"),
                            StringStruct("ProductVersion", version),
                        ],
                    )
                ]
            ),
            VarFileInfo([VarStruct("Translation", [2052, 1200])]),
        ],
    )

a = Analysis(
    [str(ROOT / "launcher.pyw")],
    pathex=[str(ROOT)],
    binaries=[],
    # app.ico 随包分发，运行时可被 icon.app_icon() 读到（冻结后位于 _MEIPASS/assets）。
    datas=[(str(ICON), "assets")],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter"],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="screenshot-ocr",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(ICON),
    version=_win_version(__version__),
)
