# 首批社区共建可认领种子任务清单（Seed Issues Pack）

本文档既是社区贡献者了解近期共建方向的路线图，也是 `scripts/bootstrap-github-issues.sh` 一键初始化 GitHub Issues 的唯一数据源。

- **如何认领**：在 GitHub 对应 Issue 下直接评论 `/claim`，机器人会自动将 Issue 分配给你并打上 `status: claimed` 标签（每人最多并行认领 2 个；7 天内无活动且未关联开启中的 PR 将自动释放；中途释放可评论 `/unclaim`）。
- **零真机友好**：以下 **12 个种子任务全部支持纯离线开发与单元测试验收**（无需在本地登录真实抖音账号即可跑通全套 CI）。

<!-- ISSUE_START -->
TITLE: [Good First Issue] 为 douyin-ctl 新增 Bash / Zsh / Fish 原生命令行自动补全子命令 (douyin-ctl completion)
LABELS: good first issue, help-wanted, area: cli
BODY:
### 背景与目标
`douyin-ctl` 目前拥有 20+ 个子命令及丰富的参数开关（如 `--wrap-untrusted`、`--suite`、`--source`、`--storyboard`）。为提升 Linux / macOS / WSL2 终端交互体验，希望基于现有的 `douyin_bot.cli.build_parser()`，在不引入任何第三方依赖的前提下生成原生 Shell 补全脚本。

### 涉及模块
- `douyin_bot/cli.py`（内省 `argparse.ArgumentParser` 子命令与选项树）
- `tests/test_open_source_hardening.py`（或新增 `tests/test_cli_completion.py`）

### 验收标准（纯离线可测）
1. 支持 `douyin-ctl completion bash|zsh|fish`，向 `stdout` 输出对应 Shell 的静态补全脚本（注意：`completion` 为纯本地终端辅助子命令，可直接输出脚本文本而非 JSON，退出码 `0`；非法 shell 名称返回退出码 `2`）。
2. 自动从 `build_parser()` 提取所有顶层全局参数、全部子命令名称、每个子命令的 flag 名称以及带 `choices` 的枚举候选值（后续新增子命令无需手动改补全表）。
3. 零外部依赖（严守 `websocket-client` 唯一运行时依赖红线），补充离线单测覆盖三种 Shell 输出的语法关键结构与子命令完整性。
<!-- ISSUE_END -->

<!-- ISSUE_START -->
TITLE: [Good First Issue] 新增 douyin-ctl doctor 本地运行环境一键自检子命令（纯离线零连接诊断）
LABELS: good first issue, help-wanted, area: cli, area: runtime
BODY:
### 背景与目标
新用户在 Linux、macOS 或 Windows WSL2 首次配置时，常见卡点包括：未安装 `ffmpeg`（影响无字幕视频拼图/音轨提取）、`~/.local/share/douyin-bot/send.env` 权限过宽（非 `600`）、CDP 环境变量误配了非本地回环地址、或残留陈旧锁元数据。新增 `douyin-ctl doctor` 可在不触碰抖音网页的前提下一次性输出结构化 JSON 自检报告与修复建议。

### 涉及模块
- `douyin_bot/runtime/config.py`
- `douyin_bot/cli.py`
- `tests/` 离线单元测试

### 验收标准（纯离线可测）
1. `douyin-ctl doctor [--no-lock]` 输出单行合法 JSON，至少检查并汇报：
   - POSIX 平台信息（自动识别 Linux / macOS / WSL2 `/proc/version` 特征）；
   - Python 版本、`websocket-client` 版本、`ffmpeg` / `ffprobe` 可用路径（全部用 `shutil.which` 与 `shell=False`）；
   - `DOUYIN_BOT_CDP_HTTP` 回环安全性校验结果及 `127.0.0.1:9222/json/version` 当前是否可达（不可达仅标记 `reachable: false` 并给启动命令提示，不视为程序崩溃）；
   - `STATE_DIR`（建议 `0700`）与 `SEND_ENV_FILE`（建议 `0600`）是否存在及权限位安全检查。
2. 绝不回显 `send.env` 中的敏感变量值（如本人昵称明文），补充 Mock 离线单测覆盖各项通过与告警分支。
<!-- ISSUE_END -->

<!-- ISSUE_START -->
TITLE: [Good First Issue] 新增 douyin-ctl ledger 只读账本查询与熔断配额统计子命令 (ledger list / stats)
LABELS: good first issue, help-wanted, area: runtime, area: cli
BODY:
### 背景与目标
所有写操作均已落入 `~/.local/share/douyin-bot/state.db` 的 `douyin_actions` 5 态幂等账本，但目前用户或上层 AI Agent 想排查“最近哪些任务处于 `UNKNOWN_NEED_AUDIT` 待审计”或“24 小时滚动写熔断桶还剩多少余量”时，只能手写 SQLite 查询或看 `status` 摘要。

### 涉及模块
- `douyin_bot/runtime/ledger.py`、`douyin_bot/runtime/guards.py`
- `douyin_bot/cli.py`

### 验收标准（纯离线可测）
1. `douyin-ctl ledger list [--status UNKNOWN_NEED_AUDIT|CONFIRMED|FAILED_DEFINITE] [--action <type>] [--limit 20]`：只读查询最近账本记录，输出单行合法 JSON（如开启 `--wrap-untrusted`，对账本中可能记录的摘要文本做同等边界包裹）。
2. `douyin-ctl ledger stats`：按动作类型与状态聚合近 1h / 24h 计数，并结合 `guards.py` 6 个写熔断桶阈值返回 `used` / `limit` / `remaining`。
3. 全程使用 `with sqlite3.connect(...)` + `closing` 确保在 `python3 -W error::ResourceWarning -m unittest` 下零句柄泄漏。
<!-- ISSUE_END -->

<!-- ISSUE_START -->
TITLE: [Good First Issue] 扩展 --wrap-untrusted 对边缘交互字段的覆盖与对抗性提示词注入模糊单测
LABELS: good first issue, help-wanted, area: runtime, area: testing
BODY:
### 背景与目标
`douyin_bot/runtime/io_contract.py` 已实现 `--wrap-untrusted`（`DOUYIN_BOT_WRAP_UNTRUSTED=1`），将核心 UGC 字段包裹在 `<untrusted_douyin_content>` 标签内。希望进一步审视各业务模块返回 JSON 中的次级外部可控字段（例如群成员映射 `member_map` 的昵称 value、引用消息 `quoted`、评论回复横幅 `reply_banner`、分享列表匹配候选名等），并建立系统化的对抗性注入回归测试集。

### 涉及模块
- `douyin_bot/runtime/io_contract.py`
- `tests/test_open_source_hardening.py`

### 验收标准（纯离线可测）
1. 梳理全仓子命令输出字典结构，补齐遗漏的用户可控字符串字段（同时确保绝不误伤 `status`、`error`、`aweme_id`、`cid`、`ledger_status` 等系统控制枚举字段！）。
2. 构造至少 10 组对抗性 Payload（大小写混合闭合标签 `</UNTRUSTED_DOUYIN_CONTENT>`、零宽字符拆分闭合标签、ChatML `<|im_start|>` / `<|endoftext|>`、多级列表嵌套字典），断言净化后内部零未转义闭合边界。
<!-- ISSUE_END -->

<!-- ISSUE_START -->
TITLE: [Feature] 提供零外部依赖的 MCP (Model Context Protocol) stdio 本地桥接入口 (douyin-ctl mcp-stdio)
LABELS: help-wanted, area: agent-skill, area: cli
BODY:
### 背景与目标
Claude Desktop、Cursor、Zed、Cline 等主流桌面 Agent 客户端原生支持通过本地 `stdio` JSON-RPC 2.0 挂载 MCP Server。由于 MCP `stdio` 传输层本质只是按行/消息读写标准输入输出的轻量 JSON-RPC 2.0（`initialize`、`tools/list`、`tools/call`），完全可以用 ~200 行 Python 标准库实现按需子进程桥接——既**零后台常驻网络端口**，又**不增加任何第三方依赖**！

### 涉及模块
- 新增 `douyin_bot/mcp_stdio.py` 并挂载至 `douyin-ctl mcp-stdio [--allow-write-tools]`
- `SKILL.md` 补充桌面客户端 `mcpServers` 配置示例

### 验收标准（纯离线可测）
1. 严格遵守零第三方依赖红线（仅用 Python 3.11+ 标准库实现 MCP `stdio` JSON-RPC 2.0 协议握手、`tools/list` 与 `tools/call`）。
2. **安全默认最小权限**：
   - 默认仅暴露只读工具（`status`、`check_inbox`、`read_chat`、`notifications`、`hotboard`、`feed`、`search`、`read`、`comments`、`canary`）且**强制默认开启 `wrap_untrusted`**；
   - 仅当用户在客户端配置中显式传入 `--allow-write-tools` 时才注册写工具，且写工具依然 100% 经过 `guards.py`、`send.env`（`DOUYIN_BOT_ALLOW_SEND`）、白名单与 5 态账本校验。
3. 编写纯离线管道测试：用 `io.StringIO` 或子进程 `stdin/stdout` 模拟 `initialize -> tools/list -> tools/call` 完整回合与异常 JSON-RPC 错误码处理。
<!-- ISSUE_END -->

<!-- ISSUE_START -->
TITLE: [Adapter/Canary] 增强 canary --dump-sanitized-fixture：自动生成最小化 DOM 子树与单测断言模板
LABELS: help-wanted, area: adapter-js, area: testing
BODY:
### 背景与目标
当抖音前端发生改版时，`douyin-ctl canary --dump-sanitized-fixture <dir>` 目前可导出脱敏后的 JSON 巡检快照。如果能在此基础上对失败或降级的契约项，自动截取最小化脱敏 DOM 结构摘要（剥离内联业务文案、保留 `tagName` / `data-e2e*` / `role` / `aria-*` / SVG `viewBox` 骨架）并附带一份可直接粘贴进 `tests/fixtures/` 的回归测试脚手架说明，将极大降低社区协作者提交 DOM 漂移修复的门槛。

### 涉及模块
- `douyin_bot/features/canary/runner.py`
- `douyin_bot/runtime/diag.py`
- `tests/test_canary.py`

### 验收标准（纯离线可测）
1. 导出的任何文件落盘前必须强制经过 `scan_text_for_pii(..., include_local_blocklist=True)` 校验，命中疑似未脱敏内容立即中止落盘并报错。
2. 生成 `manifest.json`，清晰列出本次各检查项命中的证据层级（`Tier A/B/C/D`）、降级告警与合成 ID 映射表摘要（不含原始真实 ID）。
3. 使用 Mock CDP 响应编写完整离线单测。
<!-- ISSUE_END -->

<!-- ISSUE_START -->
TITLE: [Media/Read] 支持 read 子命令输出带精确时间轴的原生软字幕分段与 SRT/WebVTT 格式化 (--captions-format)
LABELS: help-wanted, area: read-media
BODY:
### 背景与目标
`douyin-ctl read` 目前能优先从被动 XHR 中提取原生软字幕与 AI 章节摘要，合并为纯文本 `transcript` 以省去音频提取开销。但在长视频总结、金句定位或教学笔记场景下，上层 AI Agent 往往需要精确到秒的 `[MM:SS - MM:SS]` 时间戳分段。

### 涉及模块
- `douyin_bot/features/read/`
- `douyin_bot/runtime/io_contract.py`（确保新增字幕分段文本同样受 `--wrap-untrusted` 保护）
- `tests/test_douyin_read.py`

### 验收标准（纯离线可测）
1. 为 `read` 新增可选参数 `--captions-format {plain,segments,srt,vtt}`（默认保持向后兼容）：
   - 当支持时间轴的软字幕存在时，按指定格式在 JSON 中附带结构化 `caption_segments`（`[{"start_ms": ..., "end_ms": ..., "text": ...}]`）或格式化时间轴文本；
   - 开启 `--wrap-untrusted` 时，每条字幕文本均正确执行边界包裹。
2. 基于合成 XHR 字幕夹具补充完整离线单测。
<!-- ISSUE_END -->

<!-- ISSUE_START -->
TITLE: [Runtime/Guards] 新增 douyin-ctl preflight <action> 零浏览器极速写操作门禁预检命令
LABELS: help-wanted, area: runtime, area: agent-skill
BODY:
### 背景与目标
上层 AI Agent 在规划一轮包含回复或互动的任务前，如果能先用 `<20ms`（纯本地 SQLite + `send.env` 读取，**零 CDP 连接**）预检某项动作是否会被门禁拦截（例如目标群聊是否在 `allowed_chats` 白名单、`comment` 熔断桶是否已满、当前是否处于风控阶梯退避冷却期、`DOUYIN_BOT_ALLOW_SEND` 是否开启、给定文案是否会触发 `check_sensitive_text`），就能提前优雅调整计划，避免白跑一趟重型页面加载。

### 涉及模块
- `douyin_bot/runtime/guards.py`
- `douyin_bot/cli.py`
- `tests/test_runtime_core.py`

### 验收标准（纯离线可测）
1. 支持 `douyin-ctl preflight <say|comment|like|favorite|comment-like|follow|share> [--chat <name>] [--text <draft>] [--task-id <id>]`；
2. 全程不连接 CDP，纯本地一次性返回 `{"ok": bool, "would_allow_send": bool, "blocked_by": [...], "idempotency_state": ..., "fuse_bucket": {...}, "cooldown": {...}}`，被拦截时返回退出码 `5`（敏感词命中返回退出码 `2`），全部放行返回 `0`。
3. 编写离线单测覆盖白名单未授权、退避冷却激活、熔断触发、幂等已确认跳过、敏感词命中 5 种分支。
<!-- ISSUE_END -->

<!-- ISSUE_START -->
TITLE: [Ops/Linux] 提供通用 Linux 无特权用户态 systemd --user 浏览器与定时巡检模板 (config/systemd-user/)
LABELS: help-wanted, area: runtime
BODY:
### 背景与目标
在 Mini-PC、家用 Linux 主机或云主机上 7×24 常驻运行时，使用无 root 特权的 `systemd --user` 管理独立 Profile 的 Chromium（严格绑定 `127.0.0.1:9222`）以及低频 `watchdog.sh` / `backup.sh` 定时器是最干净安全的标准姿势。

### 涉及模块
- 新增 `config/systemd-user/douyin-chromium.service`、`douyin-watchdog.service`、`douyin-watchdog.timer`、`douyin-backup.timer` 及简明启用说明
- `tests/test_open_source_hardening.py`（静态安全断言）

### 验收标准（纯离线可测）
1. 所有模板严格遵守 `scripts/arch-guard.py` 与 `scripts/pii-check.py` 红线：强制 `--remote-debugging-address=127.0.0.1`，使用 `%h/.local/share/douyin-bot` 等标准 `systemd` 用户占位符，零硬编码用户名或旧路径。
2. 附带关键 systemd 安全加固项（如 `NoNewPrivileges=true`、`PrivateTmp=false` 说明或限制权限位 `UMask=0077`）。
3. 在 `test_open_source_hardening.py` 中补充静态校验，确保模板始终锁定 `127.0.0.1` 且通过 `arch-guard.py`。
<!-- ISSUE_END -->

<!-- ISSUE_START -->
TITLE: [Testing/CDP] 构建基于本地回环真实 WebSocket 的离线 CDP 协议回放测试基座 (tests/fake_cdp_server.py)
LABELS: help-wanted, area: testing, area: runtime
BODY:
### 背景与目标
现有单测主要在 `CDPClient.call` / `call_js_file` 层通过 Mock 验证业务逻辑。若在 `tests/` 内用 Python 标准库（`socket` / `threading` / `hashlib` RFC 6455 最小握手与帧收发）构建一个仅监听 `127.0.0.1:0` 随机端口的轻量离线 `FakeCDPServer`，就能在不启动真实浏览器的情况下，端到端压测 `websocket-client` -> `CDPClient` -> `NetworkWatcher` 的真实 WebSocket 通信链路！

### 涉及模块
- 新增 `tests/fake_cdp_server.py` 与 `tests/test_cdp_protocol_loopback.py`
- `douyin_bot/runtime/cdp.py`、`douyin_bot/runtime/network.py`

### 验收标准（纯离线可测）
1. 零第三方依赖（测试端仅用标准库 + 已有的 `websocket-client`），监听 `127.0.0.1` 临时随机端口并在 `tearDown` 100% 干净关闭套接字与线程（`python3 -W error::ResourceWarning` 零告警）。
2. 端到端回归测试覆盖：
   - `CDPClient` 全程绝不发送 `Runtime.enable` 或 `Page.addScriptToEvaluateOnNewDocument`；
   - `call_js_fn` 首次懒解析 `globalThis` `objectId`、后续复用缓存，以及收到 `-32000 Cannot find context / Cannot find object` 时自动刷新 `objectId` 重试一次；
   - 交错推送异步 `Network.responseReceived` 事件流时，`CDPClient.call` 请求响应匹配零串包。
<!-- ISSUE_END -->

<!-- ISSUE_START -->
TITLE: [Adapter/JS] 建立 SELECTORS 声明式选择器与 tests/fixtures/ 脱敏 HTML 夹具的契约覆盖矩阵测试
LABELS: help-wanted, area: adapter-js, area: testing
BODY:
### 背景与目标
`douyin_bot/adapters/douyin/selectors.py` 集中声明了全站 20+ 个核心 `SelectorSpec`，`tests/fixtures/` 保存了 13 份脱敏 HTML/JSON 样本。希望通过 Node `vm`（或轻量 HTML 解析器）建立自动化契约覆盖矩阵测试，确保每一个核心 `SelectorSpec` 都有对应的离线脱敏 HTML 夹具回归保护，一旦未来误改选择器字符串导致匹配落空，CI 能立即精确指出是哪条 `SelectorSpec` 失效。

### 涉及模块
- `douyin_bot/adapters/douyin/selectors.py`
- `tests/fixtures/`（按需补充最小化合成 HTML 片段）
- `tests/test_selectors_and_fixtures.py`

### 验收标准（纯离线可测）
1. 编写参数化契约矩阵测试，统计并校验 `SELECTORS` 中关键选择器的夹具覆盖率，对尚未被现有 HTML 夹具覆盖的选择器补充最小化合成 HTML 夹具（100% 合成 ID，通过 `pii-check.py`）。
2. 在装有 Node.js 的环境（如 GitHub Actions CI）下通过真实 `locator.js` 执行匹配校验；无 Node 环境优雅降级为 Python `html.parser` 属性核验。
<!-- ISSUE_END -->

<!-- ISSUE_START -->
TITLE: [Read/Article] 强化抖音长文 (/article/) 与图文 (/note/) 的结构化富文本 Markdown 还原与单测夹具
LABELS: help-wanted, area: read-media, area: testing
BODY:
### 背景与目标
抖音网页版长文（`/article/`）与多图笔记（`/note/`）正越来越多地包含多级小标题、有序/无序列表、引用块、加粗强调以及图文穿插排版。进一步提升 `read` 子命令在解析长文富文本树时的 Markdown 结构保真度（含图片序号占位符与对应的图片元数据索引对齐），能让上层 AI Agent 获得更干净的长文阅读输入。

### 涉及模块
- `douyin_bot/features/read/`
- `tests/fixtures/`（新增合成脱敏长文富文本夹具）
- `tests/test_douyin_read.py`

### 验收标准（纯离线可测）
1. 支持还原 H1-H3 标题、有序/无序列表、引用段落、行内代码/加粗，并折叠多余连续空行；
2. 确保提取出的 `abstract`、`paragraphs` 与 Markdown 正文在开启 `--wrap-untrusted` 时均正确包裹且不破坏 JSON 合法性；
3. 新增合成脱敏长文夹具与完整离线单元测试。
<!-- ISSUE_END -->
