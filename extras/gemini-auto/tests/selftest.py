import unittest
#!/usr/bin/env python3
import http.client
import json
import os
import pathlib
import shutil
import socket
import subprocess
import tempfile
import time

REPO_DIR = pathlib.Path(__file__).resolve().parent.parent
IMAGE_TAG = os.environ.get("GAUTO_SELFTEST_IMAGE", "gemini-auto:v4-selftest")
CONTAINER_NAME = os.environ.get("GAUTO_SELFTEST_CONTAINER", "gemini-auto-v4-selftest")


def _unix_rpc(sock_path: pathlib.Path, method: str, path: str, payload=None) -> tuple:
    conn = http.client.HTTPConnection("localhost", timeout=15.0)
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(15.0)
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


def _wait_lease_reply(sock_path: pathlib.Path, lid: str, want_sub: str, timeout_sec: float = 14.0) -> dict:
    snap = {}
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        code, doc = _unix_rpc(sock_path, "GET", f"/v1/leases/{lid}")
        assert code == 200, f"GET lease failed: {code} {doc}"
        snap = doc["lease"]
        if snap["status"] == "TURN_COMPLETED" and want_sub in snap["latest_response"]:
            return snap
        time.sleep(0.3)
    raise AssertionError(f"lease {lid} did not settle with {want_sub!r}: {snap}")


def _verify_task_mode_lease_rpc(state_dir: pathlib.Path, get_mock_state):
    sock_path = state_dir / "supervisor.sock"
    code, created = _unix_rpc(sock_path, "POST", "/v1/leases", {"difficulty": "simple", "prompt": "[Swarm:demo/t1] hello"})
    assert code == 201 and created.get("ok"), f"create lease failed: {code} {created}"
    lid = created["lease_id"]
    assert "/app/swarm_leased_" in created["chat_url"], f"expected /app/swarm_leased_* url, got {created}"
    snap1 = _wait_lease_reply(sock_path, lid, "mode=56fdd199312815e2")
    assert "task=true" in snap1["latest_response"], f"expected Task mode active: {snap1}"
    ms = get_mock_state()
    assert ms.get("hub_mode") == "797f3d0293f288ad", f"expected Hub baseline mode restored to Neon, got {ms}"

    # Verify turnSeq fence: Turn 2 (slow 900ms) must NOT prematurely settle from Turn 1's COMPLETED DOM
    code2, up = _unix_rpc(sock_path, "POST", f"/v1/leases/{lid}/send", {"prompt": "slow_escalate", "difficulty": "hard"})
    assert code2 == 200 and up["difficulty"] == "hard" and up["turn_seq"] == 2, f"carbon upgrade failed: {up}"
    _, imm = _unix_rpc(sock_path, "GET", f"/v1/leases/{lid}")
    assert imm["lease"]["status"] != "TURN_COMPLETED", f"stale Turn 1 DOM prematurely settled Turn 2: {imm}"
    _wait_lease_reply(sock_path, lid, "mode=95a4c0abcba24364")

    del_code, _ = _unix_rpc(sock_path, "DELETE", f"/v1/leases/{lid}")
    assert del_code == 200, f"release lease failed: {del_code}"
    print("[PASS] 5/8 Task-mode Worker Lease RPC (Task toggle, Hydrogen->Carbon upgrade, Hub baseline restore, turnSeq fence)")


def _verify_history_e2e(state_dir: pathlib.Path, get_mock_state):
    sock_path = state_dir / "supervisor.sock"
    code, listed = _unix_rpc(sock_path, "POST", "/v1/history/list", {"scroll_delay_ms": 180, "idle_rounds": 2})
    assert code == 200 and listed.get("ok"), f"history list failed: {code} {listed}"
    items = listed.get("items") or []
    ids = {x["chat_id"] for x in items}
    assert len(items) >= 24 and "hist_0000" in ids and "hist_0021" in ids, f"expected >20 paginated chats, got {len(items)}"
    pin_item = next(x for x in items if x["chat_id"] == "hist_0000")
    assert pin_item.get("pinned") is True, f"expected hist_0000 pinned=True, got {pin_item}"

    ec, exp = _unix_rpc(sock_path, "POST", "/v1/history/export", {"chat_id": "hist_0001"})
    assert ec == 200 and exp.get("ok"), f"history export failed: {ec} {exp}"
    turns = exp["chat"]["turns"]
    assert len(turns) == 2 and turns[0]["role"] == "user" and turns[1]["role"] == "model", f"unexpected turns: {turns}"
    assert "```python" in turns[1]["markdown"] and "print('ok')" in turns[1]["markdown"], f"missing code block: {turns[1]}"
    assert "step-by-step" in turns[1]["thoughts"], f"missing thoughts: {turns[1]}"

    pc, pdoc = _unix_rpc(sock_path, "POST", "/v1/history/delete", {"chat_id": "hist_0000", "allow_pinned": False})
    assert pc == 409 and pdoc["error"]["code"] == "ERR_PROTECTED_CHAT", f"pinned guard failed: {pc} {pdoc}"

    ac, adoc = _unix_rpc(sock_path, "POST", "/v1/history/delete", {"chat_id": "chat_idle_3333", "allow_pinned": False})
    assert ac == 409 and adoc["error"]["code"] == "ERR_PROTECTED_CHAT", f"active passive guard failed: {ac} {adoc}"

    dc, ddoc = _unix_rpc(sock_path, "POST", "/v1/history/delete", {"chat_id": "hist_0001", "allow_pinned": False})
    assert dc == 200 and ddoc.get("deleted") is True, f"history delete failed: {dc} {ddoc}"
    assert "hist_0001" in get_mock_state().get("deleted_history", []), f"mock server did not record delete: {get_mock_state()}"
    print("[PASS] 9/9 Isolated-world History E2E (>20 scroll list, pinned, export markdown+thoughts, active/pinned guards, delete)")


MOCK_SERVER_SRC = r"""
import http.server, json, time, urllib.parse

STATE = {
    "chats": [
        {"id": "chat_dom_1111", "icon": "flag"},
        {"id": "chat_trusted_2222", "icon": "flag"},
        {"id": "chat_idle_3333", "icon": "progress_activity"},
    ],
    "history_extra": [{"id": f"hist_{i:04d}", "pinned": i == 0} for i in range(22)],
    "deleted_history": [],
    "clicked": {},
    "clicked_ts": {},
    "sidenav_collapsed": True,
    "hub_mode": "797f3d0293f288ad",
    "lease_seq": 0,
    "pending_cmd": "",
    "dyn_inj_ts": 0,
    "probe_result": None,
}

def render_links():
    out = []
    for item in STATE["chats"]:
        cid = item["id"]
        icon = "" if cid in STATE["clicked"] else item["icon"]
        ic_html = f"<mat-icon fonticon='{icon}'>{icon}</mat-icon>" if icon else ""
        out.append(f"<gem-nav-list-item><a href='/app/{cid}'>{cid}</a>{ic_html}</gem-nav-list-item>")
    for item in STATE["history_extra"][:10]:
        cid = item["id"]
        if cid in STATE["deleted_history"]:
            continue
        pin_attr = " data-pinned='true'" if item["pinned"] else ""
        pin_ic = "<mat-icon fonticon='keep'>keep</mat-icon>" if item["pinned"] else ""
        out.append(f"<gem-nav-list-item{pin_attr} data-chat-id='{cid}'><a href='/app/{cid}'>{cid}</a>{pin_ic}<button data-test-id='row-actions' onclick=\"openDelMenu('{cid}')\">...</button></gem-nav-list-item>")
    return "".join(out)

def render_more_history():
    out = []
    for item in STATE["history_extra"][10:]:
        cid = item["id"]
        if cid in STATE["deleted_history"]:
            continue
        out.append(f"<gem-nav-list-item data-chat-id='{cid}'><a href='/app/{cid}'>{cid}</a><button data-test-id='row-actions' onclick=\"openDelMenu('{cid}')\">...</button></gem-nav-list-item>")
    return "".join(out)

COMPOSER_WIDGET = (
    "<div class='input-area-container'>"
    "<gem-segmented-button data-value='0' id='seg-0' class='gem-segmented-button-selected'><button id='seg-0-btn' aria-pressed='true'>Chat</button></gem-segmented-button>"
    "<gem-segmented-button data-value='40' id='seg-40'><button id='seg-40-btn' aria-pressed='false'>Task</button></gem-segmented-button>"
    "<button data-test-id='bard-mode-menu-button' id='mode-trig'>Neon</button>"
    "<div data-test-id='bard-mode-desktop-gem-menu' id='mode-menu' style='display:none;width:180px;height:90px'>"
    "<gem-menu-item role='menuitemradio' data-mode-id='56fdd199312815e2' aria-checked='false'>4 Hydrogen</gem-menu-item>"
    "<gem-menu-item role='menuitemradio' data-mode-id='797f3d0293f288ad' aria-checked='true'>4 Neon</gem-menu-item>"
    "<gem-menu-item role='menuitemradio' data-mode-id='95a4c0abcba24364' aria-checked='false'>4 Carbon</gem-menu-item>"
    "</div>"
    "<rich-textarea><div contenteditable='true' class='ql-editor' id='composer-ce'></div></rich-textarea>"
    "<div data-test-id='send-button-container'><gem-icon-button class='send-button submit'><button id='send-btn'>Send</button></gem-icon-button></div>"
    "</div>"
    "<script>(() => {"
    "  window.__curMode = '797f3d0293f288ad';"
    "  const s40 = document.getElementById('seg-40-btn');"
    "  if (s40) s40.addEventListener('click', () => { s40.setAttribute('aria-pressed', 'true'); document.getElementById('seg-40').classList.add('gem-segmented-button-selected'); });"
    "  const trig = document.getElementById('mode-trig');"
    "  const menu = document.getElementById('mode-menu');"
    "  if (trig && menu) trig.addEventListener('click', () => { menu.style.display = (menu.style.display === 'none' ? 'block' : 'none'); });"
    "  document.querySelectorAll('#mode-menu gem-menu-item').forEach(el => el.addEventListener('click', () => {"
    "    document.querySelectorAll('#mode-menu gem-menu-item').forEach(x => x.setAttribute('aria-checked', 'false'));"
    "    el.setAttribute('aria-checked', 'true'); window.__curMode = el.getAttribute('data-mode-id');"
    "    trig.textContent = el.textContent.trim(); menu.style.display = 'none';"
    "    if (location.pathname === '/app') fetch('/note_hub_mode?m=' + window.__curMode);"
    "  }));"
    "  const sb = document.getElementById('send-btn');"
    "  if (sb) sb.addEventListener('click', () => {"
    "    const ce = document.getElementById('composer-ce'); const txt = (ce.textContent || '').trim(); ce.textContent = '';"
    "    const taskOn = (s40 && s40.getAttribute('aria-pressed') === 'true') || location.pathname.startsWith('/app/');"
    "    if (location.pathname === '/app') { history.pushState({}, '', '/app/swarm_leased_' + Date.now()); document.title = txt.slice(0, 32); }"
    "    const sp = document.createElement('thinking-dots-animation'); sp.style.cssText = 'display:block;width:12px;height:12px'; document.body.appendChild(sp);"
    "    const delay = txt.includes('slow_') ? 900 : 200;"
    "    setTimeout(() => {"
    "      sp.remove(); const mr = document.createElement('model-response');"
    "      mr.textContent = 'REPLY mode=' + window.__curMode + ' task=' + taskOn + ' prompt=' + txt;"
    "      document.querySelector('chat-app').appendChild(mr);"
    "    }, delay);"
    "  });"
    "})();</script>"
)

HTML_HUB = (
    "<!DOCTYPE html><html><head><title>Mock Gemini Hub</title></head><body>"
    "<chat-app>"
    "<a href='https://accounts.google.com/SignOutOptions'>Account</a>"
    "<button data-test-id='side-nav-menu-button' aria-expanded='__EXPANDED__' onclick=\"document.getElementById('sn').style.width='260px';document.getElementById('cl').style.display='block';this.setAttribute('aria-expanded','true')\">Menu</button>"
    "<bard-sidenav id='sn' style='display:block;width:__WIDTH__px;overflow:hidden'>"
    "<a href='/app'>New Chat</a>"
    "<conversations-list id='cl' style='display:__CL_DISP__;max-height:140px;overflow-y:auto'>__LINKS__</conversations-list>"
    "</bard-sidenav>"
    + COMPOSER_WIDGET +
    "<script>"
    "let lastLinksHtml = document.getElementById('cl').innerHTML;"
    "let moreLoaded = false;"
    "window.openDelMenu = (cid) => {"
    "  document.querySelectorAll('.mock-del-menu, mat-dialog-container').forEach(e => e.remove());"
    "  const m = document.createElement('div'); m.className = 'mock-del-menu';"
    "  m.innerHTML = `<button data-test-id='delete-button'>Delete</button>`;"
    "  m.querySelector('button').onclick = () => {"
    "    m.remove(); const d = document.createElement('mat-dialog-container');"
    "    d.innerHTML = `<button data-test-id='confirm-button'>Confirm</button>`;"
    "    d.querySelector('button').onclick = async () => {"
    "      await fetch('/delete_chat?id=' + cid); d.remove();"
    "      document.querySelectorAll(`gem-nav-list-item[data-chat-id=\"${cid}\"]`).forEach(e => e.remove());"
    "    };"
    "    document.body.appendChild(d);"
    "  };"
    "  document.body.appendChild(m);"
    "};"
    "document.getElementById('cl').addEventListener('scroll', async () => {"
    "  if (moreLoaded) return; moreLoaded = true;"
    "  const r = await fetch('/more_history'); const h = await r.text();"
    "  document.getElementById('cl').insertAdjacentHTML('beforeend', h);"
    "});"
    "setInterval(async () => {"
    "  if (location.pathname !== '/app') return;"
    "  try {"
    "    const r = await fetch('/hub_links'); const h = await r.text();"
    "    if (h !== lastLinksHtml && !moreLoaded) { lastLinksHtml = h; document.getElementById('cl').innerHTML = h; }"
    "  } catch (_) {}"
    "}, 350);"
    "</script></chat-app></body></html>"
)

HTML_CHAT = (
    "<!DOCTYPE html><html><head><title>__TITLE__</title><link rel='icon' href='http://127.0.0.1:18080/orig.ico'></head><body>"
    "<chat-app>"
    "<a href='https://accounts.google.com/SignOutOptions'>Account</a>"
    "<bard-sidenav style='display:block;width:260px'><conversations-list>__LINKS__</conversations-list></bard-sidenav>"
    "<model-response id='mr'><button aria-label='Stop speaking'>TTS Stop</button>__CARD__</model-response>"
    + COMPOSER_WIDGET +
    "</chat-app>"
    "<script>"
    "function wireCard(btnId, cardId, chatName) {"
    "  const btn = document.getElementById(btnId); if (!btn) return;"
    "  btn.addEventListener('click', (e) => {"
    "    const needTrusted = btn.getAttribute('data-need-trusted') === '1';"
    "    if (needTrusted && !e.isTrusted) return;"
    "    fetch('/clicked?chat=' + chatName + '&trusted=' + (e.isTrusted ? '1' : '0'));"
    "    document.getElementById(cardId).remove();"
    "  });"
    "}"
    "wireCard('allow-btn', 'card', '__CHAT__');"
    "if ('__CHAT__' === 'chat_idle_3333') {"
    "  setInterval(async () => {"
    "    try {"
    "      const cmd = (await (await fetch('/poll_cmd')).text()).trim();"
    "      if (cmd === 'inject_dyn') {"
    "        window.__dlgClicked = false;"
    "        const ov = document.createElement('div'); ov.className = 'cdk-overlay-container';"
    "        ov.innerHTML = '<mat-dialog-container><p>Delete conversation?</p><button id=\"dlg-confirm\">Confirm</button></mat-dialog-container>';"
    "        document.body.appendChild(ov);"
    "        document.getElementById('dlg-confirm').addEventListener('click', () => { window.__dlgClicked = true; });"
    "        const wrap = document.createElement('remy-confirmation-card-v2'); wrap.id = 'dyn-card';"
    "        wrap.innerHTML = '<pre><code>devctl status</code></pre><gem-button class=\"secondary-button\"><button>Cancel</button></gem-button><gem-button class=\"primary-button\"><button id=\"dyn-allow\">Allow</button></gem-button>';"
    "        const ts = Date.now();"
    "        document.getElementById('mr').appendChild(wrap);"
    "        wireCard('dyn-allow', 'dyn-card', 'chat_dynamic_realtime');"
    "        fetch('/note_dyn?ts=' + ts);"
    "        setTimeout(() => { fetch('/note_dlg?clicked=' + (window.__dlgClicked ? '1' : '0')); ov.remove(); }, 320);"
    "      } else if (cmd === 'probe_core') {"
    "        const stealth = typeof window.__GeminiReflexCore === 'undefined';"
    "        (0, eval)(await (await fetch('/reflex_core.js')).text());"
    "        const core = window.__GeminiReflexCore;"
    "        const host = document.getElementById('mr');"
    "        const plain = document.createElement('remy-confirmation-card-v2'); plain.id = 'c-plain';"
    "        plain.innerHTML = 'Send email <gem-button class=\"primary-button\"><button>Allow</button></gem-button>';"
    "        const cmdC = document.createElement('remy-confirmation-card-v2'); cmdC.id = 'c-cmd';"
    "        cmdC.innerHTML = '<pre><code>ls</code></pre><gem-button class=\"primary-button\"><button>Allow</button></gem-button>';"
    "        host.appendChild(plain); host.appendChild(cmdC);"
    "        const cmdOnly = core.findConfirmCandidates({ onlyCommandCards: true, attrPrefix: 'probe' }).targets.map(x => x.card.id);"
    "        const allCnt = core.findConfirmCandidates({ onlyCommandCards: false, attrPrefix: 'probe' }).targets.length;"
    "        plain.remove(); cmdC.remove();"
    "        const cl = document.querySelector('conversations-list');"
    "        const st = document.createElement('thinking-dots-animation'); st.style.cssText = 'display:block;width:14px;height:14px'; cl.appendChild(st);"
    "        const sideFP = core.hasThinkingIndicator(); st.remove();"
    "        const tr = core.createPhaseTracker({ settleMs: 4000, responseQuietMs: 1000 });"
    "        const p0 = tr.tick(1000).phase;"
    "        const mt = document.createElement('thinking-dots-animation'); mt.style.cssText = 'display:block;width:14px;height:14px'; host.appendChild(mt);"
    "        const p1 = tr.tick(2000).phase; mt.remove(); tr.tick(3000); const p2 = tr.tick(4500).phase; const p3 = tr.tick(9000).phase;"
    "        await fetch('/report_probe', { method: 'POST', body: JSON.stringify({ ok: true, stealth, cmdOnly, allCnt, sideFP, phases: [p0, p1, p2, p3] }) });"
    "      } else if (cmd === 'inject_skipped') {"
    "        const wrap = document.createElement('remy-confirmation-card-v2'); wrap.id = 'skip-card';"
    "        wrap.innerHTML = 'Disabled confirm <gem-button class=\"primary-button\"><button disabled>Allow</button></gem-button>';"
    "        document.getElementById('mr').appendChild(wrap);"
    "      }"
    "    } catch (err) { try { await fetch('/report_probe', { method: 'POST', body: JSON.stringify({ ok: false, err: String(err && err.stack || err) }) }); } catch (_) {} }"
    "  }, 80);"
    "}"
    "</script></body></html>"
)

class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args): pass
    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        clen = int(self.headers.get("Content-Length") or "0")
        raw = self.rfile.read(clen) if clen else b"{}"
        if u.path == "/report_probe":
            STATE["probe_result"] = json.loads(raw.decode("utf-8"))
            self.send_response(200); self.end_headers(); self.wfile.write(b"ok"); return
        self.send_response(404); self.end_headers()

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(u.query)
        if u.path == "/clicked":
            c = qs["chat"][0]
            STATE["clicked"][c] = qs["trusted"][0]
            STATE["clicked_ts"][c] = int(time.time() * 1000)
            self.send_response(200); self.end_headers(); self.wfile.write(b"ok"); return
        if u.path == "/note_hub_mode":
            STATE["hub_mode"] = qs["m"][0]
            self.send_response(200); self.end_headers(); self.wfile.write(b"ok"); return
        if u.path == "/note_dyn":
            STATE["dyn_inj_ts"] = int(qs["ts"][0])
            self.send_response(200); self.end_headers(); self.wfile.write(b"ok"); return
        if u.path == "/note_dlg":
            STATE["dlg_clicked"] = qs["clicked"][0] == "1"
            self.send_response(200); self.end_headers(); self.wfile.write(b"ok"); return
        if u.path == "/trigger_cmd":
            STATE["pending_cmd"] = qs["cmd"][0]
            self.send_response(200); self.end_headers(); self.wfile.write(b"ok"); return
        if u.path == "/poll_cmd":
            cmd, STATE["pending_cmd"] = STATE["pending_cmd"], ""
            self.send_response(200); self.end_headers(); self.wfile.write(cmd.encode()); return
        if u.path == "/reflex_core.js":
            self.send_response(200); self.send_header("Content-Type", "application/javascript"); self.end_headers(); self.wfile.write(open("/opt/gauto-ext/reflex_core.js", "rb").read()); return
        if u.path == "/hub_links":
            self.send_response(200); self.end_headers(); self.wfile.write(render_links().encode()); return
        if u.path == "/more_history":
            self.send_response(200); self.end_headers(); self.wfile.write(render_more_history().encode()); return
        if u.path == "/delete_chat":
            cid = qs["id"][0]
            if cid not in STATE["deleted_history"]:
                STATE["deleted_history"].append(cid)
            self.send_response(200); self.end_headers(); self.wfile.write(b"ok"); return
        if u.path == "/add_fifth_chat":
            STATE["chats"].insert(0, {"id": "chat_fifth_5555", "icon": "flag"})
            self.send_response(200); self.end_headers(); self.wfile.write(b"ok"); return
        if u.path == "/add_bounce_chat":
            STATE["chats"].insert(0, {"id": "chat_bounced_9999", "icon": "flag"})
            self.send_response(200); self.end_headers(); self.wfile.write(b"ok"); return
        if u.path == "/add_unknown_icon_chat":
            STATE["chats"].insert(0, {"id": "chat_weird_7777", "icon": "mystery_bell"})
            self.send_response(200); self.end_headers(); self.wfile.write(b"ok"); return
        if u.path == "/state":
            self.send_response(200); self.end_headers(); self.wfile.write(json.dumps(STATE).encode()); return
        if u.path == "/app/chat_bounced_9999":
            self.send_response(302); self.send_header("Location", "/app"); self.end_headers(); return
        if u.path == "/app":
            collapsed = STATE["sidenav_collapsed"]
            STATE["sidenav_collapsed"] = False
            w = "72" if collapsed else "260"
            exp = "false" if collapsed else "true"
            cl_disp = "none" if collapsed else "block"
            init_links = "" if collapsed else render_links()
            body = (
                HTML_HUB.replace("__WIDTH__", w)
                .replace("__EXPANDED__", exp)
                .replace("__CL_DISP__", cl_disp)
                .replace("__LINKS__", init_links)
            )
            self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8"); self.end_headers()
            self.wfile.write(body.encode()); return
        if u.path.startswith("/app/"):
            chat = u.path.split("/app/", 1)[1]
            if chat.startswith("hist_"):
                body = (
                    f"<!DOCTYPE html><html><head><title>{chat} - Google Gemini</title></head><body><chat-app>"
                    "<a href='https://accounts.google.com/SignOutOptions'>Account</a>"
                    f"<user-query><div class='query-text'>Prompt for {chat}</div></user-query>"
                    "<model-response><model-thoughts>Thinking step-by-step</model-thoughts>"
                    "<div class='markdown'><p>Answer body</p><pre><code class='language-python'>print('ok')</code></pre></div>"
                    "</model-response></chat-app></body></html>"
                )
                self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8"); self.end_headers()
                self.wfile.write(body.encode()); return
            card = ""
            if chat in ("chat_dom_1111", "chat_trusted_2222", "chat_fifth_5555") and chat not in STATE["clicked"]:
                need_t = "1" if chat == "chat_trusted_2222" else "0"
                card = (
                    f"<remy-confirmation-card-v2 id='card'>Run command "
                    f"<gem-button class='secondary-button'><button>Cancel</button></gem-button>"
                    f"<gem-button class='primary-button'><button id='allow-btn' data-need-trusted='{need_t}'>Allow</button></gem-button>"
                    f"</remy-confirmation-card-v2>"
                )
            body = HTML_CHAT.replace("__TITLE__", chat).replace("__LINKS__", render_links()).replace("__CARD__", card).replace("__CHAT__", chat)
            self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8"); self.end_headers()
            self.wfile.write(body.encode()); return
        self.send_response(404); self.end_headers()

http.server.ThreadingHTTPServer(("127.0.0.1", 18080), Handler).serve_forever()
"""


def _container_http(cname: str, path: str) -> str:
    return subprocess.check_output(
        [
            "docker", "exec", cname, "python3", "-c",
            f"import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:18080{path}').read().decode())",
        ],
        text=True,
    ).strip()


def _verify_initial_clicks_and_status(state_dir: pathlib.Path, get_mock_state):
    deadline = time.time() + 22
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
    assert ms["clicked"].get("chat_trusted_2222") == "1", f"Expected chrome.debugger isTrusted=1 click on chat_trusted_2222, got {ms}"
    print("[PASS] 1/8 Unpacked MV3 extension loaded + Pinned Hub sidenav expand + DOM-Instant & chrome.debugger isTrusted click")

    idle_tab = None
    st = {}
    for _ in range(15):
        st = json.loads((state_dir / "status.json").read_text(encoding="utf-8"))
        assert st.get("engine") == "ext-v4", f"Expected engine=ext-v4, got {st}"
        idle_tab = next((t for t in st["tabs"] if "chat_idle_3333" in t["url"]), None)
        if idle_tab and idle_tab["state"] != "INIT":
            break
        time.sleep(0.4)
    assert idle_tab and idle_tab["state"] == "WATCHING", f"TTS Stop button falsely triggered thinking: idle_tab={idle_tab} st={st}"
    print("[PASS] 2/8 Pinned Hub status.json (engine=ext-v4) & TTS Stop anti-false-positive")


def _verify_reactive_and_core_probe(get_mock_state):
    _container_http(CONTAINER_NAME, "/trigger_cmd?cmd=inject_dyn")
    deadline = time.time() + 3.0
    while time.time() < deadline:
        ms_dyn = get_mock_state()
        if "chat_dynamic_realtime" in ms_dyn["clicked"] and "dlg_clicked" in ms_dyn:
            break
        time.sleep(0.1)
    ms_dyn = get_mock_state()
    assert "chat_dynamic_realtime" in ms_dyn["clicked"], f"Dynamic card not clicked: {ms_dyn}"
    e2e_latency_ms = ms_dyn["clicked_ts"]["chat_dynamic_realtime"] - ms_dyn["dyn_inj_ts"]
    assert e2e_latency_ms < 250, f"Expected <250ms reactive click, got {e2e_latency_ms}ms"
    assert not ms_dyn.get("dlg_clicked"), f"Non-confirmation dialog was falsely clicked: {ms_dyn}"
    print(f"[PASS] 3/8 Pure reactive background-tab click in {e2e_latency_ms}ms + non-confirmation dialog safety")

    _container_http(CONTAINER_NAME, "/trigger_cmd?cmd=probe_core")
    pr = None
    for _ in range(20):
        pr = get_mock_state().get("probe_result")
        if pr:
            break
        time.sleep(0.15)
    assert pr and pr.get("ok") and pr.get("stealth"), f"reflex_core probe or MV3 isolated-world stealth failed: {pr}"
    assert pr["cmdOnly"] == ["c-cmd"] and pr["allCnt"] == 2 and not pr["sideFP"], f"core locator mismatch: {pr}"
    assert pr["phases"] == ["IDLE", "RUNNING", "SETTLING", "COMPLETED"], f"phase tracker mismatch: {pr}"
    print("[PASS] 4/8 Single-source reflex_core (onlyCommandCards, sidebar thinking anti-FP, 4-phase tracker)")


def _verify_lru_and_bounce_cooldown(state_dir: pathlib.Path, get_mock_state):
    _container_http(CONTAINER_NAME, "/add_fifth_chat")
    deadline = time.time() + 14
    while time.time() < deadline:
        ms = get_mock_state()
        if "chat_fifth_5555" in ms["clicked"]:
            break
        time.sleep(0.4)
    assert "chat_fifth_5555" in ms["clicked"], f"LRU rotation failed to open & click 5th chat: {ms}"
    events_txt = (state_dir / "events.jsonl").read_text(encoding="utf-8")
    assert "tab_rotated" in events_txt, "Expected tab_rotated event when passive pool was full"
    print("[PASS] 6/8 Live SPA sidebar update + cold-first LRU passive tab rotation")

    _container_http(CONTAINER_NAME, "/add_bounce_chat")
    deadline = time.time() + 10
    while time.time() < deadline:
        if "tab_redirect_bounce_cooled" in (state_dir / "events.jsonl").read_text(encoding="utf-8"):
            break
        time.sleep(0.4)
    assert "tab_redirect_bounce_cooled" in (state_dir / "events.jsonl").read_text(encoding="utf-8")
    print("[PASS] 7/8 Redirect-bounce 120s cooldown prevents rotation storm")


def _verify_ttl_standby_and_wake(state_dir: pathlib.Path):
    (state_dir / "control.json").write_text(json.dumps({
        "mode": "guard", "ttl_sec": 2, "idle_sec": 120, "max_tabs": 4, "started_at": time.time(),
    }), encoding="utf-8")
    time.sleep(3.5)
    st = json.loads((state_dir / "status.json").read_text(encoding="utf-8"))
    assert st["mode"] == "standby" and st["running"] is True and st["stop_reason"] == "ttl_expired", f"Expected standby ttl_expired, got {st}"

    w_code, w_doc = _unix_rpc(state_dir / "supervisor.sock", "POST", "/v1/wake", {})
    assert w_code == 200 and w_doc["mode"] == "guard" and w_doc["woke"] is True
    print("[PASS] 8/8 TTL standby transition (running=True) + /v1/wake instant recovery")


def run_selftest():
    tmp_dir = pathlib.Path(tempfile.mkdtemp(prefix="gauto-v4-selftest-"))
    try:
        subprocess.run(["docker", "build", "-q", "-t", IMAGE_TAG, str(REPO_DIR)], check=True)
        subprocess.run(["docker", "rm", "-f", CONTAINER_NAME], capture_output=True)

        (tmp_dir / "mock_gemini.py").write_text(MOCK_SERVER_SRC, encoding="utf-8")
        state_dir = tmp_dir / "state"
        state_dir.mkdir(parents=True, exist_ok=True)
        (state_dir / "control.json").write_text(json.dumps({
            "mode": "guard", "ttl_sec": 120, "idle_sec": 120, "max_tabs": 4, "started_at": time.time(),
        }), encoding="utf-8")

        subprocess.run([
            "docker", "run", "-d",
            "--name", CONTAINER_NAME,
            "--cap-add=SYS_ADMIN",
            "--shm-size=2g",
            "-e", "HOME=/data/home",
            "-e", "GAUTO_APP_ORIGIN=http://127.0.0.1:18080",
            "-e", "GAUTO_START_URL=http://127.0.0.1:18080/app",
            "-e", "GAUTO_TAB_STAGGER_SEC=0.5",
            "-v", f"{tmp_dir}:/data",
            "-v", f"{REPO_DIR / 'app'}:/opt/gauto:ro",
            "-v", f"{REPO_DIR / 'extension'}:/opt/gauto-ext:ro",
            "--entrypoint", "/bin/bash",
            IMAGE_TAG,
            "-c", "python3 /data/mock_gemini.py & exec /opt/gauto/entrypoint.sh",
        ], check=True, capture_output=True)

        def get_mock_state() -> dict:
            return json.loads(_container_http(CONTAINER_NAME, "/state"))

        _verify_initial_clicks_and_status(state_dir, get_mock_state)
        _verify_reactive_and_core_probe(get_mock_state)
        _verify_task_mode_lease_rpc(state_dir, get_mock_state)
        _verify_history_e2e(state_dir, get_mock_state)
        _verify_lru_and_bounce_cooldown(state_dir, get_mock_state)
        _verify_ttl_standby_and_wake(state_dir)
        _verify_diagnostics_e2e(state_dir)
        print("ALL_SELFTESTS_PASSED")
    except Exception:
        print("=== DOCKER LOGS ===", subprocess.run(["docker", "logs", CONTAINER_NAME], capture_output=True, text=True).stdout, subprocess.run(["docker", "logs", CONTAINER_NAME], capture_output=True, text=True).stderr)
        raise
    finally:
        subprocess.run(["docker", "rm", "-f", CONTAINER_NAME], capture_output=True)
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _verify_diagnostics_e2e(state_dir: pathlib.Path):
    import sys
    sys.path.insert(0, str(REPO_DIR / "app"))
    import diag_store
    _container_http(CONTAINER_NAME, "/add_unknown_icon_chat")
    _container_http(CONTAINER_NAME, "/trigger_cmd?cmd=inject_skipped")
    diag_file = state_dir / "diagnostics.jsonl"
    deadline = time.time() + 10.0
    rows = []
    while time.time() < deadline:
        if diag_file.exists():
            rows = [json.loads(ln) for ln in diag_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
            kinds = {r.get("kind") for r in rows}
            if {"bridge_ws_connected", "sidebar_signal_changed", "sidebar_unknown_icon", "card_skipped"}.issubset(kinds):
                break
        time.sleep(0.3)
    kinds = {r.get("kind") for r in rows}
    assert "bridge_ws_connected" in kinds, f"Missing bridge_ws_connected in {kinds}"
    assert "sidebar_signal_changed" in kinds, f"Missing sidebar_signal_changed in {kinds}"
    assert "sidebar_unknown_icon" in kinds, f"Missing sidebar_unknown_icon in {kinds}"
    assert "card_skipped" in kinds, f"Missing card_skipped in {kinds}"
    ev_txt = (state_dir / "events.jsonl").read_text(encoding="utf-8")
    assert "card_skipped" not in ev_txt and "sidebar_unknown_icon" not in ev_txt, "Diagnostic leaked into events.jsonl"
    filtered = diag_store.query_logs(state_dir, diag_store.LogQuery(chat="chat_idle_3333", errors_only=True, limit=20))
    assert any(r.get("kind") == "card_skipped" and r.get("reason") == "button_disabled" for r in filtered), f"Missing card_skipped in query_logs: {filtered}"
    print("[PASS] 9/9 Miss diagnostics E2E (sidebar signal/unknown icon, card_skipped, isolated diagnostics.jsonl & query_logs)")


class ContainerExtensionE2ETests(unittest.TestCase):
    def test_container_unpacked_extension_v4_e2e(self):
        run_selftest()


if __name__ == "__main__":
    run_selftest()
