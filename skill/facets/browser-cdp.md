# Facet: Remote Browser Automation via CDP (`<BROWSER_HOST>`)

- **Health Check First:** Verify the CDP endpoint (`http://localhost:<CDP_PORT>/json/version` via local tunnel or wrapper such as `win-browser` / `agent-browser`) before issuing page actions.
- **Snapshot Over Blind Clicks:** Capture accessibility/DOM snapshots or compact text extracts rather than dumping full raw HTML into stdout.
- **Artifact Hygiene:** Save screenshots or traces into a dedicated scratch directory (`~/tmp/`) and transfer with `devctl pull` only when visual inspection is required.
- **Session Isolation:** Never dump browser cookies, `localStorage` tokens, or saved credentials to stdout.
