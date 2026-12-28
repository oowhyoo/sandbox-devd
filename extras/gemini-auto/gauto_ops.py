"""Cohesive Docker, control-file, and status-formatting helpers for gauto."""

import hashlib
import json
import os
import pathlib
import socket
import stat
import subprocess
import time

import account_ctx

REPO_DIR = pathlib.Path(__file__).resolve().parent
IMAGE_NAME = "gemini-auto:latest"
DOCKERFILE_LABEL = "gauto.dockerfile_sha"
BROWSER_SIGNIN_LABEL = "gauto.browser_signin"


def run_cmd(cmd, check=True, capture=False):
    return subprocess.run(cmd, check=check, text=True, capture_output=capture)


def _gpu_docker_args() -> list[str]:
    if os.environ.get("GAUTO_DISABLE_GPU", "").strip().lower() in ("1", "true", "yes"):
        return []
    render_node = pathlib.Path("/dev/dri/renderD128")
    if not render_node.exists():
        return []
    args: list[str] = []
    seen_gids: set[int] = set()
    for dev in (render_node, pathlib.Path("/dev/dri/card0")):
        if not dev.exists():
            continue
        args.extend(["--device", str(dev)])
        gid = dev.stat().st_gid
        if gid not in seen_gids:
            seen_gids.add(gid)
            args.extend(["--group-add", str(gid)])
    return args


def dockerfile_sha() -> str:
    df = REPO_DIR / "Dockerfile"
    if not df.is_file():
        return ""
    return hashlib.sha256(df.read_bytes()).hexdigest()[:12]


def fmt_sec(sec) -> str:
    if sec is None:
        return "unlimited"
    sec = max(0, int(sec))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h{m:02d}m"
    if m:
        return f"{m}m{s:02d}s"
    return f"{s}s"


def norm_url(url: str) -> str:
    return (url or "").split("?")[0].rstrip("/")


def inspect_label(target: str, label: str = DOCKERFILE_LABEL, runner=run_cmd) -> str:
    res = runner(
        ["docker", "inspect", "-f", f'{{{{index .Config.Labels "{label}"}}}}', target],
        check=False,
        capture=True,
    )
    if res.returncode != 0:
        return ""
    val = res.stdout.strip()
    return "" if val in ("", "<no value>") else val


def inspect_image_id(image_ref: str, runner=run_cmd) -> str:
    res = runner(["docker", "image", "inspect", "-f", "{{.Id}}", image_ref], check=False, capture=True)
    return res.stdout.strip() if res.returncode == 0 else ""


def inspect_container_status(container_name: str, runner=run_cmd) -> str:
    res = runner(
        ["docker", "inspect", "-f", "{{.State.Status}}", container_name],
        check=False,
        capture=True,
    )
    return res.stdout.strip().lower() if res.returncode == 0 else ""


def image_exists(runner=run_cmd) -> bool:
    res = runner(["docker", "image", "inspect", IMAGE_NAME], check=False, capture=True)
    return res.returncode == 0


def container_info(container_name: str, runner=run_cmd):
    res = runner(
        ["docker", "inspect", "-f", "{{.State.Status}}|{{.State.StartedAt}}", container_name],
        check=False,
        capture=True,
    )
    if res.returncode != 0:
        return None
    parts = res.stdout.strip().split("|", 1)
    return {"status": parts[0], "started_at": parts[1] if len(parts) > 1 else ""}


def read_container_browser_signin(container_name: str, running: bool, runner=run_cmd):
    if not running:
        return None
    labeled = inspect_label(container_name, BROWSER_SIGNIN_LABEL, runner=runner)
    if labeled != "":
        try:
            return int(labeled)
        except ValueError:
            pass
    res = runner(
        ["docker", "exec", container_name, "cat", "/etc/chromium/policies/managed/gauto.json"],
        check=False,
        capture=True,
    )
    if res.returncode != 0:
        return None
    try:
        return json.loads(res.stdout).get("BrowserSignin")
    except Exception:
        return None


def read_image_health(ctx: account_ctx.AccountContext, cinfo: dict, runner=run_cmd) -> dict:
    want = dockerfile_sha()
    img_sha = inspect_label(IMAGE_NAME, runner=runner)
    ctr_sha = inspect_label(ctx.container_name, runner=runner) if cinfo else ""
    running = bool(cinfo and cinfo.get("status") == "running")
    bs = read_container_browser_signin(ctx.container_name, running, runner=runner)
    active_sha = ctr_sha if cinfo else img_sha
    stale = bool(want and active_sha != want) or (running and bs != 0)
    return {
        "dockerfile_sha": want,
        "image_sha": img_sha,
        "container_sha": ctr_sha,
        "browser_signin_policy": bs,
        "image_stale": stale,
    }


def read_saved_control(ctx: account_ctx.AccountContext) -> dict:
    if ctx.control_file.is_file():
        try:
            doc = json.loads(ctx.control_file.read_text(encoding="utf-8"))
            if isinstance(doc, dict):
                return doc
        except Exception:
            pass
    return {"mode": "guard", "ttl_sec": 0, "idle_sec": 0, "max_tabs": 6, "passive_guard": bool(ctx.passive_guard)}


def write_control(ctx: account_ctx.AccountContext, doc: dict) -> None:
    account_ctx.ensure_account_dirs(ctx)
    payload = {
        "mode": str(doc.get("mode") or "guard"),
        "ttl_sec": int(doc.get("ttl_sec") or 0),
        "idle_sec": int(doc.get("idle_sec") or 0),
        "max_tabs": int(doc.get("max_tabs") or 6),
        "passive_guard": bool(doc.get("passive_guard", ctx.passive_guard)),
        "started_at": doc.get("started_at") or time.time(),
    }
    tmp = ctx.control_file.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    tmp.replace(ctx.control_file)


def resolve_proxy_url() -> str:
    val = os.environ.get("GAUTO_PROXY_URL", "").strip()
    if val:
        return val
    cfg = pathlib.Path.home() / ".config" / "gemini-auto" / "env"
    if not cfg.is_file():
        return ""
    for raw in cfg.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if line.startswith("GAUTO_PROXY_URL="):
            return line.split("=", 1)[1].strip().strip("\"'")
    return ""


def detect_lan_ips() -> list:
    ips = []
    try:
        out = subprocess.check_output(["hostname", "-I"], text=True).split()
        for ip in out:
            if (ip.startswith("192.168.") and not ip.startswith("192.168.122.")) or ip.startswith("100.") or ip.startswith("10."):
                ips.append(ip)
    except Exception:
        pass
    return ips or ["127.0.0.1"]


DEFAULT_VNC_IDLE_SEC = 900
CHALLENGE_STANDBY_REASONS = ("captcha_challenge", "auth_required")


def toggle_vnc(container_name: str, enable: bool, runner=run_cmd) -> None:
    action = "start" if enable else "stop"
    runner(["docker", "exec", container_name, "/opt/gauto/vnc-ctl.sh", action], check=False, capture=True)


def sync_standby_vnc(container_name: str, status_doc: dict, prev_mode: str = "", runner=run_cmd):
    if not isinstance(status_doc, dict) or not container_name:
        return None
    mode = str(status_doc.get("mode") or "")
    reason = str(status_doc.get("stop_reason") or "")
    if mode == "standby" and reason in CHALLENGE_STANDBY_REASONS:
        toggle_vnc(container_name, True, runner=runner)
        return True
    if mode == "guard" and not status_doc.get("needs_human_action") and not reason and (prev_mode == "standby" or status_doc.get("vnc_auto_enabled")):
        toggle_vnc(container_name, False, runner=runner)
        return False
    return None


def reap_idle_vnc(snaps: list, max_idle_sec: int = DEFAULT_VNC_IDLE_SEC, runner=run_cmd) -> list:
    stopped = []
    for snap in snaps or []:
        if not isinstance(snap, dict) or not snap.get("running"):
            continue
        cname = str(snap.get("container_name") or f"gemini-auto-{snap.get('name', '')}")
        if not cname or cname == "gemini-auto-":
            continue
        res = runner(
            ["docker", "exec", cname, "/opt/gauto/vnc-ctl.sh", "idle-stop", str(int(max_idle_sec))],
            check=False,
            capture=True,
        )
        if getattr(res, "returncode", 1) == 0 and (getattr(res, "stdout", "") or "").strip() == "stopped":
            stopped.append(str(snap.get("name") or cname))
    return stopped


def graceful_remove_container(container_name: str, info: dict, runner=run_cmd) -> None:
    if not info:
        return
    status = info.get("status")
    if status == "paused":
        runner(["docker", "unpause", container_name], check=False, capture=True)
    if status in ("running", "paused"):
        toggle_vnc(container_name, False, runner=runner)
        runner(["docker", "stop", "-t", "15", container_name], check=False, capture=True)
    runner(["docker", "rm", "-f", container_name], check=False, capture=True)


def ensure_container_running(ctx: account_ctx.AccountContext, port=None, runner=run_cmd, build_fn=None) -> bool:
    account_ctx.ensure_account_dirs(ctx)
    use_port = int(port if port is not None else ctx.vnc_port)
    if not image_exists(runner=runner) and build_fn is not None:
        build_fn(None)
    info = container_info(ctx.container_name, runner=runner)
    if info:
        fmt = '{{range .Mounts}}{{if eq .Destination "/opt/gauto"}}{{.Source}}{{end}}{{end}}|{{range .Mounts}}{{if eq .Destination "/opt/gauto-ext"}}{{.Source}}{{end}}{{end}}'
        cur_mounts = runner(["docker", "inspect", "-f", fmt, ctx.container_name], check=False, capture=True).stdout.strip()
        want_mounts = f"{(REPO_DIR / 'app').resolve()}|{(REPO_DIR / 'extension').resolve()}"
        if cur_mounts != want_mounts:
            graceful_remove_container(ctx.container_name, info, runner=runner)
            info = None
    if info and info["status"] == "paused":
        runner(["docker", "unpause", ctx.container_name], capture=True)
        return False
    if info and info["status"] == "running":
        return False
    if info:
        runner(["docker", "start", ctx.container_name], capture=True)
        return True
    want_sha, img_sha = dockerfile_sha(), inspect_label(IMAGE_NAME, runner=runner)
    if want_sha and img_sha != want_sha:
        print(
            f"[gauto] WARNING: Docker image {IMAGE_NAME} is stale "
            f"(image={img_sha or 'unlabeled'} vs Dockerfile={want_sha}). Run `./gauto build` to apply Dockerfile/policy changes."
        )
    b0, b1 = hashlib.sha256(ctx.name.encode("utf-8")).digest()[:2]
    if (b0, b1) in ((0x00, 0x00), (0xFF, 0xFF)):
        b1 = 0x01
    mac_addr = f"02:42:ac:11:{b0:02x}:{b1:02x}"
    docker_cmd = [
        "docker", "run", "-d", "--init",
        "--restart=unless-stopped",
        "--name", ctx.container_name,
        "--hostname", f"gemini-auto-{ctx.name}",
        "--mac-address", mac_addr,
        "--cap-add=SYS_ADMIN",
        "--shm-size=2g",
        *_gpu_docker_args(),
        "-p", f"{use_port}:6080",
        "-e", "HOME=/data/home",
        "-e", f"GAUTO_PROXY_URL={resolve_proxy_url()}",
        "-e", f"GAUTO_PASSIVE_GUARD={'1' if ctx.passive_guard else '0'}",
        "-v", f"{ctx.account_dir}:/data",
        "-v", f"{REPO_DIR / 'app'}:/opt/gauto:ro",
        "-v", f"{REPO_DIR / 'extension'}:/opt/gauto-ext:ro",
        IMAGE_NAME,
    ]
    runner(docker_cmd, capture=True)
    return True


def wait_supervisor_ready(ctx: account_ctx.AccountContext, timeout_sec: float = 6.0) -> None:
    sock = ctx.sock_path
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        if sock.exists():
            try:
                if not stat.S_ISSOCK(sock.stat().st_mode):
                    return
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as cli:
                    cli.settimeout(0.25)
                    cli.connect(str(sock))
                return
            except OSError:
                pass
        time.sleep(0.1)


def _apply_tab_event(per_url: dict, ev: dict) -> None:
    kind = ev.get("kind")
    if kind not in ("auto_approved", "dead_stream_refreshed", "remote_stall_refreshed"):
        return
    key = norm_url(ev.get("url", "")) or (ev.get("title") or "unknown")
    rec = per_url.setdefault(key, {
        "url": key, "title": ev.get("title") or key, "clicks": 0, "refreshes": 0,
        "last_ts": "", "last_button": "", "last_mode": "", "last_latency_ms": None, "last_snippet": "",
    })
    rec["title"] = ev.get("title") or rec["title"]
    if kind == "auto_approved":
        rec["clicks"] += 1
        rec["last_ts"] = ev.get("ts", "")
        rec["last_button"] = ev.get("button", "")
        rec["last_mode"] = ev.get("mode", "")
        rec["last_latency_ms"] = ev.get("latency_ms")
        rec["last_snippet"] = (ev.get("snippet") or "")[:60]
    else:
        rec["refreshes"] += 1
        rec["last_ts"] = rec["last_ts"] or ev.get("ts", "")


def aggregate_tab_events(ctx: account_ctx.AccountContext) -> dict:
    per_url = {}
    if not ctx.events_file.exists():
        return per_url
    for line in ctx.events_file.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            _apply_tab_event(per_url, json.loads(line))
        except Exception:
            continue
    return per_url


def print_timers_line(st: dict, running: bool) -> None:
    if st.get("mode") == "standby" or (not running and st.get("stop_reason")):
        reason = st.get("stop_reason") or "standby"
        print(f"Standby   : {reason} (at {st.get('updated_at', '-')}; run ./gauto start to wake)")
        return
    if not running:
        return
    now = time.time()
    started_at = float(st.get("started_at") or now)
    last_act = float(st.get("last_activity_ts") or started_at)
    ttl_sec = int(st.get("ttl_sec") or 0)
    ttl_left = max(0, int(ttl_sec - (now - started_at))) if ttl_sec > 0 else None
    print(
        f"Timers    : uptime={fmt_sec(now - started_at)} | "
        f"ttl_left={fmt_sec(ttl_left)} | "
        f"idle={fmt_sec(now - last_act)}/{fmt_sec(st.get('idle_limit_sec'))}"
    )


def hub_diag_suffix(t: dict, mode: str) -> str:
    if t.get("role") != "HUB" and not t.get("is_hub"):
        return ""
    age = t.get("sample_age_s")
    total = t.get("sidebar_total")
    hot = len(t.get("sidebar_hot") or [])
    if age is None and total is None:
        return " | [HUB-DIAG-MISSING]" if mode == "guard" else ""
    parts = [f"sample={age}s"]
    if t.get("last_delta_s") is not None:
        parts.append(f"delta={int(t['last_delta_s'])}s")
    if t.get("hub_refresh_s") is not None:
        parts.append(f"refresh={int(t['hub_refresh_s'])}s")
    parts.append(f"sidebar={total}(hot={hot})")
    stale = " [STALE]" if (mode == "guard" and (age is None or int(age) > 30)) else ""
    return f" | {' '.join(parts)}{stale}"


def print_status_tabs(tabs: list, agg: dict, mode: str = "") -> None:
    passive = [t for t in tabs if t.get("role") != "LEASED"]
    leased = [t for t in tabs if t.get("role") == "LEASED"]
    print(f"Tabs ({len(passive)} passive/hub, {len(leased)} leased):")
    for i, t in enumerate(passive, 1):
        title = (t.get("title") or t.get("url") or "untitled")[:44]
        rec = agg.get(norm_url(t.get("url", "")), {})
        hub_info = hub_diag_suffix(t, mode)
        print(f"  [{i}] {t.get('state', '-'):32s} | clicks={rec.get('clicks', 0):<2d} ref={rec.get('refreshes', 0):<2d} | {title}{hub_info}")
    for i, t in enumerate(leased, 1):
        title = (t.get("title") or t.get("url") or "untitled")[:44]
        rec = agg.get(norm_url(t.get("url", "")), {})
        lid = t.get("lease_id") or "-"
        print(f"  [L{i}] {t.get('state', '-'):31s} | clicks={rec.get('clicks', 0):<2d} ref={rec.get('refreshes', 0):<2d} | {lid} | {title}")


def format_image_health_line(health: dict, running: bool) -> str:
    bs = health.get("browser_signin_policy")
    bs_txt = str(bs) if bs is not None else ("missing" if running else "-")
    if health.get("image_stale"):
        cur = health.get("container_sha") or health.get("image_sha") or "unlabeled"
        want = health.get("dockerfile_sha") or "?"
        return f"Image     : STALE (current={cur} vs Dockerfile={want}, run ./gauto build) | BrowserSignin={bs_txt}"
    return f"Image     : OK ({health.get('dockerfile_sha') or '-'}) | BrowserSignin={bs_txt}"


def account_row(ctx: account_ctx.AccountContext, default_name, runner=run_cmd) -> dict:
    from task.vnc_ux import describe_human_action, read_vnc_ux_state

    raw_st = inspect_container_status(ctx.container_name, runner=runner)
    st = account_ctx.read_account_status(ctx)
    signed = st.get("signed_in_account")
    human = describe_human_action(ctx.name, ctx.vnc_port, st, vnc_state=read_vnc_ux_state(ctx.root))
    return {
        "name": ctx.name,
        "default": ctx.name == default_name,
        "container_name": ctx.container_name,
        "container_state": raw_st if raw_st in ("running", "paused") else "stopped",
        "mode": str(st.get("mode") or "-"),
        "auth_state": str(st.get("auth_state") or "-"),
        "active_leases": account_ctx.count_active_leases(st),
        "vnc_port": ctx.vnc_port,
        "vnc_url": human["vnc_url"],
        "needs_human_action": human["needs_human_action"],
        "signed_in_account": str(signed) if isinstance(signed, str) and signed.strip() else None,
        "note": ctx.note,
    }


def format_account_row(row: dict) -> str:
    mark = "*" if row["default"] else " "
    signed = row["signed_in_account"] or "-"
    vnc_suffix = f" | VNC: {row['vnc_url']}" if row.get("needs_human_action") and row.get("vnc_url") else ""
    return (
        f"{mark} {row['name']:<16s} | {row['container_state']:<7s} | mode={row['mode']:<7s} "
        f"| auth={row['auth_state']:<13s} | leases={row['active_leases']} | port={row['vnc_port']} | {signed}{vnc_suffix}"
    )


def validate_port_for_account(ctx: account_ctx.AccountContext, requested) -> int:
    if requested is None:
        return int(ctx.vnc_port)
    others = [a for a in account_ctx.list_accounts(root=ctx.root) if a.name != ctx.name]
    return account_ctx.allocate_vnc_port(others, requested=requested)
