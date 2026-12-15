# 03: Online-first `./gauto build` hot-swap, displaced image GC, and crash-bubble suppression

**What to build:** Upgrade `./gauto build` so it builds `gemini-auto:latest` while the existing container stays online, automatically hot-swaps and restarts the container using saved `control.json` parameters if it was running prior to the build (leaving it stopped if it was stopped), removes the specific displaced old image ID if untagged, and suppresses Chromium's `"Restore pages?"` crash bubble in `app/entrypoint.sh`.

**Blocked by:** None (can start immediately)

**Status:** ready-for-agent

## Acceptance Criteria

- [ ] `./gauto build` executes `docker build` before stopping a running `gemini-auto` container; if `docker build` fails, the running container is left untouched.
- [ ] When `gemini-auto` was `running` before `./gauto build`, the newly built image is immediately started back into the prior `control.json` mode (`guard` or `login`) with preserved `ttl_sec`, `idle_sec`, and `max_tabs`; when `gemini-auto` was not running, no container is started.
- [ ] When `docker build` produces a new image ID different from the previous `gemini-auto:latest` image ID, `./gauto build` attempts `docker rmi <old_id>` non-fatally so displaced `<untagged>` images do not accumulate, without pruning unrelated host images.
- [ ] `app/entrypoint.sh` launches Chromium with `--hide-crash-restore-bubble` (and resets unclean exit markers if present) so container restarts do not overlay `"Restore pages?"` on `:99`.
