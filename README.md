# douyin-bot

超轻量、零常驻内存的抖音网页版原生 CDP 自动化控制工具箱（专为树莓派 5 / Linux + Chromium Wayland 硬件渲染及 AI Agent 操控优化）。

## 核心特性

- **原生 CDP WebSocket（零常驻进程）**：直连本地 `127.0.0.1:9222`，状态检测 `<70 ms`，纯 CDP 体检 `<200 ms`，不依赖重型 Playwright 常驻驱动。
- **双 Tab 硬隔离**：
  - `chat` Tab：锁定 `/chat` 页面（代码级拦截 `Page.navigate` 偏航），稳定保持登录态与私信/群聊连接。
  - `work` Tab：专职刷流、读作品、点赞、收藏、评论，任务完成后自动停播静音并停泊至 `about:blank` 释放内存与 CPU。
- **并发防死锁互斥锁**：`run-with-lock.sh` 基于 `flock` + 祖先 PID 重入检测，支持 `--wait` / `--busy-exit` / `--timeout` / `--owner`。
- **5 态 SQLite 幂等账本（`douyin_actions.py`）**：`PENDING` / `SENDING` / `CONFIRMED` / `UNKNOWN_NEED_AUDIT` / `FAILED_DEFINITE`，杜绝重复发评或盲目重试。
- **精准命中与拟人交互（`douyin_cdp.py`）**：
  - 语义优先锚点 + 几何过滤 + 一次性 DOM 临时标记（防虚拟列表下标漂移）+ 严格 `elementFromPoint` 遮挡校验 + 顶栏精确像素位移补偿。
  - 分段缓动惯性滚动（3–6 步小 `mouseWheel` + 真实滚动容器识别 + 位移/`vid` 切换校验）。
  - 全部写操作默认 `dry-run`，显式 `--send` + 本地 `send.env` 开关才真实执行；明确后端 XHR 拒发优先于前端乐观 UI，不误取消点赞/收藏。
- **敏感信息拦截与异常熔断**：自动拦截内网/私网 IP、本机路径、SSH 密钥、密码等敏感内容；遇可见验证码或登录失效立即置 `PAUSED_FOR_HUMAN`（退出码 `3`）人工处理，绝不硬闯重试。

---

## 目录结构

```text
douyin-bot/
├── bin/
│   ├── douyin-ctl.py          # 统一主入口 CLI
│   ├── douyin_cdp.py          # 共享轻量 CDP 底座（双 Tab、精确命中、惯性滚动、安全检查）
│   ├── douyin_actions.py      # SQLite 5 态幂等账本
│   ├── douyin_chat.py         # 私聊/群聊增强（read-chat、单条引用 --quote、群聊真艾特 --mention）
│   ├── douyin_browse.py       # 浏览与组合互动（feed / profile / search / engage）
│   ├── douyin_read.py         # 图文全图翻页 + 视频抽帧 + 热评只读提取（支持自动判型 read）
│   ├── douyin_comment.py      # 作品评论原子模块（Draft.js 三信号 + XHR/DOM 双验真）
│   ├── douyin_react.py        # 作品点赞/收藏原子模块（三信号读态防误取消 + XHR 验真）
│   ├── video-digest.py        # 轻量视频文案/热评与抽帧摘要
│   ├── healthcheck.py         # 纯 CDP 综合体检（<0.2s）
│   ├── run-with-lock.sh       # 多模式 flock 防并发封装
│   ├── seestars-watchdog.sh   # 本地巡检 + work Tab 空闲 10 分钟自动停泊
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
| **状态体检** | `./bin/douyin-ctl.py status` 或 `./bin/healthcheck.py` |
| **巡检私信/群未读** | `./bin/douyin-ctl.py check-inbox` |
| **读会话消息与分享作品链接** | `./bin/douyin-ctl.py read-chat "示例群聊" --limit 15` |
| **发送私聊 / 群聊消息** | `./bin/douyin-ctl.py say "示例群聊" "收到啦"` |
| **单条消息引用回复（私聊/群聊通用）** | `./bin/douyin-ctl.py say "示例群聊" "看到了" --quote <msg_id\|片段\|last_other>` |
| **群聊艾特指定成员（自动去重 `@`）** | `./bin/douyin-ctl.py say "示例群聊" "快看这个" --mention "群成员昵称"` |
| **仅演练私聊/引用/艾特（不发、自动清草稿）** | `./bin/douyin-ctl.py reply --chat "示例群聊" --quote last_other --mention "群成员昵称" --text "演练"` |
| **刷信息流（推荐/关注/朋友，自动跳过直播）** | `./bin/douyin-ctl.py feed --source recommend`<br>`./bin/douyin-ctl.py feed --next 1 --skip-live` |
| **查看主页最新作品列表** | `./bin/douyin-ctl.py profile self --limit 10` |
| **关键词搜索作品** | `./bin/douyin-ctl.py search "树莓派" --limit 10` |
| **全量只读看作品（自动判图文/视频 + 热评）** | `./bin/douyin-ctl.py read <aweme_id或URL> [--keep-page]` |
| **同作品一次加载串行赞/藏/评（默认 dry-run）** | `./bin/douyin-ctl.py engage <ID> --like --favorite --comment "文案" --task-id t1 [--reuse-if-loaded] [--send]` |
| **单独点赞 / 收藏 / 评论（默认 dry-run）** | `./bin/douyin-ctl.py like <ID> --task-id t1 [--send]`<br>`./bin/douyin-ctl.py favorite <ID> --task-id t1 [--send]`<br>`./bin/douyin-ctl.py comment <ID> "文案" --task-id t1 [--send]` |
| **拟人分段惯性滚动** | `./bin/douyin-ctl.py scroll down 420 [--target CSS/@eN] [--at x,y]` |
| **停泊 work Tab 释放资源** | `./bin/douyin-ctl.py park-work` |

### 统一退出码约定

- `0`：成功（已验真 / 远端已生效 `already` 零点击 / dry-run 通过 / 查重跳过）
- `2`：参数非法、拒绝 `/chat` 目标或命中敏感词拦截
- `3`：检测到验证码 / 安全验证 / 登录失效 / `PAUSED_FOR_HUMAN`（必须立即中止人工处理）
- `4`：明确失败（作品不可见、URL 漂移、节点遮挡、状态 `unclear`、接口拒发；若 `rate_limited=true` 应暂缓）
- `5`：被安全闸或幂等账本拦截
- `6`：`UNKNOWN_NEED_AUDIT`（严禁盲目自动重试，须先只读审计确认远端状态后再显式 `--audit-retry`）
- `75`：`run-with-lock.sh --wait` 等待锁超时

---

## 运行离线单元测试

全套测试零网络依赖、零浏览器写操作：

```bash
python3 -m unittest discover -s tests -v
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
