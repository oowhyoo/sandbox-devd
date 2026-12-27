# Adapting `sandbox-devd` Progressive Skills to Your Devices

`skill/SKILL.md` is intentionally kept **platform-agnostic (`<= 45` lines)** so agents never waste context on OS quirks they are not touching. Tailor progressive disclosure to your own topology using either pattern below.

## Pattern A: Host-Resident L1/L2 (Recommended for SSH / LAN Hubs)

1. Copy `skill/templates/AGENTS.md.tmpl` to `~/AGENTS.md` on your host and fill in your real directories, services, and quick health commands (`<= 150` lines).
2. Copy only the matching cards from `skill/facets/*.md` into your host's `docs/nodes.md` (single file while `<= 150` lines).
3. Once `docs/nodes.md` exceeds `150` lines or nodes accumulate task runbooks, split each device into `docs/nodes/<target>/README.md` (with sibling `<task>.md` runbooks) and list them in `~/AGENTS.md`'s Progressive Context Index so agents load only the target node directory alongside `~/AGENTS.md`.

## Pattern B: Multi-File Cloud Skill (`SKILL.md` + `references/*.md`)

If you prefer self-contained cloud skills (no host-resident `docs/nodes.md`), bundle `skill/SKILL.md` together with your customized `references/<target>.md` files (derived from `skill/facets/*.md`) in one skill directory and upload it to your agent platform.

## One-Pass Read-Only Self-Discovery Prompt

Paste this prompt into an agent connected via `devctl` to generate your tailored `~/AGENTS.md` and `docs/nodes.md` automatically:

```text
Run parallel read-only atomic `devctl -- <cmd>` inspections on my host to detect:
1) OS/kernel, CPU/RAM, top-level `~` directories, and active systemd/Docker services;
2) SSH config aliases (`~/.ssh/config` hostnames/aliases only, never private keys), attached ADB devices, and local helper wrappers in `~/.local/bin`.
Do NOT read `.env`, private keys, or credentials.
Then draft a concise `~/AGENTS.md` (<= 120 lines) from `skill/templates/AGENTS.md.tmpl` and a `docs/nodes.md` selecting only the matching `skill/facets/*.md` cards for my actual devices.
```
