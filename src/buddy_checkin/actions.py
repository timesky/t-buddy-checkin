"""业务编排：签到 → 漏签补签 → 兑换 → 抽奖 → 派遣/领奖。

每个任务都返回 ActionResult，并且 **data["state"]** 明确表达当天的可终止性：

    done          已用可复核证据确认今天做完了
    impossible    今天确实做不了（补登卡 0 / 没有抽奖券 / 派遣次数用尽）
    pending       还没成功或没有确定性结论，稍后重试

账本（progress.py）按这个 state 记录；只有全部 done/impossible 才静默到 23:59。
判断依据都落在「服务端状态」或「DOM 事实变化」上，绝不用「按钮不在=做完了」
这类推测（2026-11-13 就是这样把漏签记成已签的）。

通道分工（2026-11-14 实测，5.11.3）：
  - 每日签到    : 主窗口左下角「Buddy加油站」浮层（FuelCard），判据取 React
                  fiber 上的 checkinData（服务端 /checkin-activity-status）
  - 漏签补签    : 成长中心日历漏签格 + 补登卡（GrowthBrowser.makeup），
                  补签格只认真实鼠标事件（CDP Input.dispatchMouseEvent）
  - 礼物/派遣/兑换: GrowthBrowser 直连成长中心 iframe
  - 抽奖        : 成长中心「抽奖(N)」按钮，持续抽到券为 0

旧 CuaDriver / AX 通道已不再装配；不自动登录、不碰「去完成」类任务。
"""
from __future__ import annotations

import contextlib
import json
import logging
import time
from typing import Any

from .adapters.base import ActionResult
from .progress import DONE, IMPOSSIBLE, PENDING
from .timeutil import day_key

logger = logging.getLogger(__name__)


def _state(result: ActionResult) -> str:
    return str((result.data or {}).get("state") or (DONE if result.ok else PENDING))


class Actions:
    def __init__(self, cfg: dict, state: Any, desktop: Any, growth: Any = None,
                 fuel: Any = None) -> None:
        self.cfg = cfg
        self.state = state
        self.desktop = desktop
        # growth 为 GrowthBrowser（CDP）：礼物/派遣/兑换/补签/抽奖
        self.growth = growth
        # fuel 为 FuelCard（CDP）：左下角「Buddy加油站」浮层，签到的唯一真实入口
        self.fuel = fuel

    # ---- 0. 端口：每轮开工前重新对齐客户端实际端口 --------------------------
    def refresh_port(self) -> int | None:
        """客户端可能中途重启换了端口；每轮验证/自检开头重探一次。

        只读 + 只改内存里的端口，不写文件、不重启客户端。
        """
        # agent-desktop/AX 通道适配器没有 CDP port，直接跳过端口对齐
        if not any(a is not None and hasattr(a, "port") for a in (self.growth, self.fuel)):
            return None
        try:
            from . import ports

            res = ports.resolve(self.cfg, timeout=0.4)
        except Exception:  # noqa: BLE001 - 端口探测失败不该让整轮任务崩掉
            return None
        if not res.ok:
            return None
        growth = self.cfg.setdefault("growth", {})
        growth["cdp_port"] = res.port
        growth["cdp_port_source"] = res.source
        for adapter in (self.growth, self.fuel):
            if adapter is None or not hasattr(adapter, "port"):
                continue
            if getattr(adapter, "port", None) != res.port:
                logger.info("cdp: %s 端口 %s → %s（%s）",
                            type(adapter).__name__, getattr(adapter, "port", "?"),
                            res.port, res.source)
                adapter.port = res.port
                if hasattr(adapter, "_owner_ok"):
                    adapter._owner_ok = False
        return res.port


    # ---- 1. 每日签到（点左下角浮层的「立即领取」，服务端状态确认） ----------
    def _cross_check_calendar(self, result: ActionResult) -> ActionResult:
        """bool_fallback 判据的日历交叉验证（5.12.3+ 服务端不下发
        checkin_dates，浮层 claimed/already 是前端乐观态）。

        2026-12-16 假成功事故：浮层 claimed=True、streak 连续递增，但服务端
        日历 12-16 是缺口，22:00 夜检同判据同样被骗，次日 makeup 才暴露且
        补登卡已用完。成长中心日历是服务端权威渲染（makeup 一直用它）。

        2026-12-19 二次事故修订：首版在「日历扫不到」时采取不降级原判的
        宽容策略，但 00:00 签到时成长中心页几乎必然关着，calendar_scan 纯
        eval 必然 eval_failed → scan_incomplete → 假成功天天溜过（12-19
        再漏一天）。修订为「证据不足就当作没签」：先 ensure_page 开页，
        开页失败或扫描不完整都改判 pending 并强制重签；宁可多试，不可漏签。
        """
        if self.growth is None:
            result.data["calendar_cross"] = "no_growth"
            return result
        try:
            # 用 growth session 包住：校验开的成长中心弹窗在本次校验结束时自动收掉
            # （checkin-now 单跑时没有外层 session，不收会把模态弹窗留给用户/下次签到）。
            with self.growth_session():
                opened = self.growth.ensure_page()
                scan = self.growth.calendar_scan() if opened.ok else {}
        except Exception:
            result.data["confirmed"] = False
            result.data["calendar_cross"] = "scan_error"
            result.data["state"] = PENDING
            result.ok = False
            result.detail = f"{result.detail} | calendar cross-check: scan_error"
            return result
        if not opened.ok:
            result.data["confirmed"] = False
            result.data["calendar_cross"] = "page_open_failed"
            result.data["state"] = PENDING
            result.ok = False
            result.detail = f"{result.detail} | calendar cross-check: {opened.detail}"
            return result
        if not scan.get("render_ok"):
            result.data["confirmed"] = False
            result.data["calendar_cross"] = f"scan_incomplete:{scan.get('render_reason')}"
            result.data["state"] = PENDING
            result.ok = False
            result.detail = (f"{result.detail} | calendar cross-check: "
                             f"not fully rendered ({scan.get('render_reason')}); treat as unchecked")
            return result
        if scan.get("today_checked"):
            result.data["calendar_cross"] = "confirmed"
            return result
        result.data["confirmed"] = False
        result.data["calendar_cross"] = "calendar_says_not_checked"
        result.data["state"] = PENDING
        result.ok = False
        result.detail = (f"{result.detail} | calendar cross-check: today NOT "
                         "checked on growth calendar; optimistic verdict overridden")
        return result

    def daily_checkin(self) -> ActionResult:
        if not self.cfg["daily_checkin"]["enabled"]:
            return ActionResult(True, "checkin", "disabled",
                                {"confirmed": True, "state": DONE})
        if self.fuel is None:
            return ActionResult(False, "checkin",
                                "fuel card channel not configured (set [growth].enabled=true)",
                                {"confirmed": False, "state": PENDING})
        result = self.fuel.claim()
        if result.ok and result.data.get("confirmed"):
            if result.data.get("judge") == "bool_fallback":
                result = self._cross_check_calendar(result)
                if not (result.ok and result.data.get("confirmed")):
                    # 乐观态被日历推翻：强制重签一次（绕过 already 短路），
                    # 点完再交叉验证一次；服务端幂等，多点无害。
                    retry = self.fuel.claim(skip_already=True)
                    if retry.ok and retry.data.get("confirmed"):
                        if retry.data.get("judge") == "bool_fallback":
                            retry = self._cross_check_calendar(retry)
                    if retry.ok and retry.data.get("confirmed"):
                        result = retry
                    else:
                        result.data["reclick"] = "attempted"
                        # 用户政策（2026-12-20）：未 100% 确认成功不许进入长
                        # 推迟/静默；不确定时由 scheduler 按 retry_after 复查
                        # （上限 3 小时），确保漏签当天必然被反复重试。
                        result.data["retry_after"] = 10800
        if result.ok and result.data.get("confirmed"):
            self.state.claim_once("checkin", "daily")
            self.state.kv_set("last_checkin_day", day_key())
            self.state.kv_set("last_checkin_at", time.time())
            result.data["state"] = DONE
            # 签到成功后成长中心 SPA 不会自己重取，顶部连登数字会停在签到前。
            # 2026-11-26 教训：非 force 版在 iframe 未开时直接跳过，而 00:00
            # 签到时页面几乎总是关着的 → 全天没人刷新，用户看到昨天的数字。
            # 改用 force=True：没开就从客户端入口打开一次，保证当天展示新鲜；
            # 打开失败不影响签到结果，下轮自检会再校新鲜度。
            if not result.data.get("already") and self.growth is not None:
                try:
                    result.data["display_refreshed"] = bool(
                        self.growth.refresh_display(force=True))
                except Exception:
                    result.data["display_refreshed"] = False
            if result.data.get("already"):
                result.detail = result.detail  # 服务端确认已签，同样算完成
        elif not result.ok:
            result.data.setdefault("state", PENDING)
        self.state.log("checkin", result.ok, result.detail)
        return result

    # ---- 2. 漏签补签（成长中心日历 + 补登卡） -------------------------------
    def missed_makeup(self) -> ActionResult:
        growth = self.cfg.get("growth", {}) or {}
        if not growth.get("enabled", True):
            return ActionResult(True, "makeup", "growth disabled",
                                {"state": IMPOSSIBLE})
        if not growth.get("auto_makeup", True):
            return ActionResult(True, "makeup", "auto_makeup disabled",
                                {"state": IMPOSSIBLE})
        if self.growth is None:
            return ActionResult(False, "makeup", "growth channel not configured",
                                {"state": PENDING})
        result = self.growth.makeup()
        result.data.setdefault("state", DONE if result.ok else PENDING)
        self.state.log("makeup", result.ok, result.detail[:400])
        return result

    # ---- 3. 兑换奖励 ---------------------------------------------------------
    def claim_gifts(self) -> list[ActionResult]:
        if not self.cfg["gifts"]["enabled"]:
            return []
        if self.growth is None:
            return [ActionResult(
                False, "gift",
                "growth channel not configured (set [growth].enabled=true)")]
        results = [self.growth.claim_gift()]
        if self.cfg.get("growth", {}).get("auto_exchange", True):
            exchanges = self.growth.claim_exchanges(
                lambda key: self.state.already_claimed("exchange", key)
            )
            for ex in exchanges:
                if ex.ok and not ex.data.get("skipped") and ex.data.get("count", 1) != 0:
                    self.state.claim_once("exchange", ex.data.get("key", ex.detail))
                results.append(ex)
        for r in results:
            self.state.log(r.action, r.ok, r.detail[:400])
        return results

    def check_exchanges(self) -> ActionResult:
        if not self.cfg.get("growth", {}).get("auto_exchange", True):
            return ActionResult(True, "exchange", "auto_exchange disabled",
                                {"skipped": True, "count": 0, "state": DONE})
        if self.growth is None:
            return ActionResult(False, "exchange",
                                "growth channel not configured (set [growth].enabled=true)",
                                {"state": PENDING})
        results = self.growth.claim_exchanges(
            lambda key: self.state.already_claimed("exchange", key)
        )
        for ex in results:
            if ex.ok and not ex.data.get("skipped") and ex.data.get("count", 1) != 0:
                self.state.claim_once("exchange", ex.data.get("key", ex.detail))
            self.state.log(ex.action, ex.ok, ex.detail[:400])
        ok = all(r.ok for r in results) if results else True
        detail = "; ".join(r.detail[:100] for r in results) or "nothing exchangeable"
        return ActionResult(ok, "exchange", detail,
                            {"count": len(results), "state": DONE if ok else PENDING})

    # ---- 4. 抽奖 -------------------------------------------------------------
    def draw_lottery(self) -> ActionResult:
        growth = self.cfg.get("growth", {}) or {}
        if not growth.get("auto_lottery", True):
            return ActionResult(True, "lottery", "auto_lottery disabled",
                                {"state": IMPOSSIBLE})
        if self.growth is None:
            return ActionResult(False, "lottery", "growth channel not configured",
                                {"state": PENDING})
        result = self.growth.lottery()
        result.data.setdefault("state", DONE if result.ok else PENDING)
        self.state.log("lottery", result.ok, result.detail[:400])
        return result

    # ---- 5. 派遣 / 到期领奖 / 再派遣（滚动） --------------------------------
    def travel_tick(self, force: bool = False) -> ActionResult:
        cfg = self.cfg["travel"]
        if not cfg["enabled"]:
            return ActionResult(True, "travel", "disabled", {"state": IMPOSSIBLE})
        if self.growth is None:
            return ActionResult(
                False, "travel",
                "growth channel not configured (set [growth].enabled=true)",
                {"state": PENDING})
        # 每次都从页面读真实倒计时；派遣后时长不固定，绝不套用固定间隔
        result = self.growth.tick(force=force)
        due = result.data.get("due_at")
        if due is not None:
            self.state.kv_set("travel_due_at", float(due))
        # 注意：适配器 data 里的 "state" 是**页面状态**（idle/traveling/...），
        # 与账本的任务状态同名字不同义，这里必须显式覆盖成任务状态。
        result.data["page_state"] = result.data.pop("state", None)
        if result.data.get("dispatch_blocked") == "exhausted":
            # 今天次数用尽且没有可领奖励：派遣任务今天结束了
            result.data["state"] = DONE
        else:
            result.data["state"] = PENDING
        self.state.log("travel", result.ok, result.detail[:600])
        return result

    # ---- 批量会话：多个任务共用一次打开的成长中心页面 ----------------------
    def growth_session(self):
        """补签/兑换/抽奖/派遣都在成长中心里，合并成一次打开，少开关窗口。"""
        sess = getattr(self.growth, "session", None)
        if callable(sess):
            return sess()
        return contextlib.nullcontext()

    # ---- 全流程（重启自检 / 手动 reconcile） --------------------------------
    def reconcile_all(self, reason: str = "manual") -> dict[str, Any]:
        """按顺序跑完五个任务，返回汇总。

        顺序有依赖：签到 → 补签（会解锁连登里程碑）→ 兑换（可能发抽奖券）
        → 抽奖 → 派遣（独立滚动）。
        """
        out: dict[str, Any] = {"reason": reason, "day": day_key()}
        tasks = (
            ("checkin", self.daily_checkin),
            ("makeup", self.missed_makeup),
            ("exchange", self.check_exchanges),
            ("lottery", self.draw_lottery),
            ("travel", self.travel_tick),
        )
        with self.growth_session():
            for name, fn in tasks:
                try:
                    result = fn()
                    out[name] = result.as_dict()
                    out[name]["state"] = _state(result)
                except Exception as exc:  # noqa: BLE001
                    logger.exception("task %s crashed: %s", name, exc)
                    out[name] = {"ok": False, "detail": f"crashed: {exc}",
                                 "state": PENDING}
        out["ok"] = all(v.get("state") in (DONE, IMPOSSIBLE) for v in out.values()
                        if isinstance(v, dict) and "state" in v)
        self.state.log("reconcile", out["ok"],
                       json.dumps({k: v.get("state") for k, v in out.items()
                                   if isinstance(v, dict) and "state" in v},
                                  ensure_ascii=False))
        return out
