# Facet: Custom SSH Node (`<NODE_ALIAS>`)

- **Identity:** `<OS_ARCH>` | SSH alias: `<NODE_ALIAS>` | Service manager: `<systemd|launchd|docker>`
- **Health Probe:** `ssh -o BatchMode=yes -o ConnectTimeout=5 <NODE_ALIAS> 'uname -a; uptime'`
- **Workspace & Constraints:** Document key directories, read-only mounts, and privilege boundaries (e.g. non-interactive `sudo` rules) here in `<= 15` lines.
- **Quirks:** Note non-standard shells, PATH locations, or sleep/wake behavior so agents avoid trial-and-error retries.
