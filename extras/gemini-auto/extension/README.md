# Gemini Auto-Approve (Chrome Extension v1.1.0)

Manifest V3 Chrome extension for automatically confirming tool/command approval cards across all foreground and background `https://gemini.google.com/*` tabs on desktop Chrome.

## Key Improvements in v1.1.0

1. **Background-tab `.pending` reveal**: Injects a scoped CSS rule (`response-element.pending:has(remy-confirmation-card-v2)`) while enabled so cards arriving in background tabs are never stuck at `0x0`, without disabling normal desktop animations or carets.
2. **Zero layout-thrashing structural locator**: Scopes `MutationObserver` strictly to confirmation-card subtrees (zero work during normal markdown streaming), replaces `innerText` with `textContent`, and checks `<gem-button>` host disabled state.
3. **Loop fuse & retry cap**: Enforces a 6-clicks/minute fuse (auto-recovers after 60s) and caps CDP `chrome.debugger` trusted-click fallback to 2 attempts per button (`data-gaa-exhausted="1"`).
4. **Verified CDP clicks & serialized logs**: Verifies button dismissal 250ms after `Input.dispatchMouseEvent` before logging success, and serializes `chrome.storage.local` writes to prevent multi-tab counter races.

## Install (Load Unpacked)

1. Extract or use `extras/gemini-auto/extension/` directly (for example `C:\Tools\gemini-auto-approve`).
2. Open `chrome://extensions/` and enable **Developer mode**.
3. Click **Load unpacked** and select the folder.
4. Optional: if you use a third-party tab suspender extension, whitelist `gemini.google.com`.
