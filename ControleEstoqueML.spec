# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller specification for Windows windowed (.exe) build without console window."""

import sys
import tomllib
from pathlib import Path
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

ROOT = Path(SPECPATH).resolve()
SRC = ROOT / "src"
WEB_DIR = SRC / "ml_inventory" / "adapters" / "web"

with (ROOT / "pyproject.toml").open("rb") as _fh:
    _proj_version = str(tomllib.load(_fh)["project"]["version"])
_ver_parts = tuple(int(p) for p in (_proj_version.split("-")[0].split(".") + ["0", "0", "0"])[:4])

_version_info = None
if sys.platform == "win32":
    from PyInstaller.utils.win32.versioninfo import (
        FixedFileInfo,
        StringFileInfo,
        StringStruct,
        StringTable,
        VSVersionInfo,
        VarFileInfo,
        VarStruct,
    )

    _version_info = VSVersionInfo(
        ffi=FixedFileInfo(
            filevers=_ver_parts,
            prodvers=_ver_parts,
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
                        "041604B0",
                        [
                            StringStruct("CompanyName", "CEFML — Controle de Estoque e Finanças Mercado Livre"),
                            StringStruct("FileDescription", "CEFML — Controle de Estoque e Finanças Mercado Livre"),
                            StringStruct("FileVersion", f"{_proj_version}.0"),
                            StringStruct("InternalName", "ControleEstoqueML"),
                            StringStruct("OriginalFilename", "ControleEstoqueML.exe"),
                            StringStruct("ProductName", "CEFML — Controle de Estoque e Finanças Mercado Livre"),
                            StringStruct("ProductVersion", _proj_version),
                        ],
                    )
                ]
            ),
            VarFileInfo([VarStruct("Translation", [1046, 1200])]),
        ],
    )

datas = [
    (str(WEB_DIR / "static"), "ml_inventory/adapters/web/static"),
    (str(WEB_DIR / "templates"), "ml_inventory/adapters/web/templates"),
]
datas += collect_data_files("tzdata")

hiddenimports = [
    "tzdata",
    "zoneinfo",
    "uvicorn.logging",
    "uvicorn.loops",
    "uvicorn.loops.auto",
    "uvicorn.protocols",
    "uvicorn.protocols.http",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.websockets",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.lifespan",
    "uvicorn.lifespan.on",
    "multipart",
    "python_multipart",
    "python_calamine",
    "openpyxl",
]
hiddenimports += collect_submodules("ml_inventory")

a = Analysis(
    [str(SRC / "ml_inventory" / "launcher.py")],
    pathex=[str(SRC)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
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
    name="ControleEstoqueML",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,  # Windowed mode: no black console terminal window on Windows
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    version=_version_info,
)
