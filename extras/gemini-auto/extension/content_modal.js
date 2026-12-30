(() => {
  'use strict';

  const MODAL_DIALOG_SEL = 'mat-dialog-container, [role="dialog"], [role="alertdialog"]';
  const MODAL_DISALLOW_SEL = 'input, textarea, select, [contenteditable="true"], remy-confirmation-card-v2';
  const MODAL_ACTION_BTN_SEL = 'button, [role="button"]';
  const MODAL_DISMISS_COOLDOWN_MS = 10000;
  let lastModalDismissTs = 0;

  function dismissBenignInfoModal(opts = {}) {
    const core = window.__GeminiReflexCore;
    if (!core) return { dismissed: false, reason: 'no_core' };
    const href = String(location.href || '');
    if (/accounts\.google\.com|\/sorry\b|recaptcha/i.test(href)) return { dismissed: false, reason: 'unsafe_url' };
    const normPath = String(location.pathname || '').replace(/\/+$/, '');
    if (!/^\/app(\/[a-zA-Z0-9_-]{4,})?$/.test(normPath)) return { dismissed: false, reason: 'not_app_route' };
    const cooldownMs = Number(opts.cooldownMs ?? MODAL_DISMISS_COOLDOWN_MS);
    const now = Date.now();
    if (lastModalDismissTs > 0 && (now - lastModalDismissTs) < cooldownMs) return { dismissed: false, reason: 'cooldown' };
    const dialogs = document.querySelectorAll(MODAL_DIALOG_SEL);
    for (let i = 0; i < dialogs.length; i++) {
      const dlg = dialogs[i];
      if (!core.isShown(dlg) || dlg.querySelector(MODAL_DISALLOW_SEL)) continue;
      let visibleCount = 0;
      const btns = [];
      const rawBtns = dlg.querySelectorAll(MODAL_ACTION_BTN_SEL);
      for (let j = 0; j < rawBtns.length; j++) {
        if (!core.isShown(rawBtns[j])) continue;
        visibleCount += 1;
        if (core.isButtonEnabled(rawBtns[j])) btns.push(rawBtns[j]);
      }
      if (visibleCount !== 1 || btns.length !== 1) continue;
      lastModalDismissTs = now;
      core.dispatchSyntheticClick(btns[0]);
      return { dismissed: true, label: core.extractText(btns[0], 40), snippet: core.extractText(dlg, 120) };
    }
    return { dismissed: false, reason: 'no_match' };
  }

  function maybeDismiss(enabled, a2, a3) {
    if (!enabled) return;
    const sendDiag = typeof a2 === 'function' ? a2 : a3;
    const signInLink = document.querySelector('a[href*="accounts.google.com/ServiceLogin"]');
    const hasAuthedUi = Boolean(document.querySelector('a[href*="SignOutOptions"], conversations-list a[href*="/app/"]'));
    if (signInLink && !hasAuthedUi) return;
    const res = dismissBenignInfoModal({ cooldownMs: MODAL_DISMISS_COOLDOWN_MS });
    if (res?.dismissed && typeof sendDiag === 'function') {
      sendDiag('modal_dismissed', 'info', {
        url: location.href, title: document.title, button: res.label || '', snippet: (res.snippet || '').slice(0, 120)
      }, 'modal:' + location.pathname, MODAL_DISMISS_COOLDOWN_MS);
    }
  }

  if (window.__GeminiReflexCore) window.__GeminiReflexCore.dismissBenignInfoModal = dismissBenignInfoModal;
  window.__GeminiModalGuard = { dismissBenignInfoModal, maybeDismiss };
})();
