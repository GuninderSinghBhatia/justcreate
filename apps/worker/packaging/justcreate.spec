# PyInstaller spec for the desktop app: two executables sharing one bundle.
#   JustCreate(.exe)        the background app (windowed: no console) + `register` / `unregister`
#   justcreate-host(.exe)   the native messaging host (console: the browser talks to it on stdin/stdout)
#
# Build from apps/worker (the packaging/windows/build.ps1 and packaging/macos/build.sh scripts do this):
#   uv run --with pyinstaller pyinstaller packaging/justcreate.spec --noconfirm --distpath build/dist --workpath build/work
#
# Environment read here:
#   CHROME_EXTENSION_ID / EDGE_EXTENSION_ID  → extension.json in the bundle (allowed_origins, external install)
#   MACOS_APP_IDENTITY                       → codesign identity (Developer ID Application), hardened runtime
import json
import os
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_submodules

ROOT = Path(SPECPATH).parent  # apps/worker
sys.path.insert(0, str(ROOT))
from worker.version import APP_NAME, APP_VERSION, HOST_NAME  # noqa: E402

WORK = ROOT / "build"
WORK.mkdir(exist_ok=True)
ids = {"chrome": [i for i in os.environ.get("CHROME_EXTENSION_ID", "").replace(" ", "").split(",") if i],
       "edge": os.environ.get("EDGE_EXTENSION_ID") or None}
(WORK / "extension.json").write_text(json.dumps(ids), "utf-8")

# The desktop app needs none of the AI stack yet (the job handlers still run in the online worker).
EXCLUDES = ["torch", "torchvision", "open_clip", "sklearn", "scipy", "numpy", "anthropic", "groq", "google",
            "rapidocr", "onnxruntime", "cv2",
            "tkinter", "matplotlib", "pytest", "IPython"]
# keyring finds its OS backends through entry points, which PyInstaller doesn't follow.
HIDDEN = collect_submodules("uvicorn") + collect_submodules("keyring.backends") + (
    collect_submodules("win32ctypes") if sys.platform == "win32" else [])
MAC = sys.platform == "darwin"
sign = os.environ.get("MACOS_APP_IDENTITY") if MAC else None
entitlements = str(ROOT / "packaging" / "macos" / "entitlements.plist") if MAC else None
icon_win = ROOT / "packaging" / "windows" / "justcreate.ico"

app_a = Analysis([str(ROOT / "packaging" / "app_main.py")], pathex=[str(ROOT)], hiddenimports=HIDDEN,
                 excludes=EXCLUDES, datas=[(str(WORK / "extension.json"), "."),
                                           (str(ROOT / "worker" / "ui_static"), "worker/ui_static")])
host_a = Analysis([str(ROOT / "packaging" / "host_main.py")], pathex=[str(ROOT)], excludes=EXCLUDES + ["fastapi", "uvicorn"])

app_exe = EXE(PYZ(app_a.pure), app_a.scripts, [], exclude_binaries=True, name=APP_NAME, console=False,
              icon=str(icon_win) if icon_win.exists() else None, codesign_identity=sign,
              entitlements_file=entitlements)
host_exe = EXE(PYZ(host_a.pure), host_a.scripts, [], exclude_binaries=True, name="justcreate-host", console=True,
               codesign_identity=sign, entitlements_file=entitlements)

coll = COLLECT(app_exe, app_a.binaries, app_a.datas, host_exe, host_a.binaries, host_a.datas, name=APP_NAME)

if MAC:
    app = BUNDLE(coll, name=f"{APP_NAME}.app", bundle_identifier=HOST_NAME, version=APP_VERSION,
                 codesign_identity=sign, entitlements_file=entitlements,
                 info_plist={"LSUIElement": True,  # background app: no Dock icon
                             "CFBundleShortVersionString": APP_VERSION, "NSHighResolutionCapable": True})
