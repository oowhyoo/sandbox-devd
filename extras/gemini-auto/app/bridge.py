import asyncio
import base64
import hashlib
import hmac
import json
import math
import os
import pathlib
import random
import secrets
import signal
import struct
import subprocess
import time
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from diag_store import append_diag, prune_diag_if_needed
from tab_telemetry import prune_telemetry_if_needed, record_bridge_telemetry

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
DEFAULT_VNC_CTL_PATH = pathlib.Path("/opt/gauto/vnc-ctl.sh")
_CHALLENGE_STANDBY_REASONS = ("captcha_challenge", "auth_required")
EXT_ID = "epafeeafgjmplilgakdbjbgiihcanbnd"
ALLOWED_WS_ORIGIN = f"chrome-extension://{EXT_ID}"
MANAGED_POLICY_PATH = pathlib.Path("/etc/chromium/policies/managed/gauto.json")
MAX_BODY_BYTES = 2 * 1024 * 1024
MAX_WS_BYTES = 16 * 1024 * 1024


class BridgeHTTPError(Exception):
    def __init__(self, status: int, code: str, message: str, extra: Optional[dict] = None):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message
        self.extra = dict(extra or {})


def _env_non_negative_float(name: str, default: float) -> float:
    raw = str(os.environ.get(name, "") or "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
    except ValueError:
        return default
    return max(0.0, val) if math.isfinite(val) else default


@dataclass
class BridgeConfig:
    state_dir: pathlib.Path = field(default_factory=lambda: pathlib.Path(os.environ.get("GAUTO_STATE_DIR", "/data/state")))
    sock_path: Optional[pathlib.Path] = None
    ws_host: str = "127.0.0.1"
    ws_port: int = field(default_factory=lambda: int(os.environ.get("GAUTO_BRIDGE_PORT", "9223")))
    app_origin: str = field(default_factory=lambda: os.environ.get("GAUTO_APP_ORIGIN", "https://gemini.google.com").rstrip("/"))
    tab_stagger_sec: float = field(default_factory=lambda: float(os.environ.get("GAUTO_TAB_STAGGER_SEC", "10.0")))
    captcha_grace_sec: float = field(default_factory=lambda: _env_non_negative_float("GAUTO_CAPTCHA_GRACE_SEC", 20.0))
    spawn_min_interval_sec: float = field(default_factory=lambda: max(0.0, float(os.environ.get("GAUTO_SPAWN_MIN_INTERVAL_SEC", "4.0"))))
    spawn_jitter_max_sec: float = field(default_factory=lambda: max(0.0, float(os.environ.get("GAUTO_SPAWN_JITTER_MAX_SEC", "3.0"))))
    ws_wait_sec: float = 3.0
    ping_sec: float = 15.0
    ws_token: Optional[str] = None
    vnc_ctl_path: Optional[pathlib.Path] = None
    vnc_toggle_fn: Optional[Callable[[bool], Any]] = None

    def __post_init__(self):
        if self.ws_token is None:
            self.ws_token = _load_default_ws_token()
        if self.sock_path is None:
            env_sock = os.environ.get("GAUTO_LEASE_SOCK", "")
            self.sock_path = pathlib.Path(env_sock) if env_sock else (self.state_dir / "supervisor.sock")


def _encode_ws_frame(opcode: int, payload: bytes) -> bytes:
    n, b1 = len(payload), 0x80 | (opcode & 0x0F)
    if n < 126:
        return struct.pack("!BB", b1, n) + payload
    return (struct.pack("!BBH", b1, 126, n) if n < 65536 else struct.pack("!BBQ", b1, 127, n)) + payload


async def _read_ws_frame(reader: asyncio.StreamReader) -> tuple:
    b1, b2 = await reader.readexactly(2)
    fin, opcode, masked, length = bool(b1 & 0x80), b1 & 0x0F, bool(b2 & 0x80), b2 & 0x7F
    if length in (126, 127):
        fmt, sz = ("!H", 2) if length == 126 else ("!Q", 8)
        (length,) = struct.unpack(fmt, await reader.readexactly(sz))
    if length > MAX_WS_BYTES:
        raise ValueError("WS frame exceeds limit")
    mask = await reader.readexactly(4) if masked else b""
    data = await reader.readexactly(length)
    return fin, opcode, (bytes(b ^ mask[i & 3] for i, b in enumerate(data)) if masked else data)


async def _read_ws_json(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, timeout: float) -> Optional[dict]:
    frag = bytearray()
    while True:
        fin, op, data = await asyncio.wait_for(_read_ws_frame(reader), timeout=timeout)
        if op == 0x8:
            return None
        if op == 0x9:
            writer.write(_encode_ws_frame(0xA, data))
            await writer.drain()
        elif op in (0x0, 0x1):
            frag.extend(data)
            if len(frag) > MAX_WS_BYTES:
                raise ValueError("WS fragmented message exceeds limit")
            if fin:
                return json.loads(frag.decode("utf-8", errors="replace"))


def _load_default_ws_token() -> str:
    env_tok = os.environ.get("GAUTO_WS_TOKEN", "").strip()
    if env_tok:
        return env_tok
    try:
        doc = json.loads(MANAGED_POLICY_PATH.read_text(encoding="utf-8"))
        ext = (((doc.get("3rdparty") or {}).get("extensions") or {}).get(EXT_ID) or {})
        tok = str(ext.get("wsToken") or "").strip()
        if tok:
            return tok
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(str(ext.get("bridgeUrl") or "")).query)
        return str((q.get("token") or [""])[0]).strip()
    except Exception:
        return ""


def _reject_ws(writer: asyncio.StreamWriter) -> bool:
    writer.write(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
    writer.close()
    return False


async def _handshake_ws(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, expected_token: str = "") -> bool:
    raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5.0)
    lines = raw.decode("latin-1", errors="replace").split("\r\n")
    parts = (lines[0] if lines else "").split(" ")
    if len(parts) < 2 or parts[0].upper() != "GET":
        return _reject_ws(writer)
    parsed = urllib.parse.urlsplit(parts[1])
    headers = {k.strip().lower(): v.strip() for ln in lines[1:] if ":" in ln for k, v in [ln.split(":", 1)]}
    key, origin = headers.get("sec-websocket-key", ""), headers.get("origin", "")
    if not key or parsed.path != "/ws" or not hmac.compare_digest(origin, ALLOWED_WS_ORIGIN):
        return _reject_ws(writer)
    if expected_token:
        got = (urllib.parse.parse_qs(parsed.query).get("token") or [""])[0]
        if not hmac.compare_digest(got, expected_token):
            return _reject_ws(writer)
    accept = base64.b64encode(hashlib.sha1((key + WS_GUID).encode("ascii")).digest()).decode("ascii")
    writer.write(f"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: {accept}\r\n\r\n".encode("ascii"))
    await writer.drain()
    return True


def _normalize_signed_in_account(val) -> Optional[str]:
    if not isinstance(val, str):
        return None
    cleaned = " ".join(val.split()).strip()[:60]
    return cleaned or None


_REFRESH_EVENT_KINDS = ("dead_stream_refreshed", "remote_stall_refreshed")
_REFRESH_WINDOW_SEC = 86400.0
WARM_QUOTA_MAX_PCT = 80.0


def _is_warm_quota_routable(usage: Optional[dict], max_pct: float = WARM_QUOTA_MAX_PCT) -> bool:
    if not isinstance(usage, dict):
        return True
    raw = usage.get("current_pct")
    if raw is None or isinstance(raw, bool):
        return True
    try:
        return float(raw) < max_pct
    except (TypeError, ValueError):
        return True


def _load_recent_refresh_epochs(ev_file: pathlib.Path, now: float, window_sec: float = _REFRESH_WINDOW_SEC) -> list:
    if not ev_file.is_file():
        return []
    cutoff = now - window_sec
    epochs = []
    try:
        for line in ev_file.read_text(encoding="utf-8", errors="replace").splitlines():
            if "refreshed" not in line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get("kind") in _REFRESH_EVENT_KINDS:
                ep = float(rec.get("epoch") or 0.0)
                if ep >= cutoff:
                    epochs.append(ep)
    except OSError:
        return []
    return epochs


def _atomic_write_json(path: pathlib.Path, doc: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


class ExtensionBridge:
    def __init__(self, cfg: Optional[BridgeConfig] = None):
        self.cfg, now = cfg or BridgeConfig(), time.time()
        self.mode, self.max_tabs = os.environ.get("GAUTO_MODE", "guard"), max(2, int(os.environ.get("GAUTO_MAX_TABS", "8")))
        self.passive_guard = os.environ.get("GAUTO_PASSIVE_GUARD", "").strip().lower() in ("1", "true", "yes")
        self.ttl_sec, self.idle_sec = int(os.environ.get("GAUTO_TTL_SEC", "0")), int(os.environ.get("GAUTO_IDLE_SEC", "0"))
        self.mode_started_ts, self.standby_reason, self.control_sig = now, None, None
        self.auth_required_since, self.dirty, self.stopping = 0.0, True, False
        self._auto_vnc_enabled = False
        self.ws_writer: Optional[asyncio.StreamWriter] = None
        self.ws_ready, self.ws_port_bound = asyncio.Event(), self.cfg.ws_port
        self.boot_id, self.ws_gen = secrets.token_hex(4), 0
        self.rpc_seq, self.pending_rpcs, self.idem_inflight, self.idem_cache = 0, {}, {}, {}
        self._mono_clock, self._async_sleep, self._spawn_rng, self._next_spawn_mono = time.monotonic, asyncio.sleep, random.Random(), 0.0
        self._refresh_epochs = _load_recent_refresh_epochs(self.cfg.state_dir / "events.jsonl", now)
        self.summary = self._initial_summary(now)
        self._check_control_file(now, push=False)

    def _initial_summary(self, now: float) -> dict:
        approved, refreshes, st_file = 0, 0, self.cfg.state_dir / "status.json"
        if st_file.exists():
            try:
                prev = json.loads(st_file.read_text(encoding="utf-8"))
                approved, refreshes = int(prev.get("total_approved") or 0), int(prev.get("total_dead_stream_refreshes") or 0)
            except Exception:
                pass
        return {"auth_state": "CHECKING", "captcha_halt": False, "passive_guard": self.passive_guard, "signed_in_account": None, "sidebar_hot": [], "active_leases": 0, "last_activity_ts": now, "total_approved": approved, "total_refreshes": refreshes, "ext_version": None, "usage": None, "warm_pool": None, "tabs": []}

    def _recent_refreshes_24h(self, now: float) -> int:
        cutoff = now - _REFRESH_WINDOW_SEC
        self._refresh_epochs = [ep for ep in self._refresh_epochs if ep >= cutoff]
        return len(self._refresh_epochs)

    def log_event(self, kind: str, **fields) -> None:
        self.cfg.state_dir.mkdir(parents=True, exist_ok=True)
        ev_file, now = self.cfg.state_dir / "events.jsonl", time.time()
        if kind in _REFRESH_EVENT_KINDS:
            self._refresh_epochs.append(now)
        rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(now)), "epoch": round(now, 3), "kind": kind, **fields}
        try:
            with ev_file.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            if ev_file.stat().st_size > 1_200_000:
                tail = ev_file.read_bytes()[-600_000:]
                nl = tail.find(b"\n")
                keep = tail[nl + 1:] if (0 <= nl < len(tail) - 1) else tail
                tmp = ev_file.with_suffix(".tmp")
                tmp.write_bytes(keep)
                os.replace(tmp, ev_file)
        except OSError:
            pass

    def log_diag(self, kind: str, severity: str = "warn", **fields) -> None:
        append_diag(self.cfg.state_dir, kind, severity=severity, fields=fields)

    def record_tab_telemetry(self, frame: dict, now: Optional[float] = None) -> dict:
        return record_bridge_telemetry(self.cfg.state_dir, frame, {"mode": self.mode, "passive_guard": self.passive_guard, "ext_version": self.summary.get("ext_version")}, now=now)

    def write_status(self, running: bool = True) -> None:
        self.dirty, now = False, time.time()
        dto = {
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(now)), "pid": os.getpid(), "engine": "ext-v4",
            "mode": self.mode, "started_at": self.mode_started_ts, "last_activity_ts": self.summary["last_activity_ts"],
            "ttl_sec": self.ttl_sec, "idle_limit_sec": self.idle_sec if self.idle_sec > 0 else None,
            "running": bool(running and not self.stopping), "stop_reason": self.standby_reason,
            "needs_human_action": bool(self.summary["captcha_halt"] or self.summary["auth_state"] == "AUTH_REQUIRED" or self.standby_reason in ("captcha_challenge", "auth_required")),
            "vnc_auto_enabled": bool(self._auto_vnc_enabled),
            "ws_connected": bool(self.ws_ready.is_set()),
            "auth_state": self.summary["auth_state"], "passive_guard": bool(self.passive_guard), "signed_in_account": self.summary["signed_in_account"], "sidebar_hot": list(self.summary.get("sidebar_hot") or []), "active_leases": int(self.summary["active_leases"]),
            "total_approved": int(self.summary["total_approved"]), "total_dead_stream_refreshes": int(self.summary["total_refreshes"]),
            "dead_stream_refreshes_24h": self._recent_refreshes_24h(now),
            "ext_version": self.summary.get("ext_version"),
            "usage": self.summary.get("usage"),
            "warm_pool": self.summary.get("warm_pool"),
            "tabs": list(self.summary["tabs"]),
        }
        try:
            _atomic_write_json(self.cfg.state_dir / "status.json", dto)
        except OSError:
            self.dirty = True

    def _mode_frame(self) -> dict:
        return {"id": "mode", "type": "SET_MODE", "mode": self.mode, "stop_reason": self.standby_reason, "max_tabs": self.max_tabs, "passive_guard": bool(self.passive_guard), "app_origin": self.cfg.app_origin, "tab_stagger_sec": self.cfg.tab_stagger_sec, "captcha_grace_sec": self.cfg.captcha_grace_sec, "total_approved": self.summary["total_approved"], "total_refreshes": self.summary["total_refreshes"]}

    async def _send_ws_json(self, doc: dict) -> bool:
        if not self.ws_writer or self.ws_writer.is_closing():
            return False
        try:
            self.ws_writer.write(_encode_ws_frame(0x1, json.dumps(doc, ensure_ascii=False).encode("utf-8")))
            await self.ws_writer.drain()
            return True
        except OSError:
            return False

    def _check_control_file(self, now: float, push: bool = True) -> bool:
        cfile = self.cfg.state_dir / "control.json"
        if not cfile.exists():
            return False
        try:
            raw = cfile.read_bytes()
            sig = hashlib.sha256(raw).hexdigest()
            if sig == self.control_sig:
                return False
            cfg = json.loads(raw.decode("utf-8"))
        except Exception:
            return False
        prev_mode = self.mode
        self.control_sig, self.mode = sig, str(cfg.get("mode") or self.mode)
        self.ttl_sec, self.idle_sec = int(cfg.get("ttl_sec", self.ttl_sec)), int(cfg.get("idle_sec", self.idle_sec))
        self.max_tabs = max(2, int(cfg.get("max_tabs", self.max_tabs)))
        if "passive_guard" in cfg:
            self.passive_guard = bool(cfg.get("passive_guard"))
        self.mode_started_ts = float(cfg.get("started_at") or now) if push else now
        self.standby_reason, self.dirty = None, True
        if self.mode == "guard":
            self.summary["last_activity_ts"] = max(float(self.summary["last_activity_ts"]), now)
            if prev_mode == "standby":
                self._set_auto_vnc(False, reason="guard_mode")
        if self.summary["auth_state"] == "AUTH_REQUIRED" and self.mode == "guard":
            self.auth_required_since = now
        if push:
            self.log_event("config_reloaded", mode=self.mode, ttl_sec=self.ttl_sec, idle_sec=self.idle_sec, max_tabs=self.max_tabs)
        return True

    def _evaluate_breaker_reason(self, now: float) -> Optional[str]:
        if self.mode != "guard":
            return None
        if self.summary["captcha_halt"]:
            return "captcha_challenge"
        if self.summary["auth_state"] == "AUTH_REQUIRED" and self.auth_required_since > 0 and (now - max(self.auth_required_since, self.mode_started_ts)) >= 25.0:
            return "auth_required"
        if int(self.summary["active_leases"]) > 0:
            return None
        if self.ttl_sec > 0 and (now - self.mode_started_ts) >= self.ttl_sec:
            return "ttl_expired"
        if self.idle_sec > 0 and (now - float(self.summary["last_activity_ts"])) >= self.idle_sec:
            return "idle_timeout"
        return None

    def _set_auto_vnc(self, enable: bool, reason: str = "") -> bool:
        want = bool(enable)
        if want == self._auto_vnc_enabled:
            return False
        fn = self.cfg.vnc_toggle_fn
        ctl = self.cfg.vnc_ctl_path if self.cfg.vnc_ctl_path is not None else DEFAULT_VNC_CTL_PATH
        if fn is not None:
            try:
                fn(want)
            except Exception:
                return False
        elif ctl and ctl.is_file():
            try:
                subprocess.run([str(ctl), "start" if want else "stop"], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
            except (OSError, subprocess.SubprocessError):
                return False
        else:
            return False
        self._auto_vnc_enabled = want
        self.log_event("vnc_auto_enabled" if want else "vnc_auto_disabled", reason=reason)
        return True

    async def _enter_standby(self, reason: str) -> None:
        self.mode, self.standby_reason, self.dirty = "standby", reason, True
        if reason == "captcha_challenge":
            self.log_event("captcha_breaker_halt")
        if reason in _CHALLENGE_STANDBY_REASONS:
            self._set_auto_vnc(True, reason=reason)
        self.log_event("entered_standby", reason=reason)
        await self._send_ws_json(self._mode_frame())
        self.write_status(running=True)

    def _can_auto_resume_guard(self) -> bool:
        if self.mode != "standby" or self.standby_reason not in ("captcha_challenge", "auth_required"):
            return False
        if self.summary["captcha_halt"] or self.summary["auth_state"] != "OK":
            return False
        for t in self.summary.get("tabs") or []:
            if not isinstance(t, dict):
                continue
            state = str(t.get("state") or "").strip().upper()
            if state == "CAPTCHA_PENDING":
                continue
            url = str(t.get("url") or "").lower()
            if "/sorry" in url or "recaptcha" in url or state == "CAPTCHA_HALT":
                return False
        return True

    async def _auto_resume_guard(self) -> None:
        now, prev_reason = time.time(), self.standby_reason
        self.mode, self.mode_started_ts, self.standby_reason, self.dirty = "guard", now, None, True
        self.summary["last_activity_ts"] = max(float(self.summary["last_activity_ts"]), now)
        self._set_auto_vnc(False, reason="auto_resume")
        self.log_event("challenge_auto_resumed", prev_reason=prev_reason)
        await self._send_ws_json(self._mode_frame())
        self.write_status(running=True)

    def _apply_status_push(self, snap: dict) -> None:
        now, prev_auth = time.time(), self.summary["auth_state"]
        new_auth = str(snap.get("auth_state") or prev_auth)
        if new_auth == "AUTH_REQUIRED" and prev_auth != "AUTH_REQUIRED":
            self.auth_required_since = now
        elif new_auth != "AUTH_REQUIRED":
            self.auth_required_since = 0.0
        if new_auth == "AUTH_REQUIRED":
            signed_in = None
        elif "signed_in_account" in snap:
            signed_in = _normalize_signed_in_account(snap.get("signed_in_account"))
        else:
            signed_in = self.summary.get("signed_in_account")
        usage_val = snap.get("usage") if isinstance(snap.get("usage"), dict) else self.summary.get("usage")
        warm_val = snap.get("warm_pool") if isinstance(snap.get("warm_pool"), dict) else self.summary.get("warm_pool")
        ext_ver = str(snap.get("ext_version") or self.summary.get("ext_version") or "").strip() or None
        self.summary.update({
            "auth_state": new_auth, "captcha_halt": bool(snap.get("captcha_halt")), "passive_guard": bool(snap.get("passive_guard", self.passive_guard)), "signed_in_account": signed_in, "sidebar_hot": list(snap.get("sidebar_hot") or []), "active_leases": int(snap.get("active_leases", 0)),
            "last_activity_ts": max(float(self.summary["last_activity_ts"]), float(snap.get("last_activity_ts") or 0.0)),
            "total_approved": int(snap.get("total_approved", self.summary["total_approved"])),
            "total_refreshes": int(snap.get("total_refreshes", self.summary["total_refreshes"])), "ext_version": ext_ver, "usage": usage_val, "warm_pool": warm_val, "tabs": list(snap.get("tabs") or []),
        })
        self.dirty = True

    def _resolve_ws_reply(self, msg: dict, conn_gen: int) -> None:
        if msg.get("gen") is not None and int(msg.get("gen")) != conn_gen:
            return
        fut = self.pending_rpcs.pop(str(msg["reply_to"]), None)
        if fut and not fut.done():
            fut.set_result(msg)

    async def _handle_status_push(self, summary: dict) -> None:
        self._apply_status_push(summary)
        if self._can_auto_resume_guard():
            await self._auto_resume_guard()
            return
        reason = self._evaluate_breaker_reason(time.time())
        await self._enter_standby(reason) if reason else self.write_status(running=True)

    async def _handle_ws_message(self, msg: dict, conn_gen: int) -> None:
        if "reply_to" in msg:
            self._resolve_ws_reply(msg, conn_gen)
            return
        mtype = msg.get("type")
        if mtype == "STATUS_PUSH" and isinstance(msg.get("summary"), dict):
            await self._handle_status_push(msg["summary"])
        elif mtype == "AUTO_RESUME_GUARD" and self._can_auto_resume_guard():
            await self._auto_resume_guard()
        elif mtype == "EVENT" and msg.get("kind"):
            self.log_event(str(msg["kind"]), **(msg.get("fields") or {}))
        elif mtype == "DIAG" and msg.get("kind"):
            self.log_diag(str(msg["kind"]), severity=str(msg.get("severity") or "warn"), **(msg.get("fields") or {}))
        elif mtype == "TAB_TELEMETRY":
            self.record_tab_telemetry(msg)

    def _fail_pending_rpcs(self) -> None:
        for fut in list(self.pending_rpcs.values()):
            if not fut.done():
                fut.set_exception(BridgeHTTPError(503, "ERR_EXTENSION_DISCONNECTED", "extension disconnected"))
        self.pending_rpcs.clear()

    async def _handle_ws_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            ok = await _handshake_ws(reader, writer, self.cfg.ws_token or "")
        except Exception:
            writer.close()
            return
        if not ok:
            return
        if self.ws_writer and not self.ws_writer.is_closing():
            self.ws_writer.close()
            self._fail_pending_rpcs()
        self.ws_gen += 1
        conn_gen = self.ws_gen
        self.ws_writer = writer
        self.ws_ready.set()
        self.log_diag("bridge_ws_connected", severity="info", ws_gen=conn_gen)
        self.write_status(running=True)
        await self._send_ws_json(self._mode_frame())
        disc_reason = "eof"
        try:
            while not self.stopping:
                doc = await _read_ws_json(reader, writer, self.cfg.ping_sec * 3)
                if doc is None:
                    break
                await self._handle_ws_message(doc, conn_gen)
        except Exception as exc:
            disc_reason = type(exc).__name__
        finally:
            if self.ws_writer is writer:
                self.ws_writer = None
                self.ws_ready.clear()
                self._fail_pending_rpcs()
                if not self.stopping:
                    self.write_status(running=True)
            self.log_diag("bridge_ws_disconnected", severity="warn", ws_gen=conn_gen, reason="stopping" if self.stopping else disc_reason)
            if not self.stopping:
                writer.close()

    async def _require_ws_and_env(self, wake: bool, renew: bool = False, allow_captcha: bool = False) -> bool:
        if not self.ws_ready.is_set():
            try:
                await asyncio.wait_for(self.ws_ready.wait(), timeout=self.cfg.ws_wait_sec)
            except asyncio.TimeoutError as exc:
                raise BridgeHTTPError(503, "ERR_EXTENSION_DISCONNECTED", "extension WebSocket not connected") from exc
        if self.summary["captcha_halt"] and not allow_captcha:
            raise BridgeHTTPError(503, "ERR_CAPTCHA_HALT", "captcha challenge active")
        if self.summary["auth_state"] == "AUTH_REQUIRED":
            raise BridgeHTTPError(503, "ERR_AUTH_REQUIRED", "Google session signed out")
        now = time.time()
        if wake and self.mode == "standby":
            self.mode, self.mode_started_ts, self.standby_reason, self.dirty = "guard", now, None, True
            self.summary["last_activity_ts"] = max(float(self.summary["last_activity_ts"]), now)
            self._set_auto_vnc(False, reason="rpc_wake")
            self.log_event("rpc_auto_woke_guard")
            await self._send_ws_json(self._mode_frame())
            self.write_status(running=True)
            return True
        if renew and self.mode == "guard":
            self.mode_started_ts = now
            self.summary["last_activity_ts"] = max(float(self.summary["last_activity_ts"]), now)
            self.dirty = True
            self.write_status(running=True)
        return False

    async def _call_ext_rpc(self, action: str, payload: dict, timeout: float = 45.0) -> tuple:
        self.rpc_seq += 1
        conn_gen = self.ws_gen
        rid, fut = f"r_{self.boot_id}_{conn_gen}_{self.rpc_seq}", asyncio.get_running_loop().create_future()
        deadline_ms = int((time.time() + timeout) * 1000)
        self.pending_rpcs[rid] = fut
        if not await self._send_ws_json({"id": rid, "gen": conn_gen, "deadline_ms": deadline_ms, "type": "RPC", "action": action, "payload": payload}):
            self.pending_rpcs.pop(rid, None)
            raise BridgeHTTPError(503, "ERR_EXTENSION_DISCONNECTED", "failed to send to extension")
        try:
            msg = await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError as exc:
            self.pending_rpcs.pop(rid, None)
            raise BridgeHTTPError(504, "ERR_EXTENSION_TIMEOUT", f"timeout waiting for {action}") from exc
        status = int(msg.get("http_status") or (200 if msg.get("ok") else 502))
        if not msg.get("ok"):
            err = msg.get("error") or {}
            extra = {k: v for k, v in err.items() if k not in ("code", "message")}
            raise BridgeHTTPError(status, str(err.get("code") or "ERR_RPC_FAILED"), str(err.get("message") or action), extra=extra)
        return status, dict(msg.get("data") or {"ok": True})

    def _validate_upload_files(self, body: dict) -> list:
        raw = body.get("files")
        if raw is None:
            return []
        if not isinstance(raw, list):
            raise BridgeHTTPError(400, "ERR_INVALID_FILES", "files must be a list of container paths")
        uploads_root = (self.cfg.state_dir / "uploads").resolve()
        validated = []
        for entry in raw:
            if not isinstance(entry, str) or not entry.strip() or "\x00" in entry:
                raise BridgeHTTPError(400, "ERR_INVALID_FILES", "invalid file path entry")
            raw_path = pathlib.Path(entry)
            if not raw_path.is_absolute() or ".." in raw_path.parts:
                raise BridgeHTTPError(400, "ERR_INVALID_FILES", f"disallowed file path: {entry}")
            resolved = raw_path.resolve()
            if uploads_root not in resolved.parents:
                raise BridgeHTTPError(400, "ERR_INVALID_FILES", f"file path outside uploads dir: {entry}")
            if not resolved.is_file():
                raise BridgeHTTPError(400, "ERR_UPLOAD_FILE_NOT_FOUND", f"staged file not found: {entry}")
            validated.append(str(resolved))
        return validated

    async def _call_idempotent(self, idem_key: str, action: str, payload: dict, timeout: float = 45.0) -> tuple:
        if not idem_key:
            return await self._call_ext_rpc(action, payload, timeout=timeout)
        if idem_key in self.idem_cache:
            st, doc = self.idem_cache[idem_key]
            return st, dict(doc)
        if idem_key in self.idem_inflight:
            st, doc = await asyncio.shield(self.idem_inflight[idem_key])
            return st, dict(doc)
        fut = asyncio.create_task(self._call_ext_rpc(action, payload, timeout=timeout))
        self.idem_inflight[idem_key] = fut
        try:
            st, doc = await asyncio.shield(fut)
            if len(self.idem_cache) >= 256:
                self.idem_cache.pop(next(iter(self.idem_cache)), None)
            self.idem_cache[idem_key] = (st, dict(doc))
            return st, doc
        finally:
            self.idem_inflight.pop(idem_key, None)

    async def _pace_spawn(self) -> float:
        base = max(0.0, float(self.cfg.spawn_min_interval_sec))
        jitter = max(0.0, float(self.cfg.spawn_jitter_max_sec))
        if base <= 0.0 and jitter <= 0.0:
            return 0.0
        now = float(self._mono_clock())
        wait_sec = max(0.0, self._next_spawn_mono - now)
        slot_start = now + wait_sec
        step = base + (self._spawn_rng.uniform(0.0, jitter) if jitter > 0.0 else 0.0)
        self._next_spawn_mono = slot_start + step
        if wait_sec > 0.0:
            self.log_event("spawn_paced", wait_sec=round(wait_sec, 3), next_step_sec=round(step, 3))
            await self._async_sleep(wait_sec)
        return wait_sec

    async def _dispatch_create_lease(self, body: dict) -> tuple:
        await self._require_ws_and_env(wake=True)
        files = self._validate_upload_files(body)
        fwd = dict(body, files=files) if files else body
        rid = str(body.get("request_id") or "")
        idem_key = f"create:{rid}" if rid else ""
        if not (idem_key and (idem_key in self.idem_cache or idem_key in self.idem_inflight)):
            await self._pace_spawn()
        return await self._call_idempotent(idem_key, "create_lease", fwd, timeout=90.0 if files else 45.0)

    async def _dispatch_root(self, method: str, path: str, body: dict) -> Optional[tuple]:
        if (method, path) in (("GET", "/v1/health"), ("POST", "/v1/wake")):
            is_wake = method == "POST"
            woke = await self._require_ws_and_env(wake=is_wake, renew=is_wake)
            return 200, {"ok": True, "mode": self.mode, "woke": woke, "renewed": bool(is_wake and self.mode == "guard"), "auth_state": self.summary["auth_state"], "active_leases": self.summary["active_leases"], "ext_version": self.summary.get("ext_version"), "warm_pool": self.summary.get("warm_pool")}
        if (method, path) in (("GET", "/v1/usage"), ("POST", "/v1/usage")):
            await self._require_ws_and_env(wake=False)
            st, doc = await self._call_ext_rpc("get_usage", body, timeout=35.0)
            if isinstance(doc.get("usage"), dict):
                self.summary["usage"] = doc["usage"]
                self.write_status(running=True)
            return st, doc
        if (method, path) == ("GET", "/v1/leases"):
            await self._require_ws_and_env(wake=False, allow_captcha=True)
            return await self._call_ext_rpc("list_leases", {})
        if (method, path) == ("POST", "/v1/leases"):
            return await self._dispatch_create_lease(body)
        if (method, path) == ("POST", "/v1/leases/attach"):
            await self._require_ws_and_env(wake=True)
            rid = str(body.get("request_id") or "")
            return await self._call_idempotent(f"attach:{rid}" if rid else "", "attach_lease", body)
        if (method, path) == ("POST", "/v1/history/list"):
            await self._require_ws_and_env(wake=False)
            return await self._call_ext_rpc("history_list", body, timeout=90.0)
        if (method, path) == ("POST", "/v1/history/export"):
            await self._require_ws_and_env(wake=False)
            scroll_ms = max(5000, min(1200000, int(body.get("scroll_timeout_ms") or 360000)))
            return await self._call_ext_rpc("history_export", body, timeout=scroll_ms / 1000.0 + 45.0)
        if (method, path) == ("POST", "/v1/history/delete"):
            await self._require_ws_and_env(wake=False)
            return await self._call_ext_rpc("history_delete", body, timeout=45.0)
        return None

    async def _dispatch_warm(self, method: str, path: str, body: dict) -> Optional[tuple]:
        if (method, path) == ("GET", "/v1/warm"):
            await self._require_ws_and_env(wake=False)
            return await self._call_ext_rpc("warm_status", {})
        if (method, path) == ("POST", "/v1/warm/replenish"):
            if not body.get("ignore_quota") and not _is_warm_quota_routable(self.summary.get("usage")):
                return 200, {"ok": True, "skipped": True, "reason": "quota_hot", "warm_pool": self.summary.get("warm_pool")}
            await self._require_ws_and_env(wake=True)
            return await self._call_ext_rpc("replenish_warm", body)
        return None

    async def _dispatch_http(self, method: str, path: str, body: dict) -> tuple:
        hit = await self._dispatch_root(method, path, body)
        if hit is not None:
            return hit
        warm_hit = await self._dispatch_warm(method, path, body)
        if warm_hit is not None:
            return warm_hit
        parts = [p for p in path.split("/") if p]
        if len(parts) >= 3 and parts[:2] == ["v1", "leases"]:
            return await self._dispatch_lease_item(method, parts[2], parts[3:], body)
        raise BridgeHTTPError(404, "ERR_NOT_FOUND", f"unknown route: {method} {path}")

    async def _dispatch_lease_item(self, method: str, lid: str, tail: list, body: dict) -> tuple:
        simple = {("GET", ()): "get_lease", ("DELETE", ()): "release_lease", ("POST", ("stop",)): "stop_turn"}
        action = simple.get((method, tuple(tail)))
        if action:
            await self._require_ws_and_env(wake=False, allow_captcha=True)
            return await self._call_ext_rpc(action, {"lease_id": lid})
        if (method, tail) == ("POST", ["send"]):
            await self._require_ws_and_env(wake=True)
            files = self._validate_upload_files(body)
            fwd = {"lease_id": lid, **body}
            if files:
                fwd["files"] = files
            rid = str(body.get("request_id") or "")
            return await self._call_idempotent(f"send:{lid}:{rid}" if rid else "", "send_turn", fwd, timeout=90.0 if files else 45.0)
        raise BridgeHTTPError(404, "ERR_NOT_FOUND", f"unknown lease route: {method}")

    async def _read_http_request(self, reader: asyncio.StreamReader) -> tuple:
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=10.0)
        lines = head.decode("latin-1", errors="replace").split("\r\n")
        parts = lines[0].split(" ")
        method, path = parts[0], parts[1].split("?", 1)[0]
        headers = {k.strip().lower(): v.strip() for ln in lines[1:] if ":" in ln for k, v in [ln.split(":", 1)]}
        clen = int(headers.get("content-length") or "0")
        if clen > MAX_BODY_BYTES:
            raise BridgeHTTPError(413, "ERR_BODY_TOO_LARGE", f"body exceeds {MAX_BODY_BYTES} bytes")
        if clen == 0:
            return method, path, {}
        raw = await asyncio.wait_for(reader.readexactly(clen), timeout=10.0)
        try:
            doc = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise BridgeHTTPError(400, "ERR_BAD_JSON", str(exc)) from exc
        if not isinstance(doc, dict):
            raise BridgeHTTPError(400, "ERR_BAD_JSON", "JSON root must be an object")
        return method, path, doc

    async def _handle_unix_http(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            method, path, body = await self._read_http_request(reader)
            status, doc = await self._dispatch_http(method, path, body)
        except BridgeHTTPError as err:
            err_doc = {"code": err.code, "message": err.message, **err.extra}
            status, doc = err.status, {"ok": False, "error": err_doc}
        except Exception as exc:
            status, doc = 500, {"ok": False, "error": {"code": "ERR_INTERNAL", "message": str(exc)}}
        payload = json.dumps(doc, ensure_ascii=False).encode("utf-8")
        hdr = f"HTTP/1.1 {status} OK\r\nContent-Type: application/json; charset=utf-8\r\nContent-Length: {len(payload)}\r\nConnection: close\r\n\r\n"
        try:
            writer.write(hdr.encode("ascii") + payload)
            await writer.drain()
        except OSError:
            pass
        finally:
            writer.close()

    async def _tick_periodic_jobs(self, now: float, mono: float, timers: dict) -> None:
        if self.ws_writer and (mono - timers["ping"]) >= self.cfg.ping_sec:
            timers["ping"] = mono
            try:
                self.ws_writer.write(_encode_ws_frame(0x9, b"ping"))
                await self.ws_writer.drain()
            except OSError:
                pass
        if not self.ws_writer and (mono - timers["no_ext"]) >= 60.0:
            timers["no_ext"] = mono
            self.record_tab_telemetry({"sample_reason": "periodic_no_ext", "tabs": None}, now=now)
        if (mono - timers["prune"]) >= 3600.0:
            timers["prune"] = mono
            prune_diag_if_needed(self.cfg.state_dir, now=now)
            prune_telemetry_if_needed(self.cfg.state_dir, now=now)

    async def _housekeeping_loop(self) -> None:
        m0 = time.monotonic()
        timers = {"ping": m0, "prune": m0, "no_ext": m0}
        while not self.stopping:
            now, mono = time.time(), time.monotonic()
            if self._check_control_file(now, push=True): await self._send_ws_json(self._mode_frame())
            reason = self._evaluate_breaker_reason(now)
            await self._enter_standby(reason) if reason else (self.write_status(running=True) if self.dirty else None)
            await self._tick_periodic_jobs(now, mono, timers)
            await asyncio.sleep(0.35)

    async def serve(self) -> None:
        self.cfg.state_dir.mkdir(parents=True, exist_ok=True)
        prune_diag_if_needed(self.cfg.state_dir)
        prune_telemetry_if_needed(self.cfg.state_dir)
        if self.cfg.sock_path.exists():
            self.cfg.sock_path.unlink()
        ws_srv = await asyncio.start_server(self._handle_ws_client, self.cfg.ws_host, self.cfg.ws_port)
        ux_srv = await asyncio.start_unix_server(self._handle_unix_http, path=str(self.cfg.sock_path))
        os.chmod(self.cfg.sock_path, 0o600)
        self.ws_port_bound = ws_srv.sockets[0].getsockname()[1]
        self.log_event("supervisor_started", mode=self.mode, engine="ext-v4", ttl_sec=self.ttl_sec, idle_sec=self.idle_sec, max_tabs=self.max_tabs)
        self.write_status(running=True)
        hk_task = asyncio.create_task(self._housekeeping_loop())
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            pass
        finally:
            self.stopping = True
            hk_task.cancel()
            if self.ws_writer and not self.ws_writer.is_closing():
                self.ws_writer.close()
            ws_srv.close()
            ux_srv.close()
            await asyncio.gather(ws_srv.wait_closed(), ux_srv.wait_closed(), return_exceptions=True)
            if self.cfg.sock_path.exists():
                self.cfg.sock_path.unlink()
            self.log_event("supervisor_stopped", reason="signal", total_approved=self.summary["total_approved"])
            self.write_status(running=False)


def main() -> None:
    bridge, loop = ExtensionBridge(), asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    main_task = loop.create_task(bridge.serve())
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, main_task.cancel)
    try:
        loop.run_until_complete(main_task)
    finally:
        loop.close()


if __name__ == "__main__":
    main()
