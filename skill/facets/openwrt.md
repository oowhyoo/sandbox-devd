# Facet: OpenWrt / BusyBox Router (`<ROUTER_ALIAS>`)

- **Shell Limits:** OpenWrt runs `ash` / BusyBox (`sh`), not Bash. Avoid arrays, `[[ ... ]]`, `pipefail`, `process substitution`, and GNU-only flags (`grep -P`, `sed -i` variations).
- **Safe Read-Only Probes:** Use `uci show <pkg>`, `ip -br a`, `nft list ruleset`, `logread -l 50`, and `ubus call system board` in one batched SSH call.
- **Atomic Config & Rollback Guard:** Never edit `/etc/config/*` blindly over the active uplink. Stage changes via `uci set`, verify with `uci changes`, and apply through a rollback-guarded wrapper (e.g. `owrt-apply` with a timed revert if connectivity drops).
- **Storage & Flash Wear:** Write temporary diagnostics to `/tmp` (RAM tmpfs), never to overlay flash.
