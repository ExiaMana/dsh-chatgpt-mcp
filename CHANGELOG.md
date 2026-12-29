# Changelog

## 0.8.5 — 2026-12-29

- 新增按线程刷新的 `displayTitle`，用于回传 ChatGPT 的实际短标题。过滤首条消息、截断预览和占位标题，保留原始 `title` 以及现有绑定和查找方式。

## 0.8.4 — 2026-12-29

- 绑定工具在共享目录内加锁检查重复占用，保留明确授权共享的选项。修复特殊符号绑定名的列表读取和后台生成状态误报。
- 同进程再次投递后，旧等待不再返回下一轮的回复、审批或提问。提交后缺失日志时不再用旧界面回复判定完成。
- Skill 明确只读摘要与核对范围，恢复核心附件交付步骤。新增多进程绑定竞争、多会话审批及回复和附件并发抓取回归。

## 0.8.3 — 2026-12-29

- 修复新任务开始超过 10 秒仍见旧记录时的轮次误判。取消迭代后不再继续按 Tab 或 Enter，已接受的建议保留为草稿。
- 工作区选择拒绝待定、冲突和跨会话的回答。提问与回执检查调用方，补齐跳过提示。
- 备用通道核对非空最终答复，缓存迟到通知，默认整轮超时改为 900 秒。已知不兼容的显式档位直接报错。
- 安装器拒绝改写多行路径，增加只更新已注册文件的 `-Hotfix`。快捷方式和重启入口统一核验 pwsh 7，缺失时提示安装。改进混合 CDP 目标的筛选。
- 恢复 Skill 原话转发、执行者边界、绑定冲突、档位区分、逐轮汇报、附件和备用通道规则。新增对应离线回归。

## 0.8.2 — 2026-12-29

- 修复 `run_code` 内嵌调用漏转提问与回执、同题跨线程重复询问、备用通道提前到达的回复丢失。补充相应离线回归。
- 安装预检区分 YAML 配置项与说明文字。旧项目的相对根不再阻止无关文件夹的自动添加。空 `thread` 明确拒绝，迁移方式见 README。
- 桌面初始化等待界面挂载。补齐锁等待期间取消、同名侧栏会话、快速无键回复、多段草稿和灰字的保护及测试。
- 支持中英文新聊天、权限、悬停菜单、分支、停止、添加项目与答题控件。跳过隐藏控件，操作有歧义时中止。
- 限定本机桌面 CDP 目标，核验完整输入和焦点。审批要求完整会话 ID 和最新卡片，拒绝未知、冲突和永久授权按钮。
- Windows 上协调同一端口的多个新版 MCP 服务。防止超时后误收旧轮回复及旧任务清理新投递记录。
- 提问回传区分用户已答、待确认、已确认及需人工核对。工作区检查覆盖显式路径、多根目录、注册失败及投递前变化。
- 安装器补齐缺失注册项，处理重复配置、路径转义、并发修改和回滚。新配置默认超时 20 分钟。
- 备用通道隔离状态写入，保留写入锁，失败时禁止自动改投。文档改用通用示例。新增桌面模拟、提问和安装离线回归。

## 0.8.1 — 2026-12-28

首次开源上传前的独立审查（5 个子 agent）修复：

- 审批：`approve` / `decline` 现在强制显式传 `thread` 和刚刚核对过的 `promptId`；`approval_act` 缺 `promptId` 直接拒绝。审批卡在虚拟滚动区外时，`status(inspect:true)` / `follow` 会滚到底部重读；带 `promptId` 的 `wait` 不再被立即短路。
- 草稿：`JS_STATE` 与 `JS_DRAFT` 统一只认**可见**的 composer，避免读到折叠的旧输入框而丢掉用户真实草稿。`new_chat` 的 `fresh` 必须观察到状态变化，已停在空白草稿时不再误判新会话。
- 调度：`timeout=0` 不再被 `or 900` 吃掉；过期的 pending 会清掉；rollout 停在旧 `task_started` 且 UI 已停止时在宽限期后降级为 `unavailable`；`follow` 终态清理 INFLIGHT；取消会唤醒排队等 WindowQueue 的线程并取消未开始的 future；发送前与按 Enter 前的取消检查避免「已发出但调用方以为取消」。
- 提问：DSH 会剥掉选项 label 的「（推荐）」后缀——桥现在按 DSH 的规则映射回原 label 再回传；后台 `input` 未选中时先用 `open_thread` 再核对 `questionId`，不误报 stale；skip 留下 `nextAction: chatgpt_question_still_open`；seen 清理只逐出已交付项。
- 工作区：PTC 的嵌套 `new_chat` 仍可弹工作区选择卡（不再把 `exec.parent` 当子代理）；自动添加超时后重新读取 `choices`。
- 安装 / 文档：`install.ps1` 不再硬依赖 profile 里的 js-yaml（缺失或没有 node 时退回结构检查）；备份路径对 `-Extension` / `-Skill` 位于 DSH_HOME 外的情形不再逃出 backup 目录；离线测试子进程强制 UTF-8；修正过期路径 / 命令参数 / 工具清单；移除文档中的真实 IP 与 thread UUID。
- 新增 `tests/verify_review_fixes.py` 回归（超时、审批必填、quota fail-closed、pending 过期、取消唤醒、new_chat fresh）。

## 0.8.0 — 2026-12-16

- `workspace` / `new_chat` 按 DSH 调用方目录匹配 ChatGPT 本地项目（按真实路径，可按侧栏 ID / 名称显式指定）；匹配不到时可自动添加本地项目；创建后核对落地。
- 新增 `workspace_bridge.mjs`、`chat_workspace.py`、`project_setup.js`。
- `status.workspaces` / `status.workspaceBridge` 可用于诊断工作区桥接。
- 首次开源整理：MCP 与 Skill 合并入本仓库，增加离线回归、安装脚本、MIT 许可。

## 0.7.0 — 2026-12-15

- 检测 ChatGPT 生成中弹出的原生提问卡（单选 / 多选 / 自由输入），经 `question` / `answer` 与 DSH `userQuestions` 双向回传。
- 新增 `question_bridge.mjs`、`question_card.js`；`follow` / `wait` 会带 `status=input` 并提前返回。
- 提供重复提问过滤、跨会话隔离、过期卡片保护。

## 0.6.x — 2026-12-13 → 2026-12-14

- 0.6.2 引入按模型查询推理档位和持续模式独立开关，投递前核验实际选中值。

- 调度器热修：`WindowQueue` 公平队列、`Monitor` 后台读取、多个会话并行跟进时不强制切前台。
- 改进审批跟进的响应速度，`follow` / `wait` / `approve` 后台可见。

## 0.3.x — 2026-12-04

- 初始 `chatgpt-mcp`（stdio MCP server + chatgui CDP 驱动）及 `chatgpt-codex` Skill。
