# Gemini Auto-Approve (Multi-Tab) v1.2.0

适用于桌面端 Chrome（Manifest V3）的 Google Gemini 自动确认与任务完成提醒扩展。

## 核心能力

- **前后台多标签页自动确认**：基于作用域过滤的 `MutationObserver` 监测 `remy-confirmation-card-v2` 与确认弹窗，内置 `.pending` 卡片解除隐藏样式，并保护标签页不被 Chrome 内存节省器自动丢弃。
- **双保险点击与熔断保护**：优先派发 DOM 点击；未生效时通过 `chrome.debugger` 派发 `isTrusted` 硬件级鼠标事件并做 250ms 生效校验。单页 1 分钟超过 6 次点击自动熔断 60 秒，单按钮最多重试 2 次。
- **任务完成 / 需人工确认提醒（无提示音）**：
  - `IDLE -> RUNNING -> SETTLING(2s) -> COMPLETED` 状态机检测，过滤 `< 5s` 的短对话，并排除等待确认卡片时的误报。
  - **静音常驻系统通知**：`silent: true` + `requireInteraction: true`，点击通知直接聚焦对应窗口与标签页。
  - **Chrome 任务栏闪烁**：通过 `chrome.windows.update({ drawAttention: true })` 在窗口失焦时闪烁任务栏图标。
  - **双箭头动态标签页 + 脉冲 Favicon**：临时接管标题循环播放 `▶▶ 任务完成 ◀◀` → `▷▶ 任务完成 ◀◁` → `▷▷ 任务完成 ◁◁` → `▶▷ 任务完成 ◁◀` 与绿/橙色脉冲 SVG 图标；当前页完成时同样提醒并展示右上角轻量化悬浮条，交互后自动恢复原标题与图标。

## 安装与更新

1. 解压 `gemini-auto-approve-ext-v1.2.0.zip`。
2. 打开 `chrome://extensions/`，开启右上角 **开发者模式**。
3. 点击 **加载已解压的扩展程序**（或覆盖原目录后点击扩展卡片上的刷新图标）。
4. 在任意已打开的 `https://gemini.google.com/` 标签页上，点击扩展图标里的 **测试提醒** 即可预览效果。
