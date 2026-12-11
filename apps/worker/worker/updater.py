"""Auto-update for the installed desktop app.

The release workflow publishes a feed (latest.json) next to the installers:

    {"version": "0.2.0", "notes": "...",
     "windows": {"url": "https://.../JustCreate-Setup-0.2.0.exe", "sha256": "<hex>"},
     "macos":   {"url": "https://.../JustCreate-0.2.0.pkg", "sha256": "<hex>"}}

The app reads UPDATE_FEED_URL once at start and then every UPDATE_CHECK_HOURS. A newer version is
downloaded over HTTPS, checked against the feed's SHA-256, and then against the code signature:
Authenticode (status Valid, signer's subject containing UPDATE_PUBLISHER) on Windows, Gatekeeper
(`spctl --assess --type install`, i.e. Developer ID + notarized) on macOS. Only then is it run:
silently on Windows (the installer closes the app, replaces it and starts it again), and opened in
Installer on macOS (which asks the user). The feed alone can't push an installer we didn't sign.
UPDATE_FEED_URL empty = no update checks; AUTO_UPDATE=0 = check and log only.
"""

from __future__ import annotations

import hashlib
import logging
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import httpx

from .version import APP_VERSION, parse_version

log = logging.getLogger("worker.updater")

MAX_INSTALLER_BYTES = 1_500_000_000
TIMEOUT = httpx.Timeout(60.0, connect=10.0)


class UpdateError(Exception):
    pass


@dataclass(frozen=True)
class Update:
    version: str
    url: str
    sha256: str
    notes: str = ""


@dataclass(frozen=True)
class UpdateConfig:
    feed_url: str | None
    check_hours: float = 24.0
    auto_install: bool = True
    publisher: str = "JustCreate"
    allow_unsigned: bool = False

    @classmethod
    def from_env(cls, env: dict[str, str]) -> "UpdateConfig":
        def flag(name: str, default: str) -> bool:
            return env.get(name, default).strip().lower() in ("1", "true", "yes")

        return cls(feed_url=(env.get("UPDATE_FEED_URL") or "").strip() or None,
                   check_hours=float(env.get("UPDATE_CHECK_HOURS", "24")),
                   auto_install=flag("AUTO_UPDATE", "1"),
                   publisher=env.get("UPDATE_PUBLISHER", "JustCreate"),
                   allow_unsigned=flag("UPDATE_ALLOW_UNSIGNED", "0"))


def platform_key() -> str:
    return {"win32": "windows", "darwin": "macos"}.get(sys.platform, "linux")


def _https(url: str) -> str:
    if not isinstance(url, str) or not url.lower().startswith("https://"):
        raise UpdateError(f"not an https URL: {str(url)[:100]!r}")
    return url


def check(feed_url: str, current: str = APP_VERSION, platform: str | None = None,
          client: httpx.Client | None = None) -> Update | None:
    """The newer release for this platform, or None when we're up to date."""
    _https(feed_url)
    own = client or httpx.Client(timeout=TIMEOUT, follow_redirects=True)
    try:
        response = own.get(feed_url)
        response.raise_for_status()
        feed = response.json()
    except (httpx.HTTPError, ValueError) as err:
        raise UpdateError(f"couldn't read the update feed: {err}") from err
    finally:
        if client is None:
            own.close()
    if not isinstance(feed, dict) or not isinstance(feed.get("version"), str):
        raise UpdateError("update feed has no version")
    if parse_version(feed["version"]) <= parse_version(current):
        return None
    entry = feed.get(platform or platform_key())
    if not isinstance(entry, dict):
        return None  # no build for this platform in this release
    sha = str(entry.get("sha256", "")).lower()
    if len(sha) != 64 or any(c not in "0123456789abcdef" for c in sha):
        raise UpdateError("update feed has no valid sha256")
    return Update(version=feed["version"], url=_https(entry.get("url")), sha256=sha, notes=str(feed.get("notes", "")))


def download(update: Update, folder: Path, client: httpx.Client | None = None) -> Path:
    """The installer in `folder`, its SHA-256 checked; a partial or wrong file is deleted."""
    name = Path(update.url.split("?")[0]).name or "JustCreate-update"
    path = Path(folder) / name
    digest = hashlib.sha256()
    size = 0
    own = client or httpx.Client(timeout=TIMEOUT, follow_redirects=True)
    try:
        with own.stream("GET", update.url) as response:
            response.raise_for_status()
            if not str(response.url).lower().startswith("https://"):
                raise UpdateError("installer download was redirected off https")
            with open(path, "wb") as out:
                for chunk in response.iter_bytes():
                    size += len(chunk)
                    if size > MAX_INSTALLER_BYTES:
                        raise UpdateError("installer is larger than expected")
                    digest.update(chunk)
                    out.write(chunk)
        if digest.hexdigest() != update.sha256:
            raise UpdateError("installer doesn't match the feed's sha256")
    except BaseException as err:
        path.unlink(missing_ok=True)
        if isinstance(err, httpx.HTTPError):
            raise UpdateError(f"download failed: {err}") from err
        raise
    finally:
        if client is None:
            own.close()
    return path


Runner = Callable[[list[str]], "subprocess.CompletedProcess[str]"]


def _run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=120, check=False)


def verify_signature(path: Path, publisher: str, platform: str | None = None, run: Runner = _run) -> None:
    """Raises UpdateError unless the installer is signed by us."""
    platform = platform or platform_key()
    if platform == "windows":
        literal = str(path).replace("'", "''")
        script = (f"$s = Get-AuthenticodeSignature -LiteralPath '{literal}'; "
                  "Write-Output ($s.Status.ToString() + '|' + $s.SignerCertificate.Subject)")
        result = run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script])
        status, _, subject = result.stdout.strip().partition("|")
        if result.returncode != 0 or status != "Valid":
            raise UpdateError(f"installer signature is not valid ({status or result.stderr.strip()[:200]})")
        if publisher.lower() not in subject.lower():
            raise UpdateError(f"installer is signed by someone else ({subject[:200]})")
    elif platform == "macos":
        result = run(["spctl", "--assess", "--type", "install", "-v", str(path)])
        if result.returncode != 0:
            raise UpdateError(f"installer is not signed and notarized ({(result.stderr or result.stdout).strip()[:200]})")
        signer = run(["pkgutil", "--check-signature", str(path)])
        if signer.returncode != 0 or publisher.lower() not in signer.stdout.lower():
            raise UpdateError("installer is signed by someone else")
    else:
        raise UpdateError(f"no installer for {platform}")


def launch(path: Path, platform: str | None = None, popen: Callable = subprocess.Popen) -> None:
    platform = platform or platform_key()
    if platform == "windows":
        flags = 0x00000008 | 0x00000200 | 0x01000000  # DETACHED_PROCESS | NEW_PROCESS_GROUP | BREAKAWAY_FROM_JOB
        popen([str(path), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/CLOSEAPPLICATIONS"],
              creationflags=flags, close_fds=True)
    elif platform == "macos":
        popen(["open", str(path)])  # Installer asks the user, then the postinstall restarts the app
    else:
        raise UpdateError(f"no installer for {platform}")


def check_and_install(config: UpdateConfig, *, current: str = APP_VERSION, client: httpx.Client | None = None,
                      run: Runner = _run, popen: Callable = subprocess.Popen,
                      folder: Path | None = None) -> str:
    """One round; returns what happened ("off" | "current" | "available" | "installing")."""
    if not config.feed_url:
        return "off"
    update = check(config.feed_url, current, client=client)
    if update is None:
        return "current"
    log.info("update available: %s → %s", current, update.version)
    if not config.auto_install:
        return "available"
    folder = Path(folder or tempfile.mkdtemp(prefix="justcreate-update-"))
    path = download(update, folder, client=client)
    if config.allow_unsigned:
        log.warning("UPDATE_ALLOW_UNSIGNED=1: running %s without checking its signature", path.name)
    else:
        try:
            verify_signature(path, config.publisher, run=run)
        except UpdateError:
            path.unlink(missing_ok=True)
            raise
    log.info("installing %s", update.version)
    launch(path, popen=popen)
    return "installing"


def start(config: UpdateConfig, stop: threading.Event) -> threading.Thread | None:
    """Background checks while the app runs (first one a minute after start)."""
    if not config.feed_url:
        return None

    def loop() -> None:
        wait = 60.0
        while not stop.wait(wait):
            wait = max(config.check_hours, 0.25) * 3600
            try:
                if check_and_install(config) == "installing":
                    return
            except UpdateError as err:
                log.warning("update: %s", err)
            except Exception:  # noqa: BLE001 - never take the app down over an update check
                log.exception("update check failed")

    thread = threading.Thread(target=loop, daemon=True, name="updater")
    thread.start()
    return thread
