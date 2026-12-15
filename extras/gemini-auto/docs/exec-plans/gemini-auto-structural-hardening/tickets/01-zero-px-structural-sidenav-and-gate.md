# 01: Zero-px structural sidenav auto-heal, CDP hover fallback, and harnesscheck mechanical gate

**What to build:** Replace hardcoded pixel-width sidenav heuristics (`width < 60` / `width < 160`) in `content_main.js` and `content_history.js` with pure structural DOM/ARIA collapsed detection (`<conversations-list>` presence & non-zero layout box + `aria-expanded`), add a zero-coordinate dynamic-rect CDP hover-and-click fallback (`GAUTO_TRUSTED_EXPAND_SIDENAV`) for hover-gated mini-rails on cold boot, align `tests/selftest.py`'s collapsed Hub fixture with semantic DOM visibility, and enforce a mechanical ban on pixel-dimension state thresholds in `ops/harnesscheck.py`.

**Blocked by:** None (can start immediately)

**Status:** ready-for-agent

## Acceptance Criteria

- [ ] `ops/harnesscheck.py` deterministically fails if any `extension/*.js` file compares `.width`, `.height`, `.left`, `.top`, `.right`, `.bottom`, `.clientWidth`, or `.offsetWidth` against a nonzero numeric literal threshold, while allowing zero-box checks (`=== 0`, `<= 0`, `> 0`) and midpoint math.
- [ ] `content_main.js` and `content_history.js` detect collapsed sidebars strictly via `<conversations-list>` visibility/non-zero box and `aria-expanded="false"`, never toggling an already-open sidebar closed (even on an account with zero conversations when `<conversations-list>` is rendered and visible).
- [ ] When a collapsed mini-rail only mounts or enables `button[data-test-id="side-nav-menu-button"]` upon real pointer hover in server mode, `GAUTO_TRUSTED_EXPAND_SIDENAV` hovers the structural header anchor's dynamic bounding rect center via CDP and clicks the revealed toggle button.
- [ ] `tests/notifier_harness.js` (including hover-gated & structural open/closed cases) and `tests/selftest.py` pass without hardcoded pixel-threshold heuristics.
