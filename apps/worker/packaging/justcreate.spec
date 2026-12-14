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

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

ROOT = Path(SPECPATH).parent  # apps/worker
sys.path.insert(0, str(ROOT))
from worker.version import APP_NAME, APP_VERSION, HOST_NAME  # noqa: E402

WORK = ROOT / "build"
WORK.mkdir(exist_ok=True)
ids = {"chrome": [i for i in os.environ.get("CHROME_EXTENSION_ID", "").replace(" ", "").split(",") if i],
       "edge": os.environ.get("EDGE_EXTENSION_ID") or None}
(WORK / "extension.json").write_text(json.dumps(ids), "utf-8")

# The desktop app runs the AI pipeline (numpy, scikit-learn, the provider SDKs) and OCR (rapidocr +
# onnxruntime + OpenCV, ~200 MB: fonts from pixels for the Font Tool and for every DESIGN.md, which
# otherwise only DOM captures would have). Not the heaviest local model: CLIP (torch, ~1 GB;
# clustering falls back to tags and captions, worker/embed.py NoClip).
# UMAP (numba + llvmlite, ~60 MB) is left out too: clustering then groups on the distance itself
# (cluster._stable_groups' fallback). timm comes with open_clip and is only for STRUCTURE_MODEL.
EXCLUDES = ["torch", "torchvision", "open_clip", "timm",
            "umap", "numba", "llvmlite", "pynndescent",
            "tkinter", "matplotlib", "pytest", "IPython"]
# The host needs none of it.
HOST_EXCLUDES = EXCLUDES + ["numpy", "sklearn", "scipy", "anthropic", "groq", "google", "rapidocr", "onnxruntime", "cv2"]
# keyring finds its OS backends through entry points, which PyInstaller doesn't follow.
HIDDEN = collect_submodules("rapidocr") + collect_submodules("uvicorn") + collect_submodules("keyring.backends") + (
    collect_submodules("win32ctypes") if sys.platform == "win32" else [])
# The app window (worker/ui.py open_window): pywebview picks its backend at run time.
HIDDEN += {"win32": ["webview.platforms.edgechromium", "webview.platforms.winforms", "clr"],
           "darwin": ["webview.platforms.cocoa"]}.get(sys.platform, [])
MAC = sys.platform == "darwin"
sign = os.environ.get("MACOS_APP_IDENTITY") if MAC else None
entitlements = str(ROOT / "packaging" / "macos" / "entitlements.plist") if MAC else None
icon_win = ROOT / "packaging" / "windows" / "justcreate.ico"
BOARD_APP = ROOT / "worker" / "ui_board_app"
if not (BOARD_APP / "index.html").exists():
    raise SystemExit("the board page isn't built: npm run build -w desktop-board (from the repo root)")

app_a = Analysis([str(ROOT / "packaging" / "app_main.py")], pathex=[str(ROOT)], hiddenimports=HIDDEN,
                 excludes=EXCLUDES, datas=[(str(WORK / "extension.json"), "."),
                                           (str(ROOT / "worker" / "ui_static"), "worker/ui_static"),
                                           # The canvas board (apps/desktop-board, built by build.ps1 / build.sh first).
                                           (str(BOARD_APP), "worker/ui_board_app")]
                       # rapidocr's config.yaml, default_models.yaml and its .onnx models (inside the package).
                       + collect_data_files("rapidocr"))
host_a = Analysis([str(ROOT / "packaging" / "host_main.py")], pathex=[str(ROOT)], excludes=HOST_EXCLUDES + ["fastapi", "uvicorn"])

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
