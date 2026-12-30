"""agent-desktop（AX）通道单测：严格 headless、不抢焦点、五任务契约。

全部用假 runner（JSON envelope + 状态机 UI 树），不真实点击用户屏幕、不弹授权。
"""
from __future__ import annotations

import calendar as _calendar
import json
import struct
import sys
import tempfile
import time
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from buddy_checkin.timeutil import day_key  # noqa: E402
from buddy_checkin.adapters.desktop_agent import (  # noqa: E402
    AgentDesktopGrowth, AgentDesktopSigner, _assert_headless, _is_teal,
    decode_png, parse_tree, sample_png_points,
)


# ---------------------------------------------------------------------------
# 假 UI 状态机（模拟 WorkBuddy 5.14.1 的 AX 树）
# ---------------------------------------------------------------------------
def _write_png(path: str, w: int, h: int, rgb: tuple[int, int, int]) -> None:
    raw = bytearray()
    row = bytes(rgb) * w
    for _ in range(h):
        raw.append(0)
        raw += row

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    Path(path).write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
                           + chunk(b"IDAT", zlib.compress(bytes(raw)))
                           + chunk(b"IEND", b""))


def _write_png_rgba(path: str, w: int, h: int, rect: tuple[int, int, int, int],
                    rgb: tuple[int, int, int] = (95, 231, 200), shadow_alpha: int = 90) -> None:
    """RGBA 截图：rect=(l,t,r,b) 内不透明 rgb，四周半透明黑阴影（模拟真实窗口截图）。"""
    l, t, r, b = rect
    raw = bytearray()
    for y in range(h):
        raw.append(0)
        for x in range(w):
            if l <= x < r and t <= y < b:
                raw += bytes((rgb[0], rgb[1], rgb[2], 255))
            else:
                raw += bytes((0, 0, 0, shadow_alpha))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0)
    Path(path).write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
                           + chunk(b"IDAT", zlib.compress(bytes(raw)))
                           + chunk(b"IEND", b""))


def _env_ok(data: dict, command: str = "snapshot") -> dict:
    return {"version": "2.6", "ok": True, "command": command, "data": data}


def _env_err(code: str, retry: str = "safe", message: str = "x", command: str = "click") -> dict:
    return {"version": "2.6", "ok": False, "command": command,
            "error": {"code": code, "message": message,
                      "disposition": {"delivery": "not_delivered", "retry": retry}}}


class FakeDesktop:
    """按 UI 状态机对 agent-desktop 命令作出应答，并记录每条命令。"""

    def __init__(self, **ui):
        self.calls: list[list[str]] = []
        self.token_clicks: list[str | None] = []
        self.ref_tokens: dict[str, str] = {}
        self.snap_id = "s0"
        self.nref = 0
        self.include_bounds = False
        self.state: dict = {
            "card": "growth",          # growth | fuel | other
            "fuel_label": "今日已领取",  # 或 立即领取
            "menu": False,
            "dialog": False,
            "subpage": None,           # None | exchange | lottery
            "travel": "traveling",     # traveling|idle|claimable|gift_dialog|scene_dialog
            "countdown": "02:50:00",
            "tickets": 0,
            "energy_cur": 8,
            "energy_max": 10,
            "cards_balance": 0,
            "streak": 5,
            "today_checked": True,
            "makeup_days": [1, 2],
            "toast": False,
            "toast_day": None,
            "login": False,
            "exchange_rewards": [],
            "exchange_confirm_mode": False,  # True: 点档位后先弹确认框（补登卡已满等）
            "exchange_confirm": False,
            "pending_reward": None,
            "confirm_label": "继续兑换",
            "exchange_confirm_hide_reward": False,  # True: 确认框替换掉档位按钮（真机行为）
            "fail_clicks": [],
            "shell": False,           # True = dialog 在但 AX 只剩空壳（无 webarea 子树）
            "shell_left": 0,          # 接下来 N 次打开弹窗都只给空壳（模拟 5.14.1 抽风）
            "menu_delay": 0,          # 点头像后菜单要经过几次 snapshot 才渲染出来
            "menu_delay_left": 0,
            "snap": 0,
        }
        self.state.update(ui)
        self.state["makeup_days"] = list(self.state["makeup_days"])  # 不与调用方共享列表

    # ---- 节点构造 -----------------------------------------------------------
    def _n(self, role, name=None, value=None, token=None, states=None,
           bounds=None, children=None):
        d: dict = {"role": role}
        if name is not None:
            d["name"] = name
        if value is not None:
            d["value"] = value
        if token is not None:
            ref = f"@{self.snap_id}:e{self.nref}"
            self.nref += 1
            d["ref_id"] = ref
            self.ref_tokens[ref] = token
        if states:
            d["states"] = states
        if bounds is not None:
            d["bounds"] = bounds
        if children:
            d["children"] = children
        return d

    def _today_parts(self) -> tuple[int, int, int]:
        tk = day_key()
        return int(tk[:4]), int(tk[5:7]), int(tk.rsplit("-", 1)[-1])

    def _calendar_nodes(self) -> list[dict]:
        s = self.state
        year, month, today_num = self._today_parts()
        self.state["today_num"] = today_num
        dim = _calendar.monthrange(year, month)[1]
        nodes = [self._n("statictext", "29", "29"), self._n("statictext", "30", "30")]
        for d in range(1, dim + 1):
            if d == today_num:
                b = {"x": 150.0, "y": 100.0, "width": 20.0, "height": 10.0} if self.include_bounds else None
                nodes.append(self._n("statictext", "今日", "今日", bounds=b))
            elif d < today_num:
                if d in s["makeup_days"]:
                    dis = ["disabled"] if s["cards_balance"] == 0 else None
                    nodes.append(self._n("button", str(d), token=f"cell_{d}", states=dis))
                else:
                    nodes.append(self._n("statictext", str(d), str(d)))
            else:
                nodes.append(self._n("statictext", str(d), str(d)))
        nodes += [self._n("statictext", "1", "1"), self._n("statictext", "2", "2")]
        return nodes

    def _dialog(self) -> dict:
        s = self.state
        year, month, _today_num = self._today_parts()
        nodes: list[dict] = []
        box_dis = ["disabled"] if s["energy_cur"] < s["energy_max"] else None
        nodes.append(self._n("button", f"开启盲盒 {s['energy_cur']}/{s['energy_max']}",
                             token="blindbox_btn", states=box_dis))
        travel = s["travel"]
        if travel == "traveling":
            nodes.append(self._n("button", f"旅行倒计时 {s['countdown']}", token="travel_countdown"))
        elif travel == "idle":
            nodes.append(self._n("button", "派猫猫旅行", token="travel_btn"))
        elif travel == "claimable":
            nodes.append(self._n("button", "领取礼物", token="gift_btn"))
        elif travel == "gift_dialog":
            nodes.append(self._n("button", "领取 9 积分", token="gift_claim_btn"))
        elif travel == "scene_dialog":
            nodes.append(self._n("statictext", "想让 Buddy 今天去哪里逛逛？", "想让 Buddy 今天去哪里逛逛？"))
            nodes.append(self._n("button", "切换到 咖啡馆", token="scene_btn"))
            nodes.append(self._n("button", "确定派出", token="confirm_send_btn"))
        nodes.append(self._n("button", f"抽奖({s['tickets']})", token="lottery_btn"))
        nodes.append(self._n("button", "查看", token="view_btn"))
        nodes.append(self._n("statictext", "本月已连登 5 天", "本月已连登 5 天"))
        nodes.append(self._n("heading", f"{month}月活跃地图", "2"))
        nodes.append(self._n("button", "全年活跃记录", token="year_btn"))
        nodes += [self._n("statictext", "当前连续登录 ", "当前连续登录 "),
                  self._n("statictext", str(s["streak"]), str(s["streak"])),
                  self._n("statictext", " 天", " 天")]
        nodes.append(self._n("button", "兑换奖励", token="exchange_btn"))
        nodes += self._calendar_nodes()
        nodes += [
            self._n("statictext", "已打卡", "已打卡"),
            self._n("statictext", "未打卡（可补登）", "未打卡（可补登）"),
            self._n("statictext", f"本月已兑 2 次 · 补登卡 ×{s['cards_balance']}",
                    f"本月已兑 2 次 · 补登卡 ×{s['cards_balance']}"),
        ]
        nodes.append(self._n("button", "查看活动规则", token="rules_btn"))
        if s.get("toast_day") is not None:
            nodes.append(self._n("statictext", f"补签 {s['toast_day']} 日？", f"补签 {s['toast_day']} 日？"))
            nodes.append(self._n("button", "使用补登卡", token="toast_use"))
        # 顶栏（在正文之后，与真实树同序）
        nodes.append(self._n("button", "奖品", token="prize_btn"))
        nodes.append(self._n("button", "关闭", token="dialog_close"))
        if s["subpage"] == "exchange":
            nodes.append(self._n("button", "返回", token="sub_back"))
            nodes.append(self._n("statictext", "选择奖励", "选择奖励"))
            nodes.append(self._n("statictext", "入门档", "入门档"))
            if s["exchange_rewards"]:
                # 真机 5.13.2：点「兑换」后原档位按钮会被「取消 / 继续兑换」替换
                if not (s.get("exchange_confirm") and s.get("exchange_confirm_hide_reward")):
                    for i, lbl in enumerate(s["exchange_rewards"]):
                        nodes.append(self._n("button", lbl, token=f"reward_{i}"))
                if s["exchange_confirm"]:
                    if s.get("exchange_confirm_hide_reward"):
                        nodes.append(self._n("button", "取消", token="exchange_cancel"))
                    nodes.append(self._n("button", s["confirm_label"], token="exchange_ok"))
            else:
                nodes += [
                    self._n("button", "本月已兑换", states=["disabled"]),
                    self._n("statictext", "进阶档", "进阶档"),
                    self._n("button", "本月已兑换", states=["disabled"]),
                    self._n("statictext", "巅峰档", "巅峰档"),
                    self._n("button", "还差 18 天解锁奖励", states=["disabled"]),
                ]
        elif s["subpage"] == "lottery":
            nodes.append(self._n("button", "返回", token="sub_back"))
            nodes.append(self._n("statictext", "福利抽奖", "福利抽奖"))
            nodes.append(self._n("statictext", "每日任务轮盘", "每日任务轮盘"))
            nodes += [self._n("statictext", "当前剩余", "当前剩余"),
                      self._n("statictext", str(s["tickets"]), str(s["tickets"])),
                      self._n("statictext", "次。", "次。")]
            dis = ["disabled"] if s["tickets"] <= 0 else None
            nodes.append(self._n("button", "START 抽奖", token="start_btn", states=dis))
        dlg_bounds = ({"x": 40.0, "y": 40.0, "width": 220.0, "height": 200.0}
                      if self.include_bounds else None)
        return self._n("group", children=[
            self._n("group", children=[
                self._n("dialog", "成长计划", bounds=dlg_bounds, children=[
                    self._n("group", "成长计划", children=[
                        self._n("webarea", "成长计划", children=[
                            self._n("group", children=nodes)
                        ])
                    ])
                ])
            ])
        ])

    def build_tree(self, include_bounds: bool) -> dict:
        s = self.state
        self.include_bounds = include_bounds
        self.nref = 0
        if s["login"]:
            return {"role": "window", "name": "WorkBuddy", "children": [
                {"role": "group", "children": [
                    {"role": "webarea", "name": "WorkBuddy", "children": [
                        self._n("button", "微信扫码登录", token="login_btn"),
                        self._n("statictext", "扫码登录", "扫码登录"),
                    ]}
                ]}
            ]}
        main: list[dict] = []
        if s["card"] == "fuel":
            main += [self._n("button", "Buddy加油站", token="card_fuel_title"),
                     self._n("statictext", "Buddy加油站", "Buddy加油站"),
                     self._n("statictext", "每日可领 ", "每日可领 "),
                     self._n("statictext", "100", "100"),
                     self._n("button", s["fuel_label"], token="fuel_btn")]
        elif s["card"] == "growth":
            main += [self._n("button", "成长计划", token="card_growth_title"),
                     self._n("button", "立即前往", token="go_btn")]
        else:
            main.append(self._n("button", "活动通知"))
        if s["toast"] and s["card"] != "fuel":
            main.append(self._n("statictext", "领取成功", "领取成功"))
        main.append(self._n("combobox", "AA乘风破浪 AA乘风破浪", token="avatar", states=["readonly"]))
        if s["menu"] and s.get("menu_delay_left", 0) <= 0:
            main.append(self._n("button", "Buddy加油站 去邀约 最高得 650 积分/人", token="menu_fuel"))
            main.append(self._n("button", "成长计划 连登抽取 Buddy 周边", token="menu_growth"))
        main.append(self._n("combobox", "Select model: DeepSeek-V4.1-Flash", states=["readonly"]))
        children = [self._n("group", children=main)] if not s["dialog"] else []
        if s["dialog"]:
            if s.get("shell"):
                # 真实故障态：dialog 节点在，但 iframe 子树未挂进 AX（只剩 dialog/group/group）
                children.append(self._n("group", children=[
                    self._n("group", children=[
                        self._n("dialog", "成长计划", children=[
                            self._n("group", children=[
                                self._n("group", "成长计划")
                            ])
                        ])
                    ])
                ]))
            else:
                children.append(self._dialog())
        return {"role": "window", "name": "WorkBuddy", "children": [
            {"role": "group", "children": [
                self._n("webarea", "WorkBuddy", children=children)
            ]}
        ]}

    # ---- 动作处理 -----------------------------------------------------------
    def _do_click(self, tok: str | None) -> dict:
        s = self.state
        if tok == "avatar":
            s["menu"] = not s["menu"]
            if s["menu"]:
                s["menu_delay_left"] = int(s.get("menu_delay", 0))
        elif tok == "menu_fuel":
            s["menu"] = False
            s["card"] = "fuel"
        elif tok == "menu_growth":
            s["menu"] = False
            s["card"] = "growth"
        elif tok == "card_fuel_title":
            s["card"] = "fuel"
        elif tok == "card_growth_title":
            s["card"] = "growth"
        elif tok == "fuel_btn":
            if s["fuel_label"] == "立即领取":
                s["fuel_label"] = "今日已领取"
                s["card"] = "other"
                s["toast"] = True
        elif tok == "go_btn":
            s["dialog"] = True
            if s.get("shell_left", 0) > 0:
                s["shell_left"] -= 1
                s["shell"] = True
            else:
                s["shell"] = False
        elif tok == "dialog_close":
            s["dialog"] = False
            s["subpage"] = None
        elif tok == "sub_back":
            s["subpage"] = None
        elif tok == "exchange_btn":
            s["subpage"] = "exchange"
        elif tok == "exchange_ok":
            s["exchange_confirm"] = False
            idx = s.get("pending_reward")
            if idx is not None and 0 <= idx < len(s["exchange_rewards"]):
                s["exchange_rewards"].pop(idx)
            s["pending_reward"] = None
        elif tok == "exchange_cancel":
            s["exchange_confirm"] = False
            s["pending_reward"] = None
        elif tok and tok.startswith("reward_"):
            idx = int(tok.split("_")[1])
            if s.get("exchange_confirm_mode") and not s.get("exchange_confirm"):
                s["exchange_confirm"] = True
                s["pending_reward"] = idx
            elif 0 <= idx < len(s["exchange_rewards"]):
                s["exchange_rewards"].pop(idx)
        elif tok == "lottery_btn":
            s["subpage"] = "lottery"
        elif tok == "start_btn":
            if s["tickets"] > 0:
                s["tickets"] -= 1
        elif tok == "gift_btn":
            s["travel"] = "gift_dialog"
        elif tok == "gift_claim_btn":
            s["travel"] = "idle"
        elif tok == "travel_btn":
            s["travel"] = "scene_dialog"
        elif tok == "confirm_send_btn":
            s["travel"] = "traveling"
            s["countdown"] = "02:59:58"
        elif tok and tok.startswith("cell_"):
            d = int(tok.split("_")[1])
            if d in s["makeup_days"] and s["cards_balance"] > 0:
                s["toast_day"] = d
        elif tok == "toast_use":
            d = s.get("toast_day")
            if d is not None and d in s["makeup_days"] and s["cards_balance"] > 0:
                s["makeup_days"].remove(d)
                s["cards_balance"] -= 1
            s["toast_day"] = None
        elif tok and (tok in (
                "view_btn", "year_btn", "rules_btn", "prize_btn", "blindbox_btn",
                "travel_countdown", "scene_btn", "login_btn")):
            pass
        else:
            return _env_err("INVALID_ARGS", retry="unsafe", message=f"unknown token {tok}", command="click")
        return _env_ok({"action": "click", "disposition": {"delivery": "delivered_unverified", "retry": "unsafe"}},
                       command="click")

    def __call__(self, cmd, **_kw):
        self.calls.append(list(cmd))
        c = cmd[1]
        if c == "snapshot":
            if self.state.get("menu_delay_left", 0) > 0:
                self.state["menu_delay_left"] -= 1
            self.state["snap"] += 1
            self.snap_id = f"s{self.state['snap']}"
            self.ref_tokens = {}
            bounds = "--include-bounds" in cmd
            tree = self.build_tree(bounds)
            self.state["toast"] = False  # 一次性 toast：本次快照可见，下次消失
            return self._out(_env_ok({
                "app": "WorkBuddy", "complete": True, "ref_count": 0,
                "snapshot_id": self.snap_id,
                "window": {"id": "w-1", "title": "WorkBuddy"},
                "tree": tree,
            }))
        if c == "click":
            ref = cmd[2]
            tok = self.ref_tokens.get(ref)
            self.token_clicks.append(tok)
            for item in list(self.state["fail_clicks"]):
                if item[0] == tok:
                    self.state["fail_clicks"].remove(item)
                    return self._out(item[1])
            return self._out(self._do_click(tok))
        if c == "scroll-to":
            return self._out(_env_ok({"action": "scroll-to"}, command="scroll-to"))
        if c == "press":
            if "escape" in cmd:
                self.state["dialog"] = False
                self.state["subpage"] = None
                self.state["menu"] = False
            return self._out(_env_ok({"keys": "escape", "action": "press"}, command="press"))
        if c == "screenshot":
            path = cmd[4]  # screenshot --window-id <id> <path> --session <s>
            color = (95, 231, 200) if self.state["today_checked"] else (250, 250, 250)
            _write_png(path, 300, 300, color)
            return self._out(_env_ok({"format": "png", "height": 300, "width": 300,
                                      "path": path, "scale_factor": 1.0}, command="screenshot"))
        if c == "list-windows":
            return self._out(_env_ok([{"id": "w-1", "title": "WorkBuddy",
                                       "bounds": {"x": 0.0, "y": 0.0, "width": 300.0, "height": 300.0}}],
                                     command="list-windows"))
        return self._out(_env_err("INVALID_ARGS", retry="unsafe", message=f"unexpected {c}", command=c))

    @staticmethod
    def _out(env: dict):
        import subprocess
        return subprocess.CompletedProcess(["fake"], 0, stdout=json.dumps(env), stderr="")


def cfg(tmp: Path, **overrides) -> dict:
    d = {
        "desktop": {"app": "WorkBuddy", "agent_desktop_bin": "/fake/agent-desktop",
                    "login_wait_sec": 0, "menu_wait_sec": 0.5, "screenshot_dir": str(tmp)},
        "growth": {"enabled": True, "claim_offset_sec": 3, "close_page_after_action": True},
    }
    d["desktop"].update(overrides)
    return d


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        tk = day_key()
        self.today_date = tk
        self.today_num = int(tk.rsplit("-", 1)[-1])
        # 1 号/2 号在前月，挑两个 < 今天的日号作可补登格
        self.makeup = [d for d in (1, 2) if d < self.today_num]

    def tearDown(self):
        self.tmp.cleanup()

    def growth(self, fake: FakeDesktop, ready_wait: float | None = None,
               **gover) -> AgentDesktopGrowth:
        c = cfg(self.dir)
        if ready_wait is not None:
            c["growth"]["dialog_ready_wait_sec"] = ready_wait
        c["growth"].update(gover)
        g = AgentDesktopGrowth(c, runner=fake)
        g.sleep = lambda _s: None
        if not self.makeup:
            self.skipTest("today is too early in month for makeup fixture")
        return g

    def signer(self, fake: FakeDesktop, **over) -> AgentDesktopSigner:
        s = AgentDesktopSigner(cfg(self.dir, **over), runner=fake)
        s.sleep = lambda _s: None
        return s

    def assert_headless(self, calls: list[list[str]]):
        for c in calls:
            for bad in ("--headed", "--xy"):
                self.assertNotIn(bad, c)
            if c[1] == "press":
                # 仅允许不聚焦的进程定向 Escape（空壳弹窗兜底关闭）
                self.assertIn("escape", c)
                self.assertIn("--app", c)
                continue
            self.assertNotIn(c[1], ("press", "type", "set-value", "focus", "hotkey", "drag", "hover"))


# ---------------------------------------------------------------------------
# 树解析 / 守卫 / PNG
# ---------------------------------------------------------------------------
class ParseAndGuardTests(unittest.TestCase):
    def test_parse_tree_uses_ref_id_parent_and_bounds(self):
        tree = {"role": "window", "children": [
            {"role": "group", "children": [
                {"role": "button", "name": "立即领取", "ref_id": "@s1:e1"},
                {"role": "statictext", "name": "明日再来", "value": "明日再来"},
                {"role": "button", "name": "16", "ref_id": "@s1:e2", "states": ["disabled"],
                 "bounds": {"x": 1.0, "y": 2.0, "width": 3.0, "height": 4.0}},
            ]}
        ]}
        nodes = parse_tree(tree)
        self.assertEqual(len(nodes), 5)
        btn = nodes[2]
        self.assertEqual(btn.ref, "@s1:e1")
        self.assertEqual(btn.text, "立即领取")
        self.assertEqual(btn.parent, 1)
        st = nodes[3]
        self.assertEqual(st.ref, "")
        self.assertEqual(st.text, "明日再来")
        dis = nodes[4]
        self.assertTrue(dis.disabled)
        self.assertEqual(dis.bounds["width"], 3.0)

    def test_headless_guard_rejects_physical_flags(self):
        _assert_headless(["agent-desktop", "click", "@s1:e1", "--session", "x"])
        for bad in ("--headed", "--xy"):
            with self.assertRaises(ValueError):
                _assert_headless(["agent-desktop", "click", "@s1:e1", bad])

    def test_png_decode_and_teal_classifier(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "x.png"
            _write_png(str(p), 8, 4, (95, 231, 200))
            w, h, rows = decode_png(p)
            self.assertEqual((w, h), (8, 4))
            self.assertEqual((rows[0][0], rows[0][1], rows[0][2]), (95, 231, 200))
            pts = sample_png_points(p, [(0, 0), (7, 3), (99, 99)])
            self.assertTrue(_is_teal(pts[0]))
            self.assertTrue(_is_teal(pts[1]))
            self.assertIsNone(pts[2])
            _write_png(str(p), 8, 4, (250, 250, 250))
            pt = sample_png_points(p, [(1, 1)])[0]
            self.assertFalse(_is_teal(pt))

    def test_png_opaque_bbox_uses_alpha_not_symmetric_margins(self):
        from buddy_checkin.adapters.desktop_agent import png_opaque_bbox
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "rgba.png"
            _write_png_rgba(str(p), 220, 160, (56, 38, 180, 130))
            self.assertEqual(png_opaque_bbox(p), (56, 38, 180, 130))
            rgb_p = Path(td) / "rgb.png"
            _write_png(str(rgb_p), 8, 4, (95, 231, 200))
            self.assertIsNone(png_opaque_bbox(rgb_p))


# ---------------------------------------------------------------------------
# 签到通道
# ---------------------------------------------------------------------------
class SignerTests(_Base):
    def test_probe_snapshot_uses_max_depth_and_never_physical(self):
        fake = FakeDesktop()
        s = self.signer(fake)
        res = s.probe()
        self.assertTrue(res.ok)
        snap = [c for c in fake.calls if c[1] == "snapshot"][0]
        self.assertIn("--max-depth", snap)
        self.assertEqual(snap[snap.index("--max-depth") + 1], "24")
        self.assertNotIn("-i", snap)
        self.assertNotIn("--compact", snap)
        self.assert_headless(fake.calls)

    def test_claim_already_confirmed_from_fuel_card(self):
        fake = FakeDesktop(card="fuel", fuel_label="今日已领取")
        res = self.signer(fake).claim()
        self.assertTrue(res.ok, res.detail)
        self.assertTrue(res.data["confirmed"])
        self.assertTrue(res.data["already"])
        self.assertEqual(res.data["judge"], "bool_fallback")
        self.assertEqual(fake.token_clicks, [])
        self.assert_headless(fake.calls)

    def test_claim_uses_already_open_menu_without_toggling_avatar(self):
        fake = FakeDesktop(card="other", menu=True)
        res = self.signer(fake).claim()
        self.assertTrue(res.ok, res.detail)
        self.assertTrue(res.data["already"])
        self.assertEqual(fake.token_clicks, ["menu_fuel"])  # 没有先点头像把菜单收起
        self.assert_headless(fake.calls)

    def test_claim_waits_for_menu_to_render_after_avatar_click(self):
        fake = FakeDesktop(card="other", menu_delay=2)
        res = self.signer(fake).claim()
        self.assertTrue(res.ok, res.detail)
        self.assertTrue(res.data["already"])
        self.assertEqual(fake.token_clicks, ["avatar", "menu_fuel"])
        self.assert_headless(fake.calls)

    def test_claim_via_avatar_menu_click_and_recheck(self):
        fake = FakeDesktop(card="growth", fuel_label="立即领取")
        res = self.signer(fake).claim()
        self.assertTrue(res.ok, res.detail)
        self.assertTrue(res.data["confirmed"])
        self.assertFalse(res.data["already"])
        self.assertTrue(res.data["clicked"])
        self.assertTrue(res.data["toast"])
        self.assertEqual(res.data["button"], "今日已领取")
        # 头像 → 菜单加油站 → 立即领取 → (轮播走) → 头像 → 菜单加油站 → 复核
        self.assertEqual(fake.token_clicks,
                         ["avatar", "menu_fuel", "fuel_btn", "avatar", "menu_fuel"])
        self.assert_headless(fake.calls)

    def test_claim_unsafe_click_failure_is_not_retried(self):
        fake = FakeDesktop(card="fuel", fuel_label="立即领取",
                           fail_clicks=[("fuel_btn", _env_err("TIMEOUT", retry="unsafe", message="state unknown"))])
        res = self.signer(fake).claim()
        self.assertFalse(res.ok)
        self.assertFalse(res.data.get("confirmed"))
        self.assertEqual(fake.token_clicks.count("fuel_btn"), 1)
        self.assert_headless(fake.calls)

    def test_claim_snapshot_error_reports_permission_block(self):
        fake = FakeDesktop()
        orig = fake.__call__

        def runner(cmd, **kw):
            if cmd[1] == "snapshot":
                fake.calls.append(list(cmd))
                return FakeDesktop._out(_env_err("PERM_DENIED", retry="safe", message="no AX", command="snapshot"))
            return orig(cmd, **kw)

        res = self.signer(runner).claim()
        self.assertFalse(res.ok)
        self.assertEqual(res.data.get("block"), "permission")
        self.assertIn("辅助功能", res.detail)
        self.assertIn("permissions --guide", res.detail)
        self.assertIn("/fake/agent-desktop", res.detail)
        self.assert_headless(fake.calls)

    def test_login_page_screenshots_and_never_types(self):
        fake = FakeDesktop(login=True)
        res = self.signer(fake).claim()
        self.assertFalse(res.ok)
        self.assertEqual(res.data.get("block"), "login_required")
        self.assertTrue(any(c[1] == "screenshot" for c in fake.calls))
        self.assert_headless(fake.calls)

    def test_claim_closes_blocking_growth_dialog_first(self):
        # 成长中心弹窗（模态）挡住侧栏卡片：先关它，再读油卡（模态期间主界面不在 AX 树）
        fake = FakeDesktop(card="fuel", fuel_label="今日已领取", dialog=True)
        res = self.signer(fake).claim()
        self.assertTrue(res.ok, res.detail)
        self.assertTrue(res.data["confirmed"])
        self.assertFalse(fake.state["dialog"])
        self.assertEqual(fake.token_clicks[0], "dialog_close")
        self.assertEqual(res.data["how"], "after closing growth dialog")
        self.assert_headless(fake.calls)

    def test_claim_closes_stuck_shell_dialog_via_escape(self):
        fake = FakeDesktop(card="fuel", fuel_label="今日已领取", dialog=True, shell=True)
        res = self.signer(fake).claim()
        self.assertTrue(res.ok, res.detail)
        self.assertFalse(fake.state["dialog"])
        self.assertTrue(any(c[1] == "press" and "escape" in c for c in fake.calls))
        self.assert_headless(fake.calls)


# ---------------------------------------------------------------------------
# 成长中心通道
# ---------------------------------------------------------------------------
class GrowthTests(_Base):
    def test_ensure_page_open_and_calendar_scan_pixel(self):
        fake = FakeDesktop(card="growth", dialog=False, today_checked=True,
                           makeup_days=self.makeup, cards_balance=0)
        g = self.growth(fake)
        opened = g.ensure_page()
        self.assertTrue(opened.ok, opened.detail)
        self.assertTrue(fake.state["dialog"])
        scan = g.calendar_scan()
        self.assertTrue(scan["ok"], scan)
        self.assertTrue(scan["render_ok"], scan.get("render_reason"))
        self.assertTrue(scan["today_checked"])
        self.assertIn("teal", scan["today_pixel"])
        self.assertEqual(scan["card_balance"], 0)
        self.assertEqual(scan["streak_days"], 5)
        self.assertEqual(scan["day_of_month"], self.today_num)
        dates = [i["date"] for i in scan["items"]]
        self.assertEqual(dates, [f"{self.today_date[:8]}{d:02d}" for d in self.makeup])
        self.assertEqual(len(scan["checked_days"]),
                         (self.today_num - 1 - len(self.makeup)) + 1)
        self.assert_headless(fake.calls)
        # 整窗关闭：只点与「奖品」同父的「关闭」
        self.assertTrue(g.close_page())
        self.assertFalse(fake.state["dialog"])
        self.assertEqual(fake.token_clicks[-1], "dialog_close")

    def test_ensure_page_uses_already_open_menu_without_avatar(self):
        fake = FakeDesktop(card="other", menu=True, dialog=False)
        g = self.growth(fake)
        opened = g.ensure_page()
        self.assertTrue(opened.ok, opened.detail)
        self.assertEqual(fake.token_clicks[0], "menu_growth")
        self.assertNotIn("avatar", fake.token_clicks)
        self.assertIn("go_btn", fake.token_clicks)
        self.assert_headless(fake.calls)

    def test_ensure_page_waits_for_menu_to_render(self):
        fake = FakeDesktop(card="other", menu_delay=2, dialog=False)
        g = self.growth(fake)
        opened = g.ensure_page()
        self.assertTrue(opened.ok, opened.detail)
        self.assertEqual(fake.token_clicks[:2], ["avatar", "menu_growth"])
        self.assertIn("go_btn", fake.token_clicks)
        self.assert_headless(fake.calls)

    def test_ensure_page_via_avatar_menu_when_card_not_growth(self):
        fake = FakeDesktop(card="fuel", fuel_label="今日已领取", dialog=False)
        g = self.growth(fake)
        opened = g.ensure_page()
        self.assertTrue(opened.ok, opened.detail)
        self.assertTrue(fake.state["dialog"])
        self.assertEqual(fake.token_clicks[:2], ["avatar", "menu_growth"])
        self.assertIn("go_btn", fake.token_clicks)
        self.assert_headless(fake.calls)

    def test_calendar_scan_today_unchecked_pixel_and_makeup_pending(self):
        fake = FakeDesktop(dialog=False, today_checked=False, makeup_days=self.makeup, cards_balance=1)
        g = self.growth(fake)
        scan = g.calendar_scan()
        self.assertTrue(scan["ok"])
        self.assertFalse(scan["today_checked"])
        res = g.makeup()
        self.assertFalse(res.ok)
        self.assertEqual(res.data.get("state"), "pending")
        self.assertIn("today not checked", res.detail)
        # 不会去点补登格
        self.assertFalse(any((t or "").startswith("cell_") for t in fake.token_clicks))
        self.assert_headless(fake.calls)

    def test_makeup_impossible_when_no_card_left(self):
        fake = FakeDesktop(dialog=False, today_checked=True, makeup_days=self.makeup, cards_balance=0)
        g = self.growth(fake)
        res = g.makeup()
        self.assertTrue(res.ok, res.detail)
        self.assertEqual(res.data.get("state"), "impossible")
        self.assertEqual(res.data.get("card_balance"), 0)
        self.assertFalse(any((t or "").startswith("cell_") for t in fake.token_clicks))
        self.assert_headless(fake.calls)

    def test_makeup_with_one_card_consumes_token_then_impossible(self):
        fake = FakeDesktop(dialog=False, today_checked=True, makeup_days=self.makeup, cards_balance=1)
        g = self.growth(fake)
        res = g.makeup(max_cards=1)
        self.assertTrue(res.ok, res.detail)
        self.assertEqual(res.data["made_up"], [f"{self.today_date[:8]}{self.makeup[0]:02d}"])
        self.assertEqual(res.data["card_balance"], 0)
        self.assertEqual(res.data.get("state"), "impossible")
        self.assertIn(f"cell_{self.makeup[0]}", fake.token_clicks)
        self.assertIn("toast_use", fake.token_clicks)
        self.assert_headless(fake.calls)

    def test_lottery_no_ticket_is_done(self):
        fake = FakeDesktop(dialog=False, tickets=0)
        g = self.growth(fake)
        res = g.lottery()
        self.assertTrue(res.ok)
        self.assertEqual(res.data.get("state"), "done")
        self.assertEqual(res.data.get("tickets"), 0)
        self.assertNotIn("start_btn", fake.token_clicks)
        self.assert_headless(fake.calls)

    def test_lottery_draws_until_zero(self):
        fake = FakeDesktop(dialog=False, tickets=2)
        g = self.growth(fake)
        res = g.lottery()
        self.assertTrue(res.ok, res.detail)
        self.assertEqual(res.data.get("state"), "done")
        self.assertEqual(res.data["draws"], 2)
        self.assertEqual(res.data["tickets_left"], 0)
        self.assertEqual(fake.token_clicks.count("start_btn"), 2)
        self.assertIn("sub_back", fake.token_clicks)
        self.assert_headless(fake.calls)

    def test_traveling_reads_real_countdown(self):
        fake = FakeDesktop(dialog=False, travel="traveling", countdown="02:50:00")
        g = self.growth(fake)
        before = time.time()
        res = g.tick()
        self.assertTrue(res.ok, res.detail)
        self.assertEqual(res.data.get("state"), "traveling")
        self.assertEqual(res.data.get("remaining_sec"), 2 * 3600 + 50 * 60)
        self.assertGreaterEqual(res.data["due_at"], before + 10200)
        self.assertNotIn("travel_btn", fake.token_clicks)
        self.assert_headless(fake.calls)

    def test_travel_full_flow_claim_gift_then_dispatch(self):
        fake = FakeDesktop(dialog=False, travel="claimable")
        g = self.growth(fake)
        res = g.tick()
        self.assertTrue(res.ok, res.detail)
        self.assertEqual(res.data.get("state"), "claimable")  # 页面初始状态（Actions 会改写）
        self.assertEqual(fake.state["travel"], "traveling")
        self.assertEqual(fake.state["countdown"], "02:59:58")
        self.assertTrue(res.data["dispatch"]["data"]["dispatched"])
        self.assertEqual(res.data["dispatch"]["data"]["remaining_sec"], 2 * 3600 + 59 * 60 + 58)
        seq = [t for t in fake.token_clicks if t in ("gift_btn", "gift_claim_btn", "travel_btn", "confirm_send_btn")]
        self.assertEqual(seq, ["gift_btn", "gift_claim_btn", "travel_btn", "confirm_send_btn"])
        self.assert_headless(fake.calls)

    def test_exchange_milestone_conclusive_all_redeemed(self):
        fake = FakeDesktop(dialog=False)
        g = self.growth(fake)
        res = g.claim_exchanges()
        self.assertEqual(len(res), 1, res)
        self.assertTrue(res[0].ok, res[0].detail)
        self.assertTrue(res[0].data.get("conclusive"))
        self.assertIn("本月已兑换", res[0].detail)
        self.assertIn("sub_back", fake.token_clicks)
        self.assert_headless(fake.calls)

    def test_exchange_skips_already_claimed_today(self):
        fake = FakeDesktop(dialog=False)
        g = self.growth(fake)
        res = g.claim_exchanges(lambda key: True)
        self.assertTrue(res[0].ok)
        self.assertTrue(res[0].data.get("skipped"))
        self.assertNotIn("exchange_btn", fake.token_clicks)
        self.assert_headless(fake.calls)

    def test_exchange_full_makeup_card_still_claims_reward(self):
        """补登卡已满时档位按钮文案不再含「兑换」，仍必须继续兑（积分/抽奖券同档）。"""
        fake = FakeDesktop(dialog=False, exchange_rewards=["补登卡已满，仍要兑换"])
        g = self.growth(fake)
        res = g.claim_exchanges()
        self.assertTrue(res[0].ok, res[0].detail)
        self.assertTrue(res[0].data.get("consumed"), res[0].data)
        self.assertEqual(fake.state["exchange_rewards"], [])
        self.assert_headless(fake.calls)

    def test_exchange_full_card_confirmation_is_accepted(self):
        """点档位后弹「补登卡已满…仍要兑换？」确认框：自动点确认继续，不放弃。"""
        fake = FakeDesktop(dialog=False, exchange_rewards=["兑换"],
                           exchange_confirm_mode=True, confirm_label="仍要兑换")
        g = self.growth(fake)
        res = g.claim_exchanges()
        self.assertTrue(res[0].ok, res[0].detail)
        self.assertTrue(res[0].data.get("consumed"), res[0].data)
        self.assertIn("exchange_ok", fake.token_clicks)
        self.assertEqual(fake.state["exchange_rewards"], [])
        self.assert_headless(fake.calls)

    def test_exchange_confirm_dialog_replaces_reward_button(self):
        """真机 5.13.2 实测：点「兑换」后原档位按钮消失，只剩「取消 / 继续兑换」。"""
        fake = FakeDesktop(dialog=False, exchange_rewards=["兑换"],
                           exchange_confirm_mode=True, confirm_label="继续兑换",
                           exchange_confirm_hide_reward=True)
        g = self.growth(fake)
        res = g.claim_exchanges()
        self.assertTrue(res[0].ok, res[0].detail)
        self.assertTrue(res[0].data.get("consumed"), res[0].data)
        self.assertIn("exchange_ok", fake.token_clicks)
        self.assertNotIn("exchange_cancel", fake.token_clicks)
        self.assertEqual(fake.state["exchange_rewards"], [])
        self.assert_headless(fake.calls)

    def test_refresh_display_opens_fresh_and_closes_when_standalone(self):
        fake = FakeDesktop(card="growth", dialog=False)
        g = self.growth(fake)
        self.assertFalse(g.refresh_display(force=False))
        self.assertFalse(fake.state["dialog"])
        self.assertTrue(g.refresh_display(force=True))
        self.assertFalse(fake.state["dialog"])  # 独立调用：刷新完就关，不留给用户
        self.assert_headless(fake.calls)

    def test_refresh_display_closes_dialog_it_opened_but_keeps_users(self):
        # 自己开的弹窗（ensure_page 打开过）刷新后要收掉
        fake = FakeDesktop(card="growth", dialog=False)
        g = self.growth(fake, ready_wait=0.01)
        self.assertTrue(g.ensure_page().ok)
        self.assertTrue(g._opened_this_run)
        self.assertTrue(g.refresh_display(force=True))
        self.assertFalse(fake.state["dialog"])
        self.assert_headless(fake.calls)
        # 用户自己开着的弹窗：刷新重开一次后保持打开
        fake2 = FakeDesktop(card="growth", dialog=True)
        g2 = self.growth(fake2, ready_wait=0.01)
        self.assertFalse(g2._opened_this_run)
        self.assertTrue(g2.refresh_display(force=True))
        self.assertTrue(fake2.state["dialog"])
        self.assert_headless(fake2.calls)

    def test_shell_retry_succeeds_after_reopen(self):
        # 5.14.1 抽风：前面 2 次打开都是空壳，第 3 次才完整 → 有界重试应成功
        fake = FakeDesktop(card="growth", dialog=False, shell_left=2)
        g = self.growth(fake, ready_wait=0.01)
        opened = g.ensure_page()
        self.assertTrue(opened.ok, opened.detail)
        self.assertTrue(opened.data.get("opened"))
        self.assertEqual(opened.data.get("attempts"), 3)
        self.assertTrue(fake.state["dialog"])
        self.assertFalse(fake.state["shell"])
        presses = [c for c in fake.calls if c[1] == "press" and "escape" in c]
        self.assertEqual(len(presses), 2)
        self.assert_headless(fake.calls)

    def test_shell_retry_gives_up_after_max_attempts(self):
        fake = FakeDesktop(card="growth", dialog=False, shell_left=99)
        g = self.growth(fake, ready_wait=0.01, open_attempts=2)
        opened = g.ensure_page()
        self.assertFalse(opened.ok)
        self.assertIn("empty AX shell", opened.detail)
        self.assertTrue(any(c[1] == "press" and "escape" in c for c in fake.calls))
        self.assert_headless(fake.calls)

    def test_calendar_scan_recovers_from_shell_via_ensure_page(self):
        # 弹窗开着但是空壳：calendar_scan 不应直接报无月份标题，而要先自愈重开
        fake = FakeDesktop(card="growth", dialog=True, shell=True, shell_left=0)
        g = self.growth(fake, ready_wait=0.01)
        scan = g.calendar_scan(pixel=False)
        self.assertTrue(scan["ok"], scan)
        self.assertTrue(scan["render_ok"], scan.get("render_reason"))
        self.assertTrue(fake.state["dialog"])
        self.assertFalse(fake.state["shell"])
        self.assert_headless(fake.calls)

    def test_stuck_shell_dialog_is_dismissed_and_reopened(self):
        # 真实现象：dialog 在但 iframe 子树缺（AX 只剩空壳），等多久都不恢复 → 关掉重开自愈
        fake = FakeDesktop(card="growth", dialog=True, shell=True)
        g = self.growth(fake, ready_wait=0.01)
        opened = g.ensure_page()
        self.assertTrue(opened.ok, opened.detail)
        self.assertTrue(opened.data.get("opened"))
        self.assertTrue(fake.state["dialog"])
        self.assertFalse(fake.state["shell"])
        self.assertTrue(any(c[1] == "press" and "escape" in c for c in fake.calls))
        self.assertIn("go_btn", fake.token_clicks)
        scan = g.calendar_scan()
        self.assertTrue(scan["ok"], scan)
        self.assertTrue(scan["today_checked"])
        self.assert_headless(fake.calls)
        # 空壳态也能用 Escape 关掉（没有可点的关闭按钮）
        fake.state["dialog"] = True
        fake.state["shell"] = True
        self.assertTrue(g.close_page())
        self.assertFalse(fake.state["dialog"])
        self.assert_headless(fake.calls)


# ---------------------------------------------------------------------------
# 装配层
# ---------------------------------------------------------------------------
class BuildTests(unittest.TestCase):
    def test_build_defaults_to_cdp_growth_browser(self):
        from buddy_checkin import cli
        from buddy_checkin.adapters.growth_browser import GrowthBrowser
        with tempfile.TemporaryDirectory() as td, \
                patch("buddy_checkin.ports.client_version", return_value="5.13.2"):
            cfg_ = {"state_db": f"{td}/state.sqlite3",
                    "growth": {"enabled": True, "cdp_port": 9222}}
            state, desktop, actions = cli.build(cfg_)
            try:
                self.assertIsNone(desktop)
                self.assertIsInstance(actions.growth, GrowthBrowser)
            finally:
                state.close()

    def test_auto_engine_picks_agent_desktop_on_5_14_1(self):
        """engine=auto（默认）：客户端 ≥5.14.1 自动走 agent-desktop，无需手改配置。"""
        from buddy_checkin import cli
        with tempfile.TemporaryDirectory() as td, \
                patch("buddy_checkin.ports.client_version", return_value="5.14.1"):
            cfg_ = {"state_db": f"{td}/state.sqlite3",
                    "desktop": {"engine": "auto", "agent_desktop_bin": "/fake/x"},
                    "growth": {"enabled": True, "engine": "browser"}}
            self.assertTrue(cli.use_agent_desktop(cfg_))
            state, desktop, actions = cli.build(cfg_)
            try:
                self.assertIsInstance(desktop, AgentDesktopSigner)
                self.assertIsInstance(actions.growth, AgentDesktopGrowth)
            finally:
                state.close()

    def test_auto_engine_picks_cdp_on_5_13_2(self):
        from buddy_checkin import cli
        from buddy_checkin.adapters.growth_browser import GrowthBrowser
        with tempfile.TemporaryDirectory() as td, \
                patch("buddy_checkin.ports.client_version", return_value="5.13.2"):
            cfg_ = {"state_db": f"{td}/state.sqlite3",
                    "desktop": {"engine": "auto"},
                    "growth": {"enabled": True, "engine": "browser", "cdp_port": 9222}}
            self.assertFalse(cli.use_agent_desktop(cfg_))
            state, desktop, actions = cli.build(cfg_)
            try:
                self.assertIsNone(desktop)
                self.assertIsInstance(actions.growth, GrowthBrowser)
            finally:
                state.close()

    def test_explicit_cdp_engine_overrides_auto(self):
        from buddy_checkin import cli
        with patch("buddy_checkin.ports.client_version", return_value="5.14.2"):
            cfg_ = {"desktop": {"engine": "cdp"}, "growth": {"enabled": True}}
            self.assertFalse(cli.use_agent_desktop(cfg_))
            self.assertTrue(cli.use_agent_desktop({"desktop": {"engine": "agent-desktop"}}))

    def test_build_switches_to_agent_desktop_channel(self):
        from buddy_checkin import cli
        with tempfile.TemporaryDirectory() as td:
            cfg_ = {"state_db": f"{td}/state.sqlite3",
                    "desktop": {"engine": "agent-desktop", "agent_desktop_bin": "/fake/x"},
                    "growth": {"enabled": True, "engine": "browser"}}
            state, desktop, actions = cli.build(cfg_)
            try:
                self.assertIsInstance(desktop, AgentDesktopSigner)
                self.assertIsInstance(actions.growth, AgentDesktopGrowth)
                self.assertIs(actions.fuel, desktop)
                self.assertTrue(cli.use_agent_desktop(cfg_))
            finally:
                state.close()

    def test_old_cua_modules_are_gone(self):
        import importlib
        for mod in ("buddy_checkin.adapters.desktop", "buddy_checkin.adapters.growth"):
            with self.assertRaises(ModuleNotFoundError):
                importlib.import_module(mod)


if __name__ == "__main__":
    unittest.main()
