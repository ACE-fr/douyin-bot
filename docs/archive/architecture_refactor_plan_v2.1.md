# douyin-bot 长期可维护架构重构与抗改版开工蓝图（v2.1 最终收敛开工版）

> **制定基线**：`douyin-bot`（commit `36bf8eb`｜全仓 32 文件 49,563 行｜`bin/` 核心代码 34,592 行｜离线单测 279 个 13,550 行｜零 Playwright 纯原生 CDP）  
> **版本状态**：**v2.1 双 Agent 交叉复核最终收敛定稿（可直接按 Phase 0 → Phase 4 顺序投喂开工）**  
> **核心目标**：**自用长期稳定优先，兼顾通用 Linux 与本地开发可移植性**——保留纯原生 CDP 零常驻轻量底座，通过**分层包化 + 双域差异化信源（XHR 主信源 / 受控 Fiber 内存态）+ 零 `Runtime.enable` 无痕 `callFunctionOn` JS 层 + 单一 `WriteWorkflowRunner` + 每日 `canary` 脱敏夹具回归**，将抖音前端改版后的修复半径压缩到单文件分钟级，并一举根除现存 6 类线上实锤缺陷。

---

## 0. 架构收敛决策记录（v1 → v2 → v2.1 最终拍板）

经过两轮全量源码交叉复核，以下架构分歧与隐蔽工程坑已全部收敛拍板，施工期间不再摇摆：

| 决策项 | 最终收敛定案（v2.1 唯一口径） | 核心工程依据 |
| :--- | :--- | :--- |
| **1. Tier 2 失效策略** | **砍掉跨进程 `guarded-act` 与 `fallback_tokens` 表**；所有命令失败统一输出结构化诊断并安全停泊，由每日只读 `canary` 预警单点修表 | 右键菜单、`@` 浮窗、转发面板均为失焦即逝的瞬态 UI，且 `work` Tab `finally` 必停泊 `about:blank`，跨 SSH 释放锁期间必毁现场 |
| **2. 双 Tab 主信源划分** | **`work` Tab 以被动 XHR JSON 为唯一主信源**；常驻 **`chat` Tab 采用 `[data-e2e]` 容器锚点 + 单点受控 `fiber_reader.js` 读内存 props + 无类名结构兜底** | `chat` Tab 常驻不刷新（短连接附着不重发历史 XHR），且 `imapi.douyin.com` 大量走二进制 Protobuf；读已解码的 React 内存 props 可彻底摆脱 20+ 个 CSS Modules 类名 |
| **3. 信号仲裁权重** | **废除 RGB 像素颜色一票否决**，确立 `XHR JSON > data-e2e/ARIA > 受控 Fiber > 视觉辅助`；颜色/SVG path 差异仅记 `degraded` 告警 | 现 `douyin_react.py:559-671` 将白/红/黄 RGB 设为同权否决，浅色主题、渐变色或多 1 条装饰 path 即误判 `dom_color_conflict` 全挂 |
| **4. `callFunctionOn` 上下文与反爬红线** | **严禁启用 `Runtime.enable`**！无 `object_id` 时在 `CDPClient` 内通过 `Runtime.evaluate("globalThis", returnByValue=False)` **懒缓存 `globalThis` 的 `objectId`**（导航或报 `-32000` 时自动刷新一次），再统一走 `Runtime.callFunctionOn` 结构化 `arguments` 传参 | CDP 协议要求 `Runtime.callFunctionOn` 必填 `objectId` 或 `executionContextId`；而开启 `Runtime.enable` 是字节 `secsdk` 等反爬检测 CDP 的头号特征向量（全仓现代码零 `Runtime.enable`，必须保持！） |
| **5. `say` / `reply` 幂等键策略** | **废除 `minute_bucket` 自动哈希幂等**。`reply` 与 `say` 均支持 `--task-id`：`MUSE_SKILL.md` 强制要求上层 Agent 显式传确定性 `--task-id`（严格幂等）；人工 CLI 未传时自动生成 `auto_<uuid>` 仅作 5 态账本审计留痕与熔断记账 | 分钟桶在跨秒边界（`00:59 → 01:02`）重试会漏防重，而在正常聊天 1 分钟内连发两句“好的”又会被误拦截 |
| **6. `reply` / `say` 分模态防乐观假阳性验真** | 废除 `document.body.innerText.includes`，按**纯文本 / 纯图片 / 图文混合**分模态验真，且强制核验**末尾气泡相对发送前快照新增 + 无红色失败感叹号 + 无拒绝/限流 Toast** | 纯发图时输入框本就为空；抖音发文字会先乐观清空输入框并插气泡，遇非互关/拉黑限制后才在气泡旁出红叹号或 Toast |
| **7. 文件拆分粒度与防御逻辑保护** | 软目标单文件 **`500–850` 行**（按职责自然拆分，如 `share/{popover,card_share}.py`），**严禁为凑行数删减既有真机防御分支** | 硬卡 `<=700` 行极易诱导 Coding Agent 删掉短链跳图文回填、`捎句话`翻转、粘滞搜索态退出、二段遮挡滚屏等实战护栏 |
| **8. 环境变量过渡策略** | **拍板保留 `config.py` 单点 15 行 `SEESTARS_*` 只读弃用回退**（命中仅向 `stderr` 打单次告警）；新部署与文档全切 `DOUYIN_BOT_*`，线上稳定运行 2 周后再移除回退 | 仅 15 行集中代码即可杜绝云端 Meta Muse 会话或存量 crontab 漏改变量引发的状态库指空断联 |

---

## 1. 现状量化基线与必除实锤缺陷清单

### 1.1 代码规模与前端耦合基线（基于 AST 静态扫描）

| 模块文件 | 总行数 | 顶层函数/类 | 内嵌裸 JS（块数 / 行数） | `querySelector(All)` | `eval_js(f"...")` |
| :--- | :---: | :---: | :---: | :---: | :---: |
| `bin/douyin_read.py` | 6,544 | 96 函数 / 2 类 | 31 块 / 995 行 | 100 处 | 3 处 |
| `bin/douyin_browse.py` | 6,146 | 78 函数 / 3 类 | 34 块 / 933 行 | 101 处 | 11 处 |
| `bin/douyin_react.py` | 4,538 | 40 函数 / 1 类 | 16 块 / 285 行 | 44 处 | 8 处 |
| `bin/douyin_comment.py` | 4,320 | 55 函数 / 2 类 | 40 块 / 689 行 | 100 处 | 20 处 |
| `bin/douyin_share.py` | 4,143 | 40 函数 / 1 类 | 26 块 / 644 行 | 42 处 | 10 处 |
| `bin/douyin_cdp.py` | 3,166 | 70 函数 / 2 类 | 27 块 / 432 行 | 40 处 | 5 处 |
| `bin/douyin_chat.py` | 2,562 | 40 函数 / 0 类 | 38 块 / 708 行 | 86 处 | 11 处 |
| `bin/douyin-ctl.py` | 2,196 | 47 函数 / 0 类 | 15 块 / 331 行 | 22 处 | 6 处 |
| 其余辅助脚本与 `tests/` | 15,948 | 279 个离线单测 | `video-digest.py` 2 块 / 30 行 | — | — |
| **全仓合计** | **49,563** | — | **229 块 / 5,047 行裸 JS** | **535+ 处** | **74 处** |

### 1.2 重构必须根除的 6 类现存线上实锤 Bug

1. **新机器初始化必崩缺表 Bug + SQLite 并发配置分裂**：
   - `bin/douyin_cdp.py:1084` 的 `STATE_SCHEMA_SQL` 仅创建了 `patrol_state`、`events`、`write_fuse_log`，漏建了 `allowed_chats` 与 `send_log`；在全新 Linux 机器上首次运行 `douyin-ctl.py status`（`bin/douyin-ctl.py:571`）必抛 `sqlite3.OperationalError: no such table: allowed_chats`。
   - 全库未开启 `PRAGMA journal_mode=WAL`；`douyin_cdp.py:1115` 未设 `PRAGMA busy_timeout`，与 `douyin_actions.py:78`（`10000ms` + `BEGIN IMMEDIATE`）分裂；`bin/seestars-watchdog.sh:27` 存在 Shell 字符串拼接写库；`db_set_state`（`douyin_cdp.py:1152`）写库异常静默 `pass`。
2. **`douyin_react.py` 脆弱视觉特征一票否决与固定下标偏移**：
   - `bin/douyin_react.py:127-140, 258-281, 559-700` 将纯白/红/黄 RGB 阈值与非白 SVG `<path>` 条数（`<=2`）设为同权一票否决，颜色异常时无视一致的 `aweme/detail` XHR 与 `data-e2e-state` 直接报 `EXIT_DOM_DRIFT(4)`。
   - `bin/douyin_react.py:155-183, 783-855, 1931-1957` 硬编码分享按钮兄弟偏移 `-3` / `-1`、`svg[viewBox="0 0 90 94"]`、`svg[viewBox="0 0 20 20"]` 与 `d.startsWith('M7.646')`。
3. **3 份 `read_and_stop_playback` 连播状态枚举分裂 + Tab 管理双套重复**：
   - `bin/douyin_cdp.py:3108` 仅匹配 `"video-player-auto-play-on"`；`bin/douyin_comment.py:1363` 仅匹配 `"video-player-auto-playing"`；仅 `bin/douyin_read.py:561` 同时兼容两者。
   - `bin/douyin-ctl.py:62-164, 827` 与 `bin/douyin_cdp.py:2465-2660` 维护了两套重复的 `get_page_tab` / `create_page_tab` / `park_work` 封装。
4. **7 套 `NetworkCapture` 补丁失步 + `CDPClient.events` 无界膨胀**：
   - 7 个独立捕获类中，仅 `HotboardNetworkCapture`（`douyin_browse.py:2080`）在 `loadingFinished` 即时拉取响应体防 8MB 环形缓冲驱逐；仅 `ShareNetworkCapture`（`douyin_share.py:772`）处理了二进制响应体驱逐；仅 `ReactNetworkCapture`（`douyin_react.py:1468`）过滤了 `OPTIONS` 预检请求。
   - `CDPClient.events`（`douyin_cdp.py:2238`）为无界 `list`；`engage`（`douyin_browse.py:5460`）对同一作品多步互动重复建断 WebSocket 连接。
5. **`cmd_reply`（`reply` / `say`）绕过 5 态幂等账本 + 假阳性验真 + 错误退出码**：
   - `bin/douyin-ctl.py:1253-1563` 未接入 `douyin_actions` 幂等账本；使用 `document.body.innerText.includes(probe_text)` 配合 `http_ok is None` 假阳性验真；发送未确认时误返退出码 `3`（误触发 `docs/MUSE_SKILL.md` 验证码人工告警，应返 `6` `UNKNOWN_NEED_AUDIT` 或 `4`）。
6. **硬编码混淆 Hash、Draft.js 死锁、绝对视口坐标、风控分叉与同步脚本漏项**：
   - `bin/douyin_browse.py:3975, 4156, 4163` 硬编码 Webpack 混淆类名 `.zO7imT_G`、`.dGX2pCQi`。
   - `bin/douyin_comment.py:1965-2670` 强校验已停更的 `.public-DraftEditor-content`。
   - 多处写死 `1280x720` 坐标（`r.left > 1000`、`r.left > 700`、`POPOVER_UPWARD_SAFE_TOP = 540.0`、`HEADER_SAFE_TOP` 68 vs 72）；`check_safety` 与 `check_page_health` 分叉。
   - `scripts/sync-to-pi.sh`（L25/L105/L132/L198/L212）与 `scripts/sync-from-pi.sh`（L85/L110）写死 `/var/lib/seestars` 且仅同步/提交 `bin` 与 `tests`，漏掉新包 `douyin_bot/` 与 `pyproject.toml`。

---

## 2. 不可违背的 7 条架构红线（Non-Negotiable Invariants）

1. **零重依赖与边缘低耗红线**：核心运行时仅依赖 `websocket-client>=1.6.0` 与 Python 3.11+ 标准库，**严禁引入 Playwright / Puppeteer / Selenium / Node.js 常驻守护进程**（Node 仅作为开发机可选离线 `node --check` 语法检查工具，树莓派运行时零 Node 依赖）。
2. **全量写门禁与 5 态幂等账本收口红线**：
   - **所有**写操作（`like`、`favorite`、`comment-like`、`comment`、`follow`、`share`、`reply`/`say`、`chat-react`、`chat-recall`）统一走 `WriteWorkflowRunner`、安全闸与 SQLite 5 态幂等账本。
   - 写前定位失败保持账本未派发并返回 exit `4` 后安全停泊；写动作已派发但验真未决强制置 `UNKNOWN_NEED_AUDIT` 并返回 exit `6`，严禁自动重试点击。
3. **零 `Runtime.enable` 与零 `window` 痕迹的 JS 执行红线（核心反爬护栏）**：
   - **严禁调用 `Runtime.enable`**（规避 V8 Inspector Console/Getter 序列化反爬陷阱），**严禁调用 `Page.addScriptToEvaluateOnNewDocument` 或向 `window` 挂载任何全局变量**。
   - 浏览器端 JS 统一抽离为 `douyin_bot/js/*.js` 纯匿名函数 `function(args) { ... }`，通过 `CDPClient.call_js_fn()` 基于懒缓存的 `globalThis` `objectId`（或目标 DOM 节点 `objectId`）调用 `Runtime.callFunctionOn` 结构化传参；**严禁新增 `eval_js(f"...")` 字符串源码拼接**。
4. **分级证据仲裁红线（严禁视觉颜色否决协议真源）**：
   - 状态判定与结果验真严格遵循：`Tier A 被动 XHR JSON 权威字段` > `Tier B data-e2e / ARIA 状态属性` > `Tier C 受控 fiber_reader.js 内存 props` > `Tier D 容器相对几何与视觉颜色辅助`。
   - 当 Tier A 或 Tier B 明确时，Tier D 视觉颜色/SVG path 差异仅记 `degraded_warning`，**绝不一票否决**。
5. **真机防御逻辑零删减红线**：
   - 模块拆分按职责自然内聚（单文件软目标 `500–850` 行），**严禁为了压缩行数而删减或简化既有真机踩坑沉淀的防御逻辑**（包括但不限于：短链重定向 `aweme_id` 账本回填、顶栏遮挡二段滚屏补偿、自动连播双状态关闭、`/chat` 粘滞搜索态自动退出、分享按钮翻转为「捎句话」判定、`imapi` 二进制响应容错、个人主页 SSR 死按钮水合轮询等）。
6. **CLI 管道、退出码与双 Tab 物理停泊契约红线**：
   - `stdout` 恒为严格单对象 JSON，心跳与弃用告警仅写 `stderr`；严格遵守退出码 `0 / 2 / 3 / 4 / 5 / 6 / 75`。
   - `chat` Tab 专守 `/chat` 不刷新，`work` Tab `finally` 必停播静音并停泊回 `about:blank`（显式 `--keep-page` 或 `engage` 子步中间态除外）。
7. **行为单测 100% 保绿与平滑环境切换红线**：
   - 现有 279 个离线单测的**业务行为断言 100% 保持通过**；模块拆分时同步对齐 `unittest.mock.patch` 路径，并将旧测试中锁死 `.ConversationItem*` 等源码字面量的白盒断言升级为 `tests/fixtures/` 脱敏夹具契约断言。
   - `douyin_bot/runtime/config.py` 单点保留 15 行 `SEESTARS_*` 只读弃用回退（输出单次 `stderr` 提示），确保升级零断联。

---

## 3. 目标分层架构与目录布局

### 3.1 系统分层架构图

```mermaid
flowchart TD
    Agent["上层 AI Agent (Meta Muse / 本地调度)"]
    CLI["bin/douyin-ctl.py 统一 CLI 入口 (stdout 纯 JSON / stderr 心跳)"]
    Facade["bin/douyin_*.py 薄重导出门面 (外部脚本与历史导入兼容)"]

    subgraph Runtime["douyin_bot/runtime/ 站点无关受控 CDP 运行时内核"]
        Config["config.py: DOUYIN_BOT_* 配置 + SEESTARS_* 15行只读回退 + 系统探测"]
        DB["db.py: SQLite 全量6表初始化 + WAL 模式 + busy_timeout=10000"]
        CDP["cdp.py: CDPClient (有界 deque + 懒缓存 globalThis call_js_fn, 禁 Runtime.enable) + 统一双Tab管理"]
        NetTap["network.py: 7合1 CDPNetworkTap (loadingFinished即时拉取 / OPTIONS过滤 / 二进制安全跳过)"]
        Guards["guards.py: 账号指纹锁 / 退避冷却 / 熔断桶 / 敏感词 / allowed_chats 白名单"]
        Ledger["ledger.py: SQLite 5态幂等账本 (--task-id 严格幂等 + 手动 CLI auto_uuid 审计)"]
        Safety["safety.py: 只读 check_safety (含 secsdk) + 3合1 stop_playback (双连播枚举)"]
        Workflow["workflow.py: WriteWorkflowRunner 12步写生命周期引擎 + 单会话 engage"]
        Diag["diag.py: <65KB 自适应诊断图 + pii-check 门禁脱敏夹具导出"]
    end

    subgraph JS["douyin_bot/js/ 无痕匿名纯函数库 (Runtime.callFunctionOn 结构化传参)"]
        LocatorJS["locator.js: 作用域多级定位 / 动态顶栏高度 / 视口比例几何 / 遮挡检测"]
        FiberJS["fiber_reader.js: 唯一受控 React Fiber props 提取器 (深度25 / 异常显式标记)"]
        ComposerJS["composer.js: 通用富文本适配器 (Draft.js / Lexical / Slate / contenteditable)"]
        SafetyJS["safety.js: 可见验证码 / 登录框 / 失败红叹号 / Toast 提取"]
        ChatJS["chat_probe.js: /chat 会话列表与消息快照增量提取 (data-e2e + Fiber + 结构兜底)"]
        MediaJS["media_probe.js: 媒体停播静音 / 连播双状态关闭 / 详情栏状态探测"]
    end

    subgraph Adapter["douyin_bot/adapters/douyin/ 抖音前端与协议契约唯一真源"]
        Sel["selectors.py: 声明式 SelectorSpec 注册表 (零混淆Hash / 零绝对像素)"]
        Api["endpoints.py: /aweme 与 /im 路由正则及 JSON Schema 纯函数解析器"]
        Err["errors.py: DOUYIN_ERROR_MAP + 限流/限评/拒收 Toast 分类器"]
        Evid["evidence.py: 分级证据仲裁器 (XHR > data-e2e/ARIA > Fiber > 视觉辅助)"]
        CanarySpec["canary_spec.py: 只读金丝雀探针页面与分级断言清单"]
    end

    subgraph Features["douyin_bot/features/ 按职责内聚业务模块 (软目标 500-850 行)"]
        ReadMod["read/: aweme.py / media.py / comments.py / replies.py"]
        BrowseMod["browse/: feed.py / discovery.py / social.py (单会话 engage)"]
        ReactMod["react/: work_react.py / comment_like.py"]
        CommentMod["comment/: publish.py / reply_modal.py"]
        ChatMod["chat/: inbox.py / messages.py / actions.py (分模态防乐观假阳性验真)"]
        ShareMod["share/: popover.py / card_share.py"]
        CanaryMod["canary/: runner.py"]
    end

    Browser["本地 Chromium CDP (127.0.0.1:9222 | chat Tab + work Tab)"]
    State["~/.local/share/douyin-bot/ (state.db WAL / send.env / patrol.lock)"]

    Agent --> CLI
    CLI --> Features
    Facade --> Features
    Facade --> Runtime
    Features --> Adapter
    Features --> Runtime
    Adapter --> JS
    Runtime --> JS
    Runtime --> Browser
    Runtime --> State
```

### 3.2 目标目录结构

```text
douyin-bot/
├── pyproject.toml                     # 新增：标准 Python 包元数据（仅依赖 websocket-client>=1.6.0）
├── douyin_bot/                        # 核心 Python 包
│   ├── __init__.py
│   ├── runtime/                       # 站点无关受控 CDP 运行时内核
│   │   ├── config.py                  # DOUYIN_BOT_* 配置（含 SEESTARS_* 15行只读弃用回退）+ 系统探测
│   │   ├── db.py                      # 统一 SQLite 连接工厂（WAL + busy_timeout=10000）与全量 6 表 Schema
│   │   ├── cdp.py                     # CDPClient（deque 有界队列 + 懒缓存 globalThis call_js_fn）+ 统一双 Tab 路由/停泊
│   │   ├── lock.py                    # 跨平台祖先 PID 检测（/proc 优先，ps 回退兼容 macOS）与文件锁协同
│   │   ├── network.py                 # 7合1 CDPNetworkTap（loadingFinished 即时拉取、OPTIONS 过滤、二进制跳过）
│   │   ├── safety.py                  # 统一只读 check_safety（含 secsdk）+ 3合1 stop_playback（双连播枚举）
│   │   ├── guards.py                  # 账号指纹锁、退避冷却、写熔断桶、敏感词、allowed_chats 白名单
│   │   ├── ledger.py                  # SQLite 5 态幂等账本（显式 task_id 严格幂等 + 手动 CLI auto_uuid 审计）
│   │   ├── interact.py                # AXTree(@eN) 快照、拟人鼠标/滚轮轨迹、动态顶栏二段遮挡补偿
│   │   ├── workflow.py                # WriteWorkflowRunner 12 步写生命周期引擎 + 单会话复用上下文
│   │   ├── diag.py                    # <65KB 自适应诊断图 + pii-check 强门禁脱敏 DOM/XHR 夹具导出
│   │   └── io_contract.py             # out_json、emit_heartbeat、TaskBudget、标准退出码常量
│   ├── js/                            # 独立无痕前端匿名纯函数（支持 node --check 离线语法校验）
│   │   ├── locator.js                 # 作用域多级选择器解析、动态顶栏高度、相对视口几何、elementFromPoint 遮挡
│   │   ├── fiber_reader.js            # 唯一受控 React Fiber props 读取器（默认深度 25，显式返回命中元数据）
│   │   ├── composer.js                # 通用富文本输入/清空/焦点校验（兼容 Draft.js / Lexical / Slate / contenteditable）
│   │   ├── safety.js                  # 可见验证码（含 secsdk）、登录框、页面 Toast、消息发送失败红叹号检测
│   │   ├── chat_probe.js              # /chat 会话列表、未读徽标（排除火花）、消息快照与气泡增量提取
│   │   └── media_probe.js             # 音视频暂停静音、自动连播双状态检测与关闭、详情栏状态读取
│   ├── adapters/
│   │   └── douyin/                    # 抖音前端与协议契约唯一真源
│   │       ├── selectors.py           # 声明式 SelectorSpec 注册表（零混淆 Hash / 零 1280x720 绝对像素）
│   │       ├── endpoints.py           # /aweme/v1/web/* 与 /im/* 接口匹配及 JSON 字段纯函数解析器
│   │       ├── errors.py              # DOUYIN_ERROR_MAP、Toast 限流/限评/拉黑拒收分类器
│   │       ├── evidence.py            # 分级证据仲裁器（XHR > data-e2e/ARIA > Fiber > 视觉辅助）
│   │       └── canary_spec.py         # 只读金丝雀探针目标页与契约健康度断言清单
│   └── features/                      # 按职责内聚业务模块（软目标 500–850 行，保留全部真机防御分支）
│       ├── read/
│       │   ├── aweme.py               # 视频/图文/长文 XHR 主信源解析与章节/原生字幕提取
│       │   ├── media.py               # ffmpeg 网格拼图与低码率单声道音轨按需提取
│       │   ├── comments.py            # 一级评论列表 XHR 捕获驱动巡检
│       │   └── replies.py             # 楼中楼展开与二级回复抓取
│       ├── browse/
│       │   ├── feed.py                # 推荐/关注/朋友顺序拟人刷流 + /hot 热榜
│       │   ├── discovery.py           # search / profile / notifications（清退 .zO7imT_G 与 .dGX2pCQi）
│       │   └── social.py              # follow + 单 CDPClient 会话复用的 engage 编排
│       ├── react/
│       │   ├── work_react.py          # 作品点赞/收藏（WriteWorkflowRunner + evidence 分级仲裁）
│       │   └── comment_like.py        # 评论点赞与 --verify-persist 核验（comment-item 作用域定位）
│       ├── comment/
│       │   ├── publish.py             # 一级评论发布（接入通用 composer.js，彻底解耦 Draft.js）
│       │   └── reply_modal.py         # 指定评论回复与模态框追查
│       ├── chat/
│       │   ├── inbox.py               # check-inbox / dm-user（粘滞搜索态退出 + SSR 死按钮水合轮询完整保留）
│       │   ├── messages.py            # read-chat 消息提取与向上惯性滚屏历史加载
│       │   └── actions.py             # reply/say（5态账本 + 分模态防乐观假阳性验真）、chat-react、chat-recall
│       ├── share/
│       │   ├── popover.py             # 分享悬浮窗定位、动态视口方向判断、好友搜索与唯一匹配防御
│       │   └── card_share.py          # 站内卡片发送验真（「捎句话」翻转/imapi 200/Toast）与跨 Tab 附言跟进
│       └── canary/
│           └── runner.py              # douyin-ctl.py canary 只读巡检与脱敏夹具落盘
├── bin/                               # CLI 入口 + 薄兼容门面（全部 #!/usr/bin/env python3）
│   ├── douyin-ctl.py                  # 纯路由主 CLI 入口（合并重复 Tab 函数至 runtime/cdp.py，新增 canary）
│   ├── douyin_cdp.py                  # 薄门面 -> douyin_bot.runtime.*
│   ├── douyin_actions.py              # 薄门面 -> douyin_bot.runtime.ledger
│   ├── douyin_read.py                 # 薄门面 -> douyin_bot.features.read.*
│   ├── douyin_browse.py               # 薄门面 -> douyin_bot.features.browse.*
│   ├── douyin_react.py                # 薄门面 -> douyin_bot.features.react.*
│   ├── douyin_comment.py              # 薄门面 -> douyin_bot.features.comment.*
│   ├── douyin_chat.py                 # 薄门面 -> douyin_bot.features.chat.*
│   ├── douyin_share.py                # 薄门面 -> douyin_bot.features.share.*
│   ├── healthcheck.py
│   ├── video-digest.py
│   ├── run-with-lock.sh
│   ├── watchdog.sh                    # 通用化 + 参数化 SQL（seestars-watchdog.sh 改为薄转发包装脚本）
│   ├── seestars-watchdog.sh
│   ├── backup.sh                      # 通用化（保留 seestars-backup.sh 薄包装或迁移指引）
│   ├── vnc-qr-helper.sh
│   └── xdg-open
├── config/
│   ├── chromium-flags.linux.txt
│   ├── chromium-flags.rpi5.txt
│   └── send.env.example
├── scripts/
│   ├── sync-to-pi.sh                  # 修复锁路径/send.env/py_compile/git add 覆盖 douyin_bot 与 pyproject.toml
│   ├── sync-from-pi.sh                # 修复 git archive 与 rsync 列表覆盖 douyin_bot 与 pyproject.toml
│   ├── migrate-pi5.sh                 # Pi 5 零停机平滑迁移脚本
│   └── pii-check.py
└── tests/
    ├── test_douyin_*.py               # 现有 7 个业务行为测试集
    ├── test_runtime_core.py           # 新增：SQLite 全表/WAL、call_js_fn 懒缓存、NetworkTap、WriteWorkflowRunner 测试
    ├── test_selectors_and_fixtures.py # 新增：JS 语法校验（node --check / 静态平衡）+ 真实脱敏 DOM/XHR 夹具回归
    ├── test_canary.py                 # 新增：金丝雀分级健康度与 PII 脱敏导出门禁测试
    └── fixtures/                      # 新增：通过 pii-check.py 门禁的真实脱敏 HTML 子树与 XHR JSON 样本
```

### 3.3 环境变量规范与 15 行单点只读回退表

仅在 `douyin_bot/runtime/config.py` 的 `_read_env(primary, legacy=None)` 单点保留 `SEESTARS_*` 只读回退（进程生命周期内同一旧变量最多向 `stderr` 打印 1 次 `[douyin-bot] DEPRECATED env ...`）：

| 新统一环境变量（主） | 只读兼容旧变量（`config.py` 单点回退） | 默认值（通用 Linux） |
| :--- | :--- | :--- |
| `DOUYIN_BOT_STATE_DIR` | `SEESTARS_STATE_DIR` | `~/.local/share/douyin-bot` |
| `DOUYIN_BOT_BIN_DIR` | `SEESTARS_BIN_DIR` | `Path(__file__).resolve().parents[2] / "bin"` |
| `DOUYIN_BOT_TMP_DIR` | `SEESTARS_TMP_DIR` | `/tmp/douyin-bot` |
| `DOUYIN_BOT_CDP_HTTP` | `SEESTARS_CDP_HTTP` | `http://127.0.0.1:9222` |
| `DOUYIN_BOT_LOCKFILE` | `SEESTARS_LOCKFILE` | `${DOUYIN_BOT_STATE_DIR}/patrol.lock` |
| `DOUYIN_BOT_ALLOW_SEND` | `SEESTARS_ALLOW_SEND` | `0`（默认 `dry-run` 禁发） |
| `DOUYIN_BOT_SELF_NICKNAME` | `DOUYIN_SELF_NICKNAME` | 空（从 `send.env` 读取） |
| `DOUYIN_BOT_EXTRA_SENSITIVE_REGEX` | `SEESTARS_EXTRA_SENSITIVE_REGEX` | 空 |
| `DOUYIN_BOT_FUSE_LIKE_24H` 等 6 项 | `SEESTARS_FUSE_*` | `80 / 40 / 20 / 15 / 30 / 60` |
| `DOUYIN_BOT_LOCKED` | `DOUYIN_*_LOCKED`（5 个旧重入标记） | 空 |
| `DOUYIN_BOT_LOG_DIR` | — | `${DOUYIN_BOT_STATE_DIR}/logs` |
| `DOUYIN_BOT_CHROMIUM_SERVICE` | — | 空（未配置时直接探测 CDP HTTP `/json/version`） |

---

## 4. 抗前端改版核心机制详细契约

### 4.1 零 `Runtime.enable` 的 `CDPClient.call_js_fn` 协议细节

为同时满足 **CDP `Runtime.callFunctionOn` 必填 `objectId` 约束** 与 **反爬禁止开启 `Runtime.enable` 红线**，`douyin_bot/runtime/cdp.py` 必须按如下机制实现：

```python
class CDPClient:
    def __init__(self, ...):
        self._global_obj_id: Optional[str] = None
        self.events: Deque[Dict[str, Any]] = collections.deque(maxlen=2000)

    def _get_global_object_id(self, force_refresh: bool = False) -> str:
        if self._global_obj_id and not force_refresh:
            return self._global_obj_id
        # 仅取 globalThis 引用句柄（本地回环耗时 <1ms），绝不调用 Runtime.enable！
        res = self.call("Runtime.evaluate", {"expression": "globalThis", "returnByValue": False})
        obj_id = ((res or {}).get("result") or {}).get("objectId")
        if not obj_id:
            raise RuntimeError(f"Failed to resolve globalThis objectId: {res}")
        self._global_obj_id = obj_id
        return obj_id

    def navigate(self, url: str, timeout: float = 15.0) -> Dict[str, Any]:
        self._global_obj_id = None  # 页面导航主动失效旧上下文句柄
        return self.call("Page.navigate", {"url": url}, timeout=timeout)

    def call_js_fn(
        self,
        fn_declaration: str,
        args: Optional[Dict[str, Any]] = None,
        object_id: Optional[str] = None,
        timeout: float = 15.0,
    ) -> Any:
        target_obj = object_id or self._get_global_object_id()
        call_params = {
            "objectId": target_obj,
            "functionDeclaration": fn_declaration,
            "arguments": [{"value": args or {}}],
            "returnByValue": True,
            "awaitPromise": True,
        }
        try:
            res = self.call("Runtime.callFunctionOn", call_params, timeout=timeout)
        except RuntimeError as exc:
            # 若跨导航/局部文档重建导致缓存的 globalThis objectId 失效（CDP -32000），自动刷新重试一次
            if object_id is None and ("Cannot find context" in str(exc) or "Cannot find object" in str(exc) or "-32000" in str(exc)):
                call_params["objectId"] = self._get_global_object_id(force_refresh=True)
                res = self.call("Runtime.callFunctionOn", call_params, timeout=timeout)
            else:
                raise
        if "exceptionDetails" in res:
            raise RuntimeError(f"JS execution error: {res['exceptionDetails']}")
        return (res.get("result") or {}).get("value")
```

### 4.2 双域差异化信源与声明式定位器（`SelectorSpec`）

1. **`work` Tab**：由 `CDPNetworkTap` 被动捕获 `/aweme/v1/web/*` JSON 作为主信源；定位器支持 `scope_key` 父容器作用域（例如评论点赞限定在目标 `[data-e2e="comment-item"]` 容器内查找按钮，彻底告别全局 `svg[viewBox="0 0 20 20"]` 与 `d.startsWith('M7.646')`）。
2. **`chat` Tab**：以 `[data-e2e="conversation-item"]` 和消息列表容器为锚点，优先经 `js/fiber_reader.js` 提取内存 `conversation` / `message` 对象（`serverId`、`isFromMe`、`bizType`、`unreadCount`），辅以零类名的结构/几何兜底（并记录 `degraded_via`）。
3. **清退硬编码像素与混淆 Hash**：清除 `.zO7imT_G`、`.dGX2pCQi`、`detail_bar_offset_from_share: -3/-1` 以及 `r.left > 1000` / `POPOVER_UPWARD_SAFE_TOP = 540.0`，全部改为容器作用域或 `window.innerWidth` / `window.innerHeight` 相对比例 + 动态实测 `#douyin-header` 高度。

### 4.3 通用富文本适配器（`js/composer.js`）与 `reply`/`say` 分模态验真规范

1. **多引擎富文本输入（`js/composer.js`）**：按 `[role="textbox"][contenteditable="true"]` → `[data-lexical-editor="true"]` → `[data-slate-editor="true"]` → `.public-DraftEditor-content[contenteditable="true"]` → 普通 `contenteditable="true"` / `textarea`（排除 `placeholder*=/搜索/`）探测，彻底解除评论区对 Draft.js 的死绑定。
2. **`reply` / `say` 幂等键规则**：
   - `reply` 与 `say` 均接受可选 `--task-id <id>`；`docs/MUSE_SKILL.md` 规范上层 AI Agent 调用写命令时**必须显式传入确定性 `--task-id`**（享受完整跨重试防重保护）。
   - 人工 CLI 未传 `--task-id` 时，自动生成 `auto_<uuid4_hex[:12]>` 作为单次运行键写入 5 态账本（完整留存 `SENDING -> CONFIRMED / UNKNOWN_NEED_AUDIT` 审计轨迹并计入熔断桶，不使用分钟桶猜测）。
3. **`reply` / `say` 分模态防乐观假阳性验真（彻底替代 `document.body.innerText.includes`）**：
   发送动作触发前，先通过 `chat_probe.js` 记录基线快照 `(baseline_tail_msg_key, baseline_self_count, baseline_error_icon_count)`：
   - **模态 A — 纯文本（或引用/艾特 + 文本）**：
     1. 校验输入框已清空（`composer_cleared == true`）；
     2. 在确认窗口（2.5s–3.5s 轮询）内捕获到 IM 发送接口 HTTP 200（JSON `status_code == 0` 或 200 二进制响应）**或**消息列表末尾出现相对基线新增的本人气泡（Fiber `serverId` 就绪或非 loading 态）；
     3. **反向否决检查**：气泡旁**无新增发送失败红色感叹号图标**，且页面**无拒收/拉黑/非互关限发/限流 Toast**（若检出明确拒收 Toast 或红叹号，立即判 `FAILED_DEFINITE` 返回 exit `4`；若超时未见成功信号亦无明确失败信号，置 `UNKNOWN_NEED_AUDIT` 返回 exit `6`）。
   - **模态 B — 纯图片（`--image` 无文本）**：
     不校验 `composer_cleared`；要求捕获上传/发送接口 HTTP 200 + 消息列表末尾新增本人图片气泡（已完成上传态）+ 无新增红叹号与拒收 Toast。
   - **模态 C — 图文混合（`--image` + 文本）**：
     在同一 `WriteWorkflowRunner` 会话内先后执行图片阶段与文本阶段；若图片已确认送达但文本阶段未决，在账本 `detail` 中明确标记 `image_confirmed_text_unverified` 并置 `UNKNOWN_NEED_AUDIT`（exit `6`），防止上层盲目重发导致图片重复刷屏。

### 4.4 只读金丝雀探针（`canary`）与脱敏夹具闭环

- `douyin-ctl.py canary [--suite core|chat|work|all] [--sample-aweme <id_or_url>] [--dump-sanitized-fixture <dir>]`：零写操作巡检 `/chat`、`/hot` 与公开作品页，输出 `healthy` / `degraded` / `broken`（`broken` 返回 exit `4`）。
- `--dump-sanitized-fixture` 剥离全部个人敏感信息并将 19 位真实 ID 映射至合成区间 `7000000000000000001..7000000000000009999`，落盘前内存调用 `scripts/pii-check.py` 扫描函数，0 告警方可写入 `tests/fixtures/`。

---

## 5. 部署同步修复与 Pi 5 零停机平滑迁移

### 5.1 同步与运维脚本必改清单（Phase 0 一步到位）

1. **`scripts/sync-to-pi.sh` 5 处修复**：
   - `PI_ENV_FILE` 优先探测远端 `~/.local/share/douyin-bot/send.env`，不存在时回退 `/var/lib/seestars/send.env`；
   - 昵称预检正则同时认可 `^DOUYIN_BOT_SELF_NICKNAME=` 与旧 `^DOUYIN_SELF_NICKNAME=`；
   - 忙锁告警同时检查 `${DOUYIN_BOT_STATE_DIR}/patrol.lock` 与旧 `/var/lib/seestars/patrol.lock`；
   - `rsync` 与远端 `py_compile` 列表新增 `douyin_bot/`、`pyproject.toml`、`config/send.env.example`（编译检查覆盖 `bin/*.py`、`douyin_bot/**/*.py`、`scripts/*.py`）；
   - `--commit-remote` 的 `git add` 更新为 `git add douyin_bot bin tests pyproject.toml requirements.txt`。
2. **`scripts/sync-from-pi.sh` 同步覆盖修复**：
   - `ARCHIVE_PATHS` 与本地 `rsync` 回写循环同步纳入 `douyin_bot` 与 `pyproject.toml`（做远端路径存在性探测以兼容迁移前快照）。
3. **`bin/watchdog.sh` 参数化 SQL 与软链兼容**：
   - 原 `bin/seestars-watchdog.sh` 改为 `exec "$(dirname "$0")/watchdog.sh" "$@"` 薄包装，确保切换窗口期旧 crontab 不报错；写库全部改用 Python `sqlite3` `?` 参数化占位符。

### 5.2 树莓派 5 一次性平滑迁移命令剧本

```bash
# ===== 在 Raspberry Pi 5 上以运行用户执行（保留旧目录完整备份，1 分钟内可回滚） =====
set -euo pipefail

NEW_STATE="${HOME}/.local/share/douyin-bot"
OLD_STATE="/var/lib/seestars"
BACKUP_DIR="${HOME}/douyin-bot-migration-backup-$(date +%Y%m%d-%H%M%S)"

mkdir -p "${BACKUP_DIR}" "${NEW_STATE}/logs"
cp -a "${OLD_STATE}/state.db" "${BACKUP_DIR}/state.db.bak"
cp -a "${OLD_STATE}/send.env" "${BACKUP_DIR}/send.env.bak"
chmod 700 "${NEW_STATE}" "${BACKUP_DIR}"

cp -a "${OLD_STATE}/state.db" "${NEW_STATE}/state.db"
chmod 600 "${NEW_STATE}/state.db"

sed -E \
  -e 's/^SEESTARS_ALLOW_SEND=/DOUYIN_BOT_ALLOW_SEND=/' \
  -e 's/^DOUYIN_SELF_NICKNAME=/DOUYIN_BOT_SELF_NICKNAME=/' \
  -e 's/^SEESTARS_EXTRA_SENSITIVE_REGEX=/DOUYIN_BOT_EXTRA_SENSITIVE_REGEX=/' \
  -e 's/^SEESTARS_FUSE_/DOUYIN_BOT_FUSE_/' \
  -e 's/^SEESTARS_STATE_DIR=/DOUYIN_BOT_STATE_DIR=/' \
  -e 's/^SEESTARS_TMP_DIR=/DOUYIN_BOT_TMP_DIR=/' \
  -e 's/^SEESTARS_CDP_HTTP=/DOUYIN_BOT_CDP_HTTP=/' \
  -e 's/^SEESTARS_LOCKFILE=/DOUYIN_BOT_LOCKFILE=/' \
  "${OLD_STATE}/send.env" > "${NEW_STATE}/send.env"
chmod 600 "${NEW_STATE}/send.env"

grep -E '^[A-Z0-9_]+=' "${NEW_STATE}/send.env" | cut -d= -f1
```

---

## 6. 分阶段开工路线图（5 个 Phase，最终收敛版 Coding Agent Prompt）

**全局验收门禁**：每个 Phase 结束必须全绿通过 `py_compile` + `bash -n` +（自 Phase 2 起）`node --check douyin_bot/js/*.js` + 全量 `unittest`（`-W error::ResourceWarning`）+ `scripts/pii-check.py`。

---

### Phase 0：SQLite 全表与 WAL 加固、Linux/macOS 通用化、同步脚本升级与平滑环境切换

- **可直接投喂给 Coding Agent 的开工 Prompt**：
  ```text
  执行 douyin-bot v2.1 重构蓝图 Phase 0（SQLite 全表与 WAL 加固 + 通用化 + 同步脚本修复 + 平滑环境切换）：
  1. 新增标准 pyproject.toml（仅依赖 websocket-client>=1.6.0），将 bin/*.py 与 tests/*.py 首行 shebang 统一改为 #!/usr/bin/env python3。
  2. SQLite 全表补齐与 WAL 加固：
     - 在 STATE_SCHEMA_SQL 中补齐 allowed_chats 与 send_log 的 CREATE TABLE IF NOT EXISTS 定义，确保全新空数据库首次运行 douyin-ctl.py status 零报错。
     - 所有 SQLite 连接统一启用 PRAGMA journal_mode=WAL 与 PRAGMA busy_timeout=10000；将 db_set_state 静默 pass 改为向 stderr 输出错误告警。
  3. 环境变量切换与 15 行单点只读回退：
     - 全仓切换至 DOUYIN_BOT_*（默认状态目录 ~/.local/share/douyin-bot，临时目录 /tmp/douyin-bot）。
     - 仅在配置读取入口保留约 15 行 SEESTARS_* / DOUYIN_SELF_NICKNAME / DOUYIN_*_LOCKED 只读回退函数（命中旧变量时每进程仅向 stderr 打印单次弃用提示，绝不污染 stdout JSON）。同步更新 config/send.env.example 与 tests/。
  4. 跨平台与运维脚本加固：
     - get_ancestor_pids() 在 /proc 不可用时（如 macOS）回退使用 subprocess.run(["ps", "-o", "ppid=", "-p", str(pid)], ...)（禁用 shell=True）。
     - 消除 bin/douyin-ctl.py 与 bin/healthcheck.py 中的 shell=True；vcgencmd / free / systemctl 改为可选安全探测（缺失时读 /sys/class/thermal 或返回 null，未设 DOUYIN_BOT_CHROMIUM_SERVICE 时直接探测 CDP /json/version）。
     - 新增通用 bin/watchdog.sh（原 bin/seestars-watchdog.sh 改为 exec 调用 watchdog.sh 的薄包装），将 SQLite 字符串拼接写入修复为 python3 sqlite3 参数化占位符（?）写入。
     - 全面修复 scripts/sync-to-pi.sh（send.env 新旧路径探测、DOUYIN_BOT_SELF_NICKNAME 兼容、patrol.lock 路径、新增同步与 py_compile douyin_bot/ 及 pyproject.toml、--commit-remote 的 git add 补齐 douyin_bot 与 pyproject.toml）及 scripts/sync-from-pi.sh（兼容拉取 douyin_bot/ 与 pyproject.toml）；拆分 config/chromium-flags.{linux,rpi5}.txt；新增 scripts/migrate-pi5.sh（默认 --dry-run）。
  5. 新增单测覆盖“空库跑 status 正常”与“SEESTARS_* 只读回退向 stderr 告警”，跑通 py_compile、bash -n、全套 279+ unittest（-W error::ResourceWarning）与 scripts/pii-check.py。
  ```

---

### Phase 1：`douyin_bot/runtime/` 内核包化、无 `Runtime.enable` 执行器与克隆子系统合并

- **可直接投喂给 Coding Agent 的开工 Prompt**：
  ```text
  执行 douyin-bot v2.1 重构蓝图 Phase 1（Runtime 内核包化 + 零 Runtime.enable 的 call_js_fn + 克隆合并 + WriteWorkflowRunner）：
  1. 新建 douyin_bot/runtime/（按职责拆分为 config / db / lock / io_contract / diag / guards / ledger / interact / cdp / network / safety / workflow，单文件软目标 500-850 行）：
     - cdp.py：将 self.events 改为 collections.deque(maxlen=2000)；实现 call_js_fn(fn_declaration, args=None, object_id=None)——**严禁调用 Runtime.enable**！当 object_id 为 None 时，通过 Runtime.evaluate("globalThis", returnByValue=False) 懒缓存 globalThis 的 objectId（在 Page.navigate 时清空，遇 CDP -32000 上下文失效错误自动刷新重试一次），再统一调用 Runtime.callFunctionOn 结构化 arguments 传参；同时将 bin/douyin-ctl.py 中重复的 get_page_tab / create_page_tab / close_page_tab / park_work 统一收口至 cdp.py。
     - network.py：合并 7 套 NetworkCapture 为唯一 CDPNetworkTap，必须集齐：(a) 忽略 OPTIONS 预检请求，(b) Network.loadingFinished 到达瞬间立即拉取匹配路由响应体防 8MB 缓冲驱逐，(c) 对 Protobuf 等二进制响应体安全记录状态码而不抛 UTF-8 解码异常。
     - safety.py：合并 check_safety 与 check_page_health（包含 [id*=secsdk] 检测，纯只读不隐式改库）；合并 3 份 read_and_stop_playback 为唯一 stop_playback()，强制同时识别 "video-player-auto-play-on" 与 "video-player-auto-playing" 两种连播激活态。
     - workflow.py：实现统一的 WriteWorkflowRunner 12 步状态机（支持显式 task_id 严格幂等与手动 CLI auto_<uuid> 审计键，支持传入既有 CDPClient 会话复用，写后验真未决强制置 UNKNOWN_NEED_AUDIT 并返回退出码 6）。
  2. bin/douyin_cdp.py 与 bin/douyin_actions.py 改为薄重导出门面，同步对齐 tests/ 中的 unittest.mock.patch 命名空间防止穿透。
  3. 新增 tests/test_runtime_core.py 覆盖：call_js_fn 懒缓存与 -32000 自动刷新（且断言全程零 Runtime.enable 调用）、CDPNetworkTap 三项补丁、stop_playback 双枚举、WriteWorkflowRunner 状态流转。跑通全套 unittest（-W error::ResourceWarning）、py_compile 与 pii-check.py。
  ```

---

### Phase 2：无痕 `js/` 纯函数层、声明式 `adapters/douyin/` 与 `canary` 脱敏夹具底座

- **可直接投喂给 Coding Agent 的开工 Prompt**：
  ```text
  执行 douyin-bot v2.1 重构蓝图 Phase 2（无痕 JS 纯函数层 + 声明式抖音适配层 + canary 脱敏夹具测试底座）：
  1. 创建 douyin_bot/js/（全部编写为纯匿名函数 function(args) { ... }，零 window 全局挂载，必须通过 node --check 语法检查）：
     - locator.js：支持 scope 父容器作用域的多级选择器定位、实时测量 #douyin-header/header bottom 动态安全高度（异常回退 68.0）、基于 window.innerWidth/innerHeight 的相对视口几何过滤与二段滚屏遮挡检测。
     - fiber_reader.js：全仓唯一的受控 React Fiber props 读取器（默认最大向上深度 25，支持提取 conversation / message / commentInfo / awemeItem，异常返回结构化 reason）。
     - composer.js：通用富文本输入适配器（兼容 [role="textbox"] / Lexical / Slate / Draft.js / 普通 contenteditable 与 textarea，排除搜索框；支持聚焦、末尾光标、草稿读取、清空与 composer_cleared 校验）。
     - safety.js（含可见 secsdk 验证码、登录弹窗、页面 Toast、私信气泡发送失败红叹号检测）/ chat_probe.js / media_probe.js。
  2. 创建 douyin_bot/adapters/douyin/{selectors,endpoints,errors,evidence,canary_spec}.py 及 douyin_bot/features/canary/runner.py：
     - selectors.py 注册声明式 SelectorSpec（零混淆 Hash、零 1280x720 绝对像素）。
     - evidence.py 实现分级证据仲裁（XHR > data-e2e/ARIA > 受控 Fiber > 视觉辅助，RGB 颜色差异仅记 degraded_warning 绝不否决）。
     - 在 bin/douyin-ctl.py 注册只读 `canary` 子命令（healthy / degraded / broken）与 `--dump-sanitized-fixture`（落盘前内存调用 scripts/pii-check.py 校验规则，19 位 ID 映射入 7000000000000000001..7000000000000009999）。
  3. 在 tests/fixtures/ 建立首批脱敏 HTML 子树与 XHR JSON 样本（含详情页操作栏、Lexical 与 Draft 评论框、/chat 会话与消息气泡含失败红叹号样本、通知面板），新增 tests/test_selectors_and_fixtures.py（有 node 时实跑 .js 函数验证提取结果并跑 node --check）与 tests/test_canary.py。
  4. 验收：node --check（若已安装 node）、py_compile、全量 unittest（-W error::ResourceWarning）、pii-check.py 100% 通过。
  ```

---

### Phase 3：`work` Tab 三大模块拆解（`read` / `browse` / `react`）与证据仲裁升级

- **可直接投喂给 Coding Agent 的开工 Prompt**：
  ```text
  执行 douyin-bot v2.1 重构蓝图 Phase 3（read / browse / react 按职责拆解与抗改版升级）：
  硬性前提：单文件软目标 500-850 行（按职责自然拆分），**严禁为凑行数删减任何既有真机防御逻辑**（如短链重定向 aweme_id 回填、顶栏二段遮挡补偿、长文/图文分支容错等）。每拆完一个模块立即跑通对应单测：
  1. douyin_read.py -> douyin_bot/features/read/{aweme,media,comments,replies}.py（bin/douyin_read.py 留薄门面）：
     - 复用 CDPNetworkTap 与 safety.stop_playback()，删除重复克隆代码，清除 r.x > 800 等固定视口坐标。
  2. douyin_react.py -> douyin_bot/features/react/{work_react,comment_like}.py（bin/douyin_react.py 留薄门面）：
     - 接入 WriteWorkflowRunner 与 evidence.py 分级证据仲裁器：彻底废除 RGB 像素颜色对 XHR / data-e2e-state 的一票否决；废除 detail_bar_offset_from_share (-3/-1) 下标偏移与评论点赞 svg[viewBox="0 0 20 20"] / d.startsWith('M7.646') 硬锁死，改用 comment-item 作用域内的 SelectorSpec；同步将 test_douyin_react.py 中旧颜色冲突否决与内联 JS 字符串断言升级为分级仲裁断言。
  3. douyin_browse.py -> douyin_bot/features/browse/{feed,discovery,social}.py（bin/douyin_browse.py 留薄门面）：
     - 删除 3 个克隆 NetworkCapture，解除与 comment/react 的循环导入；清退 notifications 中的混淆 Hash `.zO7imT_G` 与 `.dGX2pCQi`。
     - 升级 social.py 的 engage：在同一 CDPClient 会话与已水合页面上下文内串行执行 like / favorite / comment（零重复建连与重复水合），仅在收尾时统一停泊 work Tab。
  4. 验收：node --check（若有 node）、py_compile、全量 unittest（-W error::ResourceWarning）、pii-check.py 100% 通过。
  ```

---

### Phase 4：富交互与常驻私信拆解（`comment` / `chat` / `share`）及 `reply` 分模态账本修复

- **可直接投喂给 Coding Agent 的开工 Prompt**：
  ```text
  执行 douyin-bot v2.1 重构蓝图 Phase 4（comment / chat / share 拆解 + Draft.js 解耦 + /chat 去 CSS Modules + reply 分模态账本修复）：
  硬性前提：按职责拆分（单文件软目标 500-850 行），**完整保留所有既有真机防御逻辑**（如 /chat 粘滞搜索态退出、主页私信 SSR 死按钮水合轮询、分享按钮翻转「捎句话」与二进制 imapi 容错等）：
  1. douyin_comment.py -> douyin_bot/features/comment/{publish,reply_modal}.py（bin/douyin_comment.py 留薄门面）：
     - 接入 WriteWorkflowRunner 与通用 js/composer.js，彻底移除对 `.public-DraftEditor-content` 的硬门槛锁死。
  2. douyin_chat.py + bin/douyin-ctl.py 内联私信逻辑 -> douyin_bot/features/chat/{inbox,messages,actions}.py（bin/douyin_chat.py 留薄门面，bin/douyin-ctl.py 瘦身为纯 CLI 路由入口）：
     - check-inbox 与 read-chat 切换为“`[data-e2e="conversation-item"]` 容器锚点 + js/fiber_reader.js 读会话/消息内存 props + 无类名几何/语义文本结构兜底”，清退 `.ConversationItem*` / `.MessageBox*` / `.LeftPanelHeaderheader` 等 20+ 个 CSS Modules 类名主路径及 r.left > 1000 / 700 写死坐标。
     - 重构 reply / say 接入 WriteWorkflowRunner 与 5 态幂等账本：支持 `--task-id`（Agent 调用必传以走严格幂等；人工 CLI 未传时生成 `auto_<uuid>` 作单次审计留痕，**不使用 minute_bucket**）。
     - 废除 `document.body.innerText.includes` 假阳性验真，实现分模态验真：(a) 纯文本校验 `composer_cleared == true` +（IM 发送 HTTP 200 或末尾相对发送前基线新增本人气泡）+ 无发送失败红叹号 + 无拒收/拉黑/限流 Toast；(b) 纯发图不查 `composer_cleared`，校验上传/发送 200 + 末尾新增非 loading 本人图片气泡 + 无红叹号与拒收 Toast；(c) 图文混合分阶段记录状态，图片已送达而文本未决时记 `image_confirmed_text_unverified` 并置 UNKNOWN_NEED_AUDIT（返回退出码 6，修复原误返退出码 3 的 Bug；明确检出红叹号或拒收 Toast 则置 FAILED_DEFINITE 返回退出码 4）。
     - 将 tests/test_douyin_chat.py 中断言 `.ConversationItem*` 出现在 JS 源码中的旧白盒断言升级为基于 tests/fixtures/ 脱敏 DOM + Fiber 夹具的行为测试。
  3. douyin_share.py -> douyin_bot/features/share/{popover,card_share}.py（bin/douyin_share.py 留薄门面）：
     - 接入 WriteWorkflowRunner 与 CDPNetworkTap，`POPOVER_UPWARD_SAFE_TOP` 改为按 window.innerHeight 比例动态计算，跨 Tab 私信附言直接复用 features/chat/actions.py 的统一发送器。
  4. 同步更新 README.md、docs/MUSE_SKILL.md（明确要求 Agent 调用 say/reply --send 时显式传确定性 --task-id，并补充 canary 说明）与 docs/SYNC.md。
  5. 最终验收：核验全仓零 Runtime.enable、douyin_bot/ 内零 eval_js(f"...") 拼接、node --check（若有 node）、py_compile、bash -n、全套 unittest（-W error::ResourceWarning）与 scripts/pii-check.py 100% 通过。
  ```

---

## 7. Future Backlog（明确延后项）

1. **移除 `config.py` 中 15 行 `SEESTARS_*` 只读回退**：待树莓派 5 与云端 Meta Muse 切换至 `DOUYIN_BOT_*` 连续稳定运行 2 周、确认 `stderr` 无弃用告警后删除。
2. **Windows 原生锁与浏览器寻址支持**、**单机多账号 `--profile <name>` 隔离**、以及后续**开源仓库许可证与 GitHub Actions 离线夹具 CI 包装**。

---

## 8. 最终总验收门禁（Definition of Done）

- [ ] **全套静态与离线测试门禁全绿**：
  `python3 -m py_compile bin/*.py douyin_bot/**/*.py scripts/*.py tests/*.py && bash -n bin/*.sh scripts/*.sh && (command -v node >/dev/null && node --check douyin_bot/js/*.js || true) && python3 -W error::ResourceWarning -m unittest discover -s tests -v && python3 scripts/pii-check.py`
- [ ] **单依赖与反爬无痕红线**：`requirements.txt` 与 `pyproject.toml` 仅依赖 `websocket-client>=1.6.0`；全仓**零 `Runtime.enable` 调用**、`douyin_bot/` 内**零 `eval_js(f"...")` 拼接**、**零 `window.__` 全局变量挂载**。
- [ ] **克隆子系统全部唯一收口**：全仓仅存 **1** 份 `CDPNetworkTap`、**1** 份 `stop_playback`（兼容双连播枚举）、**1** 份 `check_safety`、**1** 份 `WriteWorkflowRunner`、**1** 份 Tab 路由/停泊器、**1** 份 `fiber_reader.js`、**1** 份 `composer.js`、**1** 份私信发送器。
- [ ] **前端高危耦合清零且真机防御零退化**：零 Webpack 混淆 Hash（`.zO7imT_G` / `.dGX2pCQi`）、零 RGB 颜色一票否决、零 `.public-DraftEditor-content` 硬门槛、`/chat` 主路径零 CSS Modules 拼接类名、零 `1280x720` 绝对像素阈值；既有短链回填、二段遮挡滚屏、粘滞搜索退出、`捎句话`翻转等真机防御分支 100% 保留。
- [ ] **实锤线上 Bug 全部闭合**：全新空目录首次执行 `douyin-ctl.py status` 零报错；`reply`/`say` 纳入 5 态账本并具备分模态防乐观假阳性验真（无退出码 `3` 误报，未决统一返 `6`）；`engage` 同作品多步互动仅建立 1 次 WebSocket 会话；`sync-to-pi.sh` 与 `sync-from-pi.sh` 完整覆盖新包目录。

---

## 附录：实机勘探偏差与适配记录

在 Phase 2 施工前，通过树莓派 5 实机只读勘探（全程加锁、零 `Runtime.enable`、零 `window.__`、零写入、收尾停泊 `work` Tab 回 `about:blank`），验证了线上真实 DOM、React Fiber 与 XHR schema，发现并闭环适配了以下 **8 项**与蓝图初始假设存在偏差或新增的关键真值：

| 编号 | 实机实测偏差 / 新发现 | 影响范围 | Phase 2–4 落地适配方案 |
| :--- | :--- | :--- | :--- |
| **1** | **Draft.js 已彻底下线，统一为 ByteDance `editor-kit` / Slate**：`/video/<id>` 样式表中 `.public-DraftEditor-content` 为 0 命中，且评论框在未点击 `.comment-input-inner-container` 前懒加载不挂载任何 `[contenteditable]`；`/chat` 输入框为 `[data-e2e="msg-input"]` 内的 `[data-slate-editor="true"][contenteditable="true"]`，**无 `role="textbox"` 与 DOM `placeholder`** | `composer.js`、`selectors.py`、Phase 4 `comment`/`chat` | `composer.js` 确立 `[data-slate-editor="true"]` → `[data-lexical-editor="true"]` → `[role="textbox"]` → `.editor-kit-container` → 历史 Draft.js 兜底的多引擎探测顺序；未挂载时返回 `needs_lazy_wake_click` 与避开 `.commentInput-right-ct` 的安全点击点，彻底废除 Draft.js 硬校验 |
| **2** | **`/chat` 实际拥有 4 个稳定原生 `[data-e2e]` 锚点 + 零类名几何真值**：`conversation-item`、`msg-item-content`、`msg-item-reference`、`msg-input`；本人消息头像在气泡右侧（中心 X 占比 `>0.5`），对方头像在左侧（`<0.5`） | `chat_probe.js`、`selectors.py`、Phase 4 `chat` | 以 4 个原生 `[data-e2e]` 为主锚点彻底清退 20+ CSS Modules 主路径；`chat_probe.js` 在 Fiber 缺失时以头像/气泡相对几何作为零类名兜底 |
| **3** | **`/chat` Fiber 中 `conversation` 与 `message` 为 3 层 `Object.create(sdkInstance)` 原型链对象**：`Object.keys()` / `{...obj}` 会丢失 90% 字段；且 **Bug 8 再次实锤**（对方消息 `isMyMessage` 恒为 `true`，仅原型 getter `isFromMe` 准确）；`isMuted`（非 `isMute`）、`createdAt`/`updatedAt` 为 `Date` 实例；评论 Fiber `commentInfo` 为 camelCase（`userDigged`/`diggCount`）而 XHR 为 snake_case | `fiber_reader.js`、`chat_probe.js`、Phase 3/4 | `fiber_reader.js` 严禁对 `conversation`/`message` 做 `Object.keys` 或对象展开，全部按具名属性直接读取以穿透原型链与 getter；严读 `isFromMe` 绝不读 `isMyMessage`；统一兼容 `Date.prototype.getTime()` 与 camelCase/snake_case 双字段 |
| **4** | **`/chat` 气泡发送状态真实 DOM 与 Fiber 双信号**：失败红叹号 `.ContentSideSendStatusretry` / `.ContentSideSendStatustoRetry` / `.ContentSideSendStatusicon`；发送中 `.ContentSideSendStatussending` / `.im-saas-message-spin`；已送达 `.ContentSideSendStatussended` + Fiber `flightStatus === 4` 及 `ext['s:send_response_check_code']` | `safety.js`、`chat_probe.js`、`evidence.py`、Phase 4 `chat/actions.py` | `chat_probe.js` `snapshot_baseline` 与 `safety.js` 同步采集红叹号计数、loading 态与 `flightStatus === 4`；`evidence.py` `arbitrate_chat_send` 完整落地纯文本/纯图片/图文混合三模态防乐观假阳性验真（红叹号或拒收 Toast 立即 `FAILED_DEFINITE` 返 `4`，超时未决返 `UNKNOWN_NEED_AUDIT` 退出码 `6`） |
| **5** | **独立 `/video/<id>` 上 `[data-e2e="video-player-digg/collect"]` 为 `0x0` 隐藏态**：其 `data-e2e-state` 与 Fiber `awemeInfo` 仍有效可作 Tier B/C 状态证据，但可见可点击按钮位于 `[data-e2e="detail-video-info"][data-e2e-aweme-id]` 内，且未点赞/未收藏态 Lottie SVG 分别含 **31 / 29 条**白色 `<path>`（证伪旧 `path_count <= 2` 规则）；作者关注按钮为 `[data-e2e="user-info"] button.semi-button` | `media_probe.js`、`selectors.py`、`evidence.py`、Phase 3 `react`/`browse` | `media_probe.js` `detail_bar` 同时采集隐藏态 `video-player-*`（Tier B/C 证据）与 `[data-e2e="detail-video-info"]` 作用域内可见目标（`viewBox` / 零计数文字 / share 兄弟兜底）；`evidence.py` 彻底废除 `path_count <= 2` 与 RGB 一票否决，Tier D 差异仅记 `degraded_warnings` |
| **6** | **播放器自动连播 `button.xg-switch` 静态假阳性 `aria-checked="true"`**：连播已关闭（`data-e2e-state="video-player-no-auto-play"`）时，其子 `button.xg-switch` 仍硬编码 `aria-checked="true"`（无 `.xg-switch-checked`） | `media_probe.js`、`runtime/safety.py` | `media_probe.js` 严禁采信 `aria-checked="true"`，仅在 `data-e2e-state` 命中 `"video-player-auto-playing"` / `"video-player-auto-play-on"` 或含 `.xg-switch-checked` 类名时才判定连播开启并触发关闭 |
| **7** | **顶栏 `#douyin-header` 双域差异**：`work` Tab 实测 `bottom=56.0px`（`z-index: 502`），`/chat` Tab 无 `#douyin-header` / `<header>`（搜索栏占 `y=0..60`） | `locator.js`、`selectors.py` | `locator.js` `measure_header` 动态测量 `#douyin-header, header` 的 `bottom + 12px`；缺失时按路径区分（`/chat` 回退 `60.0`，`work` 回退 `68.0`），彻底消除硬编码 `68/72` 分叉 |
| **8** | **`/hot` XHR 双子域与 `canary` 公开视频取样陷阱**：`/hot` 同时请求 `www.douyin.com` 与 `www-hj.douyin.com` 的 `/aweme/v1/web/hot/search/list/`；且 `word_list[i].group_id` 为热点词组 ID 而非视频 `aweme_id`（拼 `/video/<group_id>` 会返回 `aweme_detail: null` + `[data-e2e="error-page"]`）；`/hot` 真实公开视频链接 `<a data-e2e="alink-item" href="/video/7...">` 在 DOM 中常为 `0x0` 隐藏态 | `endpoints.py`、`locator.js`、`selectors.py`、`features/canary/runner.py` | `endpoints.py` 全量按 URL 路径正则匹配（不锁死 `www.douyin.com` 域名），并将热榜字段显式命名为 `hot_group_id`；`locator.js` 补齐 `href` 序列化且 `hot_video_links` 开启 `allow_hidden_state=True`；`canary` 自动取样严格从 `/hot` 页 `/video/7...` 链接或 `/aweme/v1/web/tab/feed/` 非直播 `aweme_list`（过滤 `cell_room`）中提取真实 `aweme_id` |
| **9** | **Debian/Pi 5 PEP 668 非交互 SSH 直调 `#!/usr/bin/env python3` 找不到 `venv` 依赖**（Step 5.1 实机捕获）：将硬编码 `#!/opt/seestars/venv/bin/python` 改为可移植 `#!/usr/bin/env python3` 后，非交互 SSH 直调 `/opt/seestars/bin/douyin-ctl.py` 或经 `run-with-lock.sh` 调用会解析到系统 `/usr/bin/python3` 而缺 `websocket-client` | `douyin_bot/__init__.py`、`bin/run-with-lock.sh` | `douyin_bot/__init__.py` 在非 venv 环境下自动探测 `<repo>/{venv,.venv}/{lib,lib64}/pythonX.Y/site-packages` 并调用 `site.addsitedir()`；`bin/run-with-lock.sh` 自动将存在的 `${APP_DIR}/venv/bin` 前置入 `PATH`，兼顾可移植性与零配置直调 |
| **10** | **Pi 5 Wayland 后台 Tab 节流、`canary` 二段冷启动水合时序与夹具深度脱敏**（Step 5 第一关实机捕获）：`work` Tab 后台打开会被 Wayland 节流，且 `/hot` 视频链接晚于 `hot_search_list` ~1.5s、`/video/<id>` 连播开关与评论区晚于 `aweme/detail` ~2.5s；同时 `canary` 导出夹具中会话 `title`、`tail_msg.text`、`sender_dom`、`tail_msg_key` 需超越 `pii-check` 规则做深度自由文本脱敏 | `douyin_bot/features/canary/runner.py`、`tests/fixtures/live_canary_*.json` | `run_canary` 连接 `work` Tab 启用 `bring_to_front=True`（`finally` 必停泊回 `about:blank` 并切回 `/chat`）；`_probe_hot_domain` / `_probe_work_domain` 默认等待提至 `12.0s` 并增加二段水合宽限窗口（`3.5s` / `4.5s`）；`sanitize_captured_snapshot` 全面脱敏 `title`/`text`/`desc`/`sender_dom`/`avatar_alt`/`sender_id`/`conversation_id`/`content_name`/`content_title` 及含自由文本的 `tail_msg_key`，实机导出 5 份夹具经人工逐键核查后回流 `tests/fixtures/` |
| **11** | **群聊 `@mention` 弹层中群主/管理员 `roleTag` 先于昵称 + 嵌套卡片重复计数**（Step 5 第二关实机捕获）：真机 `div.MsgInputMentionmentionContainer` 内 `div.MentionMentionItemcontainer`（`63x66`）嵌套 `innerContainer`/`avatarWrapper`，且群主/管理员的 `MentionMentionItemroleTag`（`群主`/`管理员`）出现在 `innerText` 首行、昵称 `MentionItemuserName` 在第二行，导致原 `lines[0]` 将群主昵称误解析为 `"群主"` | `douyin_bot/features/chat/composer_ops.py`、`tests/test_douyin_chat.py` | 弹层容器改为 3 层优先级查找（排除内层 `MentionItem`）；卡片行匹配排除 `innerContainer` 并做祖先去重（最小可见尺寸放宽至 `32x18`）；优先读取显式 `userName`/`roleTag` 子节点，回退分行时 `name` 严取首个非 `/^(群主|管理员)$/` 行 |

