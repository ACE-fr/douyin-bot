# douyin-bot

超轻量、零常驻内存的抖音网页版原生 CDP 自动化控制工具箱（专为树莓派 5 / Linux + Chromium Wayland 硬件渲染及 AI Agent 操控优化）。

## 核心特性

- **分层包架构与环境解耦（`douyin_bot/` + `pyproject.toml`）**：
  - `douyin_bot/runtime/`：全仓唯一零常驻原生 `CDPClient` 直连 `127.0.0.1:9222`（状态检测 `<70 ms`，纯 CDP 体检 `<200 ms`，不依赖 Playwright/Node.js 常驻驱动），提供统一 `CDPNetworkTap`、`WriteWorkflowRunner`、`TaskBudget`、`capture_failure_diag` 与 `DOUYIN_BOT_*` 环境变量解耦（默认状态目录 `~/.local/share/douyin-bot`，只读兼容旧 `SEESTARS_*` / `/var/lib/seestars`）。
  - `douyin_bot/adapters/douyin/` & `douyin_bot/js/`：声明式选择器注册表、双域名端点解析器、分级证据仲裁器（废除 RGB 一票否决）、三模态防乐观假阳性私信验真，以及 6 份独立版本化 JS 探针（零 `eval_js(f"...")`、零 `Runtime.enable`、零 `window.__`、零 CSS Modules 硬锁）。
  - `douyin_bot/features/`：按业务域拆解为 `read` / `browse` / `react` / `comment` / `chat` / `share` / `canary`；`bin/douyin-ctl.py` 瘦身为纯 CLI 路由，其余 `bin/douyin_*.py` 保留薄重导出兼容门面。
- **双 Tab 硬隔离与 `/chat` 自愈**：
  - `chat` Tab：Chromium 启动直落 `/chat`（`config/chromium-flags.linux.txt` 通用 Linux / `config/chromium-flags.rpi5.txt` 树莓派 5 专用），代码级拦截 `Page.navigate` 偏航，提供 `ensure-chat` / `status --ensure-chat` 水合恢复与 watchdog 缺失自愈。
  - `work` Tab：专职刷流、热榜、搜索、通知、看作品、点赞/收藏/评论/关注/站内分享与 `canary` 漂移巡检，任务完成后自动停播静音并停泊至 `about:blank` 释放内存与 CPU。
- **并发防死锁互斥锁**：`run-with-lock.sh` 基于 `flock` + 祖先 PID 重入检测，支持 `--wait` / `--busy-exit <code>` / `--timeout` / `--owner`，忙锁或等锁超时向 `stdout` 输出结构化 JSON（如 `{"ok":false,"error":"lock_busy",...}`）。
- **5 态 SQLite 幂等账本与私信三模态防假阳性验真（`douyin_bot/runtime/ledger.py` + `evidence.py`）**：`PENDING` / `SENDING` / `CONFIRMED` / `UNKNOWN_NEED_AUDIT` / `FAILED_DEFINITE`，完整覆盖评论、楼中楼回复、作品赞/藏、评论点赞、关注/取关、站内卡片分享与私聊/群聊发送（`reply`/`say` 显式传 `--task-id` 享跨重试严格幂等，省略时自动生成 `auto_<uuid>` 单次审计键；按 `text` / `image` / `image_text` 三模态结合输入框清空、IM 二进制 Protobuf HTTP 200、送达气泡、红叹号与 Toast 仲裁，超时/未决严格返回退出码 `6`、明确拒发返回退出码 `4`，绝不误标为验证码退出码 `3`；全链路零 SQLite `ResourceWarning`）。
- **三层写操作安全护栏（账号锁 + 自动冷却 + 防失控熔断）**：
  - **账号指纹锁（`account bind|status|reset`）**：仅保存登录账号的 SHA-256 指纹与脱敏预览，真实 `--send` 写前自动核对，串号即刻拦截（`account_mismatch`，退出码 `5`）。
  - **风控自动退避冷却（`fsm clear-cooldown`）**：命中限流自动记录 15m → 1h → 6h 阶梯冷却，冷却期内拦截写入并透出 `cooldown_remaining_sec` / `retry_after`，成功写入后自动清零连击。
  - **可配置高阈值防失控写熔断（`DOUYIN_BOT_FUSE_*`，兼容旧 `SEESTARS_FUSE_*`）**：按动作桶统计滚动窗口写入次数（赞 `80/24h`、藏 `40/24h`、评 `20/24h`、关 `15/24h`、分享 `30/24h`、聊天 `60/1h`，可在 `send.env` 调整或设 `0` 关闭单桶），仅保护真实 `--send` 写入、绝不阻断 `dry-run`。
- **通用编辑器与精准拟人交互**：
  - 彻底解耦 Draft.js 硬门槛，通过 `composer.js` 统一适配 Slate / editor-kit / Lexical / Draft.js / ARIA `textbox` / 原生 `<textarea>`（含懒加载外层触发器）；`/chat` 基于 4 个原生 `[data-e2e]` 锚点 + React Fiber 原型链穿透与视口相对几何定位，彻底清退 CSS Modules 主路径与 `1280×720` 绝对像素坐标。
  - 一次性 DOM 临时标记（防虚拟列表下标漂移）+ 严格 `elementFromPoint` 遮挡校验 + 动态顶栏高度补偿 + 分段缓动惯性滚动。
  - 全部写操作默认 `dry-run`，显式 `--send` + 本地 `send.env` 开关才真实执行；明确后端 XHR 拒发优先于前端乐观 UI，不误取消点赞/收藏/关注；致命 DOM 失败自动附带轻量 `diag_screenshot` 供排障。
  - 内置抖音错误码可读翻译（如 `3002123` 作者限制评论等）+ 可见 Toast 捕获 + 评论发布前限评预检 + `canary` 只读契约巡检（`--suite core|chat|work|all` / `--dump-sanitized-fixture`）。
- **极速阅读、视觉拼图与按需音轨（`douyin_bot/features/read/`）**：单次加载自动识别图文 `/note/`、视频 `/video/` 与长文 `/article/`（直解 `aweme_type=163` Markdown 正文与内嵌图）；优先直解 XHR 软字幕（`transcript`）与 AI 章节摘要（`chapter_abstract` / `chapters`）；支持 `--storyboard auto|2x3|3x3|4x3|off` 用本地 `ffmpeg tile` 合成单张 `<120KB` 网格拼图，以及 `--audio off|auto|always`（`--audio-max-sec`）在无软字幕时按需提取 16kHz 单声道低码率音轨（`.ogg`/`.mp3`）；提供零抽帧极速 `comments` 巡检与楼中楼展开，支持 `--timeout` 与 `--heartbeat` 纯 `stderr` 心跳保活（`stdout` 恒为纯 JSON）。
- **人类式顺序刷流、只读热榜与站内原生卡片分享**：支持 `feed --browse N --dwell min,max`（100% 真实逐条切换与随机停留）、只读热榜 `hotboard`（直访 `/hot` 并兼容 `www.douyin.com` 与 `www-hj.douyin.com` 捕获热词与上升热点），以及 `share` 站内作品卡片转发（动态视口向上安全阈值 + 白名单 + 全闸 + 幂等账本）。
- **敏感信息拦截、异常熔断与 Meta Muse 协同手册**：自动拦截内网/私网 IP、本机路径、SSH 密钥、密码及 `DOUYIN_BOT_EXTRA_SENSITIVE_REGEX` 敏感内容；遇可见验证码或登录失效立即置 `PAUSED_FOR_HUMAN`（退出码 `3`）人工处理，绝不硬闯重试；云端 Agent 协同规范见 [`docs/MUSE_SKILL.md`](docs/MUSE_SKILL.md)。

---

## 目录结构

```text
douyin-bot/
├── pyproject.toml                 # 标准 Python 包元数据与可编辑安装配置
├── douyin_bot/                    # 分层核心 Python 包
│   ├── runtime/                   # CDP 底座、网络监听、SQLite 账本、三层安全护栏、拟人交互与写工作流引擎
│   │   ├── config.py / io_contract.py / lock.py / db.py / ledger.py
│   │   ├── cdp.py / network.py / safety.py / guards.py / diag.py / interact.py / workflow.py
│   ├── adapters/douyin/           # 抖音站点契约层（声明式选择器、端点、错误码、分级证据仲裁与金丝雀规格）
│   │   ├── selectors.py / endpoints.py / errors.py / evidence.py / canary_spec.py
│   ├── js/                        # 6 份独立版本化浏览器 JS 探针（零 eval_js f-string / 零 Runtime.enable）
│   │   ├── locator.js / composer.js / chat_probe.js / media_probe.js / fiber_reader.js / safety.js
│   └── features/                  # 按业务域拆解的高内聚功能包
│       ├── read/                  # 图文/视频/长文全量阅读、软字幕与章节、拼图/按需音轨与极速 comments
│       ├── browse/                # feed 顺序刷流 / hotboard 热榜 / profile / search / notifications / follow / engage
│       ├── react/                 # 作品点赞/收藏 + comment-like（分级证据仲裁防误取消 + XHR 验真）
│       ├── comment/               # 作品评论与楼中楼回复（通用编辑器解耦 Draft.js + 限评预检 + XHR/DOM 双验真）
│       ├── chat/                  # /chat 巡检/读消息/发送/表情回应/撤回/主页私信（5 态账本 + 三模态验真）
│       ├── share/                 # 站内原生卡片分享（动态视口安全阈值 + 确认后跨 Tab 补发附言）
│       └── canary/                # 只读契约巡检（`douyin-ctl.py canary`）与脱敏夹具导出
├── bin/
│   ├── douyin-ctl.py              # 纯 CLI 路由主入口（零 shell=True，覆盖全部子命令与 canary）
│   ├── douyin_{cdp,actions,chat,browse,read,comment,react,share}.py  # 薄重导出兼容门面
│   ├── video-digest.py            # 轻量视频文案/热评与抽帧摘要
│   ├── healthcheck.py             # 纯 CDP 综合体检（<0.2s，含 chat_tab_missing 与 --ensure-chat）
│   ├── run-with-lock.sh           # 多模式 flock 防并发封装（忙锁/超时输出结构化 JSON）
│   ├── seestars-watchdog.sh       # 本地巡检 + /chat 缺失自愈（--busy-exit 75）+ work Tab 空闲停泊
│   ├── seestars-backup.sh         # 本地脱敏归档脚本（不含 Cookie/凭据）
│   ├── vnc-qr-helper.sh           # 按需一次性密码临时 wayvnc（仅绑 127.0.0.1:5900）
│   └── xdg-open                   # 外部协议探测拦截 shim
├── config/
│   ├── chromium-flags.linux.txt   # 通用 Linux Wayland/X11 Chromium 推荐参数
│   ├── chromium-flags.rpi5.txt    # 树莓派 5 V3D GPU 专用 Chromium 参数（与 chromium-flags.txt 兼容）
│   └── send.env.example           # 本地私密配置模板（运行时复制为 send.env，已 gitignore）
├── docs/
│   ├── MUSE_SKILL.md              # Meta Muse × 树莓派 5 协同操作手册（职责契约 / 双轨配方 / 退出码决策树）
│   └── SYNC.md                    # 树莓派 ↔ GitHub 双向安全同步、状态迁移与脱敏发布规则
├── scripts/
│   ├── migrate-pi5.sh             # 零停机状态目录迁移（/var/lib/seestars -> ~/.local/share/douyin-bot，默认 dry-run）
│   ├── sync-to-pi.sh              # 本地 → 树莓派安全部署（默认 dry-run + 同步 douyin_bot/ + 远端单测）
│   ├── sync-from-pi.sh            # 树莓派 → 本地安全回流（git archive + 强制 PII 门禁）
│   └── pii-check.py               # 隐私/密钥/真实 IP/真实作品 ID 静态扫描器
├── tests/                         # 全套离线单元测试 + tests/fixtures/ 脱敏 DOM/XHR 夹具
└── requirements.txt
```

---

## 快速开始

### 1. 安装依赖

```bash
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
```

### 2. 配置本地私密环境（不入库）

复制配置模板到运行目录（默认 `~/.local/share/douyin-bot/send.env`，权限 `600`；若已存在旧版 `/var/lib/seestars`，将自动只读回退并可用 `./scripts/migrate-pi5.sh` 零停机迁移）：

```bash
mkdir -p ~/.local/share/douyin-bot
chmod 700 ~/.local/share/douyin-bot
cp config/send.env.example ~/.local/share/douyin-bot/send.env
chmod 600 ~/.local/share/douyin-bot/send.env
# 按需填写 DOUYIN_BOT_SELF_NICKNAME、DOUYIN_BOT_ALLOW_SEND=1 及可选 DOUYIN_BOT_FUSE_* 熔断阈值
```

启动带有 `--remote-debugging-address=127.0.0.1 --remote-debugging-port=9222` 的 Chromium 实例并手动扫码登录抖音网页版（通用 Linux 参考 `config/chromium-flags.linux.txt`，树莓派 5 参考 `config/chromium-flags.rpi5.txt`）。登录完成后建议一次性绑定账号指纹锁：

```bash
./bin/douyin-ctl.py account bind
```

> 运行路径可通过 `DOUYIN_BOT_*` 环境变量按需覆盖（均只读兼容旧 `SEESTARS_*` 变量并输出一次 stderr 迁移提示）：`DOUYIN_BOT_STATE_DIR`（默认 `~/.local/share/douyin-bot`）、`DOUYIN_BOT_BIN_DIR`、`DOUYIN_BOT_TMP_DIR`（默认 `<system_tmp>/douyin-bot`）、`DOUYIN_BOT_CDP_HTTP`（默认 `http://127.0.0.1:9222`）、`DOUYIN_BOT_LOCKFILE`、`DOUYIN_BOT_CHROMIUM_SERVICE`。

---

## 常用命令速查（统一入口 `bin/douyin-ctl.py`）

| 场景 | 命令示例 |
| :--- | :--- |
| **状态体检、`/chat` 自愈与契约巡检** | `./bin/douyin-ctl.py status [--ensure-chat]`（含 `account_lock` / `cooldown` / `write_fuse`）<br>`./bin/douyin-ctl.py ensure-chat` 或 `./bin/healthcheck.py`<br>`./bin/douyin-ctl.py canary [--suite core\|chat\|work\|all] [--sample-aweme <ID>] [--dump-sanitized-fixture <dir>]`（只读检测前端 DOM/Fiber/XHR 契约漂移） |
| **账号指纹锁与状态机/冷却/白名单** | `./bin/douyin-ctl.py account status\|bind\|reset`<br>`./bin/douyin-ctl.py fsm show\|pause\|resume\|clear-cooldown`<br>`./bin/douyin-ctl.py fsm allow-chat "示例群聊"` |
| **巡检私信/群未读（真实未读与火花热度分离 + 搜索态自愈）** | `./bin/douyin-ctl.py check-inbox`<br>基于原生 `[data-e2e="conversation-item"]` 与 React Fiber，严格区分真实未读 `unread` / `muted_unread` 与火花天数 `heat_days`，自动退出卡滞的 `/chat` 搜索态 |
| **读会话消息（支持滚动查会话与上翻历史）** | `./bin/douyin-ctl.py read-chat "示例群聊" --limit 15 [--scroll-up 2]` |
| **发送私聊 / 群聊（5 态账本 + 三模态防假阳性验真）** | `./bin/douyin-ctl.py say "示例群聊" "收到啦" [--task-id chat_001]`<br>`./bin/douyin-ctl.py say "示例好友" --image /tmp/demo.png [--task-id img_001]`<br>传 `--task-id` 享跨重试严格幂等，省略时自动生成 `auto_<uuid>` 审计键；失败红叹号/拒发 Toast 退出码 `4`，未决/图文半成退出码 `6` |
| **单条消息引用回复 / 群聊真艾特** | `./bin/douyin-ctl.py say "示例群聊" "看到了" --quote <msg_id\|片段\|last_other> [--task-id q_001]`<br>`./bin/douyin-ctl.py say "示例群聊" "快看这个" --mention "群成员昵称" [--task-id m_001]` |
| **仅演练私聊 / 发图（dry-run 绝不自动上传）** | `./bin/douyin-ctl.py reply --chat "示例群聊" --quote last_other --text "演练" [--task-id r_001]`<br>`./bin/douyin-ctl.py reply --chat "示例好友" --image /tmp/demo.png` |
| **私聊/群聊消息表情回应与撤回本人消息（默认 dry-run）** | `./bin/douyin-ctl.py chat-react "示例群聊" --target last_other --emoji 微笑 [--send]`<br>`./bin/douyin-ctl.py chat-recall "示例好友" --target last_me [--send]`（`finally` 自动校验并收起右键浮窗） |
| **从创作者主页发起私信（不破坏双 Tab 隔离）** | `./bin/douyin-ctl.py dm-user <sec_uid或主页URL> [--no-park]` |
| **互动通知（区分 4 类子事件与关系/在线标签）** | `./bin/douyin-ctl.py notifications [--category all\|like\|comment\|at\|follow] [--limit 20] [--unread-only]`<br>透出 `subtype`（`comment_work`/`reply_comment`/`like_work`/`like_comment`）、`action_label`、`relation_label` 与 `online_status` |
| **搜索找人（精确匹配校验）与搜索作品** | `./bin/douyin-ctl.py search "关键词" --type user --limit 5`（含 `total_favorited`/`is_private`）<br>`./bin/douyin-ctl.py search "关键词" --limit 10`（含 `author_sec_uid`/`author_unique_id`） |
| **主页详情与多 Tab（作品 / 喜欢 / 收藏）** | `./bin/douyin-ctl.py profile self --limit 10`（含 `ip_location`、`aweme_count`/`public_aweme_count`/`private_aweme_count` 与 `works[].author_unique_id`）<br>`./bin/douyin-ctl.py profile <sec_uid> --tab posts\|likes\|favorites --limit 10` |
| **关注 / 取消关注博主（幂等防误切，默认 dry-run）** | `./bin/douyin-ctl.py follow <sec_uid或URL> --task-id f1 [--unfollow] [--send]` |
| **刷信息流（单步切条 / 人类式顺序多步浏览）** | `./bin/douyin-ctl.py feed --source recommend [--next 1\|--prev 1] --skip-live`<br>`./bin/douyin-ctl.py feed --source recommend\|follow\|friend --browse 6 --dwell 1.8,4.0 --skip-live --park [--timeout 90] [--heartbeat 5]`（100% 真实逐条切换停留，安全上限 `1..12`） |
| **只读热榜（`/hot` 实时热词与上升热点）** | `./bin/douyin-ctl.py hotboard [--limit 20] [--include-trending] [--no-park] [--timeout 25] [--heartbeat 5]` |
| **全量只读看作品（字幕/章节 + 拼图 + 按需音轨）** | `./bin/douyin-ctl.py read <aweme_id或URL> [--type auto\|note\|video\|article] [--storyboard auto\|2x3\|3x3\|4x3\|off] [--audio off\|auto\|always] [--audio-max-sec 300] [--comments-only] [--timeout 45] [--heartbeat 5] [--keep-page]`<br>顶层透出 `digg_count`/`comment_count`/`collect_count`/`share_count`/`create_time`/`author_follower_count`、`transcript`、`chapter_abstract`/`chapters`、`storyboard_path` 与 `audio.path` |
| **极速评论巡检与楼中楼子回复（紧凑 JSON、零翻图/零抽帧）** | `./bin/douyin-ctl.py comments <aweme_id或URL> --limit 20 [--with-replies] [--replies-of <cid>]`<br>明确区分 `comment_count`/`xhr_total`/`returned_top_level`/`has_more`/`reply_threads_attached`（网页端无按时间排序时返回 `sort_not_supported_on_web`） |
| **作品评论 / 楼中楼回复（含限评预检与错误码翻译）** | `./bin/douyin-ctl.py comment <ID> "文案" --task-id t1 [--type auto\|note\|video\|article] [--reply-to <cid\|作者\|片段>] [--timeout 45] [--heartbeat 5] [--send]` |
| **作品点赞 / 收藏 / 评论点赞（默认 dry-run）** | `./bin/douyin-ctl.py like <ID> --task-id t1 [--type auto\|note\|video\|article] [--timeout 35] [--heartbeat 5] [--send]`<br>`./bin/douyin-ctl.py favorite <ID> --task-id t1 [--type auto\|note\|video\|article] [--send]`（注：抖音网页版长文 `/article/` 无可见收藏按钮，明确返回 `favorite_unsupported_on_article` 且零点击）<br>`./bin/douyin-ctl.py comment-like <ID> --cid <cid> --task-id t2 [--type auto\|note\|video\|article] [--verify-persist\|--no-verify-persist] [--timeout 35] [--heartbeat 5] [--send]`（默认开启 `--verify-persist` 重载核验防服务端静默吞赞假确认，自动过滤 `OPTIONS` 预检并精准识别风控空 200 响应） |
| **同作品一次加载串行赞/藏/评（透出可读错误原因）** | `./bin/douyin-ctl.py engage <ID> --like --favorite --comment "文案" --task-id t1 [--type auto\|note\|video\|article] [--reuse-if-loaded] [--send]` |
| **站内原生作品卡片分享（白名单 + 全闸 + 幂等，默认 dry-run）** | `./bin/douyin-ctl.py share <ID或URL> --to "示例好友" [--note "附言"] --task-id s1 [--type auto\|note\|video\|article] [--timeout 45] [--heartbeat 5] [--send]`（默认演练零点击；识别「捎句话」按钮翻转 + Protobuf 200 + 浮层 Toast 双验真；卡片确认后若传 `--note` 自动在 `/chat` Tab 补发附言） |
| **拟人分段惯性滚动** | `./bin/douyin-ctl.py scroll down 420 [--target CSS/@eN] [--at x,y]` |
| **停泊 work Tab 释放资源** | `./bin/douyin-ctl.py park-work` |

### 统一退出码约定

- `0`：成功（已验真 / 远端已生效 `already` 零点击 / dry-run 通过 / 查重跳过）
- `2`：参数非法、拒绝 `/chat` 目标或命中敏感词拦截
- `3`：检测到验证码 / 安全验证 / 登录失效 / `PAUSED_FOR_HUMAN`（必须立即中止人工处理）
- `4`：明确失败（`FAILED_DEFINITE`：作品不可见、URL 漂移、节点遮挡、状态 `unclear`、接口拒发、私信红叹号或拒发 Toast；若 `rate_limited=true` 自动记入退避冷却；DOM 失败可附带 `diag_screenshot` 供排障；绝不误标为退出码 `3`）
- `5`：被安全闸或幂等账本拦截（含 `account_mismatch`、`rate_limit_cooldown_active`、`write_fuse_tripped`、白名单 / `send.env` 门禁拦截）
- `6`：`UNKNOWN_NEED_AUDIT`（提交状态未决，含私信超时未验真、图文并传仅图确认 `image_confirmed_text_unverified`、重复提交已被锁住的 `SENDING`/`UNKNOWN_NEED_AUDIT` 任务；严禁盲目自动重试，须先只读审计确认远端状态后再显式 `--audit-retry`）
- `75`：`run-with-lock.sh` 忙锁（`--busy-exit 75`）或 `--wait` 等待锁超时（同时向 `stdout` 输出结构化 JSON）

> 云端 AI Agent（Meta Muse）完整协同契约、双轨配方与退出码决策树请见 [`docs/MUSE_SKILL.md`](docs/MUSE_SKILL.md)。

---

## 运行离线单元测试

全套测试零网络依赖、零浏览器写操作、零 SQLite `ResourceWarning`：

```bash
python3 -W error::ResourceWarning -m unittest discover -s tests -v
```

---

## 部署与双向同步（树莓派 ↔ GitHub）

完整同步矩阵、隐私自检门禁与回滚说明见 [`docs/SYNC.md`](docs/SYNC.md)。日常速用：

```bash
# 本地配置（已 gitignore）：在仓库根目录创建 .sync.env.local 与 .pii-blocklist.local

# 1. 本地改动部署到树莓派（默认 dry-run 预览，--apply 才写入并跑远端单测）
./scripts/sync-to-pi.sh
./scripts/sync-to-pi.sh --apply --commit-remote

# 2. 树莓派现场调试后回流到本仓库（自动仅拉 git archive HEAD 并触发 PII 门禁）
./scripts/sync-from-pi.sh
./scripts/sync-from-pi.sh --apply

# 3. 提交前独立脱敏门禁检查
python3 scripts/pii-check.py --staged
```

## 安全与合规声明

- 本项目仅面向个人自用账号的辅助浏览、消息巡检与低频交互效率工具，不包含任何验证码绕过、反检测破解或批量刷量功能。
- 所有 Cookie、浏览器 Profile、SQLite 状态库（`state.db`）、`send.env` 均已通过 `.gitignore` 严格隔离，切勿提交到公开仓库。
