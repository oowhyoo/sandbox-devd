# Gemini Auto-Approve (Multi-Tab) v1.4.0

适用于桌面端 Chrome（Manifest V3）的 Google Gemini 自动确认与任务完成提醒扩展，与 `gemini-auto` 容器共享同一套 `reflex_core.js` 内核（SHA-256 门禁强一致）。

## 核心能力

- **前后台多标签页自动确认 + 折叠卡片展开**：基于作用域过滤的 `MutationObserver` 监测 `remy-confirmation-card-v2`，内置 `content-visibility: visible` 防后台虚拟化裁切，遇到折叠在思考块/折叠容器内的确认卡片时自动点击原生展开控件后完成审批，并保护标签页不被 Chrome 内存节省器自动丢弃。
- **精确四态 DOM 识别**：按具体元素区分 `WAITING_APPROVAL`（待确认卡片优先于输入框停止按钮）、`THINKING`（思考动画或 `.response-container-header-processing-state` 头部）、`TOOL_RUNNING`（仅停止按钮亮起、后台工具执行中）与 `IDLE`，清除历史 `response-element.pending` 残留导致的完成提醒漏报。
- **后台断流 SPA 软同步（零整页硬刷、不抢前台焦点）**：当跨设备发起任务或网络闪断导致**后台非活动标签页**漏掉 SSE 卡片推送时，一旦任意已打开标签的侧边栏出现对应会话的 `flag` 待审批图标，自动在该后台标签页内执行轻量 Angular SPA 路由切回拉取卡片，不重载整页、不打断前台操作。
- **双保险点击与严格生效校验**：优先派发合成 DOM 点击；未生效时通过 `chrome.debugger` 派发 `isTrusted` 硬件级鼠标事件，并严格按按钮 `disabled` / `gem-button-disabled` / 移除状态校验（隐藏或 `0x0` 绝不误判为审批成功，失败自动触发橙色人工确认提醒）。单页 1 分钟超过 6 次点击自动熔断 60 秒。
- **任务完成 / 需人工确认提醒（无提示音）**：
  - `IDLE -> RUNNING -> SETTLING(4s) -> COMPLETED` 状态机检测，过滤 `< 5s` 的短对话，排除等待确认卡片期间的误报。
  - **静音常驻系统通知**（点击通知直接聚焦对应窗口与标签页）、**Chrome 任务栏闪烁**、以及**双箭头动态标签页标题 + 脉冲 SVG Favicon**。

## 安装与更新

1. 打开 `chrome://extensions/`，开启右上角 **开发者模式**。
2. 点击 **加载已解压的扩展程序** 选择 `extras/gemini-auto/extension/` 目录（更新代码后点击扩展卡片上的 **刷新** 图标即可热更所有已打开的 Gemini 标签页）。
3. 在任意已打开的 `https://gemini.google.com/` 标签页上，点击扩展弹窗中的 **诊断当前页** 可查看实时 `domState` 四态识别结果，点击 **测试提醒** 可预览提醒效果。
