# dsh-chatgpt-mcp

DeepSeek Harness（DSH）与本机 **ChatGPT 桌面版（Codex）** 之间的本地 MCP 桥，外加配套的 `chatgpt-codex` Skill。

它通过 Chrome DevTools Protocol（CDP，默认 `localhost:9222`）驱动真实的 ChatGPT 桌面窗口，把「新建会话 / 发送消息 / 批量等待 / 审批 / 提问回传 / 模型与思考强度」等操作包装成 DSH 的 MCP 工具。

- 当前版本：**0.8.2**
- 许可证：[MIT](LICENSE)
- 运行平台：Windows（依赖 ChatGPT 桌面版 MSIX 与 CDP）

> 本项目直接操作 ChatGPT 桌面版的 DOM 选择器并对接本机 `~/.codex` 状态文件。桌面版升级后选择器或状态库可能变化，需要按 `mcp/chatgui.py` 的注释做适配。

## 运行方式

每个 MCP 进程内部按 FIFO 调度。Windows 上同一桌面会话和同一 CDP 端口的新版服务通过命名互斥量协调窗口操作。建议使用 `wait=false` 派发任务，再用 `follow` 批量跟进。普通轮询无需切换会话。投递、打开、分支以及显式检查后台卡片可切换窗口。

新会话按发起任务的 DSH 目录匹配 ChatGPT 的本地项目。用户明确指定的项目优先。未登记时默认尝试添加同一文件夹，可传 `autoAdd=false` 禁止添加。路径、多根目录、远程主机或项目归属无法确认时，先请用户选择。已有线程继续用原完整 ID。

`efforts` 动态查询当前模型支持的档位。发送前核对指定模型、档位、草稿、完整输入和焦点。审批绑定线程及当前卡片。原生提问桥向用户展示原题，并为独立的 `answer` 调用提供参数，只有点击后界面已转换才确认交付。

## 仓库结构

```text
dsh-chatgpt-mcp/
├─ README.md                     本文件
├─ LICENSE                       MIT
├─ CHANGELOG.md
├─ mcp/                          MCP server 与 GUI 驱动（安装到 <DSH_HOME>/extensions/chatgpt-mcp）
│  ├─ server.py                  stdio JSON-RPC MCP server + 工具定义
│  ├─ chatgui.py                 CDP 连接与 ChatGPT 桌面版 DOM 操作
│  ├─ chat_follow.py             FIFO WindowQueue、Monitor、rollout 读取
│  ├─ chat_workspace.py          本地工作区匹配 / 自动添加 / 落地核对
│  ├─ question_card.js           页面内提问卡读取与答题脚本
│  ├─ question_bridge.mjs        DSH 插件：把提问卡接到 DSH userQuestions
│  ├─ workspace_bridge.mjs       DSH 插件：给 workspace/new_chat 注入调用方目录
│  ├─ project_setup.js           页面内「添加本地项目」流程脚本
│  ├─ bind.py                    DSH 会话 ↔ ChatGPT thread 绑定文件工具
│  ├─ start-chatgpt-debug.ps1    带 --remote-debugging-port 启动 ChatGPT
│  ├─ launch-chatgpt.vbs         无控制台窗口的启动器（给快捷方式用）
│  └─ README.md                 更详细的设计 / 排障笔记（历史积累）
├─ skill/chatgpt-codex/          DSH Skill（安装到 <DSH_HOME>/skills/chatgpt-codex）
│  ├─ SKILL.md
│  └─ scripts/                   备用 app-server / exec 路径脚本
├─ tests/                        离线模拟回归 + 只读 live 检查
├─ scripts/install.ps1           本仓库布局的安装 / 更新脚本
└─ docs/ARCHITECTURE.md          模块关系与调度流程
```

## 环境要求

- Windows 11 + PowerShell 7（`pwsh`）
- 已安装 DSH 桌面版，profile 里有 `@deepseek-ai/dsh-mcp-client`
- 已登录的 ChatGPT 桌面版（MSIX，`OpenAI.Codex_...`）
- Python 3.12+ 与 `websocket-client`（DSH 自带 Python 运行时即可，默认在 `<DSH_HOME>/dsh-runtimes/dsh-primary-runtime/dependencies/python/python.exe`）
- Node.js 18+（`question_bridge.mjs` / `workspace_bridge.mjs` 由 DSH 宿主加载）

- 安装器需要已存在的 `<DSH_HOME>/profiles/desktop/cordis.patch.yml`。可使用空文件或顶层 YAML 列表。若能找到 Node 和 profile 中的 `js-yaml`，会做完整解析。缺少任一项则仅检查已知配置结构。
- 仅使用备用脚本时需要 Codex CLI。桌面桥运行时通过已登录的本机账户访问对应的 `<CODEX_HOME>` 数据。

## 安装与升级

在仓库根目录运行以下命令。预览会执行本仓库的 `server.py tools` 并检查配置，不安装、不连接桌面。请先核对源码与输出的三个目标路径。

```powershell
pwsh -NoProfile -File scripts/install.ps1 -Preview
pwsh -NoProfile -File scripts/install.ps1
```

安装器使用 `DSH_HOME` 或当前用户主目录下的 `.dsh`。支持 `-DshHome`、`-PythonExe`、`-ProfileFile`、`-Extension` 和 `-Skill`。它只复制清单中的 12 个 MCP 文件和 4 个 Skill 文件，配置 `mcp-chatgpt`、`chatgpt-question-bridge`、`chatgpt-workspace-bridge`，补齐缺项，遇到重复或无法识别的布局则中止。新建配置的 `toolCallTimeoutMs` 为 1200000，升级保留已有值。长任务及多轮迭代仍可能超过客户端时限。

正式安装先把配置及原有文件备份至 `<DSH_HOME>/backups/chatgpt-mcp-<后缀>`。安装失败时尝试恢复原文件、清理新增文件，跳过被外部改动的目标。回退时按安装输出核对目标和备份，外部安装路径的备份在单独目录。不要用旧备份覆盖其他人的配置变更。

安装完成后在合适的维护窗口重载 MCP 与两个 DSH 插件。运行中的旧服务不会因仓库文件变更而自动更新。

### 手工卸载

仓库没有自动卸载命令。请等待进行中的任务完成，在维护窗口处理。

1. 备份当前配置。以安装时选用的 `-ProfileFile` 为准，默认是 `<DSH_HOME>/profiles/desktop/cordis.patch.yml`。对照安装前的备份，找到 `insert` 列表中的 `mcp-chatgpt`、`chatgpt-question-bridge` 和 `chatgpt-workspace-bridge`。
2. 仅移除本次新增的三个条目及其子项。若该列表因而为空，同时移除对应的空 `insert` 块。升级前已经存在的条目应按备份恢复。保留其他条目和后续变更。
3. 让 DSH 重新加载配置，确认不再使用待移除的文件。按 `scripts/install.ps1` 中的 `$mcpFiles` 和 `$skillFiles` 清单，在实际扩展和 Skill 目录中分别移除新增文件、恢复覆盖前的文件。保留用户修改、绑定记录及备份。

### 启动与检查

先用 `python mcp/server.py tools` 查看离线清单。桌面端未启动时，可用 `pwsh -NoProfile -File mcp/start-chatgpt-debug.ps1` 带调试端口启动。若已正常连接则无须操作。端口被其他服务占用或目标不唯一时先排查。脚本的 `-Restart` 会强制关闭当前桌面会话中的匹配进程，仅在已获授权且确认没有进行中的工作后使用。默认端口 9222，其他端口需同时配置启动器 `-Port` 和 MCP 环境变量 `CHATGPT_CDP_PORT`。

在 DSH 中用 `mcp__chatgpt__status` 确认连接、调度器版本及桥状态，使用 `workspace` 和 `efforts` 只读预览。桥状态来自宿主的 PID 和注册标记，无法证明所有会话的端到端功能均正常。独立运行的 CLI 通常无法核实 DSH 父进程。

## MCP 工具速查

| 工具 | 用途 |
|---|---|
| `status` / `list` / `workspace` | 连接状态、会话列表、工作区匹配预览（只读） |
| `new_chat` / `send` / `set` / `efforts` | 新建、发消息、切换模型 / 档位、查看可用档位 |
| `wait` / `reply` / `follow` | 等一个 / 取最后一个 / 批量跟进多个会话（不切前台） |
| `draft` / `hint` / `iterate` | 看真实草稿与灰字建议、按灰字建议连续推进 |
| `question` / `answer` | 读 ChatGPT 原生提问卡并回传用户真实答复 |
| `approve` | 查询 / 批准 / 拒绝审批卡（必须带 `promptId`） |
| `stop` / `branch` / `transcript` / `open` | 停止、分支、读最近几轮、按 ID / 标题打开 |

完整参数与行为约定见 `mcp/README.md` 以及 `mcp/server.py` 的 `TOOLS` 定义。

旧调用方若用 `thread:""` 表示当前会话，需要迁移。空字符串、纯空白和 `null` 都会被拒绝，避免绑定丢失后误投前台。仅在允许使用当前会话的工具上，且明确希望使用前台时，才能省略 `thread`。多会话调用请始终传完整线程 ID。

## 安全与限制

- 这是非官方本地集成。只在有权使用的账号和目录中操作，部署前确认适用条款。CDP 能控制已登录的窗口，只允许本机回环访问，不暴露至网络。
- 此工具适用于受信单用户环境。调度、线程绑定和回传去重不提供多用户访问隔离。`status`、`list` 等工具可能返回其他任务的标题、草稿、路径或审批内容，勿直接转发给不相关用户。
- 服务以只读方式查询本机桌面数据库与会话记录。GUI 操作可改变应用状态。插件写入运行标记，绑定工具和备用脚本会保存本地状态。不要提交凭据、会话、备份或运行文件。
- 中英文控件使用离线模拟页面验证。桌面内部 URL、DOM、弹窗和 SQLite 结构会随版本变化。未识别或有歧义时中止并核对。手动点击和旧版工具不受新版锁控制。回传确认依赖界面变化，无法证明远端持久化。
- 故障排查见 [MCP 使用说明](mcp/README.md)，调度和回传流程见 [架构说明](docs/ARCHITECTURE.md)。

## 测试

```powershell
python -B -X utf8 tests/run_offline.py
```

离线套件需要 Python、websocket-client、Node.js 和 PowerShell 7。使用模拟 DOM、模拟 DSH 和仓库内临时配置验证安装及回滚，默认不连接桌面。单独运行各个 Python 检查也默认离线。

仅手动指定 `--live` 时，`verify_scheduler.py`、`verify_questions.py`、`verify_workspaces.py` 会额外连接本机桌面，读取状态或在隔离页面片段中检查渲染。可能涉及会话信息与当前视图，须在授权的测试环境进行。调度检查需要至少两个已有完成记录的会话。

## 许可

[MIT](LICENSE)
