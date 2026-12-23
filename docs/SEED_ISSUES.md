# v2.2 精简高价值种子任务清单（Lightweight Stability & UX Seed Issues）

本文档聚焦 `v2.2` **“极致轻量化、7×24 稳定运行与真实使用体验”**，剔除了所有凑数或增加运行时体积的低效需求，仅保留 **6 个直击真实源码隐患与高频体验痛点的高 ROI 任务**，同时作为 `scripts/bootstrap-github-issues.sh` 一键同步 GitHub Issues 的唯一数据源。

- **轻量化准入铁律**：零新增第三方依赖（严守 `websocket-client` 唯一依赖红线）、零后台常驻进程、拒绝冗余顶层子命令膨胀。
- **如何认领**：在 GitHub 对应 Issue 下直接评论 `/claim`，机器人会自动分配并打上 `status: claimed` 标签（每人最多并行认领 2 个；7 天无活动且未关联开启中的 PR 自动释放；中途释放评论 `/unclaim`）。
- **零真机友好**：以下 **6 个核心任务全部支持纯离线开发与单元测试验收**（无需登录真实抖音账号即可跑通全套五步门禁）。

<!-- ISSUE_START -->
TITLE: [Stability] 统一 CLI 进程内 POSIX 文件锁收口，修复 /chat 全系命令与 canary 无锁并发争抢隐患
LABELS: bug, claimable, help-wanted, area: runtime, area: cli
BODY:
### 背景与源码根因
经全仓源码排查，目前 `read`、`comment`、`react`、`browse`、`share` 模块各自散落调用了 `lock.ensure_locked()`，但 `douyin_bot/cli.py` 直辖的 **`check-inbox`、`read-chat`、`reply`、`say`、`chat-react`、`chat-recall`、`dm-user`、`canary`、`park-work` 完全未挂载互斥锁保护**。
1. **并发焦点串台隐患**：当常驻 Linux 主机后台定时执行 `feed` / `read`（切换 `work` Tab 到前台）时，若上层 Agent 同时触发 `check-inbox` 或 `say`（无锁切 `chat` Tab 到前台并派发 `Input.insertText` / `Enter`），两个进程会直接争抢同一 Chromium 实例焦点，导致输入丢焦、验真失败落入 `UNKNOWN_NEED_AUDIT` 甚至敲错输入框。
2. **二次冷启动损耗**：现有 `ensure_locked()` 通过 `os.execve()` 重新拉起 Python 解释器子进程，在低功耗主机上每次调用额外消耗 80–150ms。

### 轻量化约束与涉及模块
- `douyin_bot/runtime/lock.py`、`douyin_bot/cli.py`（净增核心代码控制在 ~40 行以内，消除散落重复加锁）
- `tests/test_runtime_core.py`、`tests/test_open_source_hardening.py`

### 验收标准（纯离线可测）
1. 在 `cli.py` 分发层建立统一的进程内 `acquire_file_lock` 上下文保护（纯本地零 CDP 命令如 `--version`、`fsm show`、`ledger list` 免锁；浏览器命令统一加锁，已持锁重入自动放行不死锁）。
2. 全局或子命令保留 `--no-lock` 仅限只读诊断逃生使用；**任何带真实写意图（`say` 或 `--send`）的命令若传入 `--no-lock`，必须零浏览器操作直接拒绝并返回退出码 `2`**。
3. 锁忙或等待超时严格按契约向 `stdout` 输出单行 `lock_busy` / `lock_wait_timeout` JSON（含当前持锁 `holder` 的 `cmd` 与 `started_at`）并返回退出码 `75`。
4. 保持 `bin/douyin-ctl.py` 与各模块兼容门面 100% 向后兼容，离线并发争用单测在 `python3 -W error::ResourceWarning -m unittest` 下零句柄泄漏。
<!-- ISSUE_END -->

<!-- ISSUE_START -->
TITLE: [UX/Stability] 修复 /chat 写命令 --send 门禁拦截静默降级退出码 0 陷阱，并新增极简 ledger 挂单排障命令
LABELS: bug, claimable, help-wanted, area: cli, area: runtime
BODY:
### 背景与源码根因
1. **静默降级“假成功”陷阱**：在 `douyin_bot/features/chat/actions.py`（`send_chat_message`、`run_chat_react`、`run_chat_recall`）中，当前逻辑 `is_dry_run = bool(blocked_by)` 会把所有门禁拦截全部静默降级为 `dry_run=True`。当 Agent 或用户显式执行 `douyin-ctl say "示例好友" "你好"` 或 `reply --send`，但 `send.env` 未开启 `ALLOW_SEND=1` 或会话不在 `allowed_chats` 白名单时，程序不仅白跑一趟浏览器打开会话与草稿演练，最后还**返回退出码 `0`**——与 `like`/`comment`/`share` 在门禁拦截时零浏览器开销立即返回退出码 `5`（`EXIT_BLOCKED_GATE`）的契约不一致，极易误导调用方以为消息已成功发送。
2. **`UNKNOWN_NEED_AUDIT` 排障断层**：写操作因网络抖动返回退出码 `6` 后，`state.db` 的 `douyin_actions` 表会锁定对应 `task_id`，目前缺少轻量 CLI 入口查看有哪些未决挂单或在人工核实后显式结案。

### 轻量化约束与涉及模块
- `douyin_bot/features/chat/actions.py`、`douyin_bot/runtime/ledger.py`、`douyin_bot/cli.py`
- `tests/test_douyin_chat.py`、`tests/test_runtime_core.py`
- **反膨胀红线**：严禁重复实现 `douyin-ctl status` 已包含的 `write_fuse` 熔断统计（不造冗余 `ledger stats`），净增代码控制在 ~70 行以内。

### 验收标准（纯离线可测）
1. **对齐写门禁退出码**：凡显式要求真实发送（`say` 或传入 `--send`）但未通过安全门禁时，必须在连接 CDP 前立即中止：命中敏感词返回退出码 `2`，命中 `send.env` 未开启 / 非白名单 / 退避冷却 / 写熔断返回退出码 `5`（`sent: false` 且明确列出 `blocked_by`）；未传 `--send` 的 `reply` / `chat-react` / `chat-recall` 保持 `dry-run` 演练（退出码 `0`）。
2. **极简账本排障子命令**：
   - `douyin-ctl ledger list [--pending-only] [--limit 20]`：纯本地只读输出最近账本记录（`--pending-only` 过滤 `SENDING` 与 `UNKNOWN_NEED_AUDIT`；开启 `--wrap-untrusted` 时对 `detail` 摘要做边界包裹）；
   - `douyin-ctl ledger resolve <task_id> --status CONFIRMED|FAILED_DEFINITE [--aweme-id <key>] [--note <reason>]`：供人工或只读核实后显式将未决挂单结案并记入 `events` 审计日志。
<!-- ISSUE_END -->

<!-- ISSUE_START -->
TITLE: [Stability/Testing] 加固 CDPClient WebSocket 半开断连/空帧异常收敛，并构建 FakeCDPServer 离线回环压测基座
LABELS: claimable, help-wanted, area: runtime, area: testing
BODY:
### 背景与源码根因
1. **断连裸栈崩溃**：`douyin_bot/runtime/cdp.py` 中 `CDPClient.call()` 在执行 `raw = self.ws.recv(); msg = json.loads(raw)` 时，若浏览器 Tab 渲染进程被系统回收或对端关闭连接返回空字符串 `""` / 底层 `WebSocketConnectionClosedException` / `BrokenPipeError`，会直接抛出未收敛的 `JSONDecodeError` 或 Socket 异常堆栈，破坏 `stdout` 纯单行 JSON 输出契约。
2. **协议层真链路盲区**：现有单测主要在 `CDPClient.call` 层通过 Mock 测试业务逻辑，尚未对 `websocket-client -> CDPClient -> CDPNetworkTap` 的真实本地回环字节帧流进行端到端压测。

### 轻量化约束与涉及模块
- `douyin_bot/runtime/cdp.py`（运行时加固控制在 ~30 行以内）
- 新增 `tests/fake_cdp_server.py` 与 `tests/test_cdp_protocol_loopback.py`（纯测试代码，仅用 Python 标准库 `socket`/`threading`/`hashlib` + 既有 `websocket-client`，运行时 0 增重）

### 验收标准（纯离线可测）
1. `CDPClient` 遇到空帧、对端关闭或半开断连时统一抛出结构化 `CDPConnectionError`（携带 `method` 与阶段上下文），由 CLI 顶层捕获并输出干净的单行错误 JSON（零裸 Python Traceback 污染 `stdout`）。
2. `FakeCDPServer` 仅绑定 `127.0.0.1:0` 随机临时端口，`tearDown` 100% 干净回收线程与套接字（`python3 -W error::ResourceWarning` 零告警），端到端验证：
   - 全程零 `Runtime.enable` 与零 `Page.addScriptToEvaluateOnNewDocument` 调用；
   - `call_js_fn` 懒解析缓存 `globalThis` `objectId`，遇到 `-32000 Cannot find context / Cannot find object` 时自动刷新 `objectId` 重试一次；
   - 高频异步推送 `Network.responseReceived` / `Network.loadingFinished` 事件流期间，`CDPClient.call` 请求响应严格按 `id` 匹配零串包，对端中途强断连接能干净报错退出。
<!-- ISSUE_END -->

<!-- ISSUE_START -->
TITLE: [Security] 修复 --wrap-untrusted 对动态字典键（群聊 member_map）与零宽拆分闭合标签的绕过漏洞
LABELS: good first issue, claimable, help-wanted, area: runtime, area: agent-skill, area: testing
BODY:
### 背景与源码根因
审视 `douyin_bot/runtime/io_contract.py` 的抗间接提示词注入包裹逻辑，存在三处具体漏口：
1. **动态主键映射逃逸**：`wrap_untrusted_payload()` 仅按固定字典键名 `k in UNTRUSTED_UGC_KEYS` 匹配，导致群聊消息返回的 `member_map`（形如 `{"10001": "恶意指令昵称"}` 的动态 `uid -> nickname` 字典）完全未被包裹；
2. **边缘外部字段遗漏与控制字段误加**：遗漏了 `sender_dom`、`sender_fiber`、`avatar_alt`、`reply_to_username`、`reference_hint`、`restricted_text`、`panel_text` 等外部可控字符串，同时误将布尔/状态键 `"verified"` 放入了 `UNTRUSTED_UGC_KEYS`；
3. **零宽字符拆分闭合标签绕过**：`_CLOSING_TAG_RE` 仅匹配连续字面量 `</untrusted_douyin_content>`，外部评论若夹入零宽字符（如 `\u200b`、`\u200c`、`\u200d`、`\ufeff`）构造伪闭合标签或特殊角色分隔符变体，可能干扰下游解析。

### 轻量化约束与涉及模块
- `douyin_bot/runtime/io_contract.py`（纯函数修改控制在 ~35 行以内）
- `tests/test_open_source_hardening.py`

### 验收标准（纯离线可测）
1. 支持对映射型 UGC 容器键（如 `member_map`）内部的所有字符串 Value 递归执行 `wrap_untrusted_text`，补齐上述遗漏的次级外部可控字段，并将 `"verified"` 从 `UNTRUSTED_UGC_KEYS` 移除（确保绝不污染 `status`、`error`、`verified`、`aweme_id`、`cid`、`ledger_status` 等系统控制字段；同步更新旧单测中针对字符串 `"verified"` 的断言）。
2. 在边界净化阶段剥离或转义混入闭合标签与角色控制标记（`<|im_start|>` 等）中的零宽/不可见格式字符，构造至少 12 组对抗性 Payload 离线回归单测验证内部零未转义闭合边界。
<!-- ISSUE_END -->

<!-- ISSUE_START -->
TITLE: [Feature/UX] 构建轻量 O(1) 用户正排身份与互动记忆索引（双键归一、好友改名防失联与内联 user_ctx）
LABELS: enhancement, claimable, help-wanted, area: runtime, area: agent-skill
BODY:
### 背景与目标
抖音用户的展示昵称（`nickname`）易变且可能重名，而 `douyin-ctl` 为零常驻短进程：目前一旦白名单好友修改抖音昵称，就会同时触发**“上层 AI Agent 认不出老熟人”、“`allowed_chats` 按名白名单失效拦截”、“`read-chat` / `say` 按原名找不到会话”**三重体验断裂。
与此同时，上层 Agent（如 Muse `MEMORY.md`）擅长维护非结构化语义印象，不适合充当高频精确 ID 映射表。在本地 `state.db` 内维护一个**类正排索引 / 持久化哈希表的超轻量确定性用户记忆层**，即可用 `<0.2ms` 的 $O(1)$ 主键点查完成跨私聊、群聊、通知与作品页的身份对齐。

### 架构与轻量化设计约束（核心代码控制在 ~220 行纯标准库内）
1. **探针补齐 3 个现成原型链 ID（`douyin_bot/js/chat_probe.js`）**：
   参照 `js/fiber_reader.js` 已验证的原型 getter，在 `chat_probe.js` 的 `readConversationFiber` 中补提 `to_user_id`（`toParticipantUserId`）与 `to_sec_uid`（`toParticipantSecUserId`），在 `readMessageFiber` 中补提 `sec_sender`（`secSender`）。
2. **`WITHOUT ROWID` 双键归一正排表（`douyin_bot/runtime/user_index.py` + `db.py`）**：
   - 在 `state.db` 新增聚簇主键表 `user_profiles(user_key PRIMARY KEY, uid, sec_uid, conv_short_id, nickname, prev_nicknames_json, relation, interact_count, last_interactions_json, agent_memo, first_seen_at, updated_at) WITHOUT ROWID` 与二级索引表 `user_aliases(alias_kind, alias_val, user_key, PRIMARY KEY(alias_kind, alias_val)) WITHOUT ROWID`；
   - 自动解决群聊常见 `uid` 与作品页常见 `sec_uid` 的异构分裂：首次仅见其一时分配稳定 `user_key`，后续在私聊/评论同时观测到 `(uid, sec_uid)` 时自动原子归并同一实体，环形保留最近 5 个曾用昵称。
3. **严格准入漏斗（零路人垃圾落盘，严守反爬虫最小化原则）**：
   - **绝不记录**刷流（`feed` / `hotboard` / `search`）或围观热评（`comments`）中未发生双向关系的路人；
   - **仅在以下高价值时机自动入库更新**：① `allowed_chats` 白名单对象与 `check-inbox` / `read-chat` 中的私聊会话对象；② `notifications` 中向本账号发起互动（回复 / `@` / 点赞 / 关注）的用户；③ 本机执行写操作达 `CONFIRMED` 状态（`say`/`reply`、`comment`、`like`、`favorite`、`share`、`follow`）的目标用户；
   - 每个用户的互动历史仅保留最近 5 条定长紧凑指针（如 `{"ts": ..., "act": "comment", "target": "7000000000000000001"}`），`agent_memo` 严格限制在 120 字以内。
4. **三大无缝使用体验闭环**：
   - **零往返内联 `user_ctx`**：`check-inbox`、`read-chat`、`notifications`、`read` 返回 JSON 时，若命中已建档用户，自动内联附带紧凑 `user_ctx`（外部观测到的 `nickname` / `prev_nicknames` 必须受 `--wrap-untrusted` 包裹，与受控 `agent_memo` 严格分字段隔离防投毒）；
   - **好友改名不断联**：当 `read-chat`、`say`、`reply`、`share` 或 `guards.check_recipient_whitelist` 传入某熟人的**曾用昵称**（或 `@<user_key>`）时，若正排表已绑定该好友的 `uid` / `conv_short_id` 并记录了其最新展示昵称，自动对齐放行并路由至最新会话名；
   - **极简管理入口**：新增 `douyin-ctl user get|memo|list|forget` 支持按昵称/`uid`/`sec_uid` 点查、写入一句速记 `memo` 或彻底删除某用户记录。

### 验收标准（纯离线可测）
1. 离线单测完整覆盖：`uid` 与 `sec_uid` 异构先分后合归并、好友改昵称后白名单校验与会话名自动解析、刷流/路人热评零落盘准入断言、`--wrap-untrusted` 下 `prev_nicknames` 与 `agent_memo` 的边界隔离、以及 SQLite `ResourceWarning` 零泄漏。
2. 严守 `arch-guard.py` 与 `pii-check.py` 全部红线（零外部依赖、单测全部使用合成 ID 与脱敏占位昵称）。
<!-- ISSUE_END -->

<!-- ISSUE_START -->
TITLE: [Adapter/Canary] 增强 canary --dump-sanitized-fixture：对失败/降级项自动截取最小脱敏 DOM 骨架
LABELS: good first issue, claimable, help-wanted, contract-drift, area: adapter-js, area: testing
BODY:
### 背景与目标
抖音网页版不定期前端改版是影响长期稳定使用的最大外部变量。目前 `douyin-ctl canary --dump-sanitized-fixture <dir>` 可导出脱敏 JSON 巡检快照；若能在**常规巡检零额外开销**的前提下，仅在某项契约出现 `fail` 或 `degraded` 且显式指定导出夹具时，自动截取目标容器的最小脱敏 DOM 属性骨架（剥离全部业务文本，仅保留 `tagName` / `data-e2e*` / `role` / `aria-*` / SVG `viewBox` 层级结构），即可把前端改版的定位修复时间压缩到 5 分钟以内。

### 轻量化约束与涉及模块
- `douyin_bot/features/canary/runner.py`（控制在 ~80 行以内，不改常规 `canary` 执行耗时）
- `tests/test_canary.py`

### 验收标准（纯离线可测）
1. 任何导出文件在落盘前必须强制调用 `scan_text_for_pii(..., include_local_blocklist=True)` 校验，一旦命中疑似未脱敏内容立即中止落盘并报错。
2. 导出的目录内包含结构化 `manifest.json`（记录各检查项命中的 `Tier A/B/C/D` 证据层级、降级原因与合成 ID 摘要，绝不含真实原始 ID）及失败项的最小脱敏 HTML 骨架片段。
3. 基于 Mock CDP 响应编写完整离线单测覆盖正常、降级导出与 PII 阻断分支。
<!-- ISSUE_END -->
