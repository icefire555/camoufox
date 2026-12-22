# Fork Firefox Upgrade Runbook & Difficulty Log

End-to-end procedure for upgrading this fork to a new Firefox release,
building both **Linux x86_64** and **Windows x86_64** packages, verifying
security and anti-detect invariants, and publishing a GitHub Release that
`camoufox fetch` consumes automatically.

For generic patch-reject mechanics (`make workspace`, `make diff`, Playwright
porting, and `stock-gpu-parity`), see [`patch-upgrading-guide.md`](patch-upgrading-guide.md)
and [`browser/patches/patch-dependencies.md`](../browser/patches/patch-dependencies.md).

---

## Automation vs. Manual Effort Map

| Phase | Point release (e.g. `162.0` -> `162.0.1`) | Major release (e.g. `161.0` -> `162.0`) | Automated today? |
|---|---|---|---|
| 0. Triage upstream fixes (`daijro/camoucat` & `camoucore`) | ~5 min | ~10–15 min | **Discovery automated** (`python3 -m ci.fork_upgrade upstream-check`); selection is manual |
| 1. Check Mozilla release & advisories | ~1 min | ~2 min | **Yes** (`python3 -m ci.fork_upgrade check`) |
| 2. Bump `upstream.sh` + PGO + Remote Settings pins | ~2 min | ~2 min | **Yes** (`python3 -m ci.fork_upgrade bump ... --pin`) |
| 3. Refresh `contentaccessible-manifest.json` | ~2 min | ~2 min | **Yes** (`python3 -m ci.fork_upgrade refresh-manifest`) |
| 4. Apply all patches & resolve rejects | Usually **0 rejects** | Typically **2-15 patches** (line/API churn; occasionally subsystem changes) | Audit + pristine check automated (`audit-patches`, `verify-pristine`); conflict porting is manual/agent-assisted |
| 5. Fast C++ compile check (`--preflight`) | ~2–5 min | ~2–10 min | **Yes** (`python3 -m ci.run_build --target ... --preflight`) |
| 6. Full PGO+LTO build & package (Linux + Windows) | ~20–40 min/target | ~30–45 min/target | **Yes** (`ci.run_build` inside reusable Linux build container) |
| 7. Binary hash & runtime verification | ~5–10 min | ~10–15 min | **Yes** (`verify-package`, `run_build_tester`, `run_patch_guards`) |
| 8. Publish GitHub Release & stamp `browser-pin.json` | ~5 min | ~5 min | **Yes** (`stamp`, `release-plan`, `gh release create`) |

**Rule of thumb:**
- **Skip non-security point releases** if a major release is only days away (check `NEXT_RELEASE_DATE` from `ci.fork_upgrade check` and [Mozilla Security Advisories](https://www.mozilla.org/en-US/security/known-vulnerabilities/firefox/)).
- **Always take major releases** (monthly MFSA security batches) and any point release that carries an MFSA advisory (e.g. `162.0.1` / MFSA 2026-142).

---

## Step-by-Step Upgrade Checklist

### 0. Triage upstream changes (optional cherry-picks)

Upstream `daijro/camoufox` was renamed to **`daijro/camoucat`** (while `CamouBrowser/camoucore` added `camoucat`, Camoucat Pro/CamouLink cloud clients, and BrowserForge 2). **Never blind-merge `upstream/main`**; instead inspect recent upstream commits and selectively port only valuable fixes:

```bash
python3 -m ci.fork_upgrade upstream-check --limit 20
```

- **Keep/port:** stealth & anti-detect fixes, memory/stability fixes, Juggler fixes, uBlock Origin / `camoufox.cfg` stock parity improvements, and small `camoucore` bug fixes.
- **Skip/exclude:** `camoucat` branding renames, anti-bot telemetry changes, `Camoucat Pro` / `CamouLink` cloud code, upstream CI/Sundial churn, and already-upstreamed Firefox 159 backports.

### 1. Check what is new (read-only)

```bash
python3 -m ci.fork_upgrade check
```

Check [Mozilla Security Advisories](https://www.mozilla.org/en-US/security/known-vulnerabilities/firefox/) to decide whether a point release has CVE fixes worth building immediately or whether to wait for the next major release.

### 2. Bump version & refresh Mozilla pins

```bash
python3 -m ci.fork_upgrade bump <firefox-version> --pin
```

This updates `browser/upstream.sh` (incrementing `beta.N`), fetches the official Mozilla PGO profile pins (`browser/scripts/data/pgo-profiles.json`), and refreshes the full signed Mozilla Remote Settings v2 snapshot (`browser/additions/services/settings/dumps/main/`).

Also refresh stock Firefox content-accessible resource parity metadata inside the Linux build container (even for point releases, because `contentaccessible-parity.py` asserts exact `firefox_version`):

```bash
python3 -m ci.fork_upgrade refresh-manifest
```

### 3. Rebase patches inside the Linux build container

Use a resource-bounded Linux container (32 GiB RAM, `CARGO_BUILD_JOBS=2`, persistent `/build` volume and `/root/.mozbuild` toolchain cache) so toolchains and `ccache` stay warm across upgrades (**point-release fast path:** keeping the container warm reuses Rust/clang/VS toolchains and `ccache` so point updates typically have zero patch rejects and skip cold bootstrap):

1. Fetch and extract fresh Firefox source with `make setup-minimal` (from `browser/`), then run a non-destructive 2-second patch audit before mutating the tree:
   ```bash
   python3 -m ci.fork_upgrade audit-patches --source browser/camoufox-<ver>-<rel>
   ```
2. Fix broken patches one at a time using [`patch-upgrading-guide.md`](patch-upgrading-guide.md). **Never hand-edit `.patch` hunks** - edit the tree and regenerate with `make diff` (or `git diff --no-index` against exact pre-patch baselines).
3. **Never delete `*.orig` recursively across the Firefox tree**: vendored Rust crates under `third_party/rust/` ship `Cargo.toml.orig` files that Cargo validates against `.cargo-checksum.json`. Delete only specific `.rej`/`.orig` files next to files you patched.
4. Verify the entire patch stack applies cleanly to pristine upstream files with zero rejects and zero drift:
   ```bash
   python3 -m ci.fork_upgrade verify-pristine \
     --tarball browser/firefox-<ver>.source.tar.xz \
     --source browser/camoufox-<ver>-<rel>
   ```

### 4. Run real compile preflight *before* a full link

```bash
python3 -m ci.run_build --target linux --arch x86_64 --preflight
python3 -m ci.run_build --target windows --arch x86_64 --preflight
```

> **Trap:** Do **not** rely on bare `./mach build <subdir>` — mach ignores the subdirectory unless `--allow-subdirectory-build` is passed. Always use `--preflight`.

### 5. Build and package Linux x86_64 and Windows x86_64

```bash
python3 -m ci.run_build --target linux --arch x86_64
python3 -m ci.run_build --target windows --arch x86_64
```

Both outputs land in `browser/dist/`:
- `camoufox-<version>-<release>-lin.x86_64.zip`
- `camoufox-<version>-<release>-win.x86_64.zip`

Verify each archive contains the newly compiled binaries (not stale cached files):

```bash
# Linux (compare against stripped staging directory dist/camoufox)
python3 -m ci.fork_upgrade verify-package \
  --zip browser/dist/camoufox-<ver>-<rel>-lin.x86_64.zip \
  --staged browser/camoufox-<ver>-<rel>/obj-x86_64-pc-linux-gnu/dist/camoufox

# Windows (compare against dist/bin)
python3 -m ci.fork_upgrade verify-package \
  --zip browser/dist/camoufox-<ver>-<rel>-win.x86_64.zip \
  --staged browser/camoufox-<ver>-<rel>/obj-x86_64-pc-windows-msvc/dist/bin
```

### 6. Run required security, proxy, and anti-detect gates

Run against the **exact extracted package** (with `CAMOUFOX_DEFAULTS` pointed at a nonexistent path to isolate from ambient user defaults):

1. **8-profile fingerprint suite:**
   ```bash
   python3 -m ci.run_build_tester --binary <path-to-camoufox-bin-or-exe>
   ```
   Expect **Grade A** (`1048/1048` on Windows; on Linux Docker watch for container-only font/GPU notes).
2. **Core security & proxy guards:**
   - `browser/tests/playwright/patches/tracking-protection-lists.py` (canonical `version` and `version_display`, 16 offline classifier tables, live Mozilla v2 settings, Google Safe Browsing off)
   - `browser/tests/playwright/patches/certificate-revocations.py` (OneCRL enforced offline)
   - `browser/tests/playwright/patches/firefox-version-pin.py` (exact engine/worker/HTTP UA parity)
   - `browser/tests/playwright/patches/no-background-traffic.py` (only allowed Mozilla security hosts)
   - `browser/tests/playwright/patches/webrtc-socks5-udp.py` (all 46 checks: SOCKS5 UDP relay, endpoint-pinned hostname consent, TURN-over-TCP, same-page loopback, capture leak protection)
3. **Linux targeted & proxy verification (every release) + full guard sweep (major bumps):**
   In a clean Linux container, run:
   - `firefox-version-pin.py`, `tracking-protection-lists.py`, `certificate-revocations.py`, `contentaccessible-parity.py`, `worker-config-reads.py`, `stock-parity-probes.py`, `context-lists-across-processes.py`, `webrtc-socks5-udp.py`, plus guards for any newly ported patches.
   - On major bumps, run the full groups:
     ```bash
     python3 -m ci.run_patch_guards --binary <camoufox-bin> --group spoofing
     python3 -m ci.run_patch_guards --binary <camoufox-bin> --group automation
     python3 -m ci.run_patch_guards --binary <camoufox-bin> --group parity
     ```
     and `stock-gpu-parity.py` to check if Firefox exposed new WebGL extensions.
4. **Unit tests:**
   ```bash
   python3 -m pytest ci/tests/test_pgo.py ci/tests/test_rust_pin.py ci/tests/test_release.py ci/tests/test_check_no_driver.py ci/tests/test_fork_upgrade.py -q
   ```

### 7. Stamp pins, commit, publish GitHub Release, and verify `camoufox fetch`

1. Update `camoufox_pin/browser-pin.json` and `npm/camoufox_pin/browser-pin.json` (`ci.fork_upgrade stamp --tag v<ver>-<rel>`), update `README.md`, `ci/tests/test_release.py`, and this difficulty log, then **commit and push first** so `manifest.json` records the exact pushed commit SHA (`HEAD`).
2. Generate `manifest.json` from `HEAD` and print the verified SHA-256 digests + `gh release create` command:
   ```bash
   python3 -m ci.fork_upgrade stamp --tag v<ver>-<rel> --manifest /tmp/manifest.json
   python3 -m ci.fork_upgrade release-plan --tag v<ver>-<rel> --dist browser/dist
   ```
3. Publish the **non-prerelease** GitHub Release on `icefire555/camoufox` (with `manifest.json`, Linux ZIP, and Windows ZIP) so `camoufox fetch` works non-interactively in Docker/CI.
4. **Live end-to-end check:** In a clean venv (`XDG_CACHE_HOME` in a temp dir), `pip install` from both forks and run `camoufox fetch` to confirm it downloads and SHA-256-verifies the new release from `icefire555/camoufox`. Update and smoke-test the local Windows `.venv` too.

---

## Fork-Specific Invariants & Pitfalls (Lessons from `159.0` -> `161.0`)

Keep these intact on every uplift:

1. **Both version files stay canonical (`browser/scripts/copy-additions.sh`):**
   `Services.vc.compare("161.0-beta.35", "161.0a1") == -1`, and Mozilla's `ClientEnvironmentBase.version` reads `MOZ_APP_VERSION_DISPLAY`. Both `version.txt` and `version_display.txt` must stay bare `<version>` (e.g. `162.0`), with the beta suffix carried only in `MOZ_SIMPLE_PACKAGE_NAME`.
2. **Signed Remote Settings snapshots (`browser/scripts/remote_settings.py`):**
   Never filter records out of a signed collection JSON — only filter which attachment bytes are bundled. Keep the `/v2` endpoint.
3. **Keyless Safe Browsing honesty (`browser/settings/camoufox.cfg`):**
   Without a build-time Google Safe Browsing API key, Google phishing/malware/download prefs must stay `false`, while `blockedURIs` and live Mozilla Remote Settings stay enabled.
4. **Proxied WebRTC architecture (`zz-webrtc-parent-transport.patch` + `zz-webrtc-sandboxed-udp.patch`):**
   - Firefox 161 removed the socket process; media transport runs in the sandboxed content process. Keep relay I/O in `UDPSocketParent` over IPC — never re-open raw sockets in content or weaken the sandbox.
   - **Header-order trap:** Do not include `WebrtcProxyConfig.h` early in `nr_socket_prsock.cpp` (it collides with nICEr's `LOG_INFO`/`LOG_WARNING`/`strlcpy` macros). Keep it behind the existing macro shield via `PUDPSocket.ipdl`.
   - **Security invariants:** Preserve (a) endpoint pinning in `UDPSocketParent::HostFilter` (post-consent traffic routed only to the consenting numeric peer) and (b) parent-owned window/tab/process authentication (`AuthenticateWebrtcProxyConfig`) on both UDP and TCP.
   - **Windows routing traps:** `UDPSocketParent::RecvConnect` must probe routes on a temporary unconnected socket (returning `0.0.0.0` breaks same-page ICE loopback), and `WebrtcTCPSocket::OpenWithoutHttpProxy` must not bind to the ICE interface when using SOCKS (LAN-to-localhost bind fails with `WinError 10049`).
5. **Toolchain & packaging traps:**
   - Mozilla's Rust version metadata in `browser/scripts/_mixin.py` can change alias format across major versions.
   - `make package-windows` writes to `browser/`, whereas `ci.run_build` moves the final archive to `browser/dist/`. Always verify binary hashes with `ci.fork_upgrade verify-package`.
   - Marionette's default recommended prefs disable security protections during tests; keep `remote.prefs.recommended = false` in `tracking-protection-lists.py`.
   - **Never sweep `*.orig` globally** (it removes `third_party/rust/**/Cargo.toml.orig` and breaks Cargo checksums).
   - **Check `contentaccessible-parity.py` `LIVE_PROBES` after refreshing `contentaccessible-manifest.json`**: if stock Firefox removes `contentaccessible=yes` from a chrome package (as Firefox 162.0 did for `chrome://global/content/`), update `LIVE_PROBES` to match stock.

---

## Upgrade Difficulty Log

Track every upgrade here to measure friction and decide what to automate next.

| Date | Upgrade | Patches touched | Key blockers / surprises | Verification | Notes for next bump |
|---|---|---|---|---|---|
| 2026-11-30 / 2026-12-01 | `159.0` -> `161.0` (`beta.35`) | 15 rebased + 2 new (`70 -> 72` total) | (1) Rust toolchain alias format changed in Mozilla metadata. (2) Non-canonical `version_display.txt` broke Mozilla Remote Settings list matching. (3) `7z u` kept stale equal-size `camoufox.exe` until atomic ZIP rewrite. (4) Firefox 161 removed socket process, breaking proxied WebRTC UDP until parent-IPC broker port + security review fixes (endpoint pinning, sender context auth, loopback route probe, Windows SOCKS TCP bind). | Windows: 1048/1048 Grade A, 46/46 WebRTC, all security guards. Linux: 93/93 applicable patch guards, live `camoufox fetch` E2E. | First full fork baseline; keep warm Docker container (`32 GiB` RAM, `CARGO_BUILD_JOBS=2`) and use `ci.fork_upgrade` for `162.0`. |
| 2026-12-08 | `161.0` -> `162.0` (`beta.36`) | 3 rebased (`72` total; `70/72` applied cleanly) | (1) Firefox 162 upstreamed Playwright's `mEvaluatingScriptCount` fix (`ScriptLoader.h/.cpp` hunks dropped from `0-playwright.patch`) and added `command` to `SynthesizeMouseEventData` (`Window.webidl`, `nsContentUtils.cpp`). (2) Linux `--preflight` caught Firefox 162 splitting `WorkerFontVisibilityProvider` out of `WorkerPrivate` (`anti-font-fingerprinting.patch` updated). (3) Recursive `*.orig` cleanup broke vendored Rust `.cargo-checksum.json` (`Cargo.toml.orig`); restored from tarball and documented. (4) Stock Firefox 162 removed `contentaccessible=yes` from 5 packages including `chrome://global/content/` (`contentaccessible-parity.py` `LIVE_PROBES` updated). | Windows: 1048/1048 Grade A, 46/46 WebRTC, all security/idle guards. Linux: `version-pin`, `tracking-protection-lists`, `certificate-revocations`, `contentaccessible-parity`, `worker-config-reads` (467M reads), `stock-parity-probes`, `context-lists-across-processes`, live `camoufox fetch` E2E. | Much smoother (~15 min rebase + unattended builds); added `ci.fork_upgrade audit-patches`, `refresh-manifest`, and LF normalization in `bump --pin`. |
| 2026-12-21 | `162.0` -> `162.0.2` (`beta.37`) + Tier 1 upstream cherry-picks | 6 new + 4 regenerated (`78` total) | (1) Mozilla shipped `162.0.2` same day (on top of `162.0.1`/MFSA 2026-142) and disabled `dom.fetch.streaming_upload` (Bug 2106544), so `camoufox.cfg` kept stock `false`. (2) Firefox 162 `VideoFrame::Resource` refactor required porting `webcodecs-canvas-protection.patch` onto `ValidateImage` + `Resource`; `idle-window-trim.patch` switched `MakeUnique` -> `std::make_unique` for 162.0.2 `WebRenderAPI.cpp`. (3) `#1191` (`GetSpoofedOS() == None` stock-only bundled fonts on Windows) omits bundled macOS fonts on bare per-context launches (`build_tester` 1045/1048 Grade A; `macOS Global` 118/118). | Windows: 1045/1048 Grade A, 46/46 WebRTC, security & Tier 1 guards. Linux: all 27 guards pass (`firefox-version-pin`, `tracking-protection-lists`, `certificate-revocations`, `contentaccessible-parity`, `webrtc-socks5-udp`, `video-frame-canvas-protection`, `timezone-local-time`, `extension-startup-gc`, `idle-window-trim`, `context-font-local-routes`, etc.). | Added `upstream-check` and `verify-pristine` to `ci/fork_upgrade.py`. |
| *(next)* | `162.0.2` -> `163.0` (`beta.38`) | *TBD* | *TBD* | *TBD* | Run `ci.fork_upgrade upstream-check`, `check`, `bump --pin`, `refresh-manifest`, `audit-patches`, `verify-pristine`, then Linux+Windows `--preflight`. |
