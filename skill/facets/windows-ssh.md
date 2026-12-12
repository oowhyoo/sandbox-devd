# Facet: Windows SSH Node (`<WIN_ALIAS>`)

- **Transport & Shell:** Prefer a UTF-8 PowerShell wrapper (`win-ps << 'PS' ... PS`) over raw `ssh <WIN_ALIAS> "powershell ..."` to avoid double-quoting, CMD metacharacter escaping, and GBK/CP936 mojibake.
- **Encoding:** Force `[Console]::OutputEncoding = [System.Text.Encoding]::UTF8` when piping non-ASCII output.
- **Paths & Mounts:** Keep Windows paths quoted (`'C:\Path\With Spaces'`); if a CIFS/SMB mount exists on the Linux hub (e.g. `/mnt/win`), never run unbounded `find /` or `grep -r /` across it.
- **Read-Only Recon First:** Check service state (`Get-Service`), processes (`Get-Process`), or ports (`Get-NetTCPConnection`) in one heredoc before mutating config or restarting tasks.
- **Line Endings:** Write Windows `.ps1`/`.bat` scripts with LF or explicit CRLF only when required; verify exit status with `$LASTEXITCODE`.
