"""Registers the desktop app with the browsers (run by the installer; undone by the uninstaller).

    JustCreate.exe register     # installed app: host manifest, external install, start at login
    JustCreate.exe unregister   # what the uninstaller runs
    uv run python -m worker register --dev     # development: a launcher script runs this checkout
    uv run python -m worker register --dry-run # print what would change, change nothing

What it writes, per user (no admin rights needed), for Chrome and Edge (D3):
- the native messaging host manifest `com.justcreate.app.json` (path → the host executable,
  allowed_origins → our extension ids only), and on Windows the registry value that points to it;
- an external-install entry for the Chrome Web Store extension, so Chrome offers to enable it on its
  next start (Edge too when it has its own Edge Add-ons id);
- start at login (Windows Run key / macOS LaunchAgent), installed app only.

The extension ids come from `extension.json` next to the executables (written by the release
build), or JUSTCREATE_EXTENSION_IDS (comma-separated Chrome ids) / JUSTCREATE_EDGE_EXTENSION_ID.
"""

from __future__ import annotations

import json
import logging
import os
import plistlib
import re
import stat
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from .version import APP_NAME, CHROME_UPDATE_URL, EDGE_UPDATE_URL, HOST_NAME

log = logging.getLogger("worker.install")

_EXTENSION_ID = re.compile(r"^[a-p]{32}$")
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
HOST_KEYS = {"chrome": rf"Software\Google\Chrome\NativeMessagingHosts\{HOST_NAME}",
             "edge": rf"Software\Microsoft\Edge\NativeMessagingHosts\{HOST_NAME}"}
EXTERNAL_KEYS = {"chrome": r"Software\Google\Chrome\Extensions", "edge": r"Software\Microsoft\Edge\Extensions"}
MAC_SUPPORT = {"chrome": "Google/Chrome", "edge": "Microsoft Edge"}
LINUX_CONFIG = {"chrome": "google-chrome", "edge": "microsoft-edge"}
LAUNCH_AGENT = f"{HOST_NAME}.plist"


class InstallError(Exception):
    pass


# ---------- configuration ----------

def bundle_dir() -> Path:
    """Where the installed executables live (the PyInstaller bundle), or None-ish in development."""
    return Path(sys.executable).resolve().parent


def frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def _ids(values) -> list[str]:
    out = []
    for value in values:
        value = str(value).strip()
        if not value:
            continue
        if not _EXTENSION_ID.match(value):
            raise InstallError(f"{value!r} is not an extension id (32 letters a-p)")
        if value not in out:
            out.append(value)
    return out


def _config_file(folder: Path | None) -> Path | None:
    """extension.json: in `folder`, else beside the executables or in the bundle's data folder
    (PyInstaller's _internal on Windows, Contents/Resources via Frameworks on macOS)."""
    folders = [folder] if folder else [bundle_dir(), Path(getattr(sys, "_MEIPASS", bundle_dir()))]
    return next((f / "extension.json" for f in folders if (f / "extension.json").is_file()), None)


def extension_config(folder: Path | None = None) -> dict:
    """{"chrome": [ids], "edge": id | None}: environment first, then extension.json in the bundle."""
    config: dict = {"chrome": [], "edge": None}
    path = _config_file(folder)
    if path is not None:
        try:
            data = json.loads(path.read_text("utf-8"))
        except ValueError as err:
            raise InstallError(f"{path} is not JSON") from err
        config["chrome"] = _ids(data.get("chrome") or [])
        config["edge"] = (_ids([data["edge"]]) or [None])[0] if data.get("edge") else None
    if env := os.environ.get("JUSTCREATE_EXTENSION_IDS"):
        config["chrome"] = _ids(env.split(","))
    if env := os.environ.get("JUSTCREATE_EDGE_EXTENSION_ID"):
        config["edge"] = _ids([env])[0]
    return config


def extension_ids(folder: Path | None = None) -> list[str]:
    """Every id allowed to talk to the host (Chrome Web Store ids + the Edge Add-ons id)."""
    try:
        config = extension_config(folder)
    except InstallError as err:
        log.error("%s", err)
        return []
    return config["chrome"] + ([config["edge"]] if config["edge"] else [])


# ---------- what to write ----------

@dataclass(frozen=True)
class FileEntry:
    path: Path
    content: bytes
    executable: bool = False


@dataclass(frozen=True)
class RegEntry:
    key: str  # under HKEY_CURRENT_USER
    name: str  # "" = the key's default value
    value: str
    remove_key: bool  # unregister deletes the whole key (else only this value)


@dataclass
class Plan:
    files: list[FileEntry]
    registry: list[RegEntry]
    folders: list[Path]  # removed on unregister when empty

    def describe(self) -> list[str]:
        return ([f"write {f.path}" for f in self.files]
                + [f"set HKCU\\{r.key} [{r.name or '(default)'}] = {r.value}" for r in self.registry])


def host_manifest(host_path: Path, ids: list[str]) -> bytes:
    manifest = {"name": HOST_NAME, "description": f"{APP_NAME} desktop app", "path": str(host_path),
                "type": "stdio", "allowed_origins": [f"chrome-extension://{i}/" for i in ids]}
    return (json.dumps(manifest, indent=2) + "\n").encode("utf-8")


def dev_launcher(platform: str, folder: Path) -> FileEntry:
    """A script that runs this checkout's host with this Python (development only)."""
    source = Path(__file__).resolve().parents[1]  # apps/worker
    if platform == "windows":
        body = (f'@echo off\r\nset "PYTHONPATH={source}"\r\n"{sys.executable}" -m worker.native_host %*\r\n')
        return FileEntry(folder / "justcreate-host.cmd", body.encode("utf-8"))
    body = f'#!/bin/sh\nPYTHONPATH="{source}" exec "{sys.executable}" -m worker.native_host "$@"\n'
    return FileEntry(folder / "justcreate-host.sh", body.encode("utf-8"), executable=True)


def plan(platform: str, *, home: Path, ids: list[str], edge_id: str | None, host_path: Path | None,
         app_path: Path | None, manifest_dir: Path, dev: bool = False, autostart: bool = True,
         removing: bool = False) -> Plan:
    """Everything register writes on `platform` ("windows" | "macos" | "linux") for the user whose home
    folder is `home`. `manifest_dir` holds the Windows manifest (and the dev launcher). `removing`: for
    unregister, where a missing id config still removes the host registration."""
    if not ids and not edge_id and not removing:
        raise InstallError("no extension id configured (extension.json or JUSTCREATE_EXTENSION_IDS)")
    files: list[FileEntry] = []
    registry: list[RegEntry] = []
    folders: list[Path] = []
    if dev:
        launcher = dev_launcher(platform, manifest_dir)
        files.append(launcher)
        host_path = launcher.path
        folders.append(manifest_dir)
    if host_path is None:
        raise InstallError("no host executable (run the installed app, or use --dev)")
    allowed = ids + ([edge_id] if edge_id else [])
    manifest = host_manifest(host_path, allowed)

    if platform == "windows":
        manifest_path = manifest_dir / f"{HOST_NAME}.json"
        files.append(FileEntry(manifest_path, manifest))
        for browser in ("chrome", "edge"):
            registry.append(RegEntry(HOST_KEYS[browser], "", str(manifest_path), remove_key=True))
        for ext_id in ids:
            registry.append(RegEntry(rf"{EXTERNAL_KEYS['chrome']}\{ext_id}", "update_url", CHROME_UPDATE_URL, True))
        if edge_id:
            registry.append(RegEntry(rf"{EXTERNAL_KEYS['edge']}\{edge_id}", "update_url", EDGE_UPDATE_URL, True))
        if (autostart or removing) and app_path and not dev:
            registry.append(RegEntry(RUN_KEY, APP_NAME, f'"{app_path}" --background', remove_key=False))
    elif platform == "macos":
        support = home / "Library" / "Application Support"
        for browser, folder in MAC_SUPPORT.items():
            files.append(FileEntry(support / folder / "NativeMessagingHosts" / f"{HOST_NAME}.json", manifest))
        for ext_id in ids:
            files.append(FileEntry(support / MAC_SUPPORT["chrome"] / "External Extensions" / f"{ext_id}.json",
                                   json.dumps({"external_update_url": CHROME_UPDATE_URL}).encode("utf-8")))
        if edge_id:
            files.append(FileEntry(support / MAC_SUPPORT["edge"] / "External Extensions" / f"{edge_id}.json",
                                   json.dumps({"external_update_url": EDGE_UPDATE_URL}).encode("utf-8")))
        if (autostart or removing) and app_path and not dev:
            agent = {"Label": HOST_NAME, "ProgramArguments": [str(app_path), "--background"], "RunAtLoad": True,
                     "KeepAlive": {"SuccessfulExit": False}, "ProcessType": "Interactive"}
            files.append(FileEntry(home / "Library" / "LaunchAgents" / LAUNCH_AGENT, plistlib.dumps(agent)))
    elif platform == "linux":  # development and CI only; no installer and no external install
        for browser, folder in LINUX_CONFIG.items():
            files.append(FileEntry(home / ".config" / folder / "NativeMessagingHosts" / f"{HOST_NAME}.json", manifest))
    else:
        raise InstallError(f"unsupported platform {platform!r}")
    return Plan(files, registry, folders)


# ---------- applying it ----------

class Registry(Protocol):
    def set_value(self, key: str, name: str, value: str) -> None: ...
    def delete_value(self, key: str, name: str) -> None: ...
    def delete_key(self, key: str) -> None: ...


class WinRegistry:
    """HKEY_CURRENT_USER through winreg (Windows only)."""

    def __init__(self):
        import winreg

        self.winreg = winreg

    def set_value(self, key: str, name: str, value: str) -> None:
        w = self.winreg
        with w.CreateKeyEx(w.HKEY_CURRENT_USER, key, 0, w.KEY_SET_VALUE) as handle:
            w.SetValueEx(handle, name, 0, w.REG_SZ, value)

    def delete_value(self, key: str, name: str) -> None:
        w = self.winreg
        try:
            with w.OpenKey(w.HKEY_CURRENT_USER, key, 0, w.KEY_SET_VALUE) as handle:
                w.DeleteValue(handle, name)
        except FileNotFoundError:
            pass

    def delete_key(self, key: str) -> None:
        try:
            self.winreg.DeleteKey(self.winreg.HKEY_CURRENT_USER, key)  # our keys have no subkeys
        except FileNotFoundError:
            pass


def apply(p: Plan, registry: Registry | None) -> None:
    for entry in p.files:
        entry.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = entry.path.with_name(entry.path.name + ".tmp")
        tmp.write_bytes(entry.content)
        if entry.executable:
            tmp.chmod(tmp.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        os.replace(tmp, entry.path)
    for reg in p.registry:
        assert registry is not None
        registry.set_value(reg.key, reg.name, reg.value)


def remove(p: Plan, registry: Registry | None) -> None:
    for entry in p.files:
        try:
            entry.path.unlink()
        except FileNotFoundError:
            pass
    for reg in p.registry:
        assert registry is not None
        if reg.remove_key:
            registry.delete_key(reg.key)
        else:
            registry.delete_value(reg.key, reg.name)
    for folder in p.folders:
        try:
            folder.rmdir()
        except OSError:
            pass


def current_platform() -> str:
    return {"win32": "windows", "darwin": "macos"}.get(sys.platform, "linux")


def installed_paths() -> tuple[Path, Path]:
    """(host, app) executables of the installed bundle."""
    folder = bundle_dir()
    if current_platform() == "windows":
        return folder / "justcreate-host.exe", folder / f"{APP_NAME}.exe"
    return folder / "justcreate-host", folder / APP_NAME


def build_plan(*, dev: bool, autostart: bool = True, removing: bool = False, platform: str | None = None,
               home: Path | None = None) -> Plan:
    platform = platform or current_platform()
    config = extension_config()
    data_home = Path(os.environ.get("JUSTCREATE_HOME") or Path.home() / "JustCreate").expanduser()
    if dev:
        host_path = app_path = None
        manifest_dir = data_home / "native-host"
    else:
        if not frozen():
            raise InstallError("not the installed app: use `python -m worker register --dev` in a checkout")
        host_path, app_path = installed_paths()
        manifest_dir = bundle_dir()
    return plan(platform, home=home or Path.home(), ids=config["chrome"], edge_id=config["edge"],
                host_path=host_path, app_path=app_path, manifest_dir=manifest_dir, dev=dev, autostart=autostart,
                removing=removing)


def main(argv: list[str]) -> int:
    """register | unregister, with --dev, --dry-run, --no-autostart."""
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    command = argv[0] if argv else "register"
    flags = set(argv[1:])
    try:
        if command not in ("register", "unregister"):
            raise InstallError(f"unknown command {command!r}")
        p = build_plan(dev="--dev" in flags, autostart="--no-autostart" not in flags,
                       removing=command == "unregister")
    except InstallError as err:
        log.error("%s failed: %s", command, err)
        return 2
    if "--dry-run" in flags:
        for line in p.describe():
            print(line)
        return 0
    registry = WinRegistry() if current_platform() == "windows" else None
    if command == "unregister":
        remove(p, registry)
        log.info("unregistered %s from Chrome and Edge", HOST_NAME)
    else:
        apply(p, registry)
        log.info("registered %s for Chrome and Edge (%d files, %d registry values)",
                 HOST_NAME, len(p.files), len(p.registry))
    return 0
