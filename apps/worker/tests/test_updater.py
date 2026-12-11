"""Auto-update (Phase 7): feed check, download + sha256, signature gate, launch."""

import hashlib
import subprocess

import httpx
import pytest

from worker import updater
from worker.updater import Update, UpdateConfig, UpdateError

INSTALLER = b"MZ fake installer " * 1000
SHA = hashlib.sha256(INSTALLER).hexdigest()
FEED = "https://updates.example.com/stable/latest.json"


def feed(version="0.2.0", **platforms):
    return {"version": version, "notes": "fixes",
            **(platforms or {"windows": {"url": "https://updates.example.com/JustCreate-Setup-0.2.0.exe", "sha256": SHA},
                             "macos": {"url": "https://updates.example.com/JustCreate-0.2.0.pkg", "sha256": SHA}})}


def client_for(feed_json=None, installer=INSTALLER, feed_status=200):
    def handler(request: httpx.Request):
        if request.url.path.endswith(".json"):
            return httpx.Response(feed_status, json=feed_json or feed())
        return httpx.Response(200, content=installer)

    return httpx.Client(transport=httpx.MockTransport(handler))


def completed(stdout="", code=0, stderr=""):
    return subprocess.CompletedProcess([], code, stdout, stderr)


def test_newer_version_for_this_platform_is_found():
    with client_for() as c:
        up = updater.check(FEED, "0.1.0", platform="windows", client=c)
    assert up == Update("0.2.0", "https://updates.example.com/JustCreate-Setup-0.2.0.exe", SHA, "fixes")


@pytest.mark.parametrize("current", ["0.2.0", "0.10.0", "1.0"])
def test_same_or_older_feed_version_is_no_update(current):
    with client_for() as c:
        assert updater.check(FEED, current, platform="windows", client=c) is None


def test_feed_problems_are_update_errors():
    with pytest.raises(UpdateError):
        updater.check("http://updates.example.com/latest.json", "0.1.0")  # not https
    for bad in [feed(windows={"url": "http://x/y.exe", "sha256": SHA}),
                feed(windows={"url": "https://x/y.exe", "sha256": "abc"}),
                {"notes": "no version"}]:
        with client_for(bad) as c, pytest.raises(UpdateError):
            updater.check(FEED, "0.1.0", platform="windows", client=c)
    with client_for(feed_status=500) as c, pytest.raises(UpdateError):
        updater.check(FEED, "0.1.0", platform="windows", client=c)
    with client_for(feed(macos={"url": "https://x/y.pkg", "sha256": SHA})) as c:
        assert updater.check(FEED, "0.1.0", platform="windows", client=c) is None  # no Windows build


def test_download_checks_the_sha256_and_deletes_a_wrong_file(tmp_path):
    up = Update("0.2.0", "https://updates.example.com/JustCreate-Setup-0.2.0.exe", SHA)
    with client_for() as c:
        path = updater.download(up, tmp_path, client=c)
    assert path.read_bytes() == INSTALLER
    other = tmp_path / "other"
    other.mkdir()
    with client_for(installer=b"tampered") as c, pytest.raises(UpdateError):
        updater.download(up, other, client=c)
    assert list(other.iterdir()) == []


def test_windows_signature_must_be_valid_and_ours(tmp_path):
    f = tmp_path / "setup.exe"
    updater.verify_signature(f, "JustCreate", "windows", run=lambda cmd: completed("Valid|CN=JustCreate Ltd, O=JustCreate"))
    for out in ["NotSigned|", "HashMismatch|CN=JustCreate", "Valid|CN=Someone Else"]:
        with pytest.raises(UpdateError):
            updater.verify_signature(f, "JustCreate", "windows", run=lambda cmd, o=out: completed(o))


def test_macos_signature_needs_gatekeeper_and_our_developer_id(tmp_path):
    f = tmp_path / "x.pkg"

    def ok(cmd):
        return completed("Developer ID Installer: JustCreate (TEAM123)" if cmd[0] == "pkgutil" else "accepted")

    updater.verify_signature(f, "JustCreate", "macos", run=ok)
    with pytest.raises(UpdateError):
        updater.verify_signature(f, "JustCreate", "macos", run=lambda cmd: completed(code=3, stderr="rejected"))


def test_full_round_installs_only_a_verified_newer_installer(tmp_path):
    launched = []
    config = UpdateConfig(feed_url=FEED)
    good_sig = lambda cmd: completed("Valid|CN=JustCreate")  # noqa: E731
    with client_for() as c:
        result = updater.check_and_install(config, current="0.1.0", client=c, run=good_sig,
                                           popen=lambda *a, **k: launched.append(a[0]), folder=tmp_path)
    assert result == "installing"
    if updater.platform_key() == "windows":
        assert launched[0][1:] == ["/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/CLOSEAPPLICATIONS"]

    launched.clear()
    with client_for() as c, pytest.raises(UpdateError):
        updater.check_and_install(config, current="0.1.0", client=c, run=lambda cmd: completed("NotSigned|"),
                                  popen=lambda *a, **k: launched.append(a), folder=tmp_path)
    assert launched == [] and not any(tmp_path.glob("*0.2.0*"))  # unsigned file removed, nothing run


def test_rounds_that_do_nothing():
    assert updater.check_and_install(UpdateConfig(feed_url=None)) == "off"
    with client_for() as c:
        assert updater.check_and_install(UpdateConfig(feed_url=FEED), current="9.0.0", client=c) == "current"
        assert updater.check_and_install(UpdateConfig(feed_url=FEED, auto_install=False), current="0.1.0",
                                         client=c) == "available"


def test_config_from_env():
    c = UpdateConfig.from_env({"UPDATE_FEED_URL": FEED, "AUTO_UPDATE": "0", "UPDATE_CHECK_HOURS": "6"})
    assert c == UpdateConfig(feed_url=FEED, check_hours=6.0, auto_install=False)
    assert UpdateConfig.from_env({}).feed_url is None
