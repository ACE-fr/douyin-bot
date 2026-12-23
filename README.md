# douyin-bot

超轻量、零常驻内存的抖音网页版原生 CDP 自动化运行时与 AI Agent 控制工具箱（支持 **macOS / Linux 桌面开箱即用** 与 **Raspberry Pi 5 Wayland 边缘低耗部署**，基于 Apache-2.0 协议开源）。

> **合规与安全红线提示**：本项目仅面向**个人单账号无障碍辅助浏览与人机协同（Human-in-the-Loop）个人 AI Agent 效率场景**。所有写操作默认 `dry-run` 禁发，遇到验证码或掉登录立即暂停交由人工处理（退出码 `3`）。项目**永久不提供、亦不接受**任何验证码识别绕过、私有协议签名逆向、多账号群控或批量刷量爬虫功能（详见文末[法务免责与反滥用声明](#法务免责与反滥用声明四不接红线)及 [`SECURITY.md`](SECURITY.md)）。

---

## 核心特性

- **分层包架构与标准 CLI 安装（`douyin_bot/` + `pyproject.toml`）**：
  - **单轻量依赖**：核心仅依赖 `websocket-client>=1.6.0` 与 Python 3.11+ 标准库，不引入 Playwright / Selenium / Node.js 常驻驱动（状态体检 `<70 ms`）。
  - `douyin_bot/runtime/`：零常驻 `CDPClient` 直连本地回环 `127.0.0.1:9222`（默认拦截非回环远端暴露端口），内置 7 合 1 `CDPNetworkTap`、12 步统一 `WriteWorkflowRunner`、跨平台互斥锁（Linux `flock` + macOS `fcntl.flock` 自动回退）与 `--wrap-untrusted` 抗间接提示词注入包裹护栏。
  - `douyin_bot/adapters/douyin/` & `douyin_bot/js/`：声明式选择器注册表、双域名端点解析器、四级证据仲裁器（`XHR > data-e2e/ARIA > Fiber > 视觉辅助`）与 7 份独立无痕匿名 JS 探针（**零 `Runtime.enable`、零 `window.__` 注入、零 `eval_js(f"...")` 拼接**）。
  - `douyin_bot/features/`：按 `read` / `browse` / `react` / `comment` / `chat` / `share` / `canary` 七大业务域高内聚拆解；支持 `pip install -e .` 直接使用 `douyin-ctl` 命令，同时保留 `./bin/douyin-ctl.py` 与 `bin/douyin_*.py` 兼容入口。
- **双 Tab 硬隔离与 `/chat` 自愈**：
  - `chat` Tab 专守 `/chat`，协议层拦截任何偏航跳转，支持 `ensure-chat` 水合恢复；
  - `work` Tab 专职刷流、热榜、搜索、通知、深度看作品与互动，任务结束自动停播静音并停泊至 `about:blank` 释放内存。
- **5 态 SQLite 幂等账本与私信三模态防假阳性验真**：
  - `PENDING` / `SENDING` / `CONFIRMED` / `UNKNOWN_NEED_AUDIT` / `FAILED_DEFINITE` 全覆盖 8 条写路径；
  - 私信按 `text` / `image` / `image_text` 三模态结合输入框清空、IM 二进制 Protobuf HTTP 200、末尾新增气泡、失败红叹号与拒收 Toast 综合仲裁，未决严格返回退出码 `6`（严禁盲目重发），明确拒发返回退出码 `4`。
- **三层写操作安全护栏（账号锁 + 阶梯退避 + 6 桶写熔断）**：
  - **账号 SHA-256 指纹锁（`account bind|status|reset`）**：仅保存哈希与脱敏预览，防误登串号（退出码 `5`）；
  - **风控自动退避冷却**：命中频率限制自动进入 `15m -> 1h -> 6h` 阶梯退避；
  - **防失控滚动写熔断（`DOUYIN_BOT_FUSE_*`）**：赞 `80/24h`、藏 `40/24h`、评 `20/24h`、关 `15/24h`、分享 `30/24h`、聊天 `60/1h`，可在本地 `send.env` 调整或设 `0` 关闭单桶，绝不阻断 `dry-run`。
- **极速多模态作品阅读与只读金丝雀探针（`canary`）**：
  - 单次加载自动识别视频 `/video/`、图文 `/note/` 与长文 `/article/`（直解 Markdown 正文）；优先提取 XHR 原生软字幕与 AI 章节摘要，按需 `ffmpeg` 合成 `<120KB` 网格拼图与低码率单声道音轨；
  - 内置 `douyin-ctl canary` 只读检测前端改版漂移，支持 `--dump-sanitized-fixture` 一键导出通过 `pii-check` 门禁的离线脱敏测试夹具。

---

## 3 分钟桌面快速开始（macOS / Linux）

无需树莓派，在你的日常开发机上即可直接体验全部只读与演练能力：

### 1. 安装包与 CLI

```bash
python3 -m venv venv
./venv/bin/pip install -e .
# 验证 CLI 就绪（也可直接运行 ./bin/douyin-ctl.py）
./venv/bin/douyin-ctl --version
```

### 2. 以独立 Profile 启动本地 Chrome / Chromium（强制绑 `127.0.0.1:9222`）

切勿使用 `--remote-debugging-address=0.0.0.0`！使用独立 `--user-data-dir` 启动浏览器并手动扫码登录抖音网页版：

```bash
# macOS (Google Chrome)
/Applications/Google\ Chrome.app/Contents/MacOS/Google\ Chrome \
  --remote-debugging-address=127.0.0.1 \
  --remote-debugging-port=9222 \
  --user-data-dir="$HOME/.local/share/douyin-bot/chrome-profile" \
  "https://www.douyin.com/chat"

# Linux 桌面 (Chromium / Google Chrome)
chromium \
  --remote-debugging-address=127.0.0.1 \
  --remote-debugging-port=9222 \
  --user-data-dir="$HOME/.local/share/douyin-bot/chrome-profile" \
  "https://www.douyin.com/chat"
```

### 3. 初始化私密运行配置与账号指纹锁（本地隔离，不入库）

```bash
mkdir -p ~/.local/share/douyin-bot && chmod 700 ~/.local/share/douyin-bot
cp config/send.env.example ~/.local/share/douyin-bot/send.env
chmod 600 ~/.local/share/douyin-bot/send.env
# 默认 DOUYIN_BOT_ALLOW_SEND=0（安全 dry-run 演练模式）；需要真实发送时再按需改为 1 并填写 DOUYIN_BOT_SELF_NICKNAME

# 体检并绑定当前登录账号的 SHA-256 指纹锁
./venv/bin/douyin-ctl status --ensure-chat
./venv/bin/douyin-ctl account bind

# 只读巡检热榜与私信收件箱（AI Agent 调用建议加 --wrap-untrusted 包裹外部不可信文本）
./venv/bin/douyin-ctl --wrap-untrusted hotboard --limit 10
./venv/bin/douyin-ctl --wrap-untrusted check-inbox
```

> **树莓派 5 / Linux Wayland 边缘无头部署**：推荐启动参数见 `config/chromium-flags.rpi5.txt`（通用 Linux 见 `config/chromium-flags.linux.txt`），双向脱敏同步与旧版状态目录零停机迁移见 [`docs/SYNC.md`](docs/SYNC.md)。

---

## 目录结构

```text
douyin-bot/
├── pyproject.toml                 # 标准 Python 包元数据与 douyin-ctl CLI 脚本入口
├── LICENSE / NOTICE               # Apache-2.0 许可证与无隶属商标免责声明
├── SECURITY.md                    # 安全威胁模型（CDP 回环强制 / 防提示词注入）与漏洞私密上报
├── CONTRIBUTING.md                # 社区贡献指南、四不接红线与零真机夹具驱动工作流
├── AGENTS.md / CLAUDE.md          # AI 编程助手强制架构与反爬红线契约
├── SKILL.md                       # 通用 AI Agent 操控技能说明（Claude Code / OpenClaw / Cursor）
├── douyin_bot/                    # 分层核心 Python 包
│   ├── cli.py / __main__.py       # 统一 CLI 路由主入口（douyin-ctl / python -m douyin_bot）
│   ├── runtime/                   # CDP 底座、网络监听、SQLite WAL 账本、三层护栏、跨平台锁与写工作流引擎
│   ├── adapters/douyin/           # 抖音站点契约唯一真源（选择器、端点、错误码、分级证据仲裁、金丝雀规格）
│   ├── js/                        # 7 份独立无痕浏览器匿名 JS 探针（零 Runtime.enable / 零 window.__）
│   └── features/                  # 业务域模块（read / browse / react / comment / chat / share / canary）
├── bin/
│   ├── douyin-ctl.py              # 向后兼容 CLI 脚本门面（转发至 douyin_bot.cli）
│   ├── douyin_{cdp,actions,chat,browse,read,comment,react,share}.py  # 向后兼容重导出门面
│   ├── run-with-lock.sh           # 跨平台防并发互斥锁包装器（Linux flock + macOS fcntl.flock 回退）
│   ├── healthcheck.py             # 纯 CDP 极速综合体检（<0.2s）
│   ├── watchdog.sh / backup.sh    # 本地巡检自愈与脱敏状态归档脚本（含 seestars-* 兼容薄包装）
│   ├── video-digest.py            # 轻量视频文案/热评与抽帧摘要
│   ├── vnc-qr-helper.sh           # 按需一次性密码临时 wayvnc（仅绑 127.0.0.1:5900）
│   └── xdg-open                   # 外部自定义协议探测拦截 shim
├── config/
│   ├── chromium-flags.linux.txt   # 通用 Linux Wayland/X11 Chromium 推荐参数
│   ├── chromium-flags.rpi5.txt    # 树莓派 5 V3D GPU 专用 Chromium 参数
│   └── send.env.example           # 本地私密配置模板（默认 DOUYIN_BOT_ALLOW_SEND=0）
├── docs/
│   ├── ARCHITECTURE.md            # 四层架构白皮书、7 条红线与 11 项抖音真机 DOM/Fiber 勘探真值
│   ├── MUSE_SKILL.md              # 云端 Agent × 树莓派 5 边缘节点 SSH 双轨协同范本
│   └── SYNC.md                    # 树莓派 ↔ GitHub 双向安全同步与脱敏发布规则
├── scripts/
│   ├── arch-guard.py              # 架构、反爬、安全与依赖红线静态门禁扫描器
│   ├── pii-check.py               # 隐私、密钥、内网 IP 与真实 19 位作品 ID 静态扫描器
│   ├── migrate-pi5.sh             # 旧版状态目录零停机平滑迁移脚本（默认 dry-run）
│   └── sync-{to,from}-pi.sh       # 边缘节点双向安全同步脚本
└── tests/                         # 350+ 离线单元测试 + tests/fixtures/ 13 份脱敏 DOM/XHR 夹具
```

---

## 常用命令速查（`douyin-ctl` 或 `./bin/douyin-ctl.py`）

| 场景 | 命令示例 |
| :--- | :--- |
| **状态体检、`/chat` 自愈与契约巡检** | `douyin-ctl status [--ensure-chat]`（含 `account_lock` / `cooldown` / `write_fuse`）<br>`douyin-ctl ensure-chat` 或 `./bin/healthcheck.py`<br>`douyin-ctl canary [--suite core\|chat\|work\|all] [--sample-aweme <ID>] [--dump-sanitized-fixture <dir>]` |
| **账号指纹锁与状态机/冷却/白名单** | `douyin-ctl account status\|bind\|reset`<br>`douyin-ctl fsm show\|pause\|resume\|clear-cooldown`<br>`douyin-ctl fsm allow-chat "示例群聊"` |
| **巡检私信/群未读（火花与真实未读分离）** | `douyin-ctl [--wrap-untrusted] check-inbox` |
| **读取会话消息（支持上翻加载历史）** | `douyin-ctl [--wrap-untrusted] read-chat "示例群聊" --limit 15 [--scroll-up 2]` |
| **发送私聊 / 群聊（5 态账本 + 三模态验真）** | `douyin-ctl say "示例群聊" "收到啦" [--task-id chat_001]`<br>`douyin-ctl say "示例好友" --image /tmp/demo.png [--task-id img_001]`<br>`douyin-ctl say "示例群聊" "看到了" --quote last_other --mention "群成员昵称" [--task-id q_001]` |
| **私聊演练 / 表情回应 / 撤回本人消息** | `douyin-ctl reply --chat "示例群聊" --quote last_other --text "演练"`（默认 `dry-run` 零发送）<br>`douyin-ctl chat-react "示例群聊" --target last_other --emoji 微笑 [--send]`<br>`douyin-ctl chat-recall "示例好友" --target last_me [--send]` |
| **从创作者主页发起私信（严守双 Tab 隔离）** | `douyin-ctl dm-user <sec_uid或主页URL> [--no-park]` |
| **互动通知、搜索与个人主页** | `douyin-ctl [--wrap-untrusted] notifications [--category all\|like\|comment\|at\|follow] [--unread-only]`<br>`douyin-ctl [--wrap-untrusted] search "关键词" [--type general\|user] --limit 10`<br>`douyin-ctl [--wrap-untrusted] profile self\|<sec_uid> [--tab posts\|likes\|favorites] --limit 10` |
| **拟人顺序刷流与实时热榜** | `douyin-ctl [--wrap-untrusted] feed --source recommend\|follow\|friend --browse 6 --dwell 1.8,4.0 --skip-live --park`<br>`douyin-ctl [--wrap-untrusted] hotboard [--limit 20] [--include-trending]` |
| **深度看作品与极速评论巡检** | `douyin-ctl [--wrap-untrusted] read <aweme_id或URL> [--storyboard auto] [--audio auto] [--timeout 45] [--heartbeat 5]`<br>`douyin-ctl [--wrap-untrusted] comments <aweme_id或URL> --limit 20 [--with-replies] [--insert-ids <cid>]` |
| **作品赞/藏、评论点赞、发评、关注与分享** | `douyin-ctl like <ID> --task-id t1 [--send]` / `douyin-ctl favorite <ID> --task-id t2 [--send]`<br>`douyin-ctl comment-like <ID> --cid <cid> --task-id t3 [--send]`（默认开启 `--verify-persist` 重载核验）<br>`douyin-ctl comment <ID> "文案" --task-id t4 [--reply-to <cid>] [--send]`<br>`douyin-ctl follow <sec_uid或URL> --task-id f1 [--unfollow] [--send]`<br>`douyin-ctl engage <ID> --like --favorite --comment "文案" --task-id e1 [--send]`<br>`douyin-ctl share <ID或URL> --to "示例好友" [--note "附言"] --task-id s1 [--send]` |
| **停泊 work Tab 释放内存** | `douyin-ctl park-work` |

### 统一退出码契约

- `0`：成功（`CONFIRMED` / 远端已生效 `already` 零点击 / `dry-run` 通过 / 幂等查重跳过）
- `2`：参数非法、拒绝 `/chat` 越界目标或命中敏感外发信息拦截
- `3`：检测到验证码 / 安全验证 / 登录失效 / `PAUSED_FOR_HUMAN`（**必须立即中止自动化交由人工处理**）
- `4`：明确业务或定位失败（`FAILED_DEFINITE`；若 `rate_limited=true` 自动记入阶梯退避冷却；DOM 失败可附 `diag_screenshot`）
- `5`：被安全护栏或账本门禁拦截（`account_mismatch`、`rate_limit_cooldown_active`、`write_fuse_tripped`、非白名单或 `ALLOW_SEND!=1`）
- `6`：`UNKNOWN_NEED_AUDIT`（提交状态未决；**严禁盲目自动重试**，须先只读核实远端状态后再显式 `--audit-retry`）
- `75`：互斥锁忙或等待锁超时（`stdout` 输出 `lock_busy` / `lock_wait_timeout` JSON）

---

## 本地测试与质量门禁

全套离线测试零网络依赖、零浏览器真机依赖、零 SQLite `ResourceWarning`：

```bash
python3 scripts/arch-guard.py
python3 scripts/pii-check.py
python3 -W error::ResourceWarning -m unittest discover -s tests -v
```

欢迎通过认领 Issue 参与共建！完整架构契约见 [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)，贡献流程与离线夹具开发指南见 [`CONTRIBUTING.md`](CONTRIBUTING.md)。

---

## 法务免责与反滥用声明（“四不接”红线）

1. **非官方无隶属声明**：“抖音”与“Douyin”为字节跳动关联公司的商标或注册商标。本项目为独立开源的个人浏览器辅助运行时，与字节跳动或抖音官方无任何隶属、合作、授权或背书关系。
2. **预期正当用途**：本项目仅设计用于用户对**本人合法持有并手动登录的单个账号**进行无障碍浏览辅助、消息摘要及人机协同低频交互。使用者须自行确保其使用行为符合所在地法律法规及目标平台服务协议，作者与贡献者不对任何违规滥用或账号限制承担责任。
3. **永久反滥用“四不接”红线**：社区**坚决拒收**以下任何形式的代码、Issue 或讨论：
   - 任何验证码识别、滑块/旋转/点选绕过或安全验证破解；
   - 任何平台私有请求签名（如 `a_bogus`、`X-Bogus` 等）逆向伪造；
   - 任何多账号池并发群控、Cookie 批量导入、删除或绕过 `guards.py` 写熔断与白名单的刷量/群发改造；
   - 任何绕过权限的批量无水印下载或大规模未授权数据抓取爬虫。
4. **AI Agent 安全提示**：请务必保持 Chrome/Chromium 仅绑定 `127.0.0.1` 本地回环，并在接入大模型 Agent 时开启 `--wrap-untrusted`（`DOUYIN_BOT_WRAP_UNTRUSTED=1`）防范评论区与私信中的间接提示词注入。完整安全指南与私密漏洞上报方式见 [`SECURITY.md`](SECURITY.md)。
