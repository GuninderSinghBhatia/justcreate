# Releasing the desktop app

The release workflow (`.github/workflows/release.yml`) builds, tests, signs and publishes the installers. This page lists what it needs, the order to do things in, and the checks only a person can make.

## One-time setup (needs your accounts)

| What | Where | Without it |
|---|---|---|
| Extension on the Chrome Web Store | Web Store dev dashboard | No fixed extension id, so a tagged release refuses to start. Dry runs use a placeholder id. |
| `CHROME_EXTENSION_ID` (and `EDGE_EXTENSION_ID`) | Repo → Settings → Variables | Same as above. |
| Windows code-signing certificate | Secrets `WINDOWS_CERT_PFX_BASE64`, `WINDOWS_CERT_PASSWORD` | The installer is unsigned: SmartScreen warns, and auto-update refuses it because the updater checks the signature. |
| Apple Developer ID + notarization | Secrets `MACOS_*`, `APPLE_ID`, `APPLE_TEAM_ID`, `APPLE_APP_PASSWORD` | The pkg is unsigned: Gatekeeper blocks it on download, and auto-update refuses it. |
| A public place for installers + `latest.json` | `UPDATE_DOWNLOAD_BASE` variable, plus `UPDATE_FEED_URL` baked into the app | The repo is private, so GitHub release downloads aren't reachable and installed apps never see updates. |
| Gateway deployed (HTTPS, persistent volume) and the HF endpoint behind it | Any host (see `apps/gateway/README.md`) | The app works with its other providers only (D4 fallback). |

## Every release

1. **Version.** Bump `APP_VERSION` in `apps/worker/worker/version.py`. If the extension changed, also bump its version (`apps/extension/package.json` / `wxt.config.ts`). If the protocol changed, update `PROTOCOL_MIN/MAX` and `MIN_EXTENSION_VERSION`, and publish the extension **first**, because the store review takes days.
2. **Tests locally.** These are the same ones CI runs:
   - `cd apps/worker && uv run --group dev pytest -q` (unit)
   - `cd apps/gateway && uv run --group dev pytest -q`
   - `npm test -w extension`
   - `cd apps/worker && uv run --group dev pytest ../../e2e -q`, then the same with `-m load -s`
   - `cd e2e/browser && node capture.mjs` (after `npm run build -w extension`)
3. **Live contract check** (once the endpoint exists): `E2E_LIVE_BASE_URL=<gateway>/v1 E2E_LIVE_API_KEY=<jcg_ token> uv run --group dev pytest ../../e2e -k live`.
4. **Dry run.** Actions → Release desktop app → Run workflow. On clean runners it runs the e2e suites, builds both installers, installs each one, runs `e2e/installed_smoke.py` against the installed app and host, uninstalls, and checks that nothing is left behind except the library. The installers are kept as workflow artifacts.
5. **Manual checks on a clean machine** (a VM or a spare user account), with the dry-run artifacts. CI can't do these:
   - [ ] Windows: SmartScreen shows the signed publisher name (not "Unknown publisher").
   - [ ] macOS: double-clicking the downloaded `.pkg` opens without a Gatekeeper block (notarized).
   - [ ] The finish page offers "Add to Chrome". After the browser restarts, Chrome asks to enable the extension (external install).
   - [ ] Right-click → Save to JustCreate, and the hover Save button: the badge shows ●, and the image appears in the app's library.
   - [ ] End the app (Task Manager / Activity Monitor), save an image, and the badge shows `1`. Start it again from the Start menu / Applications and the image arrives.
   - [ ] Open the app page (start the app a second time: the Start menu entry / Applications), sign in to the gateway, and check the token is in Credential Manager / Keychain under "JustCreate".
   - [ ] Update path: install the **previous** release, then publish this one's `latest.json`. The old app updates itself within a start/24 h and keeps the library.
   - [ ] Uninstall: the host and start-at-login entries are gone, and `~/JustCreate` is still there. If Chrome installed the extension through the installer's external-install entry, Chrome removes it too. If it came from the store page, the badge shows `!` (app not installed).
6. **Tag.** `git tag v<APP_VERSION> && git push origin v<APP_VERSION>`. The workflow refuses a tag that doesn't match `APP_VERSION`, or one pushed without `CHROME_EXTENSION_ID`. It then publishes a GitHub release with both installers, their `.sha256` files and `latest.json`.
7. **Publish the feed.** Copy the installers and `latest.json` to `UPDATE_DOWNLOAD_BASE` (while the repo is private). Installed apps pick the update up at their next start or 24-hour check.

## Rolling back

Put the previous release's `latest.json` back at the feed URL. Apps only move to a **newer** version, so anyone already updated stays on it until a fixed version ships. To get them off a bad build, ship the fix as the next version. If the extension is at fault, roll it back in the Web Store dashboard. Before re-tagging, delete the bad GitHub release and its tag (`gh release delete v<x> --cleanup-tag`).
