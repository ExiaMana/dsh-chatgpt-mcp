# ChatGPT 桌面 MCP 0.8.5

Windows 使用 PowerShell 7 或更新的 pwsh，禁止回退到 5.x。用 `python -B pwsh7.py --check` 定位可用程序，缺失时按提示安装。快捷方式使用 DSH 自带 Python，便携安装可分别指定 `CHATGPT_PYTHON` 与 `CHATGPT_PWSH`。保持连接升级时使用仓库安装器的 `-Hotfix`，已在内存中的服务和插件要等宿主重新加载才会使用新代码。

本目录包含 stdio 服务、桌面驱动、两个 DSH 桥接插件、绑定工具和启动器。Python 需要 `websocket-client`。安装时从仓库根目录运行 `scripts/install.ps1`，不要覆盖完整 DSH 配置。安装、备份与测试步骤见仓库根 README。服务不自行启动或重启桌面应用。

## 会话与工作区

`python server.py tools` 只列出工具定义。连接后通过 DSH 调用下列工具，名称前缀为 `mcp__chatgpt__`。

| 工具 | 行为及限制 |
|---|---|
| `status`、`list` | 检查 CDP、桥接状态、项目与可见会话。返回值可能包含私人信息。 |
| `workspace` | 只读预览调用方目录。默认由工作区桥注入工作目录。没有桥时传可信的 `workspacePath`。 |
| `new_chat` | 用户明确指定的 `project` 可以是 ID、精确名称或已登记根路径。默认按真实目录唯一匹配，允许尝试添加本机项目。用 `autoAdd=false` 关闭。无法确认目录时先请用户选择。 |
| `send` | 显式传完整 `thread`。兼容省略后使用前台会话，多个任务共享窗口时不要省略。非空草稿需用户授权及布尔值 `force=true` 才可覆盖。 |
| `efforts`、`set` | 查询可用模型和档位，或设置目标会话。持续模式有独立开关。历史轮的 `turnEffort` 与编辑器选择可能不同。 |
| `follow`、`wait`、`reply` | 分别批量查状态、等待单线程、获取最终文本与产物。不为读结果逐个切换窗口。 |
| `question`、`answer` | 读提问卡并提交对应用户的真实答复。两者均要求完整 thread。 |
| `approve` | 查看或处理当前卡片。执行决定必须传完整线程 ID 和最新 promptId。 |
| `draft`、`hint`、`iterate` | 检查草稿、读取灰字建议、按用户授权连续接受建议。迭代可能发送多条消息。 |
| `open`、`transcript`、`stop`、`branch` | 打开、查看已渲染轮次、停止或从助手回复处分支。这些工具可切换前台。 |

成功投递后记录 `tid`。新会话另返回 `workspace.verification`。按目录匹配时检查项目和实际工作目录，显式按 ID 或项目名选取时核对项目归属。`pending` 或 `mismatch` 表示需要检查已经发出的消息，不能重试。`sent=false` 且 `needsWorkspace=true` 时，可依据用户明确选择的 `selectedProject` 重试一次。

**兼容性**　传入 `thread` 时必须是非空字符串。空字符串、纯空白、`null` 不会自动回退到前台。支持当前会话的工具可省略该字段。批量跟进和执行审批、回传答案时使用完整线程 ID。

自动添加前会检查包含隐藏项目在内的登记表。无关旧记录里的相对路径没有可信基准，查重时跳过这些路径，仍逐一检查同记录的绝对路径。若目标项目本身有不完整的根目录或多个根，须由用户明确选择。登记表不可读、项目 ID 冲突或根列表结构损坏时仍停止自动添加。

## 会话短标题

在新建、投递和跟进结果中用 `displayTitle` 展示会话名，交付以同一线程最新的 `reply` 或 `wait` 为准。`bind.py check` 也会刷新该字段。优先读本机 `threads.name`，其次用能排除首条消息的简短侧栏标题。字段为空时不展示原始 `title` 或首条消息。显示上限 32 个字符（含省略号），保留原始标题用于匹配，不重命名会话。

## 调度及状态

Windows 上，同一桌面会话、同一 CDP 端口的新版 MCP 服务通过命名互斥量协调窗口操作。各进程内部采用可重入 FIFO。后台等待不长期占用窗口。手动点击、旧服务和独立 GUI 脚本不受此互斥量约束。共享窗口不提供租户隔离。

建议发送时传 `wait=false`，再用 `follow` 跟进 1 到 64 个线程。`follow` 默认快照，最长等 540 秒。`wait` 和同步投递默认等 900 秒。`timeout=0` 不等待结果，单线程仍在生成时 `wait` 返回超时，`reply` 可返回 `generating=true`。超时或取消等待不会终止桌面中的任务。

| 状态 | 处理方式 |
|---|---|
| `working`、`starting` | 继续等待同一线程。 |
| `done` | 调 `reply` 获取 `text` 和 `artifacts`。 |
| `approval` | 调 `approve` 的 `status`。如 `requiresOpen=true`，传 `inspect=true` 定向打开。读取前台审批时可能滚动到卡片。 |
| `input` | 调 `question`，必要时传 `inspect=true`。`follow` 可显式传 `inspectInput=true` 以定向查看后台卡片。 |
| `superseded`、`unavailable`、`aborted`、`error` | 核对原任务。原轮被替代、记录缺失、中止或报错时禁止猜测回复、重复投递。 |

### 审批与询问

审批前核实授权和完整操作，`decision=approve` 或 `decline` 只作用于当前线程已核对的 `promptId`。按钮须可见、可用、语义清晰且唯一。截断或无法识别的卡片留给用户。`nextPrompt` 必须独立核对。CLI 用 `chatgui.py approve --decision status` 查询，操作还需 `--thread` 和 `--prompt-id`。

询问桥把原题交给 DSH 的 `userQuestions`，并返回 `userAnswer` 参数。调用方仍需执行 `answer`。不支持原生卡片时按原文在原会话询问。只用对应线程和问题 ID 的真实答复。`acted` 和 `cleared` 同为真表示界面已转换。未确认时核对原卡，禁止自动重试。桥仅在内存中保存去重状态，重启后可能丢失。

## 常见故障

| 表现 | 检查 |
|---|---|
| CDP 不可用 | 核对 `CHATGPT_CDP_PORT`、启动方式、桌面是否完成加载以及是否有多个主窗口。服务拒绝普通网页、非回环调试地址及有歧义的目标。 |
| 未匹配工作目录 | 核对调用方目录、项目是否显示、多根项目、远程主机和桥注册状态。避免按相似名称投递。 |
| 找不到会话 | 从 `list` 核对完整 ID，必要时由用户展开侧栏。标题可能被改写。 |
| 草稿被阻止 | 保留现有内容，检查焦点、多个输入框、用户草稿和完整文本。不要通过按 Enter 试错。 |
| 档位不可用 | 检查 `<CODEX_HOME>/models_cache.json` 和当前模型。无法确认时停止。 |
| 桥状态为 false | 检查 DSH 的两个插件注册、当前宿主进程和扩展目录写权限。独立命令行进程的父进程通常与 DSH 不同。 |

每个 DSH 会话使用稳定、独立的 slug。默认一对一，`bind.py new` 创建，`check` 核对，`retarget` 改绑并保留历史，`show` 和 `list` 查看。各调用方须共用同一绑定目录（可设置 `CHATGPT_BIND_DIR`）。创建和改绑在目录锁内检查占用，既有重复记录不自动改写。仅用户明确授权共享时才给上述前三个命令加 `--allow-shared`。直接调用 MCP 不强制检查绑定。记录含线程 ID、标题和备注，请勿公开。

同一服务进程内，后续投递会让旧等待返回 `superseded` 或对应错误。若发送后日志仍缺失，可能返回 `unavailable`，应稍后核对原线程，勿重发。跨进程或手动操作也可能推进同一线程，交付前须比对 `tid` 和可用的 `turnId`。
