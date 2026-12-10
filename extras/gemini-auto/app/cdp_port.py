import contextlib
import dataclasses
import json
import threading
import time
from typing import Callable, Optional, Protocol


@dataclasses.dataclass
class TurnActuationSpec:
    session_id: str
    prompt: str
    mode_id: str = ""
    hub_session_id: str = ""
    is_new_tab: bool = True
    interrupt: bool = False


class ActuationLock:
    """Serializes foreground browser focus operations and staggers prompt submissions."""

    def __init__(
        self,
        min_send_interval_sec: float = 2.5,
        clock: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
    ):
        self._lock = threading.Lock()
        self.min_send_interval_sec = max(0.0, float(min_send_interval_sec))
        self._clock = clock
        self._sleep = sleep_fn
        self._last_send_ts: Optional[float] = None

    @contextlib.contextmanager
    def focus(self):
        with self._lock:
            yield

    @contextlib.contextmanager
    def send_turn(self):
        with self._lock:
            if self._last_send_ts is not None and self.min_send_interval_sec > 0:
                wait_sec = self.min_send_interval_sec - (self._clock() - self._last_send_ts)
                if wait_sec > 0:
                    self._sleep(wait_sec)
            try:
                yield
            finally:
                self._last_send_ts = self._clock()


class BrowserPort(Protocol):
    def list_page_targets(self) -> list: ...
    def attach_target(self, target_id: str, boot_js: str) -> tuple: ...
    def detach_target(self, session_id: str) -> None: ...
    def close_target(self, target_id: str) -> None: ...
    def set_active(self, session_id: str, active: bool) -> None: ...
    def update_boot_script(self, session_id: str, old_id: str, boot_js: str, want_guard: bool) -> str: ...
    def evaluate(self, session_id: str, expression: str, timeout: float = 3.0): ...
    def create_target(self, url: str) -> str: ...
    def navigate(self, session_id: str, url: str) -> None: ...
    def reload(self, session_id: str) -> None: ...
    def soft_sync_chat(self, session_id: str, chat_url: str) -> bool: ...
    def trusted_click(self, session_id: str, pid: str) -> bool: ...
    def actuate_lease_turn(self, spec: TurnActuationSpec) -> dict: ...
    def stop_generation(self, session_id: str) -> bool: ...
    def rename_chat(self, session_id: str, chat_url: str, title: str) -> bool: ...


def _extract_chat_path(chat_url: str) -> str:
    idx = (chat_url or "").find("/app/")
    if idx < 0:
        return ""
    return chat_url[idx:].split("?", 1)[0].split("#", 1)[0].rstrip("/")


class LiveCDPBrowserAdapter:
    def __init__(self, cdp, actuation_lock: Optional[ActuationLock] = None):
        self.cdp = cdp
        self.actuation_lock = actuation_lock or ActuationLock()
        self._hub_baseline_cache = ("", "", 0.0)

    def list_page_targets(self) -> list:
        infos = self.cdp.call("Target.getTargets").get("targetInfos", [])
        return [i for i in infos if i.get("type") == "page"]

    def set_active(self, session_id: str, active: bool) -> None:
        calls = [("Emulation.setFocusEmulationEnabled", {"enabled": bool(active)})]
        if active:
            calls.append(("Page.setWebLifecycleState", {"state": "active"}))
        for method, params in calls:
            try:
                self.cdp.call(method, params, session_id=session_id, timeout=2.0)
            except Exception:
                pass

    def attach_target(self, target_id: str, boot_js: str) -> tuple:
        sid = self.cdp.call("Target.attachToTarget", {"targetId": target_id, "flatten": True})["sessionId"]
        try:
            init_calls = (
                ("Runtime.enable", {}),
                ("Runtime.addBinding", {"name": "__gautoPush"}),
                ("Network.enable", {"maxPostDataSize": 1024}),
                ("Page.enable", {}),
            )
            for method, params in init_calls:
                self.cdp.call(method, params, session_id=sid)
            self.set_active(sid, True)
            reg = self.cdp.call("Page.addScriptToEvaluateOnNewDocument", {"source": boot_js}, session_id=sid)
            self.cdp.call("Runtime.evaluate", {"expression": boot_js}, session_id=sid, timeout=4.0)
            return sid, reg.get("identifier", "")
        except Exception:
            self.detach_target(sid)
            raise

    def detach_target(self, session_id: str) -> None:
        try:
            self.cdp.call("Target.detachFromTarget", {"sessionId": session_id}, timeout=2.0)
        except Exception:
            pass

    def close_target(self, target_id: str) -> None:
        if not target_id:
            return
        try:
            self.cdp.call("Target.closeTarget", {"targetId": target_id}, timeout=3.0)
        except Exception:
            pass

    def update_boot_script(self, session_id: str, old_id: str, boot_js: str, want_guard: bool) -> str:
        if old_id:
            self.cdp.call("Page.removeScriptToEvaluateOnNewDocument", {"identifier": old_id}, session_id=session_id, timeout=3.0)
        reg = self.cdp.call("Page.addScriptToEvaluateOnNewDocument", {"source": boot_js}, session_id=session_id, timeout=3.0)
        expr = f"window.__gautoCtl && window.__gautoCtl.setConfig({json.dumps({'enabled': want_guard})})"
        self.cdp.call("Runtime.evaluate", {"expression": expr}, session_id=session_id, timeout=3.0)
        return reg.get("identifier", "")

    def evaluate(self, session_id: str, expression: str, timeout: float = 3.0):
        res = self.cdp.call("Runtime.evaluate", {"expression": expression, "returnByValue": True}, session_id=session_id, timeout=timeout)
        return res.get("result", {}).get("value")

    def create_target(self, url: str) -> str:
        return self.cdp.call("Target.createTarget", {"url": url, "background": True}).get("targetId", "")

    def navigate(self, session_id: str, url: str) -> None:
        self.cdp.call("Page.navigate", {"url": url}, session_id=session_id)

    def reload(self, session_id: str) -> None:
        self.cdp.call("Page.reload", {"ignoreCache": False}, session_id=session_id)

    def soft_sync_chat(self, session_id: str, chat_url: str) -> bool:
        chat_path = _extract_chat_path(chat_url)
        if not chat_path:
            return False
        res = self.evaluate(session_id, f"window.__gautoCtl && window.__gautoCtl.softSyncChat({json.dumps(chat_path)})", timeout=3.0) or {}
        return bool(isinstance(res, dict) and res.get("ok"))

    def _dispatch_mouse_click(self, session_id: str, x: int, y: int) -> None:
        for pkt in (
            {"type": "mouseMoved", "x": x, "y": y, "button": "none"},
            {"type": "mousePressed", "x": x, "y": y, "button": "left", "buttons": 1, "clickCount": 1},
            {"type": "mouseReleased", "x": x, "y": y, "button": "left", "buttons": 0, "clickCount": 1},
        ):
            self.cdp.call("Input.dispatchMouseEvent", pkt, session_id=session_id)

    def trusted_click(self, session_id: str, pid: str) -> bool:
        if not pid:
            return False
        with self.actuation_lock.focus():
            self.cdp.call("Page.bringToFront", {}, session_id=session_id, timeout=4.0)
            time.sleep(0.05)
            pt = self.evaluate(session_id, f"window.__gautoCtl && window.__gautoCtl.prepareTrustedClick({json.dumps(pid)})", timeout=4.0)
            if not pt:
                return False
            self._dispatch_mouse_click(session_id, pt["x"], pt["y"])
            time.sleep(0.25)
            cleared = bool(self.evaluate(session_id, f"window.__gautoCtl ? window.__gautoCtl.isButtonCleared({json.dumps(pid)}) : true", timeout=3.0))
            if cleared:
                self.evaluate(session_id, "window.__gautoCtl && window.__gautoCtl.noteApproved()", timeout=2.0)
            return cleared

    def _wait_for_composer(self, session_id: str, timeout_sec: float = 12.0, require_task_toggle: bool = False) -> bool:
        deadline = time.time() + timeout_sec
        composer_expr = "Boolean(window.__gautoCtl && document.querySelector('rich-textarea [contenteditable=\"true\"]'))"
        task_expr = "Boolean(document.querySelector('gem-segmented-button[data-value=\"40\"] button'))"
        composer_seen_at = 0.0
        while time.time() < deadline:
            if self.evaluate(session_id, composer_expr, timeout=3.0):
                if not require_task_toggle:
                    return True
                if self.evaluate(session_id, task_expr, timeout=2.0):
                    return True
                composer_seen_at = composer_seen_at or time.time()
                if (time.time() - composer_seen_at) >= 4.0:
                    return True
            time.sleep(0.2)
        return False

    def _ensure_task_mode_ready(self, session_id: str, timeout_sec: float = 3.0) -> None:
        deadline = time.time() + timeout_sec
        while time.time() < deadline:
            res = self.evaluate(session_id, "window.__gautoCtl && window.__gautoCtl.ensureTaskMode()", timeout=3.0) or {}
            if isinstance(res, dict) and res.get("present") and res.get("ok"):
                return
            time.sleep(0.2)

    def _select_tab_mode(self, session_id: str, mode_id: str, ensure_task: bool) -> str:
        if ensure_task:
            self._ensure_task_mode_ready(session_id)
            time.sleep(0.15)
        if not mode_id:
            return ""
        opened = self.evaluate(session_id, "window.__gautoCtl && window.__gautoCtl.openModeMenu()", timeout=3.0) or {}
        time.sleep(0.18)
        picked = self.evaluate(session_id, f"window.__gautoCtl && window.__gautoCtl.selectModeId({json.dumps(mode_id)})", timeout=3.0) or {}
        time.sleep(0.12)
        return str(opened.get("baselineModeId") or picked.get("baselineModeId") or "")

    def _read_hub_baseline_mode(self, hub_session_id: str) -> str:
        if not hub_session_id:
            return ""
        c_sid, c_mode, c_ts = self._hub_baseline_cache
        now = time.time()
        if c_sid == hub_session_id and c_mode and (now - c_ts) < 120.0:
            return c_mode
        opened = self.evaluate(hub_session_id, "window.__gautoCtl && window.__gautoCtl.openModeMenu()", timeout=3.0) or {}
        time.sleep(0.12)
        base_id = str(opened.get("baselineModeId") or "")
        if base_id:
            self.evaluate(hub_session_id, f"window.__gautoCtl && window.__gautoCtl.selectModeId({json.dumps(base_id)})", timeout=3.0)
            self._hub_baseline_cache = (hub_session_id, base_id, now)
        return base_id

    def _await_post_submit_url(self, session_id: str, is_new_tab: bool) -> str:
        deadline = time.time() + (6.0 if is_new_tab else 1.5)
        last_url = ""
        while time.time() < deadline:
            snap = self.evaluate(session_id, "window.__gautoCtl && window.__gautoCtl.getTurnSnapshot()", timeout=3.0) or {}
            last_url = str(snap.get("url") or "")
            if not is_new_tab and (snap.get("isGenerating") or snap.get("phase") in ("RUNNING", "SETTLING")):
                return last_url
            if is_new_tab and "/app/" in last_url:
                return last_url
            time.sleep(0.2)
        return last_url

    def _submit_composer_prompt(self, session_id: str, prompt: str) -> int:
        filled = self.evaluate(session_id, f"window.__gautoCtl.fillComposer({json.dumps(prompt)})", timeout=4.0)
        if not isinstance(filled, dict) or not filled.get("ok"):
            raise RuntimeError("ERR_COMPOSER_FILL_FAILED")
        time.sleep(0.12)
        clicked = self.evaluate(session_id, "window.__gautoCtl.clickSubmit()", timeout=4.0)
        if not isinstance(clicked, dict) or not clicked.get("ok"):
            raise RuntimeError("ERR_SUBMIT_BUTTON_NOT_READY")
        return int(filled.get("respCount") or 0)

    def _restore_hub_default_if_needed(self, spec: TurnActuationSpec, baseline: str) -> None:
        if not spec.is_new_tab or not spec.hub_session_id:
            return
        if baseline and spec.mode_id and baseline != spec.mode_id:
            self._select_tab_mode(spec.hub_session_id, baseline, ensure_task=False)

    def actuate_lease_turn(self, spec: TurnActuationSpec) -> dict:
        with self.actuation_lock.send_turn():
            if not self._wait_for_composer(spec.session_id, require_task_toggle=spec.is_new_tab):
                raise RuntimeError("ERR_COMPOSER_NOT_READY")
            self.cdp.call("Page.bringToFront", {}, session_id=spec.session_id, timeout=4.0)
            if spec.interrupt:
                self.stop_generation(spec.session_id)
                time.sleep(0.25)
            hub_base = self._read_hub_baseline_mode(spec.hub_session_id) if spec.is_new_tab else ""
            tab_base = self._select_tab_mode(spec.session_id, spec.mode_id, ensure_task=spec.is_new_tab)
            baseline = hub_base or tab_base
            resp_before = self._submit_composer_prompt(spec.session_id, spec.prompt)
            chat_url = self._await_post_submit_url(spec.session_id, spec.is_new_tab)
            self._restore_hub_default_if_needed(spec, baseline)
            return {
                "ok": True,
                "chat_url": chat_url,
                "baseline_mode_id": baseline,
                "selected_mode_id": spec.mode_id,
                "resp_count_before": resp_before,
            }

    def stop_generation(self, session_id: str) -> bool:
        res = self.evaluate(session_id, "window.__gautoCtl && window.__gautoCtl.stopGeneration()", timeout=3.0) or {}
        return bool(res.get("stopped"))

    def rename_chat(self, session_id: str, chat_url: str, title: str) -> bool:
        chat_path = _extract_chat_path(chat_url)
        clean = (title or "").strip()[:120]
        if not chat_path or not clean:
            return False
        with self.actuation_lock.focus():
            opened = self.evaluate(session_id, f"window.__gautoCtl && window.__gautoCtl.openChatRenameMenu({json.dumps(chat_path)})", timeout=3.0) or {}
            if not opened.get("ok"):
                return False
            if opened.get("currentTitle") == clean:
                self.cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27}, session_id=session_id, timeout=2.0)
                return True
            time.sleep(0.25)
            clicked = self.evaluate(session_id, "window.__gautoCtl && window.__gautoCtl.clickRenameMenuItem()", timeout=3.0) or {}
            if not clicked.get("ok"):
                return False
            time.sleep(0.25)
            done = self.evaluate(session_id, f"window.__gautoCtl && window.__gautoCtl.submitRenameDialog({json.dumps(clean)})", timeout=3.0) or {}
            return bool(done.get("ok"))
