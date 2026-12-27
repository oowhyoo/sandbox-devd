"""Shared Account Sandbox registry and resolution for gemini-auto."""

from dataclasses import dataclass
import datetime
import json
import os
import pathlib
import re
import shutil
import tempfile

ACCOUNT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
BASE_VNC_PORT = 6080
CONFIG_VERSION = 1
CONTAINER_PREFIX = "gemini-auto-"
SUBDIRS = ("profile", "state", "home", "history", "swarms")


class AccountError(ValueError):
    """Domain error raised for invalid or unsafe account sandbox operations."""

    def __init__(self, message: str, code: str = "ERR_ACCOUNT"):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class AccountContext:
    """Resolved paths and metadata for a single isolated Account Sandbox."""

    name: str
    root: pathlib.Path
    vnc_port: int
    created_at: str = ""
    note: str = ""
    passive_guard: bool = False
    disabled: bool = False

    @property
    def container_name(self) -> str:
        return f"{CONTAINER_PREFIX}{self.name}"

    @property
    def account_dir(self) -> pathlib.Path:
        return self.root / "accounts" / self.name

    @property
    def meta_file(self) -> pathlib.Path:
        return self.account_dir / "account.json"

    @property
    def profile_dir(self) -> pathlib.Path:
        return self.account_dir / "profile"

    @property
    def state_dir(self) -> pathlib.Path:
        return self.account_dir / "state"

    @property
    def home_dir(self) -> pathlib.Path:
        return self.account_dir / "home"

    @property
    def history_dir(self) -> pathlib.Path:
        return self.account_dir / "history"

    @property
    def swarms_dir(self) -> pathlib.Path:
        return self.account_dir / "swarms"

    @property
    def status_file(self) -> pathlib.Path:
        return self.state_dir / "status.json"

    @property
    def control_file(self) -> pathlib.Path:
        return self.state_dir / "control.json"

    @property
    def events_file(self) -> pathlib.Path:
        return self.state_dir / "events.jsonl"

    @property
    def sock_path(self) -> pathlib.Path:
        return self.state_dir / "supervisor.sock"


def resolve_root(root=None) -> pathlib.Path:
    if root is not None:
        return pathlib.Path(root).expanduser()
    env_root = os.environ.get("GAUTO_ROOT", "").strip()
    if env_root:
        return pathlib.Path(env_root).expanduser()
    return pathlib.Path.home() / ".local" / "share" / "gemini-auto"


def _config_path(root=None) -> pathlib.Path:
    return resolve_root(root) / "config.json"


def _accounts_dir(root=None) -> pathlib.Path:
    return resolve_root(root) / "accounts"


def _utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _atomic_write_json(path: pathlib.Path, doc: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tf:
            json.dump(doc, tf, indent=2, ensure_ascii=False)
            tf.write("\n")
            tmp_path = pathlib.Path(tf.name)
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise


def _read_json_dict(path: pathlib.Path) -> dict:
    if not path.is_file():
        return {}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        return doc if isinstance(doc, dict) else {}
    except Exception:
        return {}


def validate_account_name(name: str) -> str:
    norm = str(name or "").strip().lower()
    if not ACCOUNT_NAME_RE.fullmatch(norm):
        raise AccountError(
            f"Invalid account name {name!r}: must match ^[a-z0-9][a-z0-9_-]{{0,31}}$",
            code="ERR_INVALID_NAME",
        )
    return norm


def load_config(root=None) -> dict:
    doc = _read_json_dict(_config_path(root))
    default_acct = doc.get("default_account")
    if not isinstance(default_acct, str) or not default_acct.strip():
        default_acct = None
    return {"version": CONFIG_VERSION, "default_account": default_acct}


def save_config(cfg: dict, root=None) -> dict:
    clean = {"version": CONFIG_VERSION, "default_account": cfg.get("default_account") or None}
    _atomic_write_json(_config_path(root), clean)
    return clean


def _ctx_from_meta(root_path: pathlib.Path, meta: dict) -> AccountContext:
    return AccountContext(
        name=str(meta["name"]),
        root=root_path,
        vnc_port=int(meta["vnc_port"]),
        created_at=str(meta.get("created_at") or ""),
        note=str(meta.get("note") or ""),
        passive_guard=bool(meta.get("passive_guard", False)),
        disabled=bool(meta.get("disabled", False)),
    )


def list_accounts(root=None) -> list:
    root_path = resolve_root(root)
    base = root_path / "accounts"
    if not base.is_dir():
        return []
    items = []
    for entry in sorted(base.iterdir()):
        meta = _read_json_dict(entry / "account.json")
        if not entry.is_dir() or not meta.get("name") or meta.get("vnc_port") is None:
            continue
        items.append(_ctx_from_meta(root_path, meta))
    return items


def _unknown_account_error(name: str, accounts: list) -> AccountError:
    avail = ", ".join(a.name for a in accounts) or "(none)"
    return AccountError(
        f"Unknown account {name!r}. Available accounts: {avail}",
        code="ERR_UNKNOWN_ACCOUNT",
    )


def load_account(name: str, root=None) -> AccountContext:
    norm = validate_account_name(name)
    root_path = resolve_root(root)
    meta = _read_json_dict(root_path / "accounts" / norm / "account.json")
    if not meta.get("name") or meta.get("vnc_port") is None:
        raise _unknown_account_error(norm, list_accounts(root_path))
    return _ctx_from_meta(root_path, meta)


def allocate_vnc_port(accounts: list, requested=None) -> int:
    used = {int(a.vnc_port): a.name for a in accounts}
    if requested is not None:
        port = int(requested)
        if port < 1 or port > 65535:
            raise AccountError(f"Invalid VNC port {port}: must be 1..65535", code="ERR_PORT_CONFLICT")
        if port in used:
            raise AccountError(
                f"Port conflict: {port} is already assigned to account {used[port]!r}",
                code="ERR_PORT_CONFLICT",
            )
        return port
    candidate = BASE_VNC_PORT
    while candidate in used:
        candidate += 1
    return candidate


def resolve_account(explicit=None, root=None, env=None) -> AccountContext:
    root_path = resolve_root(root)
    env_map = env if env is not None else os.environ
    candidate = (
        str(explicit).strip()
        if explicit
        else str(env_map.get("GAUTO_ACCOUNT") or "").strip()
        or str(load_config(root_path).get("default_account") or "").strip()
    )
    if not candidate:
        accounts = list_accounts(root_path)
        if not accounts:
            raise AccountError(
                "ERR_NO_ACCOUNT: No account sandboxes registered. Run `gauto account add <name>` first.",
                code="ERR_NO_ACCOUNT",
            )
        avail = ", ".join(a.name for a in accounts)
        raise AccountError(
            f"ERR_NO_ACCOUNT: No default account set. Available: {avail}. Pass -a <name> or run `gauto account use <name>`.",
            code="ERR_NO_ACCOUNT",
        )
    return load_account(candidate, root=root_path)


def ensure_account_dirs(ctx: AccountContext) -> None:
    for sub in SUBDIRS:
        (ctx.account_dir / sub).mkdir(parents=True, exist_ok=True)


def add_account(name: str, root=None, port=None, note: str = "", passive_guard: bool = False) -> AccountContext:
    norm = validate_account_name(name)
    root_path = resolve_root(root)
    acct_dir = root_path / "accounts" / norm
    if acct_dir.exists():
        raise AccountError(f"Account already exists: {norm}", code="ERR_DUPLICATE")
    existing = list_accounts(root_path)
    vnc_port = allocate_vnc_port(existing, requested=port)
    meta = {
        "name": norm,
        "vnc_port": vnc_port,
        "created_at": _utc_now_iso(),
        "note": str(note or ""),
        "passive_guard": bool(passive_guard),
    }
    ctx = _ctx_from_meta(root_path, meta)
    ensure_account_dirs(ctx)
    _atomic_write_json(ctx.meta_file, meta)
    cfg = load_config(root_path)
    if not cfg.get("default_account"):
        cfg["default_account"] = norm
        save_config(cfg, root_path)
    return ctx


def use_account(name: str, root=None) -> AccountContext:
    root_path = resolve_root(root)
    ctx = load_account(name, root=root_path)
    cfg = load_config(root_path)
    cfg["default_account"] = ctx.name
    save_config(cfg, root_path)
    return ctx


def read_account_status(ctx: AccountContext) -> dict:
    return _read_json_dict(ctx.status_file)


def count_active_leases(status: dict) -> int:
    if not isinstance(status, dict):
        return 0
    raw = status.get("active_leases")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return max(0, int(raw))
    tabs = status.get("tabs")
    if not isinstance(tabs, list):
        return 0
    return sum(1 for t in tabs if isinstance(t, dict) and t.get("role") == "LEASED")


def check_remove_allowed(ctx: AccountContext, yes: bool, container_status: str = "") -> None:
    if not yes:
        raise AccountError(
            f"--yes required to remove account sandbox {ctx.name!r}",
            code="ERR_UNSAFE_RM",
        )
    st_name = str(container_status or "").strip().lower()
    if st_name in ("running", "paused"):
        raise AccountError(
            f"container {ctx.container_name} is {st_name} — run `gauto stop -a {ctx.name} --kill` first",
            code="ERR_UNSAFE_RM",
        )
    leases = count_active_leases(read_account_status(ctx))
    if leases > 0:
        raise AccountError(
            f"active worker leases > 0 ({leases}) on account {ctx.name!r}",
            code="ERR_UNSAFE_RM",
        )


def delete_account_files(ctx: AccountContext):
    if ctx.account_dir.exists():
        shutil.rmtree(ctx.account_dir)
    cfg = load_config(ctx.root)
    if cfg.get("default_account") == ctx.name:
        remaining = list_accounts(ctx.root)
        cfg["default_account"] = remaining[0].name if remaining else None
        save_config(cfg, ctx.root)
    return cfg.get("default_account")
