# Facet: Android Device via ADB (`<DEVICE_SERIAL>`)

- **Always Bound Calls:** Prefix every `adb` command with `timeout <N>` (e.g. `timeout 15 adb -s <DEVICE_SERIAL> ...`) so USB/TCP stalls never hang the session.
- **Non-Interactive Output:** Use `adb exec-out` for clean binary/UTF-8 streams (screenshots, `dumpsys`, `getprop`) without PTY CRLF mangling; never open an interactive `adb shell`.
- **Bounded Logs:** Always dump logs with `adb logcat -d -t 200` instead of unbounded streaming `adb logcat`.
- **State Check First:** Start with `adb devices -l` to confirm `device` state (not `offline` or `unauthorized`) before running target commands.
