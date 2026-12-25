# Available Gemini Web Models (Task Mode)

Last verified: `2026-12-25` on Account Sandbox `pro` (Gemini Web Task mode).

| Model | UI Description | `data-mode-id` | CLI `-m` / `--model` | Status |
| :--- | :--- | :--- | :--- | :--- |
| **Helium** | Everyday help | `56fdd199312815e2` | `helium` | Active on `pro` |
| **Neon** | Deeper analysis | `e6fa609c3fa255c0` | `neon` (default) | Active on `pro` |
| **Carbon** | Deepest reasoning (when available) | `95a4c0abcba24364` | `carbon` | Account-dependent (not present on `pro` as of 2026-12-25) |

## Maintenance Notes

- Source of truth in runtime: `MODEL_MODE_IDS` in `extension/bg_lease.js`.
- Previous `Neon` ID `797f3d0293f288ad` was replaced by `e6fa609c3fa255c0` on `pro`.
- If a model selection fails with `ERR_MODE_SELECT_FAILED`, the error message reports the live `data-mode-id=label` list observed in the UI menu so this table and `extension/bg_lease.js` can be updated directly.
