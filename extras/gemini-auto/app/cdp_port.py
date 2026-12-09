import contextlib
import json
import threading
import time
from typing import Callable, Optional, Protocol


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
                elapsed = self._clock() - self._last_send_ts
                wait_sec = self.min_send_interval_sec - elapsed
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
    def trusted_click(self, session_id: str, pid: str) -> bool: ...


class LiveCDPBrowserAdapter:
    def __init__(self, cdp, actuation_lock: Optional[ActuationLock] = None):
        self.cdp = cdp
        self.actuation_lock = actuation_lock or ActuationLock()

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

    def trusted_click(self, session_id: str, pid: str) -> bool:
        if not pid:
            return False
        with self.actuation_lock.focus():
            self.cdp.call("Page.bringToFront", {}, session_id=session_id, timeout=4.0)
            time.sleep(0.05)
            pt = self.evaluate(session_id, f"window.__gautoCtl && window.__gautoCtl.prepareTrustedClick({json.dumps(pid)})", timeout=4.0)
            if not pt:
                return False
            for pkt in (
                {"type": "mouseMoved", "x": pt["x"], "y": pt["y"], "button": "none"},
                {"type": "mousePressed", "x": pt["x"], "y": pt["y"], "button": "left", "buttons": 1, "clickCount": 1},
                {"type": "mouseReleased", "x": pt["x"], "y": pt["y"], "button": "left", "buttons": 0, "clickCount": 1},
            ):
                self.cdp.call("Input.dispatchMouseEvent", pkt, session_id=session_id)
            time.sleep(0.25)
            return bool(self.evaluate(session_id, f"window.__gautoCtl ? window.__gautoCtl.isButtonCleared({json.dumps(pid)}) : true", timeout=3.0))
