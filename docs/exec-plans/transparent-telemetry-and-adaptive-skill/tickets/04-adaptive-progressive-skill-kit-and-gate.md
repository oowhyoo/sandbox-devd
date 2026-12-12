# 04: User-Adaptive Progressive Skill Kit, Portability Gate & Host `v0.3.0` Rollout

**What to build:** Upgrade `skill/SKILL.md` to a strictly platform-agnostic `<= 45`-line L0 contract (`<!-- skill-rev: v0.3.0 -->`), add `skill/ADAPTATION.md`, `skill/templates/AGENTS.md.tmpl`, and composable `skill/facets/*.md`, enforce `skill/` line-cap and zero-personal-IP portability in `ops/verify-harness.sh`, and roll out `v0.3.0` on the Debian host with live self-update verification.

**Blocked by:** 02, 03

**Status:** ready-for-agent

## Acceptance Criteria

- [ ] `skill/SKILL.md` is `<= 45` lines, contains `<!-- skill-rev: v0.3.0 -->`, encodes batching, bounded wait, `POLICY_DECISION_DENY` circuit-breaker, and 2-step progressive routing, and contains zero RFC1918/Tailscale IPs or personal hostnames.
- [ ] `skill/facets/{windows-ssh,openwrt,android-adb,browser-cdp,custom-ssh-node}.md`, `skill/templates/AGENTS.md.tmpl`, and `skill/ADAPTATION.md` (Pattern A + Pattern B + read-only self-discovery prompt) are complete and portable.
- [ ] `ops/verify-harness.sh` fails if `skill/SKILL.md` exceeds 45 lines, lacks `skill-rev`, or contains private IPs.
- [ ] Host `./ops/setup-host.sh` deploys `0.3.0+<sha>`, refreshes `~/backups/devd/devctl-sandbox-bundle.tar.gz`, and a live `devctl status` from this sandbox records a valid entry in `~/.local/share/devd/audit.jsonl`.
