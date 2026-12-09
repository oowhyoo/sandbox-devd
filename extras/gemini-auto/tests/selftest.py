#!/usr/bin/env python3
import json
import pathlib
import shutil
import subprocess
import tempfile
import time

REPO_DIR = pathlib.Path(__file__).resolve().parent.parent


def _verify_reflex_core_and_notifier(cname: str):
    notifier_js = (REPO_DIR / "extension" / "notifier.js").read_text(encoding="utf-8")
    probe_script = r"""
import json, sys
from cdp_client import CDPConnection, discover_browser_ws

notifier_src = sys.stdin.read()
cdp = CDPConnection(discover_browser_ws())
t = [x for x in cdp.call('Target.getTargets')['targetInfos'] if 'chat_idle_3333' in x['url']][0]
sid = cdp.call('Target.attachToTarget', {'targetId': t['targetId'], 'flatten': True})['sessionId']

js = f'''(() => {{
  const core = window.__GeminiReflexCore;
  if (!core) return {{ ok: false, err: 'missing core' }};

  // 1. Structural onlyCommandCards + non-confirmation .cdk-overlay-container dialog safety
  window.__dlgClicked = false;
  const host = document.getElementById('mr');
  const plainCard = document.createElement('remy-confirmation-card-v2');
  plainCard.id = 'card-plain';
  plainCard.innerHTML = 'Send email <gem-button class="primary-button"><button>Allow</button></gem-button>';
  const cmdCard = document.createElement('remy-confirmation-card-v2');
  cmdCard.id = 'card-cmd';
  cmdCard.innerHTML = '<pre><code>devctl status</code></pre><gem-button class="primary-button"><button>Allow</button></gem-button>';
  const overlay = document.createElement('div');
  overlay.className = 'cdk-overlay-container';
  overlay.innerHTML = '<mat-dialog-container><p>Delete conversation?</p><button id="dlg-confirm">Confirm</button></mat-dialog-container>';
  host.appendChild(plainCard);
  host.appendChild(cmdCard);
  document.body.appendChild(overlay);
  document.getElementById('dlg-confirm').addEventListener('click', () => {{ window.__dlgClicked = true; }});

  const cmdOnly = core.findConfirmCandidates({{ onlyCommandCards: true, attrPrefix: 'selftest' }});
  const allCards = core.findConfirmCandidates({{ onlyCommandCards: false, attrPrefix: 'selftest' }});
  plainCard.remove();
  cmdCard.remove();
  if (window.__gautoCtl) window.__gautoCtl.scanNow();
  const dlgClicked = window.__dlgClicked;
  overlay.remove();

  // 2. Thinking anti-false-positive (sidebar ignored, model-response tracked IDLE->RUNNING->SETTLING->COMPLETED)
  const cl = document.querySelector('conversations-list');
  const sideThink = document.createElement('thinking-dots-animation');
  sideThink.style.cssText = 'display:block !important;width:16px;height:16px;';
  cl.appendChild(sideThink);
  const sideFalsePos = core.hasThinkingIndicator();
  let completedCount = 0;
  const tracker = core.createPhaseTracker({{ settleMs: 4000, responseQuietMs: 1000, onComplete: () => {{ completedCount++; }} }});
  const pIdle = tracker.tick(1000).phase;
  sideThink.remove();

  const mrThink = document.createElement('thinking-dots-animation');
  mrThink.style.cssText = 'display:block !important;width:16px;height:16px;';
  host.appendChild(mrThink);
  const pRun = tracker.tick(2000).phase;
  mrThink.remove();
  tracker.tick(3000);
  const pSettle = tracker.tick(4500).phase;
  const pDone = tracker.tick(9000).phase;

  // 3. Title & favicon restore via extension/notifier.js
  const icon = document.createElement('link');
  icon.rel = 'icon';
  icon.href = 'https://example.test/orig.ico';
  document.head.appendChild(icon);
  document.title = 'Original Chat Title';
  window.chrome = {{
    runtime: {{ id: 'selftest-ext', sendMessage: () => Promise.resolve({{ ok: true }}), onMessage: {{ addListener: () => {{}} }} }},
    storage: {{ local: {{ get: (_d, cb) => cb({{ settings: {{ notifyOnComplete: true, notifyMinSec: 0 }} }}) }}, onChanged: {{ addListener: () => {{}} }} }}
  }};
  (0, eval)({json.dumps(notifier_src)});
  window.__GAA_NOTIFIER__.testAlert('completed');
  const animTitle = document.title;
  const animIcon = icon.getAttribute('href') || '';
  window.__GAA_NOTIFIER__.clearAlert(false);
  const restoredTitle = document.title;
  const restoredIcon = icon.getAttribute('href') || '';

  return {{
    ok: true,
    cmdOnlyIds: cmdOnly.targets.map(x => x.card.id),
    allCount: allCards.targets.length,
    dlgClicked,
    sideFalsePos,
    phases: [pIdle, pRun, pSettle, pDone],
    completedCount,
    animTitle,
    animIconSvg: animIcon.startsWith('data:image/svg+xml'),
    restoredTitle,
    restoredIcon
  }};
}})()'''

res = cdp.call('Runtime.evaluate', {'expression': js, 'returnByValue': True}, session_id=sid)
print(json.dumps(res['result']['value']))
"""
    out = subprocess.check_output(
        ["docker", "exec", "-i", cname, "python3", "-c", probe_script],
        input=notifier_js,
        text=True,
    ).strip()
    data = json.loads(out)
    assert data.get("ok"), f"Reflex core probe failed: {data}"
    assert data["cmdOnlyIds"] == ["card-cmd"], f"onlyCommandCards mismatch: {data}"
    assert data["allCount"] == 2 and not data["dlgClicked"], f"Dialog safety or card count failed: {data}"
    assert not data["sideFalsePos"], f"Sidebar thinking indicator false positive: {data}"
    assert data["phases"] == ["IDLE", "RUNNING", "SETTLING", "COMPLETED"], f"Phase transitions mismatch: {data}"
    assert data["completedCount"] == 1, f"Expected 1 completion callback: {data}"
    assert "任务完成" in data["animTitle"] and data["animIconSvg"], f"Alert animation not applied: {data}"
    assert data["restoredTitle"] == "Original Chat Title", f"Title not restored: {data}"
    assert data["restoredIcon"] == "https://example.test/orig.ico", f"Favicon not restored: {data}"
    print("[PASS] 7/7 Unified reflex_core (onlyCommandCards, dialog safety, thinking anti-FP, phase + title/favicon restore)")



def _unix_rpc(sock_path: pathlib.Path, method: str, path: str, payload=None) -> tuple:
    import http.client
    import socket
    conn = http.client.HTTPConnection("localhost")
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.connect(str(sock_path))
    conn.sock = s
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if body is not None else {}
    conn.request(method, path, body=body, headers=headers)
    resp = conn.getresponse()
    doc = json.loads(resp.read().decode("utf-8"))
    code = resp.status
    conn.close()
    return code, doc


def _wait_lease_reply(sock_path: pathlib.Path, lid: str, want_sub: str) -> dict:
    snap = {}
    for _ in range(30):
        _, doc = _unix_rpc(sock_path, "GET", f"/v1/leases/{lid}")
        snap = doc["lease"]
        if snap["status"] == "TURN_COMPLETED" and want_sub in snap["latest_response"]:
            return snap
        time.sleep(0.3)
    raise AssertionError(f"lease {lid} did not settle with {want_sub!r}: {snap}")


def _verify_task_mode_lease_rpc(state_dir: pathlib.Path):
    sock_path = state_dir / "supervisor.sock"
    code, created = _unix_rpc(sock_path, "POST", "/v1/leases", {"difficulty": "simple", "prompt": "[Swarm:demo/t1] hello"})
    assert code == 201 and created.get("ok"), f"create lease failed: {code} {created}"
    lid = created["lease_id"]
    assert "/app/swarm_leased_1" in created["chat_url"], f"expected /app/swarm_leased_1 url, got {created}"
    snap1 = _wait_lease_reply(sock_path, lid, "mode=56fdd199312815e2")
    assert "task=True" in snap1["latest_response"], f"expected Task mode active: {snap1}"

    code2, up = _unix_rpc(sock_path, "POST", f"/v1/leases/{lid}/send", {"prompt": "escalate", "difficulty": "hard"})
    assert code2 == 200 and up["difficulty"] == "hard", f"carbon upgrade failed: {up}"
    _wait_lease_reply(sock_path, lid, "mode=95a4c0abcba24364")

    del_code, _ = _unix_rpc(sock_path, "DELETE", f"/v1/leases/{lid}")
    assert del_code == 200, f"release lease failed: {del_code}"
    print("[PASS] 8/8 Task-mode Worker Lease RPC (Task toggle, Hydrogen->Carbon upgrade, baseline restore, turn settlement)")


def run_selftest():
    tmp_dir = pathlib.Path(tempfile.mkdtemp(prefix="gauto-selftest-"))
    cname = "gemini-auto-selftest"
    try:
        subprocess.run(["docker", "build", "-q", "-t", "gemini-auto:latest", str(REPO_DIR)], check=True)
        subprocess.run(["docker", "rm", "-f", cname], capture_output=True)

        mock_srv = tmp_dir / "mock_gemini.py"
        mock_srv.write_text(r"""
import http.server, json, time, urllib.parse

STATE = {
    "chats": ["chat_dom_1111", "chat_trusted_2222", "chat_idle_3333"],
    "clicked": {},
    "clicked_ts": {},
    "sidenav_collapsed": True,
}

HTML_HUB = (
    "<!DOCTYPE html><html><head><title>Mock Gemini Hub</title></head><body>"
    "<chat-app>"
    "<a href='https://accounts.google.com/SignOutOptions'>Account</a>"
    "<button data-test-id='side-nav-menu-button' onclick=\"document.getElementById('sn').style.width='260px'\">Menu</button>"
    "<bard-sidenav id='sn' style='display:block;width:__WIDTH__px;overflow:hidden'>"
    "<a href='/app'>New Chat</a>"
    "<conversations-list id='cl'>__LINKS__</conversations-list>"
    "</bard-sidenav>"
    "<div class='input-area-container'><gem-segmented-button data-value='0' id='seg-0' class='gem-segmented-button-selected'><button id='seg-0-btn' aria-pressed='true'>Chat</button></gem-segmented-button><gem-segmented-button data-value='40' id='seg-40'><button id='seg-40-btn' aria-pressed='false'>Task</button></gem-segmented-button><button data-test-id='bard-mode-menu-button' id='mode-trig'>Neon</button><div data-test-id='bard-mode-desktop-gem-menu' id='mode-menu' style='display:none;width:180px;height:90px'><gem-menu-item role='menuitemradio' data-mode-id='56fdd199312815e2' data-test-id='bard-mode-option-56fdd199312815e2' aria-checked='false'>4 Hydrogen</gem-menu-item><gem-menu-item role='menuitemradio' data-mode-id='797f3d0293f288ad' data-test-id='bard-mode-option-797f3d0293f288ad' aria-checked='true'>4 Neon</gem-menu-item><gem-menu-item role='menuitemradio' data-mode-id='95a4c0abcba24364' data-test-id='bard-mode-option-95a4c0abcba24364' aria-checked='false'>4 Carbon</gem-menu-item></div><rich-textarea><div contenteditable='true' class='ql-editor' id='composer-ce'></div></rich-textarea><div data-test-id='send-button-container'><gem-icon-button class='send-button submit'><button id='send-btn'>Send</button></gem-icon-button></div></div><script>(() => {  window.__curMode = '797f3d0293f288ad';  const s40 = document.getElementById('seg-40-btn');  if (s40) s40.addEventListener('click', () => { s40.setAttribute('aria-pressed', 'true'); document.getElementById('seg-40').classList.add('gem-segmented-button-selected'); });  const trig = document.getElementById('mode-trig');  const menu = document.getElementById('mode-menu');  if (trig && menu) trig.addEventListener('click', () => { menu.style.display = (menu.style.display === 'none' ? 'block' : 'none'); });  document.querySelectorAll('#mode-menu gem-menu-item').forEach(el => el.addEventListener('click', () => {    document.querySelectorAll('#mode-menu gem-menu-item').forEach(x => x.setAttribute('aria-checked', 'false'));    el.setAttribute('aria-checked', 'true'); window.__curMode = el.getAttribute('data-mode-id');    trig.textContent = el.textContent.trim(); menu.style.display = 'none';  }));  const sb = document.getElementById('send-btn');  if (sb) sb.addEventListener('click', () => {    const ce = document.getElementById('composer-ce'); const txt = (ce.textContent || '').trim(); ce.textContent = '';    const taskOn = (s40 && s40.getAttribute('aria-pressed') === 'true') || location.pathname.startsWith('/app/');    if (location.pathname === '/app') { history.pushState({}, '', '/app/swarm_leased_1'); document.title = txt.slice(0, 32); }    const sp = document.createElement('thinking-dots-animation'); sp.style.cssText = 'display:block;width:12px;height:12px'; document.body.appendChild(sp);    setTimeout(() => { sp.remove(); const mr = document.createElement('model-response');      mr.textContent = 'REPLY mode=' + window.__curMode + ' task=' + taskOn + ' prompt=' + txt; document.querySelector('chat-app').appendChild(mr);    }, 200);  });})();</script>"
    "</chat-app></body></html>"
)

HTML_CHAT = (
    "<!DOCTYPE html><html><head><title>__TITLE__</title></head><body>"
    "<chat-app>"
    "<a href='https://accounts.google.com/SignOutOptions'>Account</a>"
    "<bard-sidenav style='display:block;width:260px'><conversations-list>__LINKS__</conversations-list></bard-sidenav>"
    "<model-response id='mr'>"
    "<button aria-label='Stop speaking'>TTS Stop</button>"
    "__CARD__"
    "</model-response>"
    "<div class='input-area-container'><gem-segmented-button data-value='0' id='seg-0' class='gem-segmented-button-selected'><button id='seg-0-btn' aria-pressed='true'>Chat</button></gem-segmented-button><gem-segmented-button data-value='40' id='seg-40'><button id='seg-40-btn' aria-pressed='false'>Task</button></gem-segmented-button><button data-test-id='bard-mode-menu-button' id='mode-trig'>Neon</button><div data-test-id='bard-mode-desktop-gem-menu' id='mode-menu' style='display:none;width:180px;height:90px'><gem-menu-item role='menuitemradio' data-mode-id='56fdd199312815e2' data-test-id='bard-mode-option-56fdd199312815e2' aria-checked='false'>4 Hydrogen</gem-menu-item><gem-menu-item role='menuitemradio' data-mode-id='797f3d0293f288ad' data-test-id='bard-mode-option-797f3d0293f288ad' aria-checked='true'>4 Neon</gem-menu-item><gem-menu-item role='menuitemradio' data-mode-id='95a4c0abcba24364' data-test-id='bard-mode-option-95a4c0abcba24364' aria-checked='false'>4 Carbon</gem-menu-item></div><rich-textarea><div contenteditable='true' class='ql-editor' id='composer-ce'></div></rich-textarea><div data-test-id='send-button-container'><gem-icon-button class='send-button submit'><button id='send-btn'>Send</button></gem-icon-button></div></div><script>(() => {  window.__curMode = '797f3d0293f288ad';  const s40 = document.getElementById('seg-40-btn');  if (s40) s40.addEventListener('click', () => { s40.setAttribute('aria-pressed', 'true'); document.getElementById('seg-40').classList.add('gem-segmented-button-selected'); });  const trig = document.getElementById('mode-trig');  const menu = document.getElementById('mode-menu');  if (trig && menu) trig.addEventListener('click', () => { menu.style.display = (menu.style.display === 'none' ? 'block' : 'none'); });  document.querySelectorAll('#mode-menu gem-menu-item').forEach(el => el.addEventListener('click', () => {    document.querySelectorAll('#mode-menu gem-menu-item').forEach(x => x.setAttribute('aria-checked', 'false'));    el.setAttribute('aria-checked', 'true'); window.__curMode = el.getAttribute('data-mode-id');    trig.textContent = el.textContent.trim(); menu.style.display = 'none';  }));  const sb = document.getElementById('send-btn');  if (sb) sb.addEventListener('click', () => {    const ce = document.getElementById('composer-ce'); const txt = (ce.textContent || '').trim(); ce.textContent = '';    const taskOn = (s40 && s40.getAttribute('aria-pressed') === 'true') || location.pathname.startsWith('/app/');    if (location.pathname === '/app') { history.pushState({}, '', '/app/swarm_leased_1'); document.title = txt.slice(0, 32); }    const sp = document.createElement('thinking-dots-animation'); sp.style.cssText = 'display:block;width:12px;height:12px'; document.body.appendChild(sp);    setTimeout(() => { sp.remove(); const mr = document.createElement('model-response');      mr.textContent = 'REPLY mode=' + window.__curMode + ' task=' + taskOn + ' prompt=' + txt; document.querySelector('chat-app').appendChild(mr);    }, 200);  });})();</script>"
    "</chat-app>"
    "<script>"
    "function wireCard(btnId, cardId, chatName) {"
    "  const btn = document.getElementById(btnId);"
    "  if (!btn) return;"
    "  btn.addEventListener('click', (e) => {"
    "    const needTrusted = btn.getAttribute('data-need-trusted') === '1';"
    "    if (needTrusted && !e.isTrusted) return;"
    "    fetch('/clicked?chat=' + chatName + '&trusted=' + (e.isTrusted ? '1' : '0'));"
    "    document.getElementById(cardId).remove();"
    "  });"
    "}"
    "wireCard('allow-btn', 'card', '__CHAT__');"
    "window.__injectDynamicCard = () => {"
    "  const wrap = document.createElement('remy-confirmation-card-v2');"
    "  wrap.id = 'dyn-card';"
    "  wrap.innerHTML = 'Run command <gem-button class=\"secondary-button\"><button>Cancel</button></gem-button><gem-button class=\"primary-button\"><button id=\"dyn-allow\">Allow</button></gem-button>';"
    "  document.getElementById('mr').appendChild(wrap);"
    "  wireCard('dyn-allow', 'dyn-card', 'chat_dynamic_realtime');"
    "  return Date.now();"
    "};"
    "</script>"
    "</body></html>"
)

class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args): pass
    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        if u.path == '/clicked':
            qs = urllib.parse.parse_qs(u.query)
            c = qs['chat'][0]
            STATE['clicked'][c] = qs['trusted'][0]
            STATE['clicked_ts'][c] = int(time.time() * 1000)
            self.send_response(200); self.end_headers(); self.wfile.write(b'ok'); return
        if u.path == '/add_fifth_chat':
            STATE['chats'] = ['chat_fifth_5555', 'chat_dom_1111', 'chat_trusted_2222', 'chat_idle_3333']
            self.send_response(200); self.end_headers(); self.wfile.write(b'ok'); return
        if u.path == '/state':
            self.send_response(200); self.end_headers()
            self.wfile.write(json.dumps(STATE).encode()); return

        links_html = "".join(f"<a href='/app/{c}'>{c}</a>" for c in STATE['chats'])
        if u.path == '/app':
            w = "20" if STATE['sidenav_collapsed'] else "260"
            STATE['sidenav_collapsed'] = False
            body = HTML_HUB.replace("__WIDTH__", w).replace("__LINKS__", links_html)
            self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8"); self.end_headers()
            self.wfile.write(body.encode()); return

        if u.path.startswith('/app/'):
            chat = u.path.split('/app/', 1)[1]
            card = ""
            if chat in ('chat_dom_1111', 'chat_trusted_2222', 'chat_fifth_5555') and chat not in STATE['clicked']:
                need_t = "1" if chat == 'chat_trusted_2222' else "0"
                card = (
                    f"<remy-confirmation-card-v2 id='card'>Run command This action has been flagged as potentially unsafe. "
                    f"<gem-button class='secondary-button'><button>Cancel</button></gem-button><gem-button class='primary-button'><button id='allow-btn' data-need-trusted='{need_t}'>Allow</button></gem-button>"
                    f"</remy-confirmation-card-v2>"
                )
            body = HTML_CHAT.replace("__TITLE__", chat).replace("__LINKS__", links_html).replace("__CARD__", card).replace("__CHAT__", chat)
            self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8"); self.end_headers()
            self.wfile.write(body.encode()); return

        self.send_response(404); self.end_headers()

http.server.ThreadingHTTPServer(('127.0.0.1', 18080), Handler).serve_forever()
""", encoding="utf-8")

        state_dir = tmp_dir / "state"
        state_dir.mkdir(parents=True, exist_ok=True)
        (state_dir / "control.json").write_text(json.dumps({
            "mode": "guard",
            "ttl_sec": 120,
            "idle_sec": 120,
            "max_tabs": 4,
            "started_at": time.time(),
        }))

        subprocess.run([
            "docker", "run", "-d", "--rm",
            "--name", cname,
            "--cap-add=SYS_ADMIN",
            "--shm-size=2g",
            "-e", "HOME=/data/home",
            "-e", "GAUTO_APP_ORIGIN=http://127.0.0.1:18080",
            "-e", "GAUTO_START_URL=http://127.0.0.1:18080/app",
            "-e", "GAUTO_TAB_STAGGER_SEC=0.6",
            "-e", "GAUTO_WATCHDOG_SEC=60",
            "-v", f"{tmp_dir}:/data",
            "-v", f"{REPO_DIR / 'app'}:/opt/gauto:ro",
            "--entrypoint", "/bin/bash",
            "gemini-auto:latest",
            "-c", "python3 /data/mock_gemini.py & exec /opt/gauto/entrypoint.sh"
        ], check=True, capture_output=True)

        def get_mock_state():
            out = subprocess.check_output([
                "docker", "exec", cname, "python3", "-c",
                "import urllib.request, json; print(urllib.request.urlopen('http://127.0.0.1:18080/state').read().decode())"
            ], text=True)
            return json.loads(out)

        deadline = time.time() + 18
        while time.time() < deadline:
            try:
                ms = get_mock_state()
                if "chat_dom_1111" in ms["clicked"] and "chat_trusted_2222" in ms["clicked"]:
                    break
            except Exception:
                pass
            time.sleep(0.4)
        ms = get_mock_state()
        assert ms["clicked"].get("chat_dom_1111") == "0", f"Expected DOM-Instant click on chat_dom_1111, got {ms}"
        assert ms["clicked"].get("chat_trusted_2222") == "1", f"Expected CDP+Front isTrusted=1 click on chat_trusted_2222, got {ms}"
        print("[PASS] 1/7 Reactive sidenav expand + Tier-1 DOM-Instant click + Tier-2 CDP+Front fallback (watchdog=60s)")

        idle_tab = None
        for _ in range(12):
            st = json.loads((state_dir / "status.json").read_text())
            idle_tab = next((t for t in st["tabs"] if "chat_idle_3333" in t["url"]), None)
            if idle_tab and idle_tab["state"] != "INIT":
                break
            time.sleep(0.4)
        assert idle_tab and idle_tab["state"] == "WATCHING", f"TTS Stop button falsely triggered thinking: {idle_tab}"
        print("[PASS] 2/7 Scoped composer stopBtn ignores message-body TTS Stop button")

        inj_ts_str = subprocess.check_output([
            "docker", "exec", cname, "python3", "-c",
            "from cdp_client import CDPConnection, discover_browser_ws; cdp=CDPConnection(discover_browser_ws()); "
            "t=[x for x in cdp.call('Target.getTargets')['targetInfos'] if 'chat_idle_3333' in x['url']][0]; "
            "sid=cdp.call('Target.attachToTarget',{'targetId':t['targetId'],'flatten':True})['sessionId']; "
            "r=cdp.call('Runtime.evaluate',{'expression':'window.__injectDynamicCard()','returnByValue':True},session_id=sid); "
            "print(r['result']['value'])"
        ], text=True).strip()
        inj_ms = int(inj_ts_str)
        time.sleep(0.35)
        ms_dyn = get_mock_state()
        assert "chat_dynamic_realtime" in ms_dyn["clicked"], f"Dynamic card was not clicked within 350ms: {ms_dyn}"
        e2e_latency_ms = ms_dyn["clicked_ts"]["chat_dynamic_realtime"] - inj_ms
        assert e2e_latency_ms < 250, f"Expected <250ms reactive click, got {e2e_latency_ms}ms"
        print(f"[PASS] 3/7 Pure reactive background-tab click in {e2e_latency_ms}ms (zero polling, zero focus switch)")

        _verify_reflex_core_and_notifier(cname)
        _verify_task_mode_lease_rpc(state_dir)

        subprocess.run([
            "docker", "exec", cname, "python3", "-c",
            "import urllib.request; urllib.request.urlopen('http://127.0.0.1:18080/add_fifth_chat').read()"
        ], check=True)
        subprocess.run([
            "docker", "exec", cname, "python3", "-c",
            "from cdp_client import CDPConnection, discover_browser_ws; cdp=CDPConnection(discover_browser_ws()); "
            "t=[x for x in cdp.call('Target.getTargets')['targetInfos'] if x['url'].endswith('/app')][0]; "
            "sid=cdp.call('Target.attachToTarget',{'targetId':t['targetId'],'flatten':True})['sessionId']; "
            "cdp.call('Page.reload',{},session_id=sid)"
        ], check=True)

        deadline = time.time() + 12
        while time.time() < deadline:
            ms = get_mock_state()
            if "chat_fifth_5555" in ms["clicked"]:
                break
            time.sleep(0.5)
        assert "chat_fifth_5555" in ms["clicked"], f"Pool rotation failed to open & click 5th chat: {ms}"
        events_txt = (state_dir / "events.jsonl").read_text()
        assert "tab_rotated" in events_txt, "Expected tab_rotated event when pool was full"
        print("[PASS] 4/7 Event-driven LRU tab-pool rotation + 5th chat auto-approval")

        (state_dir / "control.json").write_text(json.dumps({
            "mode": "guard",
            "ttl_sec": 2,
            "idle_sec": 120,
            "max_tabs": 4,
            "started_at": time.time(),
        }))
        time.sleep(3.8)
        st = json.loads((state_dir / "status.json").read_text())
        assert st["mode"] == "standby" and st["stop_reason"] == "ttl_expired", f"Expected standby ttl_expired, got {st}"
        print("[PASS] 5/7 Sub-second local TTL expiry enters standby and disables reflex")

        ev_before = (state_dir / "events.jsonl").read_text().count("entered_standby")
        subprocess.run(["docker", "pause", cname], check=True)
        time.sleep(1.5)
        (state_dir / "control.json").write_text(json.dumps({
            "mode": "guard",
            "ttl_sec": 3600,
            "idle_sec": 3600,
            "max_tabs": 4,
            "started_at": time.time(),
        }))
        subprocess.run(["docker", "unpause", cname], check=True)
        time.sleep(2.2)
        st2 = json.loads((state_dir / "status.json").read_text())
        ev_after = (state_dir / "events.jsonl").read_text().count("entered_standby")
        assert st2["mode"] == "guard" and ev_after == ev_before, f"Spurious standby after unpause: {st2}"
        print("[PASS] 6/7 Pause/unpause resume + hot config broadcast zero race")
        print("ALL_SELFTESTS_PASSED")
    finally:
        subprocess.run(["docker", "rm", "-f", cname], capture_output=True)
        shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    run_selftest()
