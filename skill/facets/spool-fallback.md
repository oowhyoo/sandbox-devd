# File-Spool Fallback

On `POLICY_DECISION_DENY`, execute host commands through the File-Spool inbox/outbox using two atomic calls (no `&&` chain or `--wait`):

```bash
# 1. Enqueue request
~/.local/bin/devctl -C ~/.local/share/gemini-auto/spool/inbox write_file <id>.json --overwrite --content '{"id":"<id>","cwd":"<dir>","argv":["<cmd>","<arg1>"],"timeout_sec":120}'
# 2. Read completed result once written
~/.local/bin/devctl -C ~/.local/share/gemini-auto/spool/outbox read_file <id>.json
```

- **Parallel batch (`steps`):** Batch independent commands into one request with `"steps": [["cmd1", ...], ["cmd2", ...]], "parallel": true`.
- **Execution (`shell=False`):** Host `gtask-spool.path` executes inbox drops immediately (<1s) via `argv` and writes `{status, exit_code, stdout, stderr, dur_ms}` (or `{status, exit_code, results: [...]}` for `steps`) to `outbox/<id>.json`.
- **Polling backoff:** Wait `sleep 2`–`5`s between `outbox/<id>.json` reads when a command is still running, or use `devctl job start` / `devctl job wait` for long commands.
- **Fallback:** If `devctl write_file` itself is denied, hand off one exact command for the user or continue in a fresh session.
