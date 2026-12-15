# 03: `ghistory --chat-id` alias, zero-exec `BrowserSignin` label inspection, and root `pre-commit` hook

**What to build:** Add `--chat-id` and `--chat` aliases to `ghistory export`, bake `gauto.browser_signin=0` into `Dockerfile` / `./gauto build` so `read_image_health` reads `BrowserSignin` from `docker inspect` labels without spawning `docker exec` on every `./gauto status`, and activate an executable `.git/hooks/pre-commit` in `sandbox-devd` that runs `extras/gemini-auto/ops/verify-harness.sh` when `extras/gemini-auto/` changes are staged.

**Blocked by:** None (can start immediately)

**Status:** ready-for-agent

## Acceptance Criteria

- [ ] `ghistory export --chat-id <id>` and `ghistory export --chat <id>` resolve target IDs identically to `--ids <id>`.
- [ ] `gauto` labels built images with `gauto.browser_signin=0`, and `read_image_health` resolves `browser_signin_policy == 0` via `docker inspect` without calling `docker exec` when the label is present (retaining `docker exec` fallback for unlabeled containers).
- [ ] `extras/gemini-auto/ops/pre-commit` exists and routes staged `extras/gemini-auto/` changes to `extras/gemini-auto/ops/verify-harness.sh` (and root staged changes to root `ops/verify-harness.sh`) without modifying `sandbox-devd/ops/verify-harness.sh`.
