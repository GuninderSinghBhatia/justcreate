"""Browser registration (Phase 7): host manifest, registry entries, external install, start at login,
and that unregister takes all of it away again."""

import json
import plistlib
from pathlib import Path

import pytest

from worker import install
from worker.version import CHROME_UPDATE_URL, EDGE_UPDATE_URL, HOST_NAME

CHROME = "abcdefghijklmnopabcdefghijklmnop"
EDGE = "ponmlkjihgfedcbaponmlkjihgfedcba"


class FakeRegistry:
    def __init__(self):
        self.values: dict[tuple[str, str], str] = {}

    def set_value(self, key, name, value):
        self.values[(key, name)] = value

    def delete_value(self, key, name):
        self.values.pop((key, name), None)

    def delete_key(self, key):
        self.values = {k: v for k, v in self.values.items() if k[0] != key}


@pytest.fixture(autouse=True)
def _no_env_ids(monkeypatch):
    monkeypatch.delenv("JUSTCREATE_EXTENSION_IDS", raising=False)
    monkeypatch.delenv("JUSTCREATE_EDGE_EXTENSION_ID", raising=False)


def windows_plan(tmp_path, **kw):
    folder = tmp_path / "Programs" / "JustCreate"
    args = dict(home=tmp_path, ids=[CHROME], edge_id=EDGE, host_path=folder / "justcreate-host.exe",
                app_path=folder / "JustCreate.exe", manifest_dir=folder)
    return install.plan("windows", **{**args, **kw})


def test_windows_manifest_points_at_the_host_and_allows_only_our_ids(tmp_path):
    p = windows_plan(tmp_path)
    (manifest,) = p.files
    data = json.loads(manifest.content)
    assert manifest.path.name == f"{HOST_NAME}.json"
    assert data["name"] == HOST_NAME and data["type"] == "stdio"
    assert data["path"].endswith("justcreate-host.exe")
    assert data["allowed_origins"] == [f"chrome-extension://{CHROME}/", f"chrome-extension://{EDGE}/"]


def test_windows_registry_for_both_browsers_external_install_and_autostart(tmp_path):
    p = windows_plan(tmp_path)
    reg = FakeRegistry()
    install.apply(p, reg)
    manifest = str(p.files[0].path)
    assert reg.values[(rf"Software\Google\Chrome\NativeMessagingHosts\{HOST_NAME}", "")] == manifest
    assert reg.values[(rf"Software\Microsoft\Edge\NativeMessagingHosts\{HOST_NAME}", "")] == manifest
    assert reg.values[(rf"Software\Google\Chrome\Extensions\{CHROME}", "update_url")] == CHROME_UPDATE_URL
    assert reg.values[(rf"Software\Microsoft\Edge\Extensions\{EDGE}", "update_url")] == EDGE_UPDATE_URL
    assert reg.values[(install.RUN_KEY, "JustCreate")].endswith('JustCreate.exe" --background')
    assert p.files[0].path.is_file()

    reg.values[(install.RUN_KEY, "SomethingElse")] = "keep me"
    install.remove(p, reg)
    assert reg.values == {(install.RUN_KEY, "SomethingElse"): "keep me"}  # only the Run value, not the key
    assert not p.files[0].path.exists()


def test_without_an_edge_id_edge_gets_the_host_but_no_external_install(tmp_path):
    p = windows_plan(tmp_path, edge_id=None)
    keys = {r.key for r in p.registry}
    assert rf"Software\Microsoft\Edge\NativeMessagingHosts\{HOST_NAME}" in keys
    assert not any(k.startswith(r"Software\Microsoft\Edge\Extensions") for k in keys)


def test_macos_files_for_chrome_and_edge_plus_launch_agent(tmp_path):
    app = tmp_path / "Applications" / "JustCreate.app" / "Contents" / "MacOS"
    p = install.plan("macos", home=tmp_path, ids=[CHROME], edge_id=None, host_path=app / "justcreate-host",
                     app_path=app / "JustCreate", manifest_dir=app)
    install.apply(p, None)
    support = tmp_path / "Library" / "Application Support"
    for browser in ("Google/Chrome", "Microsoft Edge"):
        data = json.loads((support / browser / "NativeMessagingHosts" / f"{HOST_NAME}.json").read_text())
        assert data["path"].endswith("justcreate-host")
    external = json.loads((support / "Google/Chrome" / "External Extensions" / f"{CHROME}.json").read_text())
    assert external == {"external_update_url": CHROME_UPDATE_URL}
    agent = plistlib.loads((tmp_path / "Library" / "LaunchAgents" / install.LAUNCH_AGENT).read_bytes())
    assert agent["ProgramArguments"] == [str(app / "JustCreate"), "--background"] and agent["RunAtLoad"]
    assert p.registry == []

    install.remove(p, None)
    assert not any(f.path.exists() for f in p.files)


def test_dev_registration_writes_a_launcher_and_no_autostart(tmp_path):
    p = install.plan("windows", home=tmp_path, ids=[CHROME], edge_id=None, host_path=None, app_path=None,
                     manifest_dir=tmp_path / "native-host", dev=True)
    launcher, manifest = p.files
    assert launcher.path.name == "justcreate-host.cmd" and b"-m worker.native_host" in launcher.content
    assert json.loads(manifest.content)["path"] == str(launcher.path)
    assert not any(r.key == install.RUN_KEY for r in p.registry)
    install.apply(p, FakeRegistry())
    install.remove(p, FakeRegistry())
    assert not (tmp_path / "native-host").exists()  # its folder goes too once empty

    sh = install.plan("linux", home=tmp_path, ids=[CHROME], edge_id=None, host_path=None, app_path=None,
                      manifest_dir=tmp_path / "nh", dev=True)
    assert sh.files[0].executable and sh.files[0].path.suffix == ".sh"


def test_register_needs_an_id_but_unregister_does_not(tmp_path):
    with pytest.raises(install.InstallError):
        windows_plan(tmp_path, ids=[], edge_id=None)
    p = windows_plan(tmp_path, ids=[], edge_id=None, removing=True, autostart=False)
    keys = {r.key for r in p.registry}
    assert rf"Software\Google\Chrome\NativeMessagingHosts\{HOST_NAME}" in keys
    assert install.RUN_KEY in keys  # unregister always removes start-at-login


def test_extension_ids_from_the_bundle_file_and_the_environment(tmp_path, monkeypatch):
    (tmp_path / "extension.json").write_text(json.dumps({"chrome": [CHROME], "edge": EDGE}))
    assert install.extension_config(tmp_path) == {"chrome": [CHROME], "edge": EDGE}
    assert install.extension_ids(tmp_path) == [CHROME, EDGE]
    monkeypatch.setenv("JUSTCREATE_EXTENSION_IDS", f" {EDGE} ,")
    assert install.extension_config(tmp_path)["chrome"] == [EDGE]
    monkeypatch.setenv("JUSTCREATE_EXTENSION_IDS", "not-an-id")
    with pytest.raises(install.InstallError):
        install.extension_config(tmp_path)
    assert install.extension_ids(tmp_path) == []  # the host then refuses every caller


def test_cli_dry_run_changes_nothing(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("JUSTCREATE_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("JUSTCREATE_EXTENSION_IDS", CHROME)
    assert install.main(["register", "--dev", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "native-host" in out and not (tmp_path / "home").exists()
    assert install.main(["register"]) == 2  # not the installed app
    assert install.main(["frobnicate", "--dev"]) == 2


@pytest.mark.skipif(install.current_platform() != "windows", reason="winreg")
def test_the_real_registry_backend_on_a_throwaway_key():
    import uuid
    import winreg

    key = rf"Software\JustCreateTest-{uuid.uuid4().hex}\NativeMessagingHosts\{HOST_NAME}"
    reg = install.WinRegistry()
    try:
        reg.set_value(key, "", r"C:\x\manifest.json")
        reg.set_value(key, "other", "v")
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as h:
            assert winreg.QueryValueEx(h, "")[0] == r"C:\x\manifest.json"
        reg.delete_value(key, "other")
        reg.delete_value(key, "missing")  # no error
        reg.delete_key(key)
        reg.delete_key(key)  # already gone: no error
        with pytest.raises(FileNotFoundError):
            winreg.OpenKey(winreg.HKEY_CURRENT_USER, key)
    finally:
        parts = key.split("\\")
        for depth in range(len(parts), 1, -1):  # remove the throwaway parents too
            try:
                winreg.DeleteKey(winreg.HKEY_CURRENT_USER, "\\".join(parts[:depth]))
            except OSError:
                pass
