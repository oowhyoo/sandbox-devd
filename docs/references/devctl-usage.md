# devx & devctl Reference

## 1. Python Module (`python3 -m devx`)

Write `.devx.py` in the working directory and run `python3 -m devx` with zero arguments. Running `python3 -m devx` with no `.devx.py` prints connectivity status and function signatures:

```python
import devx

devx.sh("git status -sb", cwd="projects/app", timeout=300)
devx.py("script.py", args=["--check"], cwd="projects/app")
devx.pull(["projects/app/a.go", "projects/app/b.go"], "./work/")
devx.sync("./work", "projects/app", delete=True)
jid = devx.job_start(["bash", "-lc", "make build"], cwd="projects/app")
devx.job_logs(jid, follow=True)
```

- Always use home-relative remote paths (`projects/<repo>`, without `~`).
- Protected host paths (`~/.config/devd`, `~/.local/bin/devd`, `~/.config/systemd/user/devd.service`) reject remote HTTP file writes; update via source repo and host shell instead.

## 2. Direct CLI (`devctl`)

Run `devctl --help` or `devctl <subcmd> --help` (`status`, `run`, `exec`, `push`, `pull`, `sync`, `job`, `install-sdk`, `pool-stop`) for terminal usage.

## 3. Troubleshooting

- `401 ERR_UNAUTHORIZED`: Token expired or rotated; re-export bundle via `devd bundle` or mint a key with `devd token static`.
- `403 ERR_PATH_OUTSIDE_ROOT`: Path resolved outside `allowed_roots` in `~/.config/devd/config.json`; pass home-relative paths (`projects/app`).
