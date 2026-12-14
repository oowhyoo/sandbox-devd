# 04: Cut Container Over to Unpacked Extension Runtime and Pass Chromium E2E `selftest.py`

**What to build:** Switch the `gemini-auto` Docker image, `app/entrypoint.sh`, and host `./gauto` CLI from port-9222 CDP injection to native Chromium unpacked extension loading (`--load-extension=/opt/gauto/extension` + managed `server` policy + `bridge.py`), and update `tests/selftest.py` to verify L1, L2, and L3 end-to-end inside the real containerized Chromium runtime alongside `tests/test_gswarm_git.py`.

**Blocked by:** `01: Build Stateless asyncio IPC Bridge and Public Socket Seam`, `03: Add Extension Worker Lease Engine, Priority uiQueue, and turnSeq Settlement`.

**Status:** ready-for-agent

## Acceptance Criteria

- [ ] `extras/gemini-auto/Dockerfile` installs `/etc/chromium/policies/managed/gauto.json` configuring `{"role": "server", "bridgeUrl": "ws://127.0.0.1:9223/ws"}`.
- [ ] `extras/gemini-auto/app/entrypoint.sh` launches Chromium under Xvfb/Openbox with `--load-extension=/opt/gauto/extension --disable-features=DisableLoadExtensionCommandLineSwitch,CalculateNativeWinOcclusion,HttpsUpgrades,DeviceBoundSessions,BoundSessionCredentials --silent-debugger-extension-api` (without `--remote-debugging-port=9222`) and supervises `python3 /opt/gauto/bridge.py`.
- [ ] `extras/gemini-auto/gauto` bind-mounts `extension/` read-only to `/opt/gauto/extension:ro` alongside `app/` (`/opt/gauto:ro`), recreates the container automatically when mount topology changes, and keeps `build`, `start`, `standby`, `login`, `reload`, `stop`, `status`, `stats`, and `logs` working unchanged.
- [ ] `extras/gemini-auto/tests/selftest.py` passes end-to-end against the real containerized Chromium + unpacked `extension/` + `bridge.py` + deterministic mock Gemini server, verifying `DOM-Instant` approval, `chrome.debugger` `isTrusted` click fallback, non-confirmation dialog immunity, Pinned Hub sidebar rotation, redirect-bounce cooldown, dead-stream reload, `auth_required` and `/sorry` CAPTCHA halts, 5-lease concurrency cap, Task-mode & `Hydrogen`/`Neon`/`Carbon` model selection + Hub baseline restoration, stale-turn `turnSeq` settlement protection, in-place `Carbon` escalation, and lease release.
- [ ] `extras/gemini-auto/tests/test_gswarm_git.py` and `extras/gemini-auto/tests/test_bridge_rpc.py` pass with zero regressions.
