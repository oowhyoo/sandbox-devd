(() => {
  'use strict';
  if (window.top !== window) return;

  const core = window.__GeminiReflexCore;
  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
  const CHAT_PATH_RE = /^(?:\/u\/\d+)?\/app\/([a-zA-Z0-9_-]{4,})$/;
  const EXCLUDE_LINK_SEL = 'conversation-action-menu, top-bar-actions, message-actions, model-response, user-query';
  const PIN_ICON_NAMES = new Set(['keep', 'push_pin', 'pin']);

  function silenceGuardInHistoryTab() {
    if (window.__GAA_INSTANCE__ && typeof window.__GAA_INSTANCE__.destroy === 'function') {
      try { window.__GAA_INSTANCE__.destroy(); } catch (_) {}
      window.__GAA_INSTANCE__ = null;
    }
  }

  function checkPageHealth() {
    const curHref = location.href || '';
    if (/\/sorry\b|recaptcha/i.test(curHref)) {
      return { ok: false, httpStatus: 429, code: 'ERR_CAPTCHA_CHALLENGE', message: 'captcha challenge active' };
    }
    const signInLink = document.querySelector('a[href*="accounts.google.com/ServiceLogin"]');
    const hasAuthedUi = Boolean(document.querySelector('a[href*="SignOutOptions"], conversations-list a[href*="/app/"]'));
    if (signInLink && !hasAuthedUi) {
      return { ok: false, httpStatus: 401, code: 'ERR_AUTH_REQUIRED', message: 'Google session signed out' };
    }
    return { ok: true };
  }

  async function ensureSidenavOpen() {
    if (core && core.isSidenavOpen()) return;
    if (core) core.dispatchHoverReveal(core.findSidenavAnchor());
    const btn = core ? core.findSidenavMenuBtn() : document.querySelector('button[data-test-id="side-nav-menu-button"]');
    if (btn) {
      try { btn.click(); } catch (_) {}
      await sleep(260);
    }
    if (core && !core.isSidenavOpen() && chrome.runtime?.sendMessage) {
      await chrome.runtime.sendMessage({ type: 'GAUTO_TRUSTED_EXPAND_SIDENAV' }).catch(() => {});
      await sleep(240);
    }
  }

  function findSidebarScroller() {
    const list = document.querySelector('conversations-list');
    let cur = list;
    while (cur && cur !== document.body && cur !== document.documentElement) {
      const st = getComputedStyle(cur);
      const oy = st.overflowY || '';
      if ((oy === 'auto' || oy === 'scroll' || oy === 'overlay') && cur.scrollHeight > cur.clientHeight + 4) {
        return cur;
      }
      cur = cur.parentElement;
    }
    return (
      list ||
      document.querySelector('side-navigation-content') ||
      document.querySelector('mat-sidenav') ||
      document.querySelector('bard-sidenav') ||
      document.scrollingElement
    );
  }

  function isRowPinned(row) {
    if (!row) return false;
    if (row.getAttribute('data-pinned') === 'true' || row.closest('[data-test-id*="pinned"], [data-pinned="true"]')) return true;
    if (row.querySelector('[data-test-id*="pin"], [data-pinned="true"]')) return true;
    const icons = row.querySelectorAll('mat-icon');
    for (const ic of icons) {
      const name = (ic.getAttribute('fonticon') || ic.getAttribute('data-mat-icon-name') || ic.textContent || '').trim().toLowerCase();
      if (PIN_ICON_NAMES.has(name)) return true;
    }
    return false;
  }

  function collectSidebarEntries() {
    const items = [];
    const seen = new Set();
    const anchors = document.querySelectorAll('conversations-list a[href*="/app/"], bard-sidenav a[href*="/app/"], a[href*="/app/"]');
    for (const a of anchors) {
      if (a.closest(EXCLUDE_LINK_SEL)) continue;
      let u = null;
      try { u = new URL(a.href, location.origin); } catch (_) { continue; }
      if (u.origin !== location.origin) continue;
      const m = CHAT_PATH_RE.exec(u.pathname);
      if (!m) continue;
      const chatId = m[1];
      if (seen.has(chatId)) continue;
      seen.add(chatId);
      const row = a.closest('gem-nav-list-item, .conversation-items-container, li') || a.parentElement;
      const title = (a.textContent || '').replace(/\s+/g, ' ').trim();
      items.push({
        chat_id: chatId,
        url: u.origin + u.pathname,
        title: title || chatId,
        pinned: isRowPinned(row),
        sidebar_index: items.length
      });
    }
    return items;
  }

  async function listSidebarChats(opts = {}) {
    const health = checkPageHealth();
    if (!health.ok) return health;
    await ensureSidenavOpen();
    const maxItems = Math.max(0, Number(opts.max_items) || 0);
    const scrollDelayMs = Math.max(120, Math.min(5000, Number(opts.scroll_delay_ms) || 650));
    const idleRounds = Math.max(1, Math.min(10, Number(opts.idle_rounds) || 3));
    const deadline = Date.now() + Math.max(5000, Number(opts.timeout_ms) || 75000);

    let items = collectSidebarEntries();
    let stable = 0;
    let complete = true;

    while (Date.now() < deadline) {
      if (maxItems > 0 && items.length >= maxItems) {
        items = items.slice(0, maxItems);
        complete = false;
        break;
      }
      const scroller = findSidebarScroller();
      if (!scroller) break;
      const prevLen = items.length;
      const prevHeight = scroller.scrollHeight;
      scroller.scrollTop = scroller.scrollHeight;
      scroller.dispatchEvent(new Event('scroll', { bubbles: true }));
      await sleep(scrollDelayMs);
      items = collectSidebarEntries();
      if (items.length === prevLen && scroller.scrollHeight === prevHeight) {
        stable += 1;
        if (stable >= idleRounds) break;
      } else {
        stable = 0;
      }
    }
    if (Date.now() >= deadline) complete = false;
    return { ok: true, items, complete, total: items.length };
  }

  function extractCodeBlock(pre) {
    const code = pre.querySelector('code') || pre;
    const cls = `${pre.className || ''} ${code.className || ''}`;
    const langMatch = cls.match(/language-([a-zA-Z0-9_+#.-]+)/);
    const lang = langMatch ? langMatch[1] : '';
    const text = (code.textContent || '').replace(/\r/g, '').replace(/\n$/, '');
    const runs = text.match(/`{3,}/g) || [];
    const maxTicks = runs.reduce((m, s) => Math.max(m, s.length), 2);
    const fence = '`'.repeat(Math.max(3, maxTicks + 1));
    return `\n${fence}${lang}\n${text}\n${fence}\n\n`;
  }

  function tableToMarkdown(table) {
    const rows = Array.from(table.querySelectorAll('tr'));
    if (!rows.length) return '';
    const matrix = rows.map((tr) =>
      Array.from(tr.children)
        .filter((c) => c.tagName && /^(th|td)$/i.test(c.tagName))
        .map((c) => domToMarkdown(c).replace(/\s*\n+\s*/g, ' ').replace(/\|/g, '\\|').trim())
    ).filter((r) => r.length > 0);
    if (!matrix.length) return '';
    const cols = matrix.reduce((m, r) => Math.max(m, r.length), 0);
    const pad = (r) => Array.from({ length: cols }, (_, i) => r[i] || '');
    const head = `| ${pad(matrix[0]).join(' | ')} |`;
    const sep = `| ${Array.from({ length: cols }, () => '---').join(' | ')} |`;
    const body = matrix.slice(1).map((r) => `| ${pad(r).join(' | ')} |`);
    return `\n${[head, sep, ...body].join('\n')}\n\n`;
  }

  function domToMarkdown(node) {
    if (!node) return '';
    if (node.nodeType === Node.TEXT_NODE) return node.nodeValue || '';
    if (node.nodeType !== Node.ELEMENT_NODE) return '';
    const tag = node.tagName.toLowerCase();
    if (['script', 'style', 'button', 'mat-icon', 'message-actions', 'remy-confirmation-card-v2', 'model-thoughts', 'thinking-dots-animation'].includes(tag)) {
      return '';
    }
    if (node.classList && (
      node.classList.contains('thoughts-container') ||
      node.classList.contains('thinking-dots-animation') ||
      node.classList.contains('cdk-visually-hidden') ||
      node.classList.contains('sr-only') ||
      node.classList.contains('visually-hidden')
    )) {
      return '';
    }
    if (node.classList && (node.classList.contains('katex-display') || node.classList.contains('katex'))) {
      const ann = node.querySelector('annotation[encoding="application/x-tex"]');
      if (ann) {
        const tex = (ann.textContent || '').trim();
        if (tex) return node.classList.contains('katex-display') ? `\n$$\n${tex}\n$$\n\n` : `$${tex}$`;
      }
    }
    if (node.classList && node.classList.contains('katex-mathml')) {
      return '';
    }
    if (tag === 'pre') return extractCodeBlock(node);
    if (tag === 'code-block') {
      const pre = node.querySelector('pre');
      if (pre) return extractCodeBlock(pre);
    }
    if (tag === 'table') return tableToMarkdown(node);
    if (tag === 'br') return '\n';
    const inner = Array.from(node.childNodes).map(domToMarkdown).join('');
    if (tag === 'code') return inner.includes('\n') ? `\n\`\`\`\n${inner}\n\`\`\`\n` : `\`${inner}\``;
    if (/^h[1-6]$/.test(tag)) return `\n${'#'.repeat(Number(tag[1]))} ${inner.trim()}\n\n`;
    if (tag === 'p') return `${inner.trim()}\n\n`;
    if (tag === 'li') {
      const pTag = node.parentElement ? node.parentElement.tagName.toLowerCase() : '';
      let bullet = '-';
      if (pTag === 'ol') {
        const sibs = Array.from(node.parentElement.children).filter((c) => c.tagName && c.tagName.toLowerCase() === 'li');
        const idx = sibs.indexOf(node);
        bullet = `${idx >= 0 ? idx + 1 : 1}.`;
      }
      return `${bullet} ${inner.trim().replace(/\n+/g, '\n  ')}\n`;
    }
    if (tag === 'ul' || tag === 'ol') return `\n${inner}\n`;
    if (tag === 'a') {
      const href = node.getAttribute('href') || '';
      const txt = inner.trim() || href;
      return href ? `[${txt}](${href})` : txt;
    }
    if (tag === 'blockquote') {
      return '\n' + inner.trim().split('\n').map((l) => `> ${l}`).join('\n') + '\n\n';
    }
    if (tag === 'div' || tag === 'section' || tag === 'article' || tag === 'tr') return `${inner}\n`;
    return inner;
  }

  function normalizeMarkdown(raw) {
    return String(raw || '').replace(/\r/g, '').replace(/[ \t]+\n/g, '\n').replace(/\n{3,}/g, '\n\n').trim();
  }

  function collectAttachments(container) {
    const out = [];
    const seen = new Set();
    container.querySelectorAll('img[src], a[download], [data-test-id*="attachment"], [data-test-id*="file"]').forEach((el) => {
      const tag = el.tagName.toLowerCase();
      const url = el.getAttribute('src') || el.getAttribute('href') || '';
      const label = (el.getAttribute('alt') || el.getAttribute('download') || el.getAttribute('aria-label') || el.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 120);
      const kind = tag === 'img' ? 'image' : 'file';
      const key = `${kind}|${url}|${label}`;
      if (!url && !label) return;
      if (seen.has(key)) return;
      seen.add(key);
      out.push({ kind, label, url });
    });
    return out;
  }

  function findChatScroller() {
    const firstTurn = document.querySelector('user-query, model-response');
    let cur = firstTurn ? firstTurn.parentElement : null;
    while (cur && cur !== document.body && cur !== document.documentElement) {
      const st = getComputedStyle(cur);
      const oy = st.overflowY || '';
      if ((oy === 'auto' || oy === 'scroll' || oy === 'overlay') && cur.scrollHeight > cur.clientHeight + 4) {
        return cur;
      }
      cur = cur.parentElement;
    }
    return (
      document.querySelector('infinite-scroller') ||
      document.querySelector('[data-test-id="chat-history-container"]') ||
      document.querySelector('chat-window-content') ||
      document.scrollingElement
    );
  }

  async function loadAllEarlierTurns(opts = {}) {
    const stepWaitMs = Math.max(300, Math.min(6000, Number(opts.scroll_delay_ms) || 2200));
    const idleRounds = Math.max(1, Math.min(8, Number(opts.idle_rounds) || 2));
    const maxScrollMs = Math.max(5000, Math.min(1200000, Number(opts.scroll_timeout_ms) || 360000));
    const deadline = Date.now() + maxScrollMs;
    let stable = 0;
    let rounds = 0;
    let reachedTop = false;
    let scroller = findChatScroller();

    while (Date.now() < deadline) {
      if (!scroller || !scroller.isConnected) scroller = findChatScroller();
      if (!scroller) {
        reachedTop = true;
        break;
      }
      if (scroller.scrollTop === 0 && scroller.scrollHeight <= scroller.clientHeight + 4) {
        reachedTop = true;
        break;
      }
      const prevCount = document.querySelectorAll('user-query, model-response').length;
      scroller.scrollTop = 0;
      scroller.dispatchEvent(new Event('scroll', { bubbles: true }));
      scroller.dispatchEvent(new WheelEvent('wheel', { deltaY: -600, bubbles: true }));
      rounds += 1;
      let grew = false;
      const stepDeadline = Math.min(deadline, Date.now() + stepWaitMs);
      while (Date.now() < stepDeadline) {
        await sleep(140);
        if (document.querySelectorAll('user-query, model-response').length > prevCount) {
          await sleep(80);
          grew = true;
          break;
        }
      }
      if (grew) {
        stable = 0;
      } else {
        stable += 1;
        if (stable >= idleRounds) {
          reachedTop = true;
          break;
        }
      }
    }
    return { rounds, complete: reachedTop };
  }

  async function extractChatTranscript(opts = {}) {
    const health = checkPageHealth();
    if (!health.ok) return health;
    const timeoutMs = Math.max(1500, Math.min(30000, Number(opts.timeout_ms) || 12000));
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
      if (document.querySelector('user-query, model-response')) break;
      await sleep(180);
    }
    const postHealth = checkPageHealth();
    if (!postHealth.ok) return postHealth;
    const scrollMeta = await loadAllEarlierTurns(opts);

    const m = CHAT_PATH_RE.exec(location.pathname || '');
    const chatId = String(opts.chat_id || (m ? m[1] : '')).trim();
    const nodes = Array.from(document.querySelectorAll('user-query, model-response'));
    const turns = [];
    nodes.forEach((el, idx) => {
      const isUser = el.tagName.toLowerCase() === 'user-query';
      const attachments = collectAttachments(el);
      if (isUser) {
        const body = el.querySelector('.query-text, .user-query-container, [data-test-id*="query"]') || el;
        turns.push({
          turn_index: idx,
          role: 'user',
          markdown: normalizeMarkdown(domToMarkdown(body)),
          thoughts: '',
          attachments
        });
      } else {
        const thoughtEl = el.querySelector('model-thoughts, .thoughts-container');
        const thoughts = thoughtEl ? normalizeMarkdown(thoughtEl.innerText || thoughtEl.textContent || '') : '';
        const body = el.querySelector('.markdown, message-content, .model-response-text') || el;
        turns.push({
          turn_index: idx,
          role: 'model',
          markdown: normalizeMarkdown(domToMarkdown(body)),
          thoughts,
          attachments
        });
      }
    });
    const cleanTitle = (document.title || '').replace(/\s*-\s*Google Gemini\s*$/i, '').trim() || chatId;
    return {
      ok: true,
      chat: {
        chat_id: chatId,
        url: location.origin + location.pathname,
        title: cleanTitle,
        captured_at: new Date().toISOString(),
        complete: scrollMeta.complete,
        scroll_rounds: scrollMeta.rounds,
        turns
      }
    };
  }

  async function locateSidebarAnchor(chatId, scrollDelayMs, maxScrollRounds) {
    const sel = `a[href="/app/${chatId}"], a[href$="/app/${chatId}"]`;
    const find = () => Array.from(document.querySelectorAll(sel)).find((a) => !a.closest(EXCLUDE_LINK_SEL));
    let anchor = find();
    if (anchor) return anchor;
    const scroller = findSidebarScroller();
    if (!scroller) return null;
    for (let i = 0; i < maxScrollRounds; i += 1) {
      const prevH = scroller.scrollHeight;
      scroller.scrollTop = scroller.scrollHeight;
      scroller.dispatchEvent(new Event('scroll', { bubbles: true }));
      await sleep(scrollDelayMs);
      anchor = find();
      if (anchor) return anchor;
      if (scroller.scrollHeight === prevH && i >= 2) break;
    }
    return null;
  }

  async function deleteSidebarChat(opts = {}) {
    const health = checkPageHealth();
    if (!health.ok) return health;
    const chatId = String(opts.chat_id || '').trim();
    if (!chatId) return { ok: false, httpStatus: 400, code: 'ERR_INVALID_INPUT', message: 'missing chat_id' };
    await ensureSidenavOpen();
    const scrollDelayMs = Math.max(120, Math.min(3000, Number(opts.scroll_delay_ms) || 400));
    const anchor = await locateSidebarAnchor(chatId, scrollDelayMs, 25);
    if (!anchor) return { ok: false, httpStatus: 404, code: 'ERR_CHAT_NOT_FOUND', message: `chat not found in sidebar: ${chatId}` };

    const row = anchor.closest('gem-nav-list-item, .conversation-items-container, li') || anchor.parentElement;
    if (!opts.allow_pinned && isRowPinned(row)) {
      return { ok: false, httpStatus: 409, code: 'ERR_PROTECTED_CHAT', message: `chat is pinned: ${chatId}` };
    }
    const menuBtn = row ? (row.querySelector('button[data-test-id*="actions"], button[aria-haspopup="menu"], button') || null) : null;
    if (!menuBtn) return { ok: false, httpStatus: 502, code: 'ERR_DELETE_MENU_MISSING', message: 'sidebar row menu button not found' };
    menuBtn.click();
    await sleep(220);

    const delBtn = document.querySelector('button[data-test-id="delete-button"], [data-test-id="delete-button"]');
    if (!delBtn) return { ok: false, httpStatus: 502, code: 'ERR_DELETE_BUTTON_MISSING', message: 'delete menu item not found' };
    delBtn.click();
    await sleep(260);

    const dlg = document.querySelector('mat-dialog-container, [role="dialog"]');
    if (!dlg) return { ok: false, httpStatus: 502, code: 'ERR_CONFIRM_DIALOG_MISSING', message: 'delete confirm dialog not found' };
    let confirmBtn = dlg.querySelector('button[data-test-id="confirm-button"], gem-button.primary-button button, button[color="warn"]');
    if (!confirmBtn) {
      const btns = Array.from(dlg.querySelectorAll('button:not([disabled])'));
      confirmBtn = btns[btns.length - 1] || null;
    }
    if (!confirmBtn || confirmBtn.disabled) {
      return { ok: false, httpStatus: 502, code: 'ERR_CONFIRM_BUTTON_MISSING', message: 'delete confirm button unavailable' };
    }
    confirmBtn.click();

    const sel = `a[href="/app/${chatId}"], a[href$="/app/${chatId}"]`;
    const deadline = Date.now() + 4500;
    while (Date.now() < deadline) {
      const still = Array.from(document.querySelectorAll(sel)).find((a) => !a.closest(EXCLUDE_LINK_SEL));
      if (!still) return { ok: true, chat_id: chatId, deleted: true };
      await sleep(160);
    }
    return { ok: false, httpStatus: 502, code: 'ERR_DELETE_UNVERIFIED', message: `chat still present after delete: ${chatId}` };
  }

  chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
    if (msg?.type === 'GAUTO_LOCATE_SIDENAV_TARGET' && core) {
      sendResponse(core.locateSidenavTarget(msg.phase || 'hover'));
      return false;
    }
    const handlers = {
      HISTORY_LIST: () => listSidebarChats(msg.opts || {}),
      HISTORY_EXPORT: () => extractChatTranscript(msg.opts || {}),
      HISTORY_DELETE: () => deleteSidebarChat(msg.opts || {})
    };
    const fn = handlers[msg?.type];
    if (!fn) return false;
    silenceGuardInHistoryTab();
    fn().then(sendResponse).catch((err) => {
      sendResponse({ ok: false, httpStatus: 502, code: 'ERR_HISTORY_CONTENT_FAILED', message: String(err?.message || err) });
    });
    return true;
  });

  window.__gautoHistoryCtl = { listSidebarChats, extractChatTranscript, deleteSidebarChat };
})();
