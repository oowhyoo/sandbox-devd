# 02: Incremental Dual-Format Export Vertical Slice (`ghistory export`)

**What to build:** Deliver end-to-end incremental conversation export: `POST /v1/history/export` in `app/bridge.py`, isolated-world conversation DOM extractor in `extension/bg_history.js` + `extension/content_history.js` (extracting `user-query`, `model-response` Markdown with code blocks, separate `model-thoughts` field, and `attachments` metadata), and host `./ghistory export [--ids ... | --ids-file ... | --all] [--force] [--include-thoughts-md] [--delay-range ...] [--json]` writing `chats/<chat_id>.{json,md}` with per-item `index.json` updates, jittered rate limiting, and circuit breaker.

**Blocked by:** 01: History List Vertical Slice

**Status:** ready-for-agent

## Acceptance Criteria

- [ ] `POST /v1/history/export` navigates the **History Worker Tab** to `/app/<chat_id>`, waits for rendered turns, and returns structured `turns` preserving Markdown/code blocks, optional `thoughts`, and `attachments` metadata without any `MAIN`-world injection.
- [ ] `./ghistory export` skips already-exported `chat_id` records by default and re-exports them when `--force` is passed.
- [ ] Each exported record writes `chats/<chat_id>.json` and `chats/<chat_id>.md` (with YAML frontmatter `chat_id`, `title`, `url`, `exported_at`, optional `<details>` thoughts when `--include-thoughts-md` is set) and atomically updates `index.json` immediately so partial runs are resumable.
- [ ] Encountering `auth_required`, `captcha_challenge`, or `3` consecutive per-item failures immediately halts the remaining batch, retains completed files, and emits `aborted_reason` + `remaining_ids` with non-zero exit code.
- [ ] Host contract tests verify incremental skip, `--force`, dual-format output content (code blocks, thoughts, attachment metadata), and 3-failure / auth circuit breaker resumability.
