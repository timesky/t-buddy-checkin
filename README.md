<style>
  :root { --wb-max-width: 980px; }
  body { max-width: var(--wb-max-width); margin: 0 auto; padding: 0 24px 48px; }
  pre, table { max-width: 100%; overflow-x: auto; }
  img { max-width: 100%; height: auto; }
</style>

# buddy-web-checkin

**WorkBuddy 每日活跃自动化**：签到、兑换、抽奖、派遣，五个任务一个账本，全程后台静默。

[![WorkBuddy](https://img.shields.io/badge/WorkBuddy-%E2%89%A5%205.11.0-6f6fe5)](docs/compatibility.md)
[![macOS](https://img.shields.io/badge/platform-macOS%2012%2B-lightgrey)](docs/compatibility.md)
[![Python](https://img.shields.io/badge/python-%E2%89%A5%203.11-3776ab)](docs/compatibility.md)
[![Node](https://img.shields.io/badge/node-%E2%89%A5%2022-339933)](docs/compatibility.md)
[![tests](https://img.shields.io/badge/tests-159%20passing-brightgreen)](docs/architecture.md#测试)
[![license: MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

[English](README_EN.md) · [文档索引](docs/README.md) · [SKILL.md](SKILL.md)

---

两条通道**自动选择**（`[desktop].engine = "auto"`，默认）：

- **≤ 5.13.2**：走 **CDP**，直连 WorkBuddy 客户端内嵌的成长中心页面做 DOM 级操作；
- **≥ 5.14.1**：客户端封锁 CDP，自动改走 **agent-desktop（macOS 辅助功能 / AX）** 语义点击。

两条通道都**不激活窗口、不移动光标、不抢鼠标键盘**，你照常用电脑；成长中心弹窗用完即关。

零第三方 Python 包（只用标准库 `tomllib` / `sqlite3` / `zoneinfo`）；npm 侧两个依赖都是**必需**：
`agent-browser`（CDP 通道）与 `agent-desktop`（≥ 5.14.1 的 AX 通道）。`bash scripts/setup.sh`
一键装齐（`./run.sh` 发现缺依赖也会自动 `npm install`）。

## 一眼看懂

- **五任务 + 当日账本**：签到 → 兑换 → 补签 → 抽奖 → 派遣，每个任务给出 `done` /
  `impossible` / `pending` 三态之一，**只有全部终态才静默**，否则按 60→120→300→600s 退避重试。
- **判据可复核**：不靠界面文案，`done` 一律以服务端状态/页面结构为准（`checkin_dates` 含今天、
  奖励项变「已兑换」、抽奖券为 0、派遣次数用尽）。
- **不写死时间**：派遣从页面读真实「旅行倒计时」，到点先领奖励再派下一次。
- **重启会自纠**：启动时用真实状态复核账本，写错的 `done` 会被改回 `pending` 立即补做。
- **端口自适应**：跟随客户端自报的 `DevToolsActivePort`，被占时 `ports negotiate` 换端口，不写死 9222。

## 版本要求（不满足就先升级）

| 客户端版本 | 结论 |
|---|---|
| **≥ 5.14.1** | ✅ 自动走 **agent-desktop（AX）** 通道（daemon 需给启动器授权，见安装文档 §6） |
| **≥ 5.11.0 ~ 5.13.2**（实测基线 5.11.3） | ✅ 自动走 **CDP** 通道 |
| 5.10.x | ❌ 未公开、未实测 |
| **≤ 5.9.x** | ❌ 不支持：成长中心还是**网页版活动中心**，客户端里没有内嵌成长中心和「Buddy加油站」浮层 |

> 5.11 目前是**灰度**版本：官网下载页最新只到 5.9.3，照着官网装会直接踩坑。
> 两条可用路径（客户端内「检查更新」/ 官方 CDN 直链）见
> **[兼容性文档](docs/compatibility.md)**。

**其余硬依赖**：macOS 12+、Python ≥ 3.11、Node **≥ 22**、npm 依赖 `agent-browser` 与
`agent-desktop`（均必需）、客户端**已登录且主窗口不关**、界面为**简体中文**（50+ 处按中文文案定位）。
完整清单与「不满足会怎样」见 [docs/compatibility.md §3](docs/compatibility.md#3-其余硬依赖)。

## 快速开始

```bash
git clone git@github.com:timesky/t-buddy-checkin.git
cd buddy-web-checkin
bash scripts/setup.sh                     # 一键：npm install（两个必需依赖）+ 生成 config.toml + deps check
                                          # （也可手动 cd tools && npm install；./run.sh 缺依赖会自动安装）

./run.sh install-launchd                  # 写 daemon 登录项（≥5.14.1 先看下方说明）
./run.sh deps check                       # 六项全 OK 才算装好
./run.sh inspect                          # 只读诊断（会自动显示当前通道：CDP 或 agent-desktop）
BUDDY_FREE_MODEL=1 ./run.sh once          # 跑一轮真实流程
```

每一步的期望输出、开机自启、卸载方式见 **[安装文档](docs/install.md)**；
端口为什么需要单独处理见 **[端口文档](docs/ports.md)**。

> **WorkBuddy ≥ 5.14.1**：客户端封锁 CDP，**不用手动改配置**——`engine = "auto"` 会自动走
> agent-desktop（辅助功能 / AX）通道。daemon 还差两步：编译启动器 + 在系统设置给
> `bin/buddy-checkin-daemon` 授「辅助功能」与「屏幕录制」，见 **[安装文档 §6](docs/install.md)**。

## 常用命令

```bash
BUDDY_FREE_MODEL=1 ./run.sh <command>
```

| 命令 | 作用 | 命令 | 作用 |
|---|---|---|---|
| `deps check` | 依赖体检（首项是版本红线） | `inspect` | 只读诊断，跨机器排查首选 |
| `status` | 当日账本 + 退避时间 | `once` | 按账本跑完五个任务一遍 |
| `checkin-now` | 只签到 | `daemon` | 常驻，全终态静默到 23:59 |
| `exchange-now` | 只兑换 | `install-launchd` | 装/重装开机自启 |
| `makeup-now` | 只补签 | `ports status` | 端口全貌与归属判定 |
| `lottery-now` | 只抽奖 | `ports negotiate` | 协商空闲端口（`--apply` 落盘） |
| `travel-now` | 只派遣 | `model-check` | 免费模型策略 |

除 `deps` / `inspect` / `install-launchd` / `model-check` / `ports` 外都要带
`BUDDY_FREE_MODEL=1`（免费模型闸门，plist 内已内置）。完整命令表、账本规则与退避策略见
**[用法文档](docs/usage.md)**。

## 文档

| 文档 | 内容 |
|---|---|
| [docs/compatibility.md](docs/compatibility.md) | 版本红线、5.9.x 为什么不行、官方升级/下载路径、硬依赖清单 |
| [docs/install.md](docs/install.md) | 新机器安装 5 步 + 验证输出 + 开机自启 + 卸载 |
| [docs/usage.md](docs/usage.md) | 命令表、五个任务、当日账本、退避与静默 |
| [docs/ports.md](docs/ports.md) | CDP 端口自适应四级来源、归属判定、换端口流程 |
| [docs/checkin-semantics.md](docs/checkin-semantics.md) | 签到在哪、凭什么算签上、漏签怎么补（含图例色值） |
| [docs/architecture.md](docs/architecture.md) | 链路图、Electron 实测约束、模块职责、测试 |
| [docs/troubleshooting.md](docs/troubleshooting.md) | 按现象查原因、跨机器排查、诊断字段含义 |
| [docs/changelog.md](docs/changelog.md) | 行为变化与踩过的坑 |
| [CONTRIBUTING.md](CONTRIBUTING.md) | 开发环境、测试约定、提交规范 |

文档语言：中文为主，英文见 [README_EN.md](README_EN.md)。分隔符（`_` / `.` / `-`）
没有国际标准，本仓库按中文开源圈最常见的下划线写法统一，约定与实测依据见
[docs/README.md](docs/README.md#文档语言与命名约定)。

## 安全边界

- **不碰登录态**：不自动登录、不填账号密码、不绕验证码、不读取或导出任何 token。
- **不超权消费**：兑换只点已解锁档位，`抽奖(N)` 仅 N>0，补登卡与日期按钮永不自动消耗。
- **不做任务**：「去完成」一类按钮永不点击。
- **不静默降级**：CDP 不可达时明确报错并给修复命令，不会换个通道假装成功。
- **会收尾**：只关自己打开的成长中心弹窗，用户自己打开的页面不动。

> **免责声明**：本项目通过客户端调试端口操作你自己的 WorkBuddy 客户端，属于本机自动化，
> 不破解、不代理、不改服务端数据。使用前请确认符合 WorkBuddy 用户协议与活动规则；
> 因自动化产生的账号风险与积分变动由使用者自行承担。

## 开发

```bash
python3 -m unittest discover -s tests -q     # 159 项，全部 mock 掉 CDP
BUDDY_FREE_MODEL=1 ./run.sh inspect          # 真机只读诊断
```

代码结构、模块职责与测试覆盖见 [docs/architecture.md](docs/architecture.md)；
提交前请读 [CONTRIBUTING.md](CONTRIBUTING.md)。

## License

[MIT](LICENSE) © 2026 TimeSky —— **完全开源、可商用**：可自由使用、复制、修改、合并、
发布、分发、再授权乃至销售，唯一条件是保留版权与许可声明；软件按「现状」提供，不含任何担保。

第三方依赖同样是宽松开源许可：`agent-browser` / `agent-desktop` 均为 Apache-2.0
（见 [tools/package.json](tools/package.json)），依赖树里没有 BUSL / FSL / PolyForm-NC
一类「源可得非开源」许可。本项目不分发 `node_modules`，因此不触发 Apache-2.0 的 NOTICE
分发义务；新增依赖的许可规则见 [CONTRIBUTING.md](CONTRIBUTING.md#依赖许可硬规则)。
