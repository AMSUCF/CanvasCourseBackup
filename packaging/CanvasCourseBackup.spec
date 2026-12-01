# PyInstaller build recipe.  Build with:  pyinstaller --noconfirm packaging/CanvasCourseBackup.spec
#
# macOS   -> dist/Canvas Course Backup.app   (folder-style app bundle, universal2 if the
#                                             Python used is the python.org universal2 build)
# Windows -> dist/CanvasCourseBackup.exe      (single file)
#
# Optional macOS signing: set MACOS_SIGN_IDENTITY to a "Developer ID Application: ..." identity.

import os
import re
import sys
from pathlib import Path

ROOT = Path(SPECPATH).resolve().parent
VERSION = re.search(r'VERSION = "([^"]+)"', (ROOT / "canvas_backup" / "__init__.py").read_text()).group(1)
APP_NAME = "Canvas Course Backup"

a = Analysis(
    [str(ROOT / "run.py")],
    pathex=[str(ROOT)],
    datas=[(str(ROOT / "canvas_backup" / "static"), "canvas_backup/static")],
    hiddenimports=["truststore", "certifi", "websocket"],
    excludes=["unittest", "pydoc", "test", "tests", "playwright"],
    noarchive=False,
)
pyz = PYZ(a.pure)

if sys.platform == "darwin":
    sign_identity = os.environ.get("MACOS_SIGN_IDENTITY") or None
    exe = EXE(
        pyz, a.scripts, [],
        exclude_binaries=True,
        name=APP_NAME,
        console=False,
        target_arch=os.environ.get("MACOS_TARGET_ARCH", "universal2"),
        codesign_identity=sign_identity,
        entitlements_file=str(ROOT / "packaging" / "entitlements.plist") if sign_identity else None,
    )
    coll = COLLECT(exe, a.binaries, a.datas, name=APP_NAME)
    app = BUNDLE(
        coll,
        name=f"{APP_NAME}.app",
        bundle_identifier="io.github.canvas-course-backup",
        version=VERSION,
        info_plist={
            "CFBundleDisplayName": APP_NAME,
            "CFBundleShortVersionString": VERSION,
            "NSHighResolutionCapable": True,
            "LSMinimumSystemVersion": "11.0",
        },
    )
else:
    exe = EXE(
        pyz, a.scripts, a.binaries, a.datas, [],
        name="CanvasCourseBackup",
        console=False,
        upx=False,  # compressed executables trip antivirus scanners more often
    )
