---
name: buddy-web-checkin
description: 独立运行 WorkBuddy 每日活跃（签到）校验、签到礼物自动兑换、派猫猫旅行自动派遣，并在旅行精确到期时领取礼物后立刻再次派遣。全部通过 CDP 直连 WorkBuddy 客户端内嵌的成长中心页面，DOM 级操作，全程后台隔离、不抢焦点、不干扰人工操作。触发词：帮我签到、领今日礼包、自动签到、签到礼物兑换、派猫猫旅行、自动派遣、领取旅行礼物、旅行到期领奖、签到守护进程。
---

# buddy-web-checkin

这是一个**可作为独立服务执行的 CLI 技能**：运行时不依赖 WorkBuddy agent / 模型 / 在线 API，调度器是自带的标准库 `heapq`，状态在 SQLite，由 macOS LaunchAgent 直接拉起常驻进程。

**通道自动选择**（`[desktop].engine = "auto"`，默认）：WorkBuddy ≤5.13.2 走 **CDP**（`agent-browser` 打开客户端侧栏里的成长中心，`tools/cdp_client.mjs` 直连 iframe 做 DOM 级读取与点击）；≥5.14.1 客户端封锁 CDP，自动走 **agent-desktop**（macOS 辅助功能 / AX 语义点击，严格 headless）。两条通道都不抢焦点、不动光标。

操作对象依赖 WorkBuddy **5.11+**：成长中心是客户端内嵌页面，客户端需带调试端口启动（`scripts/launch-workbuddy-debug.sh` 一键完成）。

> `BUDDY_FREE_MODEL=1` 是按 WorkBuddy 技能设计时的运维确认闸门，**独立服务下不消耗额度，但按约定保留**：除 `model-check` / `deps` / `install-launchd` / `inspect` 纯本地运维外，所有命令都要该环境变量。LaunchAgent plist 已内置。

## 运行前置（硬依赖，缺一不可，先全过一遍再动手）

| 前置 | 要求 | 说明 |
|---|---|---|
| **WorkBuddy 版本** | **≥ 5.11.0**（实测 5.11.3） | **≤ 5.9.x 不支持**：成长中心还是网页版活动中心，客户端里没有内嵌成长中心和「Buddy加油站」浮层。官方日志里没有公开的 5.10，也未实测，按不支持处理 |
| 平台 | **仅 macOS 12+** | 依赖 `launchd` / `launchctl` / `lsof` / `defaults` / `pgrep` / `osascript`；Windows/Linux 不可用 |
| 客户端状态 | 已登录 + 主窗口存在（可最小化、不能关窗） | 成长中心挂在登录态里；关窗后没有可连的 webContents |
| 界面语言 | **简体中文** | 50+ 处按中文文案定位（`成长计划`/`立即领取`/`兑换`/`使用`/`抽奖(N)`…），仅成长中心入口可通过 `[growth].open_labels` 改 |
| 安装位置 | 默认 `/Applications/WorkBuddy.app` | 装在别处用 `WORKBUDDY_APP=/path/WorkBuddy.app` 指定（否则版本读不到） |
| Python | ≥ 3.11 | `tomllib` / `sqlite3` / `zoneinfo` |
| Node.js | **≥ 22** | `tools/cdp_client.mjs` 用全局 `WebSocket`；`agent-browser` 也要求 `engines.node >= 22` |
| 网络 | 能访问 `workbuddy.cn` + npm registry | 成长中心数据来自服务端；`npm install` 要拉包 |

**版本红线是自动的**：`deps check` 首项校验客户端版本；`checkin-now` / `once` /
`daemon` / `verify` 在版本过低时会**先退出（退出码 3）**并打印升级方式，
不会空跑一天。升级入口有两个：

1. 客户端左下角头像 → **检查更新**（5.11 目前灰度，可能提示已是最新）
2. 官方安装包覆盖安装（2026-11-15 验证可下载；务必拖进「应用程序」）：
   - Apple 芯片：`https://download.codebuddy.cn/workbuddy/saas/darwin-arm64/WorkBuddy-darwin-arm64-5.11.3.43806934-ecace0f7.dmg`
   - Intel：`https://download.codebuddy.cn/workbuddy/saas/darwin-x64/WorkBuddy-darwin-x64-5.11.3.43806934-ecace0f7.dmg`

> 注意：官方「历史版本下载」页最新只到 **5.9.3**，那就是网页版活动中心那一版，
> 照着官网下载会直接踩坑。完整兼容矩阵与升级步骤见 `docs/compatibility.md`。

## 安装第三方依赖（安装 / 重新拉取技能时必跑）

```bash
bash scripts/setup.sh               # 一键：npm install + config.toml + deps check（./run.sh 缺依赖也会自动安装）
./run.sh deps check                 # 六项：客户端版本 / Python / node / agent-browser / agent-desktop / WorkBuddy CDP
```

| 依赖 | 必需 | 说明 |
|---|---|---|
| WorkBuddy ≥ 5.11.0 | ✅ | 提供内嵌成长中心 + 左下角浮层；≤5.9.x 不支持 |
| Python ≥ 3.11 | ✅ | 标准库 tomllib / sqlite3 / zoneinfo |
| node ≥ 22 | ✅ | 跑 `tools/cdp_client.mjs`（CDP 桥，用全局 `WebSocket`） |
| agent-browser | ✅ | 跨 webContents 聚合快照/点击，打开成长中心（CDP 通道） |
| agent-desktop | ✅ | ≥5.14.1 的 AX 通道引擎；`npm install` 一并装齐；daemon 需给启动器 `bin/buddy-checkin-daemon` 授辅助功能 + 录屏，终端手跑给终端授权 |
| WorkBuddy CDP 端口 | 仅 ≤5.13.2 | 端口自适应（跟随客户端自报的 `DevToolsActivePort`）；缺失时 `ports negotiate --apply` + 重启客户端；≥5.14.1 自动走 AX 不需要 |

CDP 端口是全新安装最容易漏的一步：客户端**不认** `--remote-debugging-port` 启动参数，只认环境变量，且端口被占时没有任何回退。先 `./run.sh ports status` 看全貌（它会把每个候选端口的归属标出来），需要换端口用 `./run.sh ports negotiate --apply`，再重启客户端；`install-launchd` 会把端口写进登录项，避免重启电脑后失效。

## 用法

手动执行：`BUDDY_FREE_MODEL=1 ./run.sh <command>`。

| 命令 | 作用 | 是否需要人工 |
|---|---|---|
| `deps check` | 逐项检查依赖（安装后必跑） | 否 |
| `inspect` | 只读诊断：CDP 连通 / targets / 浮层签到状态 / 页面按钮（跨机器排查首选） | 否 |
| `status` | 当日任务账本 + 各任务下次检查 + 最近运行 | 否 |
| `checkin-now` | 每日签到一轮（点左下角浮层「立即领取」，服务端状态确认） | 否 |
| `makeup-now` | 漏签补签（成长中心日历 + 补登卡） | 否 |
| `exchange-now` | 兑换一轮 | 否 |
| `lottery-now` | 抽奖一轮（抽到券为 0） | 否 |
| `travel-now` | 派遣一轮（领礼物→派遣→读真实倒计时） | 否 |
| `once` / `verify` | 按账本跑完五个任务（= 一次重启自检） | 否 |
| `daemon` | 常驻：五个任务滚动，全终态静默到 23:59 | 否 |
| `install-launchd` | 写 daemon plist + 端口持久化（`--load` 立即加载） | 加载命令由你确认 |
| `ports status` | 端口全貌与判定（只读；跨机器排查把这段贴回即可） | 否 |
| `ports negotiate` | 协商空闲端口（`--apply` 落盘，需重启客户端生效） | 落盘可选 |
| `model-check` | 查看免费模型策略与确认状态 | 否 |

## 签到语义（2026-11-14 更正，重要）

**当日签到 = 点主窗口左下角「Buddy加油站」浮层的「立即领取」**。之前「已无签到
按钮、签到 = 读活跃地图」的结论是错的：卡片是远端运营位下发的 HTML（`app.asar`
里搜不到），且活跃地图只代表今天用过客户端，与签到领积分无关 —— 那版实现从来没
真正签到过，却天天报 `confirmed=True`。

- 卡片在 `div.daily-checkin` 内 `.wb-slot--avatar-top-combo` 的 **shadow DOM**，
  light DOM 永远为空（读 textContent 会误判浮层不存在）
- 签到按钮 `#go` + `data-track-props={"type":"checkin"}`；成功后 `#tt` 出现
  「领取成功」，签到卡从轮播里消失
- **权威判据是服务端状态**：React fiber 上 `AvatarTopComboSlot.checkinData`
  （`today_checked_in` / `today_credit` / `checkin_dates`），可用
  `onRefreshCheckin()` 现场重新拉一次。卡片在不在、toast 文案都只是外观，
  不能当判据（卡片消失也可能是运营位换配置或被关掉）
- 浮层被关掉时先从侧栏用户菜单重新唤起（`avatar_menu_fuel_station`），再点 `#go`
- 漏签在成长中心日历补：漏签格 `.gs-cal-cell.is-makeup-clickable`（`dt-remark`
  里有 date / cardBalance），点开 `.gs-cell-toast--makeup` 再点「使用」消耗一张
  补登卡；**这些格子只认 CDP 真实鼠标事件**（`Input.dispatchMouseEvent`），
  JS 的 `element.click()` 点了没有任何反应
- 日历图例（2026-11-15 实测）：**已打卡**是同一色系 4 阶（`--wb-heat-cell-1..4`，
  alpha 0.18/0.36/0.58/0.82，深浅只代表活跃度）；**未打卡（可补登）**是纯白
  `rgb(250,250,250)`，与未来日期 `is-todo` 同色。所以「未打卡」必须叠加 class 判断，
  只看颜色会把未来日期也算成漏签。今日已签 = 该格实心 `rgb(111,229,198)` alpha=1
- 补签判定不查签到元数据，只消费服务端下发的可补入口，另加两道校验：
  **渲染完整性**（格子数≥28、恰有一个 `is-today`、有 `is-todo`、本月每格都在，
  否则记 pending）与**缺口交叉校验**（已过天数 − 已打卡格数 = 缺口；
  已打卡格数不可能少于「当前连续登录 N 天」）

## 五个任务与当日账本

任务：`checkin` 签到 / `exchange` 兑换 / `makeup` 补签 / `lottery` 抽奖 / `travel` 派遣。
顺序固定为 **checkin → exchange → makeup → lottery → travel**：补登卡来自兑换奖励，
先拿卡再补签。每个任务给出三态之一，写进账本 `~/.local/share/buddy-web-checkin/progress.json`：

- `done`：用可复核证据确认完成（服务端状态 / 奖励项变已兑换 / 券为 0 / 次数用尽）
- `impossible`：今天确实做不了（补登卡 0 / 没有抽奖券）
- `pending`：还没成功，按 60→120→300→600s 退避重试

**只有五项全部终态**才静默到 23:59；次日 0 点账本翻页。**重启不受静默控制**：
启动即五项各跑一遍并用真实状态纠正账本，写错的 `done` 会被改回 `pending` 并补做。

**派遣时长每次不同**：页面只提示 1～4 小时，必须派遣后重读「旅行倒计时 HH:MM:SS」
算 `due_at`，禁止写死间隔。倒计时走完先领奖励（「领取礼物」）再派下一次；
页面提示「明天再来 / 今日已派完 / 次数已用完」才记为今天结束。

## 执行约束

- **不抢焦点**：所有操作走 CDP 协议（DOM 级 click），不激活窗口、不移动光标、不合成物理输入
- **状态只认结构**：用 `.gs-cal-cell` 类名、`button` 的 disabled、`旅行倒计时` 文本判定；不靠模糊文案猜测
- **兑换保守**：`兑换奖励` 只点弹窗里已解锁档位，`抽奖(N)` 仅 N>0，`开启盲盒 a/b` 仅能量满；补登卡与日期按钮永不自动消耗
- **不做任务**：`去完成` 一类任务按钮永不点击
- **用完收界面**：任务结束（签到校验 / 领取 / 派遣 / 兑换）后关闭成长中心弹窗；只关本次由工具打开的，用户自己开着的页面保持原样、不抢。`close_page_after_action=false` 可关闭该行为
- **幂等**：所有领取经 SQLite 唯一键去重，重复运行不重复领
- **失败不换通道**：CDP 不可达时明确报错并给修复命令，不静默降级
- **不自动登录**：不填账号密码、不绕验证码
- **时间口径**：一律北京时间；naive 时间按北京时间解释
- **凭据**：输出脱敏，不读取或导出客户端登录态与令牌

## 跨机器排查

另一台机器失败时按顺序跑：`./run.sh deps check` → `./run.sh ports status` → `./run.sh inspect`
→ 对照 `docs/troubleshooting.md` 的现象表。入口文案不同改 `[growth].open_labels`（如 `["成长计划"]`）。

文档导航：`docs/README.md`（安装 `docs/install.md` / 端口 `docs/ports.md` / 判据
`docs/checkin-semantics.md` / 用法 `docs/usage.md` / 架构 `docs/architecture.md` / 排查
`docs/troubleshooting.md`）。

## 免费模型约束（历史约定，独立服务下不耗额度）

1. 手动执行前以 `BUDDY_FREE_MODEL=1` 显式确认，否则命令拒绝执行（退出码 2）。
2. `install-launchd` 生成的 plist 已内置 `BUDDY_FREE_MODEL=1`。
3. 查看策略：`./run.sh model-check`（纯本地运维）。

## Git 管理

仓库 `https://github.com/timesky/t-buddy-checkin`（`main`）。`.gitignore` 排除 `config.toml`、`tools/node_modules/`、`*.png`、`*.sqlite3`、`last-checkin-result.json` 等本地产物。
