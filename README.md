# douyin-bot

超轻量、零常驻内存的抖音网页版原生 CDP 自动化控制工具箱（专为树莓派 5 / Linux + Chromium Wayland 硬件渲染及 AI Agent 操控优化）。

## 核心特性

- **原生 CDP WebSocket（零常驻进程）**：直连本地 `127.0.0.1:9222`，状态检测 `<70 ms`，纯 CDP 体检 `<200 ms`，不依赖重型 Playwright 常驻驱动。
- **双 Tab 硬隔离与 `/chat` 自愈**：
  - `chat` Tab：Chromium 启动直落 `/chat`（`config/chromium-flags.txt`），代码级拦截 `Page.navigate` 偏航，提供 `ensure-chat` / `status --ensure-chat` 水合恢复与 watchdog 缺失自愈。
  - `work` Tab：专职刷流、搜索、通知、看作品、点赞/收藏/评论/关注，任务完成后自动停播静音并停泊至 `about:blank` 释放内存与 CPU。
- **并发防死锁互斥锁**：`run-with-lock.sh` 基于 `flock` + 祖先 PID 重入检测，支持 `--wait` / `--busy-exit <code>` / `--timeout` / `--owner`，忙锁或等锁超时向 `stdout` 输出结构化 JSON（如 `{"ok":false,"error":"lock_busy",...}`）。
- **5 态 SQLite 幂等账本（`douyin_actions.py`）**：`PENDING` / `SENDING` / `CONFIRMED` / `UNKNOWN_NEED_AUDIT` / `FAILED_DEFINITE`，覆盖评论、楼中楼回复、作品赞/藏、评论点赞与关注/取关，杜绝重复提交或盲目重试（全链路无 SQLite `ResourceWarning`）。
- **精准命中、拟人交互与错误可解释性（`douyin_cdp.py`）**：
  - 语义优先锚点 + 几何过滤 + 一次性 DOM 临时标记（防虚拟列表下标漂移）+ 严格 `elementFromPoint` 遮挡校验 + 顶栏精确像素位移补偿。
  - 分段缓动惯性滚动（3–6 步小 `mouseWheel` + 真实滚动容器识别 + 位移/`vid` 切换校验）。
  - 全部写操作默认 `dry-run`，显式 `--send` + 本地 `send.env` 开关才真实执行；明确后端 XHR 拒发优先于前端乐观 UI，不误取消点赞/收藏/关注。
  - 内置抖音错误码可读翻译（如 `3002123` 作者限制评论等）+ 可见 Toast 捕获 + 评论发布前限评预检，统一透出 `error_code` / `error_category` / `human_message` / `retryable` / `toast_text`。
- **极速阅读与长任务保护（`douyin_read.py`）**：单次加载自动识别图文 `/note/`、视频 `/video/` 与长文 `/article/`（直解 `aweme_type=163` Markdown 正文与内嵌图）；提供零抽帧/零翻图的极速 `comments` 巡检与楼中楼子回复展开；支持 `--timeout` 优雅返回与 `--heartbeat` 纯 `stderr` 心跳保活（`stdout` 恒为纯 JSON）。
- **敏感信息拦截与异常熔断**：自动拦截内网/私网 IP、本机路径、SSH 密钥、密码等敏感内容；遇可见验证码或登录失效立即置 `PAUSED_FOR_HUMAN`（退出码 `3`）人工处理，绝不硬闯重试。

---

## 目录结构

```text
douyin-bot/
├── bin/
│   ├── douyin-ctl.py          # 统一主入口 CLI（含 ensure-chat / chat-react / chat-recall / dm-user）
│   ├── douyin_cdp.py          # 共享轻量 CDP 底座（双 Tab、ensure_chat_tab、错误码翻译/Toast、心跳、惯性滚动）
│   ├── douyin_actions.py      # SQLite 5 态幂等账本（零未关闭连接警告）
│   ├── douyin_chat.py         # 私聊/群聊增强（滚动查会话、--scroll-up 历史、--image 发图、--quote、--mention、表情回应/撤回）
│   ├── douyin_browse.py       # 发现与社交模块（feed / profile 多 Tab / search 含找人 / notifications / follow / engage）
│   ├── douyin_read.py         # 单次加载全量阅读（图文/视频/长文 /article/）+ 极速 comments 巡检（支持 --timeout / --heartbeat）
│   ├── douyin_comment.py      # 作品评论与楼中楼回复（--reply-to + 限评预检 + Draft.js 三信号 + XHR/DOM 双验真）
│   ├── douyin_react.py        # 作品点赞/收藏 + 评论点赞 comment-like（三信号读态防误取消 + XHR 验真）
│   ├── video-digest.py        # 轻量视频文案/热评与抽帧摘要
│   ├── healthcheck.py         # 纯 CDP 综合体检（<0.2s，含 chat_tab_missing 与 --ensure-chat）
│   ├── run-with-lock.sh       # 多模式 flock 防并发封装（忙锁/超时输出结构化 JSON）
│   ├── seestars-watchdog.sh   # 本地巡检 + /chat 缺失自愈（--busy-exit 75）+ work Tab 空闲 10 分钟自动停泊
│   ├── seestars-backup.sh     # 本地脱敏归档脚本（不含 Cookie/凭据）
│   ├── vnc-qr-helper.sh       # 按需一次性密码临时 wayvnc（仅绑 127.0.0.1:5900）
│   └── xdg-open               # 外部协议探测拦截 shim
├── config/
│   ├── chromium-flags.txt     # 树莓派 5 Wayland + V3D GPU 推荐 Chromium 参数
│   └── send.env.example       # 本地私密配置模板（运行时复制为 send.env，已 gitignore）
├── docs/
│   └── SYNC.md                # 树莓派 ↔ GitHub 双向安全同步与脱敏发布规则
├── scripts/
│   ├── sync-to-pi.sh          # 本地 → 树莓派安全部署（默认 dry-run + 远端单测）
│   ├── sync-from-pi.sh        # 树莓派 → 本地安全回流（git archive + 强制 PII 门禁）
│   └── pii-check.py           # 隐私/密钥/真实 IP/真实作品 ID 静态扫描器
├── tests/                     # 全套离线单元测试（零网络、零浏览器写操作）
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

复制配置模板到运行目录（默认 `/var/lib/seestars/send.env`，权限 `600`）：

```bash
sudo mkdir -p /var/lib/seestars
cp config/send.env.example /var/lib/seestars/send.env
chmod 600 /var/lib/seestars/send.env
# 按需填写 DOUYIN_SELF_NICKNAME 与 SEESTARS_ALLOW_SEND=1
```

启动带有 `--remote-debugging-address=127.0.0.1 --remote-debugging-port=9222` 的 Chromium 实例并手动扫码登录抖音网页版（可参考 `config/chromium-flags.txt`）。

---

## 常用命令速查（统一入口 `bin/douyin-ctl.py`）

| 场景 | 命令示例 |
| :--- | :--- |
| **状态体检与 `/chat` 自愈** | `./bin/douyin-ctl.py status [--ensure-chat]`<br>`./bin/douyin-ctl.py ensure-chat` 或 `./bin/healthcheck.py` |
| **巡检私信/群未读（真实未读与火花热度分离 + 搜索态自愈）** | `./bin/douyin-ctl.py check-inbox`<br>严格区分真实未读 `unread` / `muted_unread` 与火花天数 `heat_days`，自动退出卡滞的 `/chat` 搜索态 |
| **读会话消息（支持滚动查会话与上翻历史）** | `./bin/douyin-ctl.py read-chat "示例群聊" --limit 15 [--scroll-up 2]` |
| **发送私聊 / 群聊（支持文本与本地图片）** | `./bin/douyin-ctl.py say "示例群聊" "收到啦"`<br>`./bin/douyin-ctl.py say "示例好友" --image /tmp/demo.png` |
| **单条消息引用回复 / 群聊真艾特** | `./bin/douyin-ctl.py say "示例群聊" "看到了" --quote <msg_id\|片段\|last_other>`<br>`./bin/douyin-ctl.py say "示例群聊" "快看这个" --mention "群成员昵称"` |
| **仅演练私聊 / 发图（dry-run 绝不自动上传）** | `./bin/douyin-ctl.py reply --chat "示例群聊" --quote last_other --text "演练"`<br>`./bin/douyin-ctl.py reply --chat "示例好友" --image /tmp/demo.png` |
| **私聊/群聊消息表情回应与撤回本人消息（默认 dry-run）** | `./bin/douyin-ctl.py chat-react "示例群聊" --target last_other --emoji 微笑 [--send]`<br>`./bin/douyin-ctl.py chat-recall "示例好友" --target last_me [--send]`（`finally` 自动校验并收起右键浮窗） |
| **从创作者主页发起私信（不破坏双 Tab 隔离）** | `./bin/douyin-ctl.py dm-user <sec_uid或主页URL> [--no-park]` |
| **互动通知（区分 4 类子事件与关系/在线标签）** | `./bin/douyin-ctl.py notifications [--category all\|like\|comment\|at\|follow] [--limit 20] [--unread-only]`<br>透出 `subtype`（`comment_work`/`reply_comment`/`like_work`/`like_comment`）、`action_label`、`relation_label` 与 `online_status` |
| **搜索找人（精确匹配校验）与搜索作品** | `./bin/douyin-ctl.py search "关键词" --type user --limit 5`（含 `total_favorited`/`is_private`）<br>`./bin/douyin-ctl.py search "关键词" --limit 10`（含 `author_sec_uid`/`author_unique_id`） |
| **主页详情与多 Tab（作品 / 喜欢 / 收藏）** | `./bin/douyin-ctl.py profile self --limit 10`（含 `ip_location`、`aweme_count`/`public_aweme_count`/`private_aweme_count` 与 `works[].author_unique_id`）<br>`./bin/douyin-ctl.py profile <sec_uid> --tab posts\|likes\|favorites --limit 10` |
| **关注 / 取消关注博主（幂等防误切，默认 dry-run）** | `./bin/douyin-ctl.py follow <sec_uid或URL> --task-id f1 [--unfollow] [--send]` |
| **刷信息流（Fiber 精确整数计数 + 前后切换水合等待）** | `./bin/douyin-ctl.py feed --source recommend`<br>`./bin/douyin-ctl.py feed --next 1 --skip-live` / `--prev 1` |
| **全量只读看作品（紧凑 JSON + 完整互动统计与发布时间）** | `./bin/douyin-ctl.py read <aweme_id或URL> [--type auto\|note\|video\|article] [--comments-only] [--timeout 45] [--heartbeat 5] [--keep-page]`<br>顶层透出 `digg_count`/`comment_count`/`collect_count`/`share_count`/`create_time`/`author_follower_count` |
| **极速评论巡检与楼中楼子回复（紧凑 JSON、零翻图/零抽帧）** | `./bin/douyin-ctl.py comments <aweme_id或URL> --limit 20 [--with-replies] [--replies-of <cid>]`<br>明确区分 `comment_count`/`xhr_total`/`returned_top_level`/`has_more`/`reply_threads_attached`（网页端无按时间排序时返回 `sort_not_supported_on_web`） |
| **作品评论 / 楼中楼回复（含限评预检与错误码翻译）** | `./bin/douyin-ctl.py comment <ID> "文案" --task-id t1 [--type auto\|note\|video\|article] [--reply-to <cid\|作者\|片段>] [--timeout 45] [--heartbeat 5] [--send]` |
| **作品点赞 / 收藏 / 评论点赞（默认 dry-run）** | `./bin/douyin-ctl.py like <ID> --task-id t1 [--type auto\|note\|video\|article] [--timeout 35] [--heartbeat 5] [--send]`<br>`./bin/douyin-ctl.py favorite <ID> --task-id t1 [--type auto\|note\|video\|article] [--send]`（注：抖音网页版长文 `/article/` 无可见收藏按钮，明确返回 `favorite_unsupported_on_article` 且零点击）<br>`./bin/douyin-ctl.py comment-like <ID> --cid <cid> --task-id t2 [--type auto\|note\|video\|article] [--verify-persist\|--no-verify-persist] [--timeout 35] [--heartbeat 5] [--send]`（默认开启 `--verify-persist` 重载核验防服务端静默吞赞假确认，自动过滤 `OPTIONS` 预检并精准识别风控空 200 响应） |
| **同作品一次加载串行赞/藏/评（透出可读错误原因）** | `./bin/douyin-ctl.py engage <ID> --like --favorite --comment "文案" --task-id t1 [--type auto\|note\|video\|article] [--reuse-if-loaded] [--send]` |
| **拟人分段惯性滚动** | `./bin/douyin-ctl.py scroll down 420 [--target CSS/@eN] [--at x,y]` |
| **停泊 work Tab 释放资源** | `./bin/douyin-ctl.py park-work` |

### 统一退出码约定

- `0`：成功（已验真 / 远端已生效 `already` 零点击 / dry-run 通过 / 查重跳过）
- `2`：参数非法、拒绝 `/chat` 目标或命中敏感词拦截
- `3`：检测到验证码 / 安全验证 / 登录失效 / `PAUSED_FOR_HUMAN`（必须立即中止人工处理）
- `4`：明确失败（作品不可见、URL 漂移、节点遮挡、状态 `unclear`、接口拒发；若 `rate_limited=true` 应暂缓）
- `5`：被安全闸或幂等账本拦截
- `6`：`UNKNOWN_NEED_AUDIT`（严禁盲目自动重试，须先只读审计确认远端状态后再显式 `--audit-retry`）
- `75`：`run-with-lock.sh` 忙锁（`--busy-exit 75`）或 `--wait` 等待锁超时（同时向 `stdout` 输出结构化 JSON）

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
