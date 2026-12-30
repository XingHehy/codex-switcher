# Codex Switcher

轻量的本机 **Codex 多账号 / 多空间切换工具**（支持同一 ChatGPT 账号下的个人空间 + 团队空间，或多个独立账号）。
使用 Python 3.12+ 和 lmfpd，内置免构建中文 Web 管理页、本机 HTTP API、CLI 工具与后台定时巡检，面向人工日常使用与自动化 Agent 调度。

![Codex Switcher 界面预览](docs/screenshot.png)

---

## 核心特性

- **独立直查实时额度**：直接请求 OpenAI 官方 `wham/usage` 接口获取所有已归档账号（含非活跃备用号）的实时 `5h` / `7d` 余量与重置时间，不依赖第三方缓存。
- **防无脑切号与全耗尽智能调度**：
  - 当前账号仍有可用额度时自动切号保持不动；
  - 手动切向已耗尽/受限账号默认拦截并提示恢复时间（`--force` / `force: true` 可强切）；
  - 当所有已启用账号均耗尽时，自动计算每个账号受限窗口中最晚的重置时间，切换或保留至**最快恢复**的账号，并返回 `all_exhausted`、`next_reset_at`、`retry_after_seconds` 与可读中文 `message`，便于 Agent 精确排期。
- **东八区直观时间格式**：窗口 `resets_at` 与恢复时间统一输出 `YYYY-MM-DD HH:MM:SS+08:00`，Agent 和终端用户无需手动换算时区。
- **安全的 `refresh_token` 保护**：
  - 切号前自动将 `~/.codex/auth.json` 中 Codex 运行时轮换出的最新 `refresh_token` 回存至原档案，再原子替换目标档案；
  - 备用账号遇 `401` 自动 OAuth 刷新重试一次；活跃账号禁止抢刷，避免与运行中的 Codex 竞争一次性 `refresh_token`。
- **开箱即用的 Web 管理页**：双同心圆环展示 `5h` / `7d` 余量（悬停重置倒计时看具体日期）、可读套餐徽章（`Plus` / `Pro` / `Team Plus` / `Team Pro Lite` 等）、一键浏览器/设备码隔离登录、后台自动切号开关（默认关闭）、可调定时刷新间隔（默认 30 分钟）、定时预热与自动测降智后台异步执行与实时进度提示，内置 HTTP API / CLI 双 Tab 调用文档。
- **可选密码访问**：默认本机免密直进；启动时传入 `--token`（或 `CODEX_SWITCHER_API_TOKEN`）后启用无状态 Bearer 鉴权与密码解锁弹窗，支持多端/多标签页同时访问（`localStorage` 持久化登录态，点击「锁定退出」可随时清除）。

---

## 快速开始

### 1. 克隆项目

```bash
git clone https://github.com/XingHehy/codex-switcher.git
cd codex-switcher
```

> 环境要求：Python 3.12+。建议在虚拟环境中执行 `python3 -m pip install .` 安装命令（提供 `codex-switcher` 与 `codex_switcher` 入口）和 `lmfpd` 依赖；直接运行源码时，用启动服务的同一解释器执行 `python3 -m pip install lmfpd`。

### 2. 启动本机 Web 管理页与 HTTP 服务

macOS 推荐直接运行一键安装脚本，同时安装全局命令（`codex_switcher` / `codex-switcher`）与开机常驻系统服务：

```bash
./scripts/install-macos.sh --port 18765 --token "你的访问密码"
```

也可以手动临时启动：

```bash
python3 -m codex_switcher serve --port 18765 --refresh-interval 1800
```

启动后在浏览器打开 `http://127.0.0.1:18765/`：

1. 点击 **「＋ 新增账号 → 扫描本地当前账号」**，自动识别并归档当前正在使用的 `~/.codex/auth.json`（无需手填别名）。
2. 点击 **「＋ 新增账号 → 一键浏览器登录」**（或设备码登录），在隔离目录中登录另一个空间/账号并自动入库（全程不覆盖当前活跃登录）。
3. 顶部可配置 **「后台自动切号」开关（默认关闭）** 与 **「定时刷新」间隔（默认 30 分钟）**；切号后对**新启动或重启/续跑的 Codex 会话**立即生效。

如需启用访问密码保护：

```bash
CODEX_SWITCHER_API_TOKEN="你的访问密码" python3 -m codex_switcher serve --port 18765
# 或通过参数指定：python3 -m codex_switcher serve --port 18765 --token "你的访问密码"
```

---

## 定时预热（5h / 7d 窗口）

升级后重启 `serve` 并刷新管理页。默认每天东八区 **05:29、10:31、15:33、20:35** 检查所有启用且勾选「预热」的账号。定时预热和各账号「预热」默认开启。顶部可直接通过时间选择器添加或删除 `HH:MM` 时间点（24 小时制，自动去重、排序，全部清空即取消定时）。

- 仅 `serve` 在实时额度模式下每 15 秒检查一次，独立于定时刷新和自动切号。仅在目标分钟触发，先持久化当天时间点再执行，重启不重复，错过或中断不补发。
- 「立即预热」和 `codex-switcher warmup [name] [--force]` 可在关闭定时后手动使用。省略名称处理所有参与的启用账号。每次先查实时额度：
  - 有 `5h` 窗口的账号（如 `Plus` / `Team Plus`）：`5h` 已开启且未重置时跳过（`window_active`）；
  - 仅 `7d` 窗口的账号（如 `Pro` / `Team Pro Lite`）：`7d` 已开启且未重置时跳过（`window_7d_active`），满额或过期时正常预热；
  - 强制模式（`--force`）仅绕过窗口已开启检查；`7d` 耗尽或接口报告限额（`quota_exhausted`）、完全无窗口数据（`quota_unavailable`）、探测失败或账号停用时均不发模型请求。
- 每次实际调用会消耗少量额度。需要可用的 Codex CLI（可用 `CODEX_BIN` 指定）和账号可用的 `gpt-6-luna` 模型。使用独立临时 `CODEX_HOME`、0600 凭据和空工作目录，执行只读、低推理强度的 `codex exec` 请求回复 `ok`，40 秒超时，结束后清理。不会切号或写入当前登录文件。备用账号按原有逻辑在 401 后刷新，子进程不携带可用刷新令牌。
- CLI 和 HTTP 的结果数组逐账号返回 `name`、`at`、`slot`、`status`、`reason`。成功表示 CLI 正常结束，实际重置时间以之后的实时额度为准。账号行显示最近一次记录。

## 自动测降智（模型指纹）

升级并重启 `serve`，刷新管理页。在「降智检测」列勾选需要监控的账号，再打开概览的「自动测降智」。两级开关默认均关闭。默认每 60 分钟依次检测，开启或调整间隔后等一个完整间隔开始首轮。间隔设为 0 暂停定时检测，其余值须为至少 30 的整数分钟。

**「降智自动停用」默认开启，手动检测也生效。** 只想观察时请先关闭它。确认降智后停用该档案，若完成时仍是活跃号，使用现有切号流程切到有余量的备用号，与额度巡检的自动切号开关独立。无可用备用号时保留当前登录并记录原因。恢复参与切号需要手动启用账号。

```bash
codex-switcher fingerprint team5x --model gpt-6.3-astra --effort medium
codex-switcher fingerprint
```

- 「立即测降智」或省略名称只测已勾选且启用的账号。行末「··· → 测降智」或指定名称可单独测试未勾选的账号。默认跳过停用、额度耗尽的账号。手动 `--force` 可绕过停用和额度检查，未指定名称时仍限勾选范围。
- [lmfpd Python SDK](https://pypi.org/project/lmfpd/) 0.4.0 没有 CLI 入口。程序用当前 Python 生成三道题，调用本机 Codex CLI（可设 `CODEX_BIN`）并行采样，再由 SDK 严格评分。首次需要联网下载参考库，缓存于 `~/.cache/lmfpd/data.bin`。每轮最多 150 秒，消耗 3 次模型请求，复测时合计 6 次。采样复用预热隔离机制，临时凭据权限为 0600，清空刷新令牌和 API Key，结束后清理进程组和临时目录。
- 第一候选与目标同名（忽略大小写）且置信度 ≥50% 为正常。模型不匹配或置信度 <30% 时复测一次，连续两次异常才确认降智。匹配但置信度在 [30%, 50%)、样本不足、目标不在参考库或执行失败均标为未判定，不停用。置信度是参考库内的相对概率，无法证明服务端实际使用的模型。
- `POST /settings` 可更新 `fingerprint_enabled`、`fingerprint_interval_minutes`、`fingerprint_model`（默认 `gpt-6.3-astra`）、`fingerprint_effort`（默认 `medium`）和 `fingerprint_auto_disable`。账号独立开关通过 `POST /profiles/team5x/update` 传 `{"fingerprint_enabled":true}`。
- `GET /status` 的 `data` 和 `GET /profiles` 的响应顶层提供全局指纹配置和 `next_fingerprint_at`（东八区时间或 null）。后者的 `data` 仍是账号数组。账号含 `last_fingerprint_at`（Unix 秒）、`last_fingerprint_status`（`ok/degraded/failed/skipped`）、`last_fingerprint_model`、`last_fingerprint_confidence`、`last_fingerprint_reason`。
- 悬停或聚焦检测结果可查看 `fingerprint_history`，按新到旧保留最近 3 条。每条含 `at/status/target_model/reason` 及前三名 `candidates`（`rank/model/score/confidence`，置信度单位为百分比）。复测仅记录最终一轮，无有效评分时列表为空。不会保存题目或模型原始回复。

## Agent / 自动化接入

当 Codex 会话撞上额度上限中断时，调度 Agent 只需调用一次自动切号接口：

### HTTP API（推荐）

```bash
# 自动切号（有额度不动；用完切最优号；全耗尽切最快恢复号）
curl -sS -X POST http://127.0.0.1:18765/switch \
  -H "Content-Type: application/json" \
  -d '{"auto":true}'

# 查看当前状态与全局恢复时间
curl -sS http://127.0.0.1:18765/status

# 查看全部账号列表
curl -sS http://127.0.0.1:18765/profiles

# 立即刷新全部（或单个）账号实时额度
curl -sS -X POST http://127.0.0.1:18765/quota/refresh \
  -H "Content-Type: application/json" \
  -d '{}'
```

> 若服务端启用了 `--token`，请求需附带 `-H "Authorization: Bearer <密码>"`。所有 JSON 响应均为 UTF-8 原文（不转义中文），成功为 `{"ok": true, "data": ...}`，失败为 `{"ok": false, "error": "..."}`。

### CLI（服务未启动时可直接调用）

安装全局命令后可直接运行 `codex_switcher` 或 `codex-switcher`（未安装时用 `python3 -m codex_switcher`）：

```bash
codex_switcher status [--full]
codex_switcher list [--full]
codex_switcher probe [--full]        # 刷新全部已启用账号实时额度
codex_switcher switch --auto         # 自动切号
```

> `list` / `status` / `probe` 默认输出面向 Agent 的精简 JSON（仅含账号核心信息、实时额度与调度字段）；传入 `--full` 返回与 Web 端一致的完整 JSON。

### 关键调度字段

| 字段 | 说明 |
| --- | --- |
| `all_exhausted` | `false` 表示存在可用账号（`action == "switch"` 立即新开/续跑会话）；`true` 表示全部启用账号均已耗尽，已自动切至最快恢复账号 `active` |
| `next_reset_at` / `next_reset_iso` | 全耗尽时的最早恢复时间（`YYYY-MM-DD HH:MM:SS+08:00`），便于直接排期 |
| `retry_after_seconds` | 距离最早恢复的剩余秒数 |
| `message` | 可直接透传给日志或用户的中文结论 |
| `windows["5h"]` / `["7d"]` | `{remaining_pct, resets_at}`，配合 `cooldown` 与 `limit_reached` 判断单号可用性 |

---

## 全部 CLI 命令速查

全局选项（`--home`、`--auth`、`--usage-url`、`--quota-ttl`、`--issuer` 等）放在子命令之前：

```bash
python3 -m codex_switcher login [别名] [--device-auth]
python3 -m codex_switcher save [别名]
python3 -m codex_switcher list [--full]
python3 -m codex_switcher status [--full]
python3 -m codex_switcher probe [别名] [--full]
python3 -m codex_switcher warmup [别名] [--force]
python3 -m codex_switcher fingerprint [别名] [--model M] [--effort E] [--force]
python3 -m codex_switcher switch <别名> [--force] [--allow-untracked]
python3 -m codex_switcher switch --auto [--force]
python3 -m codex_switcher sync
python3 -m codex_switcher refresh <别名> [--force]
python3 -m codex_switcher edit <别名> [--note '备注'] [--priority 10] [--rename 新名]
python3 -m codex_switcher enable <别名>
python3 -m codex_switcher disable <别名>
python3 -m codex_switcher remove <别名>
python3 -m codex_switcher serve [--port 18765] [--refresh-interval 1800] [--token <密码>]
python3 -m codex_switcher daemon [--interval 30] [--once] [--dry-run]
python3 -m codex_switcher launchd-plist [--mode serve|daemon]
```

---

## HTTP API 一览

仅 `GET /`、`GET /static/app.css`、`GET /static/app.js` 公开；配置 `--token` 后下表所有接口均需 Bearer 鉴权，请求体最大 256 KiB。

`POST /warmup` 和 `POST /fingerprint` 默认异步执行。服务校验参数并预留账号后立即返回，例如 `{"ok":true,"data":{"started":true,"async":true,"targets":["work"],"already_running":["team5x"]}}`。`targets` 是本次新接收的账号，列表为空时 `started` 为 false。同一账号的同类任务不会重复启动。需要等待逐账号结果数组的脚本请在请求体中加 `"sync":true`。两个 CLI 命令仍同步返回完整 JSON。

`GET /status` 和 `GET /profiles` 的账号对象含 `warmup_running` 和 `fingerprint_running`，涵盖排队和执行中的手动、定时任务。任务结束后读取对应的 `last_warmup_status` 或 `last_fingerprint_status` 查看结果。管理页运行期间约每 2 秒刷新，空闲时每 60 秒刷新，临近计划时间会提前检查。

| 方法与路径 | 说明 |
| --- | --- |
| `GET /health` | 健康检查 |
| `GET /status` | 当前活跃账号、设置与全局恢复状态，含 `warmup_enabled`、`warmup_times`、`next_warmup_at`（东八区 ISO 时间或 null）及 `profiles` 中各账号的 `warmup_enabled`、`last_warmup_at`（Unix 秒）、`last_warmup_status`、`last_warmup_reason`、`last_warmup_slot` |
| `GET /profiles` | 全部已归档账号列表 |
| `POST /quota/refresh` | 直查官方实时额度：`{}` 刷全部，`{"name":"..."}` 刷单号 |
| `POST /switch` | 自动或指定切号：`{"auto":true}` 或 `{"name":"...","force":false}` |
| `POST /settings` | 持久化更新 `auto_switch`（布尔）、`refresh_minutes`（0–1440 整数）、`warmup_enabled`（布尔）、`warmup_times`（如 `["05:29","20:35"]` 或 `[]`） |
| `POST /fingerprint` | `{}` 检测已勾选账号，或 `{"name":"team5x","model":"gpt-6.3-astra","effort":"medium","force":false}` |
| `POST /warmup` | `{}` 预热全部参与账号，或 `{"name":"work","force":false}` 指定单个账号 |
| `POST /sync` | 将 `~/.codex/auth.json` 最新登录态回存至当前档案 |
| `POST /daemon/check` | 立即执行一轮守护巡检（支持 `{"dry_run":true}`） |
| `POST /profiles/save` / `/profiles/import` | 归档当前登录或导入完整 `auth.json` |
| `POST /profiles/{name}/update` | 更新 `rename`、`note`、`priority`、`enabled`、`warmup_enabled`、`fingerprint_enabled`（布尔） |
| `POST /profiles/{name}/refresh` | 轮换备用档案 OAuth 凭据（活跃档案需 `force: true`） |
| `DELETE /profiles/{name}` | 删除归档档案（保留当前 `~/.codex/auth.json`） |
| `POST /login/start`、`GET /login/status/{id}`、`POST /login/cancel/{id}` | 启动、轮询或取消隔离登录任务 |

---

## macOS 开机常驻（launchd）

### 方式一：一键安装脚本（推荐）

安装全局命令（`codex_switcher` / `codex-switcher`）并配置用户级 LaunchAgent（`RunAtLoad` + `KeepAlive`，日志写入 `~/.codex-switcher/server.log`，plist 权限自动设为 `0600`）：

```bash
./scripts/install-macos.sh --port 18765 --token "你的访问密码"
```

常用管理命令：

```bash
launchctl kickstart -k "gui/$(id -u)/local.codex-switcher"   # 重启服务
launchctl print "gui/$(id -u)/local.codex-switcher"          # 查看状态
./scripts/install-macos.sh --uninstall                       # 卸载全局命令与服务
```

### 方式二：手动生成 plist

内置 `launchd-plist` 默认生成 `serve` 模式的用户级常驻配置：

```bash
umask 077
mkdir -p "$HOME/Library/LaunchAgents" "${CODEX_SWITCHER_HOME:-$HOME/.codex-switcher}"
agent="$HOME/Library/LaunchAgents/local.codex-switcher.plist"
python3 -m codex_switcher launchd-plist --port 18765 --refresh-interval 1800 > "$agent"
plutil -lint "$agent" && launchctl bootstrap "gui/$(id -u)" "$agent"
launchctl print "gui/$(id -u)/local.codex-switcher"
```

停止或卸载常驻服务：

```bash
launchctl bootout "gui/$(id -u)/local.codex-switcher"
```

> 如仅需无 Web/HTTP 的旧版后台巡检模式，可传 `--mode daemon --interval 30`。

---

## 安全设计与数据目录

- **监听与隔离**：服务仅绑定 `127.0.0.1`，校验 `Host` 与同源 `Origin`，Web 页启用严格 CSP（`'self'`），所有 API 与页面绝不回显任何 token 原文。
- **权限与原子写入**：默认数据目录为 `~/.codex-switcher`（可通过 `--home` 或 `CODEX_SWITCHER_HOME` 指定），目录权限 `0700`，档案文件权限 `0600`，所有写入使用 `flock` 文件锁 + 临时文件 `os.replace` 原子落盘。
- **严禁同步或上传数据目录**：`~/.codex-switcher/profiles/*.json` 包含明文 OAuth 凭据，切勿纳入 Git 或云盘同步。

---

## 项目结构与测试

```text
codex_switcher/
├── __main__.py   # CLI 入口与 launchd-plist 生成
├── api.py        # 本机 HTTP 服务、鉴权与后台定时刷新线程
├── core.py       # Store 核心协调层（档案 CRUD、探测、切号、设置）
├── fingerprint.py  # 指纹检测、复测和调度
├── _fingerprint_worker.py  # SDK 出题、Codex 采样与评分
├── warmup.py     # 东八区定时预热、额度判断和隔离执行
├── policy.py     # 纯策略逻辑（候选排序、耗尽判定、最早恢复计算）
├── quota.py      # 官方实时额度抓取与东八区时间格式化
├── oauth.py      # OAuth refresh_token 刷新（自动遵循系统/环境代理）
├── login.py      # 隔离目录 Codex 浏览器/设备码登录
├── claims.py     # JWT 身份解析与自动命名
├── storage.py    # 原子落盘、文件锁与输入校验
└── web/          # 零构建前端（index.html / app.css / app.js）
scripts/
└── install-macos.sh  # macOS 全局命令与 LaunchAgent 一键安装/卸载脚本
docs/
└── screenshot.png    # Web 管理页最新预览截图（模拟数据）
tests/                # 单元测试（临时目录 + 回环 mock 服务，不触碰真实凭据）
```

运行全部单元测试：

```bash
python3 -m unittest discover -s tests -v
```
