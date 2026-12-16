# -*- mode: python ; coding: utf-8 -*-
# Reproducible AI Manager build: `.venv\Scripts\python build.py`
from pathlib import Path

ROOT = Path(SPECPATH)

a = Analysis(
    [str(ROOT / 'main.py')],
    pathex=[str(ROOT)],
    binaries=[],
    datas=[
        (str(ROOT / 'helpers' / 'claude_statusline_bridge.sh'), 'helpers'),
        (str(ROOT / 'helpers' / 'launch_host.ps1'), 'helpers'),
        (str(ROOT / 'helpers' / 'keep_active_helper.ahk'), 'helpers'),
        (str(ROOT / 'assets' / 'icon.ico'), 'assets'),
    ],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['tkinter', 'unittest', 'pytest', 'PyQt6.QtWebEngineCore', 'PyQt6.QtWebEngineWidgets',
              'PyQt6.QtMultimedia', 'PyQt6.QtQml', 'PyQt6.QtQuick', 'PyQt6.Qt3DCore', 'PyQt6.QtBluetooth'],
    noarchive=False,
    optimize=0,
)
# Not used by this widgets-only, English UI: the software OpenGL fallback
# (Qt Quick/OpenGL only), the PDF image plugin and Qt's translations.
UNUSED = {'opengl32sw.dll', 'qt6pdf.dll', 'qpdf.dll'}
a.binaries = [b for b in a.binaries if Path(b[0]).name.lower() not in UNUSED]
a.datas = [d for d in a.datas if '/qt6/translations/' not in d[0].replace('\\', '/').lower()]
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='AIManagerPublic',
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
    icon=[str(ROOT / 'assets' / 'icon.ico')],
    version=str(ROOT / 'version_info.txt'),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name='AIManagerPublic',
)
