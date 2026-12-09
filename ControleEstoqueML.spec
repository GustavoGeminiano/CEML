# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller specification for Windows windowed (.exe) build without console window."""

from pathlib import Path
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

ROOT = Path(SPECPATH).resolve()
SRC = ROOT / "src"
WEB_DIR = SRC / "ml_inventory" / "adapters" / "web"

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
    [],
    exclude_binaries=True,
    name="ControleEstoqueML",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,  # Windowed mode: no black console terminal window on Windows
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name="ControleEstoqueML",
)
