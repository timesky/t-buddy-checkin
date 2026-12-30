<style>
  :root { --wb-max-width: 980px; }
  body { max-width: var(--wb-max-width); margin: 0 auto; padding: 0 24px 48px; }
  pre, table { max-width: 100%; overflow-x: auto; }
  img { max-width: 100%; height: auto; }
</style>

# 变更记录

[← 文档索引](README.md) · [主 README](../README.md)

只记「行为/判据发生变化」和「踩过的坑」，不记纯重构。

## 2026-12-30 · 远端实测：兑换确认弹层（取消 / 继续兑换）+ 半渲染误判 done 修复

- **补登卡满强制兑换实测（远端 5.13.2）**：点奖励档位「兑换」后，弹层会把原档位按钮
  **整个替换**成「取消 / 继续兑换」（不是确认按钮追加在原按钮旁边）。旧判据
  `target in 可兑列表` 因此永远为假 → 每轮报 `milestone click had no effect: 兑换`。
  现在看到确认按钮（`EXCHANGE_CONFIRM_LABELS` 且非 target）就直接点继续：实测点「继续兑换」
  后三档全部变「已兑换」，`抽奖(1)` 到账；AX 通道（≥5.14.1）同步修复。
- **半渲染不再误判 done**：成长中心 iframe 未渲染完（`state=unknown`、0 个按钮）时，
  兑换曾返回 ok `nothing exchangeable`、抽奖曾返回 ok `no lottery ticket`，把任务记成
  终态并静默一整天。现在两者在页面不可读时一律 pending 重试。
- **踩坑**：WorkBuddy 重启后令牌未就绪期间，`_reload_iframe()` 可能把 iframe 刷成
  `{"error":"invalid or expired login credential"}` 整页 JSON；此时读到的状态全空，
  等客户端登录态就绪后从入口重新打开即恢复（不是凭证真的失效）。
- **远端重启后 CDP 恢复条件**：WorkBuddy 若先于 `com.local.workbuddy-cdp-env` 启动，
  不会带 `--remote-debugging-port`（18488 退回内部服务返回 `{"ok":false,"error":"Not Found"}`），
  需要重启一次 WorkBuddy 客户端。

## 2026-12-30 · 通道自动识别 + 补登卡已满仍强制兑换 + 依赖必装/自动安装

- **通道自动选择**：`[desktop].engine` 默认 `auto`，按 WorkBuddy 客户端版本自动判定：
  ≥5.14.1 → agent-desktop（AX，CDP 已被封锁）；≤5.13.2 → CDP。`status` / `inspect`
  打印「通道判定」（如 `auto：客户端 5.14.2 ≥ 5.14.1 封锁 CDP → agent-desktop`）。
  显式 `agent-desktop` / `cdp` 仍可覆盖；`[growth].engine="agent-desktop"` 旧写法继续生效。
- **兑换（两条通道）**：补登卡/补签卡持有量已满时，奖励档位按钮文案可能变化（如
  「补登卡已满，仍要兑换」）或点击后弹确认框；现在这类档位仍判为可兑并自动点确认继续，
  不再因为补签卡满而跳过同档的积分、能量、抽奖券。
- **依赖必装 + 开箱即用**：`agent-browser`（CDP）与 `agent-desktop`（AX）都列为必需依赖；
  新增 `scripts/setup.sh` 一键安装（npm install + 生成 config.toml + deps check）；
  `./run.sh` 发现缺 npm 依赖自动 `npm install`；`deps check` 在 auto→AX 模式下不再把
  CDP 端口算作必需项，`agent-desktop` 缺失会判红。
- 实测（12-30）：本机 5.14.2 自动选中 agent-desktop；`once` 五任务终态。

## 2026-12-30 · TCC 授权落地：daemon 经启动器实测跑通 + 安装教程补授权步骤

- **实测结果**：给 `bin/buddy-checkin-daemon` 加进「辅助功能」与「录屏与系统录音」列表后
  `launchctl bootstrap` 拉起 daemon（pid 78720），00:48:58 起五任务全绿：
  checkin done（油卡「今日已领取」）、exchange done（本月已兑换）、makeup impossible
  （无补登卡）、lottery done（无券）、travel pending（已领 6 积分 + 已派遣，10799s 后到点再领）。
  `state.sqlite3` 的 `claims` 记录了 `2026-12-30|checkin|daily`。
- **确认的坑**：
  - 授权必须加 **启动器** `bin/buddy-checkin-daemon`（launchd 主进程），不是 python、
    不是 `agent-desktop` 本体；加完后**不需要重启客户端**，daemon 重新 bootstrap 即可。
  - 系统设置里用 **+** → **⌘⇧G** 粘贴路径选中文件（或 Finder 里拖进去）；提示页面是
    「录屏与系统录音」+「辅助功能」（macOS 27 叫「设备控制与数据访问」）。
  - 重编启动器 cdhash 变化需重新添加授权。
  - `launchctl bootout` 在沙箱里能成功但 `bootstrap` 会失败（5 号错误）→ **不要在沙箱里
    bootout daemon**，否则要用户终端手动 bootstrap 才能恢复。
- **文档（开源面向读者，全程用仓库相对路径）**：`docs/install.md` 新增 §6「agent-desktop
  通道（WorkBuddy ≥ 5.14.1 必做）」含 build 启动器 → 配置 → 两个系统设置页面授权 →
  自检命令 → 终端手动跑需授权终端 App；§4 改为仅 ≤5.13.2 适用；README / README_EN
  快速开始处加 ≥5.14.1 指引。

## 2026-12-29 · 5.14.1 封锁 CDP → 新增 agent-desktop（AX）通道

- **背景**：WorkBuddy 5.14.1 起客户端封锁 `remote-debugging-port`，CDP 通道彻底失效
  （本机 12-27/28/29 三天漏签）。基线 tag `wb-5.14.1-pre-agent-desktop`。
- **通道**：`adapters/desktop_agent.py` 重写为 agent-desktop CLI 适配器（严格 headless：
  只有 AXPress 语义点击 / snapshot / scroll-to / screenshot --window-id，绝不
  `--headed`、`--xy`、`focus-window`、物理点击，不抢焦点不动光标）：
  - `AgentDesktopSigner`（签到）：先读侧栏「Buddy加油站」卡片动作按钮；不在轮播位
    时经「卡片标题 → 头像菜单 → Buddy加油站」唤出；文案 `立即领取/今日已领取…`
    判已签/点击，点后等「领取成功」或按钮变已签再复核。成长中心模态弹窗挡住主界面
    时先关掉弹窗再读（`_dismiss_blocking_dialog`，close 或 Escape）。
  - `AgentDesktopGrowth`（五任务）：`ensure_page` 打开「成长计划」dialog
    （立即前往 → 成长计划标题 → 头像菜单），`calendar_scan` 读月历（今日格靠截图像素
    判底色），`makeup` / `claim_gift` / `dispatch` / `tick` / `lottery` /
    `claim_exchanges` / `refresh_display` 与 CDP 版同契约；任务级 `@_ax_auto_close`
    与 `session()` 在结束时收掉子页、仅关自己开的弹窗。
- **开关**：`[desktop].engine = "agent-desktop"` / `[growth].engine = "agent-desktop"`
  （`cli.use_agent_desktop`）；该模式下跳过 CDP 端口探测（`inject_port`/`ensure_env`）。
- **实测坑 1（AX 空壳）**：成长中心 iframe 是独立 renderer；同样点「立即前往」，
  有时打开即完整（45 refs），有时永远只有空壳（11 refs：`dialog→group→group 成长计划`，
  无 webarea 子树），等 15s+ 不恢复，但关掉重开约一半概率恢复。→ `_open_page`
  改为有界重试（`growth.open_attempts` 默认 4，`dialog_ready_wait_sec` 默认 3s）：
  空壳就关掉（关闭按钮或进程定向 Escape）再走入口重开；`calendar_scan` 在弹窗
  开着但未就绪时也走 `ensure_page` 自愈。
- **实测坑 2（今日格像素坐标）**：`screenshot --window-id` 截图四周阴影边距
  **不对称**（实测 2032×1072 截图对应 1920×960 窗口：左 56 右 56，上 38 下 74），
  旧公式 `(shot−window)/2` 套 y 轴会偏 1 行多。改用截图 **alpha=255 包围盒**原点上
  映射（`png_opaque_bbox`，PIL 或标准库解码均可）；「今日」文字节点只是格内小标签
  （25×18），胶囊背景 106×31，采样点改为文字中心左右 ±42/±34、上下 ±6 共 8 点，
  ≥5 点青绿 `(95,231,200)` 判已签。
- **实测坑 3（展示刷新）**：AX 版 dialog 关掉即卸载、重开即重新拉数据；`refresh_display`
  已开分支"关→重开"后，若弹窗是自己开的（`_opened_this_run`）且不在 session 内，
  刷新完顺手关掉，不留给用户；用户自己的弹窗保持打开。
- **实测坑 4（沙箱）**：agent-desktop `press`/`list-apps` 依赖 `ps` 进程清单，在受限
  沙箱下会 TIMEOUT；`press_escape` 失败时退回 `CGEventPostToPid` 直接向目标 pid 投递
  Escape（同样不聚焦、不动光标）。daemon（launchd）下无此问题。
- **判据不动**：签到仍 `judge=bool_fallback` + 成长中心日历交叉验证（像素判今日格），
  交叉验证失败照旧 pending + 强制重签 + `retry_after=10800`。
- **兼容性**：5.14.1+ 用 agent-desktop 通道；5.13.2 及更早继续 `engine=cdp`（CDP 通道
  代码未动）。复测全测 253 项通过。
- **实测坑 5（TCC 授权归属，2026-12-29 晚）**：macOS 把辅助功能/屏幕录制授权记在
  **责任进程**上。旧 plist 是 `/bin/sh run.sh daemon` → exec python3.11，责任进程成了
  Homebrew 的 python 解释器：给 `agent-desktop` 本体授权**对 daemon 无效**（子进程继承
  的是 python 的责任身份），给 python 授权又随 brew 升级换路径/cdhash 失效且范围过宽。
  → 新增 C 启动器 `launcher/daemon_launcher.c`（构建为 `bin/buddy-checkin-daemon`，
  `scripts/build-daemon-launcher.sh`）：作为 launchd 主进程 fork 出 `run.sh daemon`，
  自己常驻转发信号；agent-desktop 模式下 `install-launchd` 自动改用它启动，TCC 授权
  只需绑定这一个稳定可执行文件（辅助功能 + 屏幕录制各加一条；**重编启动器后 cdhash
  变化需重新授权**）。诊断证据（daemon 真实上下文）：python 进程 `AXIsProcessTrusted=False`、
  子进程 `agent-desktop permissions` 报 `accessibility: denied`。

## 2026-12-23 · 主窗口 tab 编号洗牌：动态识别替代硬编码 t1

- **现象**：12-23 本机签到实际成功（强制重签 claimed streak=74d），但日历
  交叉验证打不开成长中心页，按政策挂起 10800s；`agent-browser snapshot`
  返回 `(no interactive elements)` 全天空转。
- **根因**：客户端重启后 tab 编号**洗牌**——WorkBuddy 主窗口变成 t2，
  t1 是一个 data: 内嵌空白页。12-11 的修复硬编码「切回 t1」，这次反而
  切到错误页面，且 `_looks_like_client` 检查不到按钮但不触发自杀重建
  （快照里没有 workbuddy 字样时才计数）。
- **修复**：新增 `_select_main_tab` 动态识别主窗口——遍历 tab 列表，
  title 含 WorkBuddy 或 url 含 WorkBuddy.app 的才是主窗口；data: 内嵌页、
  global-search 等辅助窗口全部排除。活跃 tab 已是主窗口则直接通过，
  否则 `tab <id>` 切过去；列表里没有主窗口则 connect 重连。
- **兼容性**：纯本机 agent-browser 交互逻辑，不涉 WorkBuddy 版本不兼容；
  基于 `wb-5.13.2-uncertain-3h`（5.13.2 实测）之上，修复后 tag
  `wb-5.13.2-dynamic-tab`。
- **教训**：tab 编号不是稳定标识（客户端重启会洗牌）；同一次事故里
  「日志说签到成功」和「日历无法确认」可以并存——跨链路证据不足时按
  未完成处理是正确的（12-20 政策），但也说明强制重签成功后的证据链
  必须能自证（claimed streak=74d 已是真签，只是日历通道没打开）。

## 2026-12-20 · 每次检查都 reload（用户要求，杜绝旧渲染文字不一致）

- **背景**：SPA 旧渲染问题持续演化——11-23 跨天不刷新、12-21 同天内连登
  数字/奖励到账展示延迟（「本月已连登1天」vs 实际 2 天）。凡基于旧渲染的
  检查都可能读到与真实状态不一致的文字。
- **变更**：用户要求**每次检查都无条件 reload**，不再判断新旧：
  - `calendar_scan`：扫描前重载 iframe 再读（删除 stale 二次扫逻辑）；
  - `ensure_page` 已开分支：无条件重载；
  - `refresh_display` 已开分支：无条件重载；
  - `_refresh_if_stale` 删除，统一为 `_reload_iframe`（无条件 reload + 轮询恢复）。
- **代价与收益**：每次检查多 2~5 秒（reload 等待）；换来检查结果与真实状态
  永远一致，连登数字/奖励到账/日历缺口不再有延迟窗口。
- **兼容性**：纯行为变更，不涉版本不兼容，无需迁移；基于
  `wb-5.13.2-crosscheck-v2`（WorkBuddy 5.13.2 实测）之上。

## 版本兼容 tag 政策（2026-12-17 起）

每次遇到 WorkBuddy 版本不兼容：**先给当前还能工作的最后状态打 tag 固定基线，再修复；修复验证后打新 tag**。每个 tag 的 message 注明该阶段兼容/实测的 WorkBuddy 版本与已知限制。历史阶段已回溯补齐：

| tag | commit | 实测兼容 WorkBuddy | 已知限制 |
|---|---|---|---|
| `wb-5.11.x-final` | f636de8 | 5.11.2 / 5.11.3 | 5.12.1+ 升级换 node 目录会瘫 |
| `wb-5.12.x-final` | bff308e | 5.12.1 / 5.12.3 | 5.12.3+ bool_fallback 判据不可靠（12-16 假成功） |
| `wb-5.13.1-crosscheck` | f253291 | 5.13.1（5.12.3 亦适用） | **交叉验证有漏洞：scan 不可用时宽容放行（12-19 二次假成功）** |
| `wb-5.13.2-crosscheck-v2` | （本条目修复） | 5.13.2 实测 | — |

## 2026-12-20 · 交叉验证二次事故修订：证据不足当作没签

- **现象**：12-19 再漏一天——浮层 claimed streak=70d 连续递增、夜检 already，
  makeup 次日报 `missed=2026-12-16,2026-12-19`。12-17 部署的交叉验证没有拦住。
- **根因**：首版交叉验证在「日历扫不到」时采取不降级原判的宽容策略。而
  `calendar_scan` 是纯 eval、**没有内部开页**——00:00 签到时成长中心页几乎
  必然关着，scan 必然 eval_failed → `scan_incomplete` → 假成功天天溜过。
  交叉验证自部署以来实际从未生效。
- **修复**：`_cross_check_calendar` 修订为「证据不足就当作没签」：
  1. 先 `ensure_page` 打开成长中心页；
  2. 开页失败 / 扫描不完整 / 日历说没签，一律推翻乐观态改判 pending
     （绝不写账本），并触发一次 `claim(skip_already=True)` 强制重签；
  3. 重签后再交叉验证，日历确认已签才记 done。
- **兼容性**：仅依赖既有 ensure_page/calendar_scan/claim 通道，向后兼容
  5.11.x / 5.12.x / 5.13.x，无配置、无 API 破坏，不需要迁移 tag；新 tag
  `wb-5.13.2-crosscheck-v2` 注明实测兼容 5.13.2。
- **教训**：「宁可多试，不可漏签」——证据不足时的宽容策略在凭证天生缺失
  的场景等于没有防线；交叉验证必须自己保证证据可得（先开页再验证）。

## 2026-12-17 · bool_fallback 假成功漏签：日历交叉验证 + 强制重签

- **现象**：12-16 本机浮层 `claimed credit=100, streak=67d`、22:00 夜检 `already`，
  但 12-17 凌晨 makeup 扫描发现服务端日历 12-16 是缺口，补登卡 0 张无法补。
  streak 66→67→68 连续递增进一步证实浮层 streak 是乐观摘要、与服务端落库脱钩。
- **根因**：5.12.3+ 服务端不下发 `checkin_dates`，`judge_checked_today` 退化
  `bool_fallback`（信 `todayCheckedIn` 布尔）；前端乐观态把假成功锁死成
  already 短路，当天永远不会重试点击。
- **修复**：
  1. `Actions._cross_check_calendar`：判据为 `bool_fallback` 时用成长中心日历
     （服务端权威渲染）交叉验证——日历说没签就推翻乐观态改判 pending，绝不写账本；
     日历扫不到时不降级原判（避免误伤真成功）。
  2. 乐观态被推翻后 `fuel.claim(skip_already=True)` 强制重签一次（绕过 already
     短路；按钮在乐观态下文案仍是「立即领取」，服务端幂等），点完再交叉验证。
  3. `date_in_dates` 权威判据不触发交叉验证。
- **兼容性**：仅依赖既有 calendar_scan / claim 通道，向后兼容 5.11.x / 5.12.x /
  5.13.1，无配置、无 API 破坏，**不需要迁移 tag**；新 tag
  `wb-5.13.1-crosscheck` 注明实测兼容 5.13.1。
- **教训**：展示层摘要（streak 递增）不能当落库证据；判据字段消失后必须找
  服务端权威渲染做交叉验证，而不是退回乐观布尔。

## 2026-12-11 · 辅助窗口抢占活跃 tab：必须切回主窗口 t1

- **现象**：12-10 本机签到成功但 exchange/makeup/lottery/travel 全日报
  `snapshot has no button "成长计划"`，daemon 连续 3 轮看不到 WorkBuddy 窗口
  就自杀重启，重启后仍复现，全天 100+ 次空转。
- **根因**：用户打开了 WorkBuddy「全局搜索」辅助窗口，CDP 多出一个 page
  target，agent-browser 活跃 tab 停在 t2（搜索面板）。旧 `_ensure_connected`
  判据 `"t1" in out` 只查 t1 **存在**、不查是否**活跃**，误判连接正常，
  后续所有 snapshot 都在搜索面板上找入口。
- **修复**：判据改为 `→ [t1]`（活跃标记）；t1 存在但非活跃时执行
  `agent-browser tab t1` 切回主窗口，无需重新 connect。
- **兼容性**：仅依赖 agent-browser 既有的 `tab t1` 命令，兼容 5.11.x / 5.12.x，
  无配置/API 破坏，不需要迁移，未打不兼容 tag。
- **教训**：CDP 可达 ≠ 连对窗口；多 target 场景下必须校验活跃 tab。

## 2026-12-04 · 客户端弹层遮挡入口：Esc 收层后重试

- **现象**：12-04 远端全天五任务 pending。客户端升级重启后恢复了一个
  user-menu 弹层（`div#wb-popover` 内 `div.user-menu-section`），把侧栏
  「成长计划」入口盖住，agent-browser 报
  `Element '@e103' is covered by … at its click point`；同日本机客户端
  5.12.1→5.12.3 升级重启，CDP 9222 数小时拒绝连接后自行恢复。
- **根因**：`ensure_page` 的入口点击路径只处理「找不到入口」，没有处理
  「入口存在但被弹层遮挡」——点击被弹层拦截后就直接放弃，全天空转。
- **修复**：`_open_via_labels` 点击失败且错误含 `covered by` 时，按一次
  `Escape`（trusted 按键，复用任务收尾的 `_ab("press", …)`）收掉最上层
  弹层，再重试该入口一次。无遮挡时不触发。
- **兼容性**：向后兼容 5.11.x / 5.12.x，无配置、无 API 破坏，**不需要
  升级迁移**；未打不兼容 tag。C 覆盖场景是通用兜底，任何客户端弹层
  挡入口都适用。
- **教训**：客户端升级有两类破坏——CDP 端口层（历史上 3 次，均需重启
  客户端恢复）和 UI 弹层层（本次）；后者 agent-browser 会明说
  `covered by`，按提示 dismiss 即可，不要当成「入口被删」。

## 2026-11-23 · 跨天不刷新：makeup 报幽灵缺口、travel 全天没派遣

- **现象**：11-23 两台机器凌晨起，makeup 每 10 分钟报
  `calendar not fully rendered (missing_days=[22])` 直到晚间；travel 在
  00:00 读到「明天再来」误判派遣次数用完（实际当天一次没用），全天没派出、
  没领奖。而用新进程现场扫描，日历完好（22 号已签、23 号已签）。
- **根因**：成长中心 SPA **跨天后不自动重取数据**——iframe 一直停留在昨天
  打开时的渲染（is-today 指着 22）。旧渲染下：
  - CALENDAR_SCAN_JS 把 is-today 格子的 day 强制映射为客户端当天日号（23），
    昨天（22）的格子被顶掉，`seen` 恰好吃掉 22 → `missing_days=[22]`，
    render_ok=False，makeup 只能 pending——幽灵缺口，实际上 22 号无缺口；
  - travel/exchange 读到的按钮状态全是昨天的（「明天再来」是 11-22 的真实
    状态），误判成今天的终态。
- **修复**：新增跨天新鲜度探测（is-today 格子渲染的日号 ≠ 客户端真实日号
  即判 stale），`ensure_page()` 与 `calendar_scan()` 发现 stale 就
  `location.reload()` 重载 iframe（只重载 iframe，不动客户端主窗口）并等待
  重扫一轮。182 项测试全绿（新增 4 项守卫）。
- **教训**：长驻 SPA 页面的「已渲染状态」不可跨天信任；任何「已用完/已签」
  类读数前先校验页面日期上下文，否则读到的是昨天的世界。

## 2026-11-21 · 夜检 22:00（checkinData 乐观态假成功）

- **事故**：11-20 00:00:02 本机判定 `claimed: credit=100, streak=42d`，
  浮层全天显示已签到；次日 0 点 makeup 却用补签卡补了 11-20 —— 服务端
  当天没落库。checkinData 是前端乐观更新，claim 反馈不是服务端回执；
  连签天数回显（42/43d）也与服务端重算值（20d）不符。
- **修复**：调度器新增**夜检**（`[schedule].evening_check_at`，默认 22:00）：
  全部终态后先睡到 22:00 做一次全量复核，然后才静默到次日 0 点。假成功
  会在夜检被日历缺口交叉暴露（makeup 变 pending 而非 no missed day），
  当天还能重试补救，0 点翻页后的 makeup 仍是最后兜底。置 `""` 关闭。
- 单测 178 项全绿（新增夜检守卫 2 项：只检一次 / 抓假成功并重试）。

## 2026-11-18 续 · 内部端口 18488 误判成 CDP（e72e7a2）

- **事故**：两台机器重启后 daemon 全部任务报
  `CDP 18488 unreachable: HTTP Error 404`。18488 是客户端**内部服务**端口，
  不是 CDP。
- **根因链**：旧版 `owner_state()` 在 HTTP 探测失败时用 lsof 兜底，只要监听
  进程的 exe 属于 WorkBuddy 就判 `owned`——而客户端很多内部端口都是它自己的
  进程在听，全部中招。更糟的是曾在这个误判状态下跑过 `ports negotiate
  --apply`，把 18488 写进了登录项 plist / gui 域 env / config.toml 三处持久化；
  电脑重启后客户端带着 18488 启动 → CDP 绑定失败（端口被内部服务占用）→
  整个客户端无 CDP。
- **修复**：`probe()` 对 `/json/version` 非 200 记 `http_error`；
  `owner_state()` 对 `http_error` 直接判 `foreign`，**不走 lsof 兜底**——
  exe 归属只在「200 但无 UA」时参与判定。404 ≠ CDP。
- **顺带发现**：客户端 5.11.3 会**自己协商 CDP 端口**并写 DevToolsActivePort
  （不完全吃环境变量）；候选链里新增「进程监听」来源（`lsof` 按客户端 pid
  过滤），active_file 优先正好兜住这种行为。
- **文档**：`docs/ports.md` 更新候选来源表（六级）与归属判据；
  `negotiate --apply` 增加警告：必须在归属判定正常的版本上执行。
- 单测 174 项全绿（新增 404 守卫测试）。

## 2026-11-18 · 端口自愈 + 跨天强制翻页（另一台机器 11-18 全天没跑）

- **事故**：另一台机器 11-17 10:37 起 `checkin` 每 10 分钟报
  `CDP 9222 unreachable`，持续到 11-18 全天；浮层显示可签到但工具连不上，
  11-18 的派遣/领取/补签/兑换/抽奖全部没有执行。
- **原因一（端口缓存）**：`fuel_card.py` 构造时取 `config_port` 且永不重探；
  daemon 长驻期间客户端重启换到 9223 后，签到任务一直打旧端口 9222。
  `growth_browser` 每轮 `ensure_page()` 都 `ports.resolve()` 自愈，所以
  travel/exchange 昨天还能跑——同机同 daemon 两条路径行为不一致。
- **修复一**：`fuel_card.page_ws()` 增加 `_heal()`：CDP 不可达时按真实状态
  重探端口（env / active_file / 区间探测）并清 renderer 缓存后重试一次，
  与 `growth_browser._heal()` 行为对齐。
- **原因二（跨天不翻页）**：账本翻页只走「全部终态 → 静默 → 午夜醒来
  reset」路径；只要有任务整夜 pending（heap 永不为空），该路径永远走不到，
  账本日期停在昨天，新的一天其余四个任务挂着旧 done 全天无人调度。
- **修复二**：调度主循环在弹出任务时检查 `day_key(now) != progress.day`，
  跨天即强制 `reset_all` + 全量 `verify_pass`，不再依赖静默路径。
  `reset_all` 显式传调度器时钟的日期，避免依赖真实系统时间。
- **顺带**：`test_unmounted_slot_is_reopened_before_giving_up` 的假数据
  硬编码 11-15/11-16 日期，两天后自然失效——改为按真实今天/昨天构造。
- **端口发现补强（同日）**：`ports.process_ports()` 直接问客户端进程在监听
  哪些 TCP 端口（lsof 按 pid 过滤），作为候选源插入 `active_file → env →
  process → cache → config`；端口落在配置区间外或 active_file 缺失时，
  这是唯一可靠的兜底。候选仍要过 probe/owner_state 校验，不盲信。
- 单测 173 项全绿（新增跨天翻页守卫 1 项、进程端口发现 3 项）。

## 2026-11-16 · 修复多窗口下签到整天漏签

- **事故**：11-16 00:00 账本正常翻页，但 `checkin` 从 00:00 到 10:58 每 10 分钟
  重试一次、共 69 次全部 `checkinData not found (slot not mounted)`，整天没签到。
  daemon 与 LaunchAgent 均正常，四项其它任务都 `done`。
- **原因一**：客户端同时存在 4 个 `app.asar` page，只有挂浮层的那个 shadow DOM 里有
  `#go`；`page_ws()` 取 `/json/list` 第一个 URL 匹配项，窗口顺序一变就选错页。
- **原因二**：`claim()` 先读状态、读不到直接返回失败，`ensure_visible()` 排在后面，
  浮层未挂载时形成「读不到 → 不唤起 → 继续读不到」的循环，重试不会自愈。
- **修复**：`page_ws()` 逐个探测选含浮层的 renderer 并缓存；CDP 失败/未挂载时清缓存
  重扫；回退页优先主窗口（跳过表格窗口）；`claim()` 读不到时先重新选页 +
  `ensure_visible()` 唤起浮层再读一次，仍失败才记 `pending`；失败证据新增 `reopen`
  字段区分 `reopened` / `reopen_failed` / `not_needed`。
- 单测 167 项全绿（新增 8 项覆盖选页、缓存失效、回退优先级、恢复顺序）。
- 当天 11:03 已用 `checkin-now` 补签：`credit=100`、`streak=38`、判据 `date_in_dates`。

## 2026-11-16 · 成长中心入口兜底（另一台机器礼物/派遣整天没做）

- **现象**：雷电网桥另一台机器（10.53.0.1）上，`exchange` / `makeup` / `lottery` /
  `travel` 四项全天 `pending`，`travel` 重试 47 次，全是
  `no growth entry found in client`；礼物没领、新派遣没发生。签到走浮层所以仍 `done`。
- **原因**：该机器客户端侧栏里没有 `["成长计划","做任务赢积分","任务中心"]` 任何一个
  按钮，但左下角浮层运营卡直接挂着一个 `#go` 且
  `data-track-props={"type":"growth"}` 的「立即前往」。旧代码只有「先点侧栏入口 →
  再点立即前往」一条路径，第一步失败就永远走不到第二步。
- **修复**：`ensure_page()` 在所有常规入口之后追加「立即前往」兜底；
  `_open_via_labels()` 认出该按钮本身就是最后一步，不再二次点击；点完仍必须验证
  growth-center iframe 出现才算成功，避免误点其它运营卡。
- 单测 169 项全绿（新增 2 项：兜底能打开、兜底排在常规入口之后）。
- 排查顺序与现象说明补进 [troubleshooting.md](troubleshooting.md)。

## 2026-11-15 · 兼容性前置（版本成一等公民）

- 新增 [`compat.py`](../src/buddy_checkin/compat.py)：集中放版本红线（≥ 5.11.0，实测基线
  5.11.3）、官方下载直链与升级指引，措辞只有一份。
- `deps check` **首项**校验客户端版本；`checkin-now` / `once` / `daemon` 在版本过低时
  **动手前退出**（退出码 `3`），不空跑一天。
- `node` 门槛从「装了就行」收紧到 **≥ 22**（`cdp_client.mjs` 用全局 `WebSocket`，
  `agent-browser` 的 `engines.node` 也是 `>= 22`）。
- `ports status` / `inspect` 打印客户端版本、安装路径与判定；客户端路径不再写死
  `/Applications`（`WORKBUDDY_APP` 可覆盖）。
- 文档补齐「5.9.x 是网页版活动中心、不支持」的原因与 5.11 灰度期的下载方式；
  文档从单文件 README 拆成 `docs/`，并补英文版 README。

## 2026-11-15 · 兑换先于补签；签到判据以服务端日期为准

- 任务顺序调整为 **checkin → exchange → makeup → lottery → travel**：补登卡来自兑换奖励，
  先拿卡才能当轮补签。
- 签到判据从裸布尔 `today_checked_in` 改为 `today in checkin_dates`；布尔仅作兜底。
  检测到「布尔为真但今天不在列表」→ `_wait_rollover` 等翻日（30s × 6，最多 180s），
  **绝不记终态**。
- 补签新增**渲染完整性**与**缺口交叉校验**两道闸（见 [签到判据](checkin-semantics.md)），
  两者不满足只记 `pending`，不下终态。

## 2026-11-14 · 五任务 + 当日账本

- 整体改为「五任务 + 当日账本」模型，账本 `progress.json` 三态
  `pending / done / impossible`，退避 `60 → 120 → 300 → 600s`，全终态静默到 23:59。
- 签到判据换成服务端 `checkinData`（`onRefreshCheckin` 现场刷新），不再用「卡片在不在」推测。
- 新增漏签自动补签（补签格只认 CDP 真实鼠标事件，JS `click()` 无效）、自动抽奖
  （抽奖是子页不是弹层）、兑换后必须复核奖励项变化。
- **重启不受静默控制**：启动即用真实状态复核账本，写错的 `done` 会被改回 `pending` 并补做。

## 2026-11-14 · 更正签到通道

- 签到一直在主窗口左下角「Buddy加油站」浮层（shadow DOM 内的远端 slot html），
  新增 [`adapters/fuel_card.py`](../src/buddy_checkin/adapters/fuel_card.py)；
  `GrowthBrowser.checkin()` 降级为「活跃地图只读参考」。
- 修正 11-12 的错误结论（当时因 `app.asar` 搜不到该文案就判定「按钮已取消」，
  导致签到线连着两天一次都没真正执行却报成功）。

## 2026-11-12 · 改用 CDP 通道

- 改用 CDP（`agent-browser` + 客户端调试端口）。删除 `adapters/desktop.py`（CuaDriverSigner）
  与 `adapters/growth.py`（GrowthCenter），CuaDriver 不再是依赖。
- 关键实测：客户端不认 `--remote-debugging-port` 参数只认环境变量；成长中心是
  `type=iframe` 的独立 target；`Target.createTarget` 被生产版禁用。

## 更早

- **2026-11-10**：引入 `agent-desktop` 第二引擎（严格 headless，不抢焦点）。
- **2026-11-09**：首版，CuaDriver AX 通道。
