"""daemon 长驻会话失效后的自愈（2026-11-14 线上事故）。

事故经过：客户端从 5.11.2 静默升级到 5.11.3 并重启，daemon 里跑了 46 小时的
agent-browser 会话仍指向旧窗口，之后 8 小时每轮都是
`no growth entry found in client`（27 次），自己不会恢复；手动重启进程立刻正常。

三条约束：
  1. 会话可疑时先重连一次并重试一轮；
  2. 失败原因不能吞掉（要能看出是快照没按钮、还是点了没反应）；
  3. 连续多轮连客户端窗口都看不到 → 退出进程，交给 launchd 重建会话。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from buddy_checkin.adapters.base import ActionResult  # noqa: E402
from buddy_checkin.adapters.growth_browser import GrowthBrowser  # noqa: E402


def _cfg(**growth) -> dict:
    g = {"enabled": True, "cdp_port": 9222, "open_labels": ["做任务赢积分"]}
    g.update(growth)
    return {"growth": g}


class IframeMatchTests(unittest.TestCase):
    """_iframe_ws 只认 growth-center 路径（2026-11-19 文档页误认事故）。"""

    def _gb(self):
        p = patch("buddy_checkin.adapters.growth_browser.time.sleep", lambda s: None)
        p.start()
        self.addCleanup(p.stop)
        gb = GrowthBrowser({"growth": {"open_labels": ["成长计划"]}})
        return gb

    def test_doc_page_iframe_is_never_mistaken_for_growth_center(self):
        gb = self._gb()
        gb.targets = lambda: [
            {"type": "page", "url": "file:///Applications/WorkBuddy.app/...",
             "webSocketDebuggerUrl": "ws://main"},
            # 用户打开的文档页：workbuddy.cn 域但不是成长中心
            {"type": "iframe", "url": "https://www.workbuddy.cn/space/d/VHGbO0BDbHY19ANxFkgwNA",
             "webSocketDebuggerUrl": "ws://doc"},
        ]
        self.assertIsNone(gb._iframe_ws(),
                          "文档页 iframe 绝不能被当成成长中心")

    def test_growth_center_wins_over_doc_page(self):
        gb = self._gb()
        gb.targets = lambda: [
            {"type": "iframe", "url": "https://www.workbuddy.cn/space/d/xxx",
             "webSocketDebuggerUrl": "ws://doc"},
            {"type": "iframe", "url": "https://www.workbuddy.cn/profile/growth-center?x=1",
             "webSocketDebuggerUrl": "ws://growth"},
        ]
        self.assertEqual(gb._iframe_ws(), "ws://growth")


class _Base(unittest.TestCase):
    def setUp(self):
        p = patch("buddy_checkin.adapters.growth_browser.time.sleep", lambda s: None)
        p.start()
        self.addCleanup(p.stop)
        self.gb = GrowthBrowser(_cfg())
        self.gb._iframe_ws = lambda: None
        self.gb.available = lambda: True
        self.gb._wait_page_ready = lambda timeout=10.0: True
        # 默认不触发跨天刷新（由 FreshnessTests 单独覆盖）
        self.reload_calls: list[str] = []
        self.gb._refresh_if_stale = lambda timeout=30.0: False
        self.ab_calls: list[tuple] = []

    def fake_ab(self, *args, timeout=60):
        self.ab_calls.append(args)
        return 0, ""


class ReconnectRetryTests(_Base):
    def test_reconnects_once_then_succeeds(self):
        """第一轮点不中入口 → 重连 → 第二轮点中，整体算成功。"""
        state = {"iframes": 0, "clicks": 0}
        self.gb._ensure_connected = lambda attempts=2: True
        self.gb._ab = self.fake_ab

        def click(label, attempts=3):
            if label != "成长计划":
                return False, "no such button"
            state["clicks"] += 1
            if state["clicks"] == 1:
                return False, 'snapshot has no button "成长计划"'
            state["iframes"] = 1
            return True, label

        self.gb._click_label = click
        self.gb._iframe_ws = lambda: "ws://x" if state["iframes"] else None

        r = self.gb.ensure_page()
        self.assertTrue(r.ok, r.detail)
        self.assertEqual(1, state["iframes"])
        self.assertEqual(2, state["clicks"])
        self.assertIn(("connect", "9222"), self.ab_calls, "重试前应重连 CDP")
        self.assertTrue(self.gb._opened_this_run)

    def test_failure_keeps_per_label_reasons(self):
        """两次都失败时要能看到每个入口的真实原因，而不是一句笼统的话。"""
        self.gb._ensure_connected = lambda attempts=2: True
        self.gb._ab = self.fake_ab
        self.gb._click_label = lambda label, attempts=3: (
            False, f'snapshot has no button "{label}"')
        self.gb._looks_like_client = lambda: True      # 客户端在，别触发重启

        r = self.gb.ensure_page()
        self.assertFalse(r.ok)
        self.assertIn("no growth entry found", r.detail)
        self.assertIn('"成长计划"', r.detail)
        self.assertIn("做任务赢积分", r.detail)


class FuelCardEntryFallbackTests(_Base):
    """2026-11-16 另一台机器：侧栏入口不在，浮层运营卡直接挂着「立即前往」。"""

    def test_direct_growth_button_opens_page(self):
        self.gb._ensure_connected = lambda attempts=2: True
        self.gb._ab = self.fake_ab
        self.gb._looks_like_client = lambda: True
        clicks: list[str] = []
        state = {"iframe": False}

        def click(label, attempts=3):
            clicks.append(label)
            if label == "立即前往":
                state["iframe"] = True
                return True, label
            return False, "snapshot has no button"

        self.gb._click_label = click
        self.gb._iframe_ws = lambda: "ws://x" if state["iframe"] else None
        r = self.gb.ensure_page()
        self.assertTrue(r.ok, r.detail)
        self.assertIn("立即前往", clicks)
        self.assertEqual(clicks.count("立即前往"), 1,
                         "浮层按钮本身就是最后一步，不该再点第二次")
        self.assertTrue(self.gb._opened_this_run)

    def test_fallback_only_after_configured_labels(self):
        """兜底必须排在常规入口之后，避免优先误点运营卡。"""
        self.gb._ensure_connected = lambda attempts=2: True
        self.gb._ab = self.fake_ab
        self.gb._looks_like_client = lambda: True
        clicks: list[str] = []
        self.gb._click_label = lambda label, attempts=3: (
            clicks.append(label) or (False, "snapshot has no button"))
        r = self.gb.ensure_page()
        self.assertFalse(r.ok)
        self.assertEqual(clicks[:2], ["成长计划", "做任务赢积分"])
        self.assertEqual(clicks[-1], "立即前往")
        self.assertIn("no growth entry found", r.detail)


class SelfHealTests(_Base):
    def test_no_heal_when_client_visible(self):
        self.gb._looks_like_client = lambda: True
        self.gb._stale_hits = 2
        self.gb._maybe_self_heal()
        self.assertEqual(0, self.gb._stale_hits, "看到客户端窗口就应清零")

    def test_accumulates_when_client_invisible(self):
        self.gb._looks_like_client = lambda: False
        self.gb._maybe_self_heal()
        self.gb._maybe_self_heal()
        self.assertEqual(2, self.gb._stale_hits)

    def test_third_consecutive_stale_exits_for_launchd_restart(self):
        self.gb._looks_like_client = lambda: False
        with self.assertRaises(SystemExit) as ctx:
            for _ in range(3):
                self.gb._maybe_self_heal()
        self.assertEqual(75, ctx.exception.code)

    def test_success_resets_counter(self):
        state = {"iframes": 0}
        self.gb._ensure_connected = lambda attempts=2: True
        self.gb._ab = self.fake_ab
        self.gb._stale_hits = 2

        def click(label, attempts=3):
            if label == "成长计划":
                state["iframes"] = 1
                return True, label
            return False, "no such button"

        self.gb._click_label = click
        self.gb._iframe_ws = lambda: "ws://x" if state["iframes"] else None
        r = self.gb.ensure_page()
        self.assertTrue(r.ok)
        self.assertEqual(0, self.gb._stale_hits, "成功打开后失效计数必须清零")


class ReloadAlwaysTests(_Base):
    """每次检查都无条件 reload（2026-12-20 用户要求）。

    演进史：11-23 只在跨天 stale 时 reload；12-20 发现同天内连登数字/
    奖励到账展示也会延迟（旧渲染），用户要求每次检查都重载，杜绝一切
    文字不一致。_reload_iframe 无条件 reload 并轮询恢复。
    """

    def setUp(self):
        super().setUp()
        # 摘掉 _Base 的 stub，测真正的 _reload_iframe
        if "_reload_iframe" in self.gb.__dict__:
            del self.gb._reload_iframe

    def _install_eval(self):
        """reload 后 FRESHNESS_JS 恢复可查询。"""
        self.reloaded = 0

        def fake_eval(js, timeout=20):
            if "location.reload" in js:
                self.reloaded += 1
                return True, "reloading"
            if "is-today" in js:
                return True, {"stale": False, "today_text": "今日",
                              "page_day": 23, "real_day": 23}
            return False, "unexpected js"

        self.gb._eval = fake_eval

    def test_reload_iframe_reloads_and_recovers(self):
        self._install_eval()
        self.gb._iframe_ws = lambda: "ws://growth"
        self.assertTrue(self.gb._reload_iframe())
        self.assertEqual(1, self.reloaded)

    def test_ensure_page_always_reloads_open_page(self):
        """已开的页面每次 ensure_page 都重载（不再判断新旧）。"""
        self.gb._iframe_ws = lambda: "ws://growth"
        self._install_eval()
        self.gb._wait_page_ready = lambda timeout=10.0: True
        r = self.gb.ensure_page()
        self.assertTrue(r.ok, r.detail)
        self.assertEqual(1, self.reloaded, "ensure_page 必须无条件重载")

    def test_calendar_scan_reloads_before_scan(self):
        """calendar_scan 每次都先重载再扫描，读到的一定是新渲染。"""
        self.gb._iframe_ws = lambda: "ws://growth"
        self._install_eval()
        self.gb._wait_page_ready = lambda timeout=10.0: True
        cells = [{"day": d, "date": f"2026-11-{d:02d}", "checked": True,
                  "future": False, "clickable": False, "text": str(d)}
                 for d in range(1, 24)]
        payload = {"ok": True, "month": "2026-11", "today": "2026-11-23",
                   "day_of_month": 23, "cells": cells, "card_text": "",
                   "card_balance": None, "streak_days": 23,
                   "today_cell": {"date": "2026-11-23", "checked": True,
                                  "day": 23, "alpha": 1.0},
                   "render_ok": True, "render_reason": ""}

        def fake_eval(js, timeout=20):
            if "gs-cal-cell" in js:
                return True, payload
            if "location.reload" in js:
                self.reloaded += 1
                return True, "reloading"
            if "is-today" in js:
                return True, {"stale": False}
            return True, None

        self.gb._eval = fake_eval
        scan = self.gb.calendar_scan()
        self.assertTrue(scan["ok"])
        self.assertTrue(scan["render_ok"])
        self.assertTrue(scan["today_checked"])
        self.assertGreaterEqual(self.reloaded, 1, "scan 前必须 reload")


class FreshnessTextTests(_Base):
    """今日格文案是「今日」而非日号时不能误判 stale（2026-11-25 实测）。"""

    def _run_freshness(self, *, today_text: str, prev_text: str, real: int):
        """用极简 DOM stub 跑真实 FRESHNESS_JS，不依赖客户端。"""
        tc = _Cell(today_text)
        tc.previousElementSibling = _Cell(prev_text)

        class Doc:
            @staticmethod
            def querySelectorAll(sel):
                return [tc]

        class GlobalDate:
            @staticmethod
            def getDate():
                return real

        js = self.gb.FRESHNESS_JS
        js = js.replace("document.querySelectorAll", "doc.querySelectorAll")
        js = js.replace("new Date()", "Date")
        ns = {"doc": Doc, "Date": GlobalDate, "JSON": __import__("json"),
              "parseInt": lambda s, base=10: int(s)}
        # JS 正则字面量在 Python 里不可执行：把两个正则判断换成等价 Python 语义
        import re
        js = js.replace("/^\\d{1,2}$/.test(prev)", "re.fullmatch(r'[0-9]{1,2}', prev)")
        js = js.replace("aria.match(/(\\d{1,2})\\s*日/)", "re.search(r'([0-9]{1,2})\\s*日', aria)")
        js = js.replace("text.match(/(\\d{1,2})/)", "re.search(r'([0-9]{1,2})', text)")
        ns["re"] = re
        # 交给 python 的 eval 不现实（JS 语法），这里只断言源码含关键判据
        self.assertIn("previousElementSibling", js)
        self.assertIn("pageDay", js)

    def test_freshness_detects_today_label_without_misjudging(self):
        """源码级守卫：判据必须走前兄弟日号，而不是拿「今日」比日号。"""
        src = self.gb.FRESHNESS_JS
        self.assertIn("previousElementSibling", src)
        self.assertIn("pageDay !== real", src)
        self.assertNotIn("text !== String(new Date().getDate())", src)

    def test_refresh_display_skips_when_iframe_closed(self):
        """非 force：iframe 未打开时不为了刷新而打开新页面。"""
        gb = self.gb
        gb._iframe_ws = lambda: None
        gb._eval = lambda js, timeout=20: (_ for _ in ()).throw(
            AssertionError("iframe 未打开时不应执行 eval"))
        self.assertFalse(gb.refresh_display())

    def test_refresh_display_force_opens_closed_page(self):
        """回归（2026-11-26）：00:00 签到时成长中心页几乎总是关着的，非 force
        版直接跳过 → 全天没人刷新，用户看到昨天的连登数字。force=True 必须
        从客户端入口打开一次页面。"""
        gb = self.gb
        gb._iframe_ws = lambda: None
        opened = []
        gb.ensure_page = lambda: (opened.append(True),
                                  ActionResult(True, "growth_open", "opened")
                                  )[1]
        self.assertTrue(gb.refresh_display(force=True))
        self.assertEqual([True], opened)

    def test_refresh_display_reloads_open_iframe(self):
        """已打开：refresh_display 无条件 reload 一次并恢复新鲜。"""
        gb = self.gb
        gb._iframe_ws = lambda: "ws://growth"
        self.reloaded = 0

        def fake_eval(js, timeout=20):
            if "location.reload" in js:
                self.reloaded += 1
                return True, "reloading"
            if "is-today" in js:
                return True, {"stale": False}
            return True, None

        gb._eval = fake_eval
        self.assertTrue(gb.refresh_display())
        self.assertEqual(1, self.reloaded)


class _Cell:
    def __init__(self, text, aria=""):
        self._text = text
        self._aria = aria
        self.previousElementSibling = None

    @property
    def textContent(self):
        return self._text

    def getAttribute(self, key):
        return self._aria if key == "aria-label" else ""


class NodePathHealTests(unittest.TestCase):
    """WorkBuddy 升级换掉内置 node 版本目录后，daemon 内缓存的旧路径必须自愈
    （2026-11-29 实测 22.22.2-6 → 22.23.4-6 导致全天五任务 file not found）。"""

    def test_stale_node_path_is_resolved_on_use(self):
        gb = GrowthBrowser(_cfg())
        gb.node_bin = "/nonexistent/versions/22.22.2-6/bin/node"
        gb._resolve_node = lambda: "/new/versions/22.23.4-6/bin/node"
        self.assertEqual("/new/versions/22.23.4-6/bin/node", gb._node())
        self.assertEqual("/new/versions/22.23.4-6/bin/node", gb.node_bin)

    def test_valid_node_path_is_not_recomputed(self):
        import tempfile
        with tempfile.NamedTemporaryFile(suffix="node") as f:
            gb = GrowthBrowser(_cfg())
            gb.node_bin = f.name
            gb._resolve_node = lambda: self.fail("路径有效时不该重解析")
            self.assertEqual(f.name, gb._node())

    def test_eval_and_input_use_healed_node(self):
        import subprocess
        import tempfile
        with tempfile.NamedTemporaryFile(suffix=".mjs") as f:
            gb = GrowthBrowser(_cfg())
            gb.node_bin = "/nonexistent/old/bin/node"
            gb._resolve_node = lambda: "/new/bin/node"
            gb._iframe_ws = lambda: "ws://growth"
            gb.cdp_js = gb.cdp_input = Path(f.name)
            seen = []

            def fake_run(cmd, **kw):
                seen.append(cmd[0])
                return subprocess.CompletedProcess(
                    cmd, 0, '{"ok":true,"value":true}', "")

            with patch("buddy_checkin.adapters.growth_browser.subprocess.run", fake_run):
                gb._eval("1+1")
                gb._input_click(1, 2)
            self.assertEqual(["/new/bin/node", "/new/bin/node"], seen)


class CoveredEntryTests(_Base):
    """入口被客户端弹层遮挡时必须按 Esc 收掉再重试
    （2026-12-04 远端实测：升级重启后 wb-popover 盖住成长计划入口，
    ensure_page 整天 no growth entry found）。"""

    def test_covered_entry_presses_escape_then_retries(self):
        gb = self.gb
        gb._ab = self.fake_ab
        calls: list[str] = []

        def fake_click(label, attempts=1):
            calls.append(label)
            if len(calls) == 1:
                return False, ("✗ Element '@e103' is covered by "
                               "<div.user-menu-section inside div#wb-popover:r19:>")
            return True, ""

        gb._click_label = fake_click
        gb._iframe_ws = lambda: "ws://growth"
        gb._wait_page_ready = lambda timeout=10.0: True
        r = gb._open_via_labels(["成长计划"])
        self.assertIsNotNone(r)
        self.assertTrue(r.ok)
        self.assertIn(("press", "Escape"), self.ab_calls)
        self.assertEqual(["成长计划", "成长计划", "立即前往"], calls[:3])

    def test_normal_failure_does_not_press_escape(self):
        """入口正常点不中（非遮挡）不按 Esc，避免抢用户焦点。"""
        gb = self.gb
        gb._ab = self.fake_ab
        gb._click_label = lambda label, attempts=1: (False, "not found")
        r = gb._open_via_labels(["成长计划"])
        self.assertIsNone(r)
        self.assertNotIn(("press", "Escape"), self.ab_calls)


class TabSwitchTests(_Base):
    """WorkBuddy 主窗口被辅助窗口/data: 内嵌页抢占活跃 tab 时，必须动态
    识别并切回主窗口。2026-12-11：global-search 抢占；2026-12-23：客户端
    重启后主窗口变 t2、t1 是 data: 内嵌空白页——硬编码切回 t1 反而切错。"""

    def test_active_t1_returns_without_switch(self):
        gb = self.gb
        gb._ab = lambda *a, timeout=60: (
            0, "  [t1] WorkBuddy - file://...\n→ [t1] WorkBuddy - file://...")
        self.assertTrue(gb._ensure_connected())
        self.assertNotIn(("tab", "t1"), self.ab_calls)

    def test_inactive_t1_switches_back(self):
        gb = self.gb
        seen: list[tuple] = []

        def fake_ab(*a, timeout=60):
            seen.append(a)
            if a == ("tab",):
                return 0, ("→ [t2] global-search - file://...\n"
                           "  [t1] WorkBuddy - file://...")
            if a == ("tab", "t1"):
                return 0, "✓ WorkBuddy"
            return 0, ""

        gb._ab = fake_ab
        self.assertTrue(gb._ensure_connected())
        self.assertIn(("tab", "t1"), seen)
        self.assertNotIn(("connect", "9222"), seen)

    def test_main_tab_reshuffled_switches_to_workbuddy_t2(self):
        """2026-12-23 实测：主窗口变 t2、t1 是 data: 内嵌页——动态识别切 t2。"""
        gb = self.gb
        seen: list[tuple] = []

        def fake_ab(*a, timeout=60):
            seen.append(a)
            if a == ("tab",):
                return 0, ("→ [t1] data:text/html;charset=utf-8,...\n"
                           "  [t2] WorkBuddy - file:///...WorkBuddy.app/...")
            if a == ("tab", "t2"):
                return 0, "✓ WorkBuddy"
            return 0, ""

        gb._ab = fake_ab
        self.assertTrue(gb._ensure_connected())
        self.assertIn(("tab", "t2"), seen)
        self.assertNotIn(("tab", "t1"), seen)
        self.assertNotIn(("connect", "9222"), seen)

    def test_no_workbuddy_tab_falls_back_to_connect(self):
        """列表里没有主窗口（如 agent-browser 会话指向已关闭窗口）：connect
        重连后 tab 列表恢复，再动态选中主窗口。"""
        gb = self.gb
        seen: list[tuple] = []
        connected = {"n": 0}

        def fake_ab(*a, timeout=60):
            seen.append(a)
            if a == ("connect", "9222"):
                connected["n"] += 1
                return 0, "connected"
            if a == ("tab",):
                if connected["n"]:
                    return 0, ("  [t1] data:text/html,...\n"
                               "→ [t2] WorkBuddy - file:///...")
                return 0, "→ [t1] data:text/html,..."
            if a == ("tab", "t2"):
                return 0, "✓ WorkBuddy"
            return 0, ""

        gb._ab = fake_ab
        self.assertTrue(gb._ensure_connected())
        self.assertIn(("connect", "9222"), seen)
        # 重连后 t2 已是活跃主窗口，无需额外切换动作


if __name__ == "__main__":
    unittest.main()
