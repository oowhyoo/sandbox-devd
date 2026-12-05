"""Workspace client helper library for devd."""

import os
import subprocess
import sys
import threading
from pathlib import Path

SUMMARY = """Usage (create .devx.py in working directory and run 'python3 -m devx'):
  import devx
  devx.sh(script, cwd="", timeout=300, check=True)    # Bash on Linux hosts, PowerShell on Windows hosts
  devx.py(code_or_file, args=None, cwd="", timeout=300, check=True)
  devx.cmd(argv, cwd="", stdin="", timeout=300, check=True)
  devx.pull(remote_or_list, local_path, include_all=False)
  devx.push(local_path, remote_path, mode="")
  devx.sync(local_dir, remote_dir, delete=False, force=False)
  devx.job_start(argv, cwd="", label="", timeout=3600)
  devx.job_logs(job_id, follow=False) / devx.job_list() / devx.job_cancel(job_id)"""


def _cli_path() -> str:
    ext = ".exe" if os.name == "nt" else ""
    for p in (
        os.environ.get("DEVCTL_BIN", ""),
        str(Path.home() / ".local" / "share" / "devctl" / f"devctld{ext}"),
        str(Path.home() / ".local" / "bin" / f"devctl{ext}"),
    ):
        if p and os.path.isfile(p):
            return p
    raise FileNotFoundError("devctl binary not found")


def _pump_fd(pipe, dst_buf, acc: bytearray) -> None:
    fd = pipe.fileno()
    try:
        while True:
            chunk = os.read(fd, 4096)
            if not chunk:
                break
            acc.extend(chunk)
            if dst_buf is not None:
                dst_buf.write(chunk)
                dst_buf.flush()
    finally:
        pipe.close()


def _invoke(args: list[str], stdin_text: str | None = None, check: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.Popen(
        [_cli_path(), *args],
        stdin=(subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    out_acc, err_acc = bytearray(), bytearray()
    out_buf = getattr(sys.stdout, "buffer", None)
    err_buf = getattr(sys.stderr, "buffer", None)
    t_out = threading.Thread(target=_pump_fd, args=(proc.stdout, out_buf, out_acc), daemon=True)
    t_err = threading.Thread(target=_pump_fd, args=(proc.stderr, err_buf, err_acc), daemon=True)
    t_out.start()
    t_err.start()
    if stdin_text is not None and proc.stdin is not None:
        try:
            proc.stdin.write(stdin_text.encode("utf-8"))
        except BrokenPipeError:
            pass
        finally:
            proc.stdin.close()
    rc = proc.wait()
    t_out.join()
    t_err.join()
    out_str = out_acc.decode("utf-8", errors="replace")
    err_str = err_acc.decode("utf-8", errors="replace")
    if check and rc != 0:
        raise subprocess.CalledProcessError(rc, args[0], out_str, err_str)
    return subprocess.CompletedProcess(args, rc, out_str, err_str)


def status() -> str:
    return _invoke(["status"]).stdout.strip()


def cmd(argv: list[str], cwd: str = "", stdin: str = "", timeout: int = 300, check: bool = True) -> subprocess.CompletedProcess:
    cli_args = ["exec", "--timeout", str(timeout)]
    if cwd:
        cli_args.extend(["-C", cwd])
    if stdin:
        cli_args.extend(["--stdin", "-"])
    cli_args.append("--")
    cli_args.extend(str(a) for a in argv)
    return _invoke(cli_args, stdin_text=(stdin if stdin else None), check=check)


def sh(script: str, cwd: str = "", timeout: int = 300, check: bool = True) -> subprocess.CompletedProcess:
    cli_args = ["run", "--timeout", str(timeout)]
    if cwd:
        cli_args.extend(["-C", cwd])
    cli_args.extend(["-f", "-"])
    return _invoke(cli_args, stdin_text=script, check=check)


def py(code_or_file: str, args: list[str] | None = None, cwd: str = "", timeout: int = 300, check: bool = True) -> subprocess.CompletedProcess:
    source = code_or_file
    if "\n" not in code_or_file and Path(code_or_file).is_file():
        source = Path(code_or_file).read_text(encoding="utf-8")
    argv = ["python3", "-"] + [str(a) for a in (args or [])]
    return cmd(argv, cwd=cwd, stdin=source, timeout=timeout, check=check)


def pull(remote: str | list[str], local_path: str, include_all: bool = False) -> str:
    items = [remote] if isinstance(remote, str) else list(remote)
    flags = ["--include-all"] if include_all else []
    return _invoke(["pull", *flags, *items, str(local_path)]).stdout


def push(local_path: str, remote_path: str, mode: str = "") -> str:
    flags = ["--mode", mode] if mode else []
    return _invoke(["push", str(local_path), remote_path, *flags]).stdout


def sync(local_dir: str, remote_dir: str, delete: bool = False, force: bool = False, exclude: list[str] | None = None) -> str:
    cli_args = ["sync"]
    if delete:
        cli_args.append("--delete")
    if force:
        cli_args.append("--force")
    for pat in exclude or []:
        cli_args.extend(["--exclude", pat])
    cli_args.extend([str(local_dir), remote_dir])
    return _invoke(cli_args).stdout


def job_start(argv: list[str], cwd: str = "", label: str = "", timeout: int = 3600) -> str:
    cli_args = ["job", "start", "--timeout", str(timeout)]
    if cwd:
        cli_args.extend(["-C", cwd])
    if label:
        cli_args.extend(["--label", label])
    cli_args.append("--")
    cli_args.extend(str(a) for a in argv)
    return _invoke(cli_args).stdout.strip()


def job_list() -> str:
    return _invoke(["job", "list"]).stdout


def job_logs(job_id: str, follow: bool = False) -> str:
    flags = ["--follow"] if follow else []
    return _invoke(["job", "logs", job_id, *flags]).stdout


def job_cancel(job_id: str) -> str:
    return _invoke(["job", "cancel", job_id]).stdout


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    task_py = Path(".devx.py")
    if task_py.is_file():
        code = compile(task_py.read_text(encoding="utf-8"), str(task_py), "exec")
        exec(code, {"__name__": "__main__", "__file__": str(task_py)})
        return 0
    status()
    print(SUMMARY)
    return 0


if __name__ == "__main__":
    sys.exit(main())
