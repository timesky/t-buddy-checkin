"""桌面端通道 · agent-desktop 引擎（严格 headless，不与人争抢操控）。

什么时候用它
------------
WorkBuddy 5.14.1 起客户端封锁了 ``remote-debugging-port``（CDP 全端口不可达），
CDP 通道（``fuel_card.py`` / ``growth_browser.py``）失效。本模块是等价替代：
读 macOS 辅助功能（AX）树、用 **AXPress 语义点击**完成五件事（签到 / 补签 /
兑换 / 抽奖 / 派遣），由 ``[desktop].engine = "agent-desktop"`` 或
``[growth].engine = "agent-desktop"`` 启用（见 ``cli.build``）。

对「不影响人对机器的操控」的硬约束
----------------------------------
* 只发 headless 语义命令：``snapshot`` / ``click <ref>`` / ``scroll-to`` /
  ``screenshot --window-id``（只读窗口画面）。
* **绝不**加 ``--headed``、不用 ``--xy`` 像素点击、不移动光标、不激活窗口、
  不 ``press`` 按键（物理输入会抢焦点、打断正在打字的用户）。
* ``_assert_headless`` 在每条命令发出前再兜底拦一道，单测同样守着。
* 失败**不**降级到 headed（agent-desktop 官方红线）。

agent-desktop 1.2.0 实测要点（2026-12-29，WorkBuddy 5.14.1）
------------------------------------------------------------
* 信封：``{"version":"2.6","ok":true,"command":...,"data"|"error"}``；节点字段
  ``role/name/value/ref_id/states/bounds/children``（**是 ref_id，不是 ref**）。
* 默认 ``--max-depth 10`` 读不到成长中心日历，必须 ``--max-depth 24``。
* 不要 ``-i`` / ``--compact``：会把 statictext 裁掉、卡片按钮变 group。
* ``--include-bounds`` 才带坐标（屏幕逻辑点）；截图 PNG 四周带窗口阴影边
  （逻辑 23pt，按截图尺寸反推），像素换算见 ``_to_px``。
* 沙箱里 ``list-apps`` / ``screenshot --app`` 会 TIMEOUT（``ps`` 被拒）；
  窗口号取 snapshot 的 ``data.window.id``，截图一律 ``screenshot --window-id``。
* 今日是否已打卡在 AX 里区分不出来（已打卡格与「今日」格都是 statictext，
  可补登格是 disabled button）。用截图像素判今日格底色：已签=亮青绿
  (95,231,200)，未签=白(~250)。见 ``_pixel_today_checked``。
* 加油站卡片：头像菜单 →「Buddy加油站 …」才稳定唤出（轮播不确定），动作
  按钮文案 ``立即领取`` / ``今日已领取``；点完出现 toast ``领取成功`` 后卡片被
  轮播走，需再唤一次看重读的文案确认。
* 成长中心：侧栏/头像菜单「成长计划」→ 卡片按钮「立即前往」→ dialog；
  整窗关闭键是「奖品」按钮同父的那个「关闭」；子页用「返回」退出。
"""
from __future__ import annotations

import calendar as _calendar
import contextlib
import functools
import json
import logging
import re
import struct
import subprocess
import tempfile
import time
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .base import ActionResult, DesktopAdapter
from .growth_browser import (
    COUNTDOWN_RE,
    DISPATCH_EXHAUSTED_MARKERS,
    EXCHANGE_CONFIRM_LABELS,
    EXCHANGE_NO_MORE_MARKERS,
    is_claimable_exchange_reward,
    is_exchange_reward,
)
from ..timeutil import day_key

logger = logging.getLogger(__name__)

DEFAULT_BIN = "agent-desktop"
MAX_DEPTH = 24
SNAP_TIMEOUT_MS = 12000
CLICK_TIMEOUT_MS = 8000

# 物理输入参数：任何时候都不允许出现在命令行里（会抢焦点/移动光标）
FORBIDDEN_FLAGS = ("--headed", "--xy")

# 登录/验证页强特征：命中即判「需人工」，不自动处理。
LOGIN_MARKERS = (
    "微信扫码登录", "扫码登录", "立即登录", "账号密码登录", "短信登录",
    "验证码", "滑动验证", "人机验证", "wechat-qrcode", "登录以继续",
)
# 签到按钮文案（加油站卡片）
ALREADY_LABELS = ("今日已领取", "已领取", "明日再来", "今日已领", "已签到")
CHECKIN_LABELS = ("立即领取", "今日礼包", "签到领取", "领取今日礼包")
FUEL_CARD_TITLE = "Buddy加油站"

# 头像菜单按钮的排除名单（这些 combobox 不是用户头像）
_BLOCK_COMBO = ("发现应用", "获取 WorkBuddy 移动应用", "更多操作", "允许完全访问",
                "Select model", "模型")

_MONTH_HEADING_RE = re.compile(r"^(\d{1,2})月活跃地图$")

# 今日格底色（已签=亮青绿；未签=白/浅灰）
_TEAL = (95, 231, 200)


def _norm(t: Any) -> str:
    return re.sub(r"\s+", " ", str(t or "")).strip()


def _env_err(env: dict) -> tuple[str, str, bool]:
    err = env.get("error")
    if isinstance(err, dict):
        disp = err.get("disposition") or {}
        return (str(err.get("code") or ""), str(err.get("message") or ""),
                disp.get("retry") == "safe")
    return "", "", False


def _assert_headless(cmd: list[str]) -> None:
    """安全闸：headless 语义通道绝不带物理输入参数。"""
    for bad in FORBIDDEN_FLAGS:
        if bad in cmd:
            raise ValueError(f"refusing physical-input flag {bad!r} in {cmd!r}")


# ---------------------------------------------------------------------------
# AX 树解析
# ---------------------------------------------------------------------------
@dataclass
class AxNode:
    idx: int
    parent: int
    depth: int
    role: str
    name: str
    value: str
    ref: str
    states: tuple[str, ...] = ()
    bounds: dict[str, float] | None = None

    @property
    def text(self) -> str:
        return _norm(self.name or self.value or "")

    @property
    def disabled(self) -> bool:
        return "disabled" in self.states


def parse_tree(tree: Any) -> list[AxNode]:
    """把 agent-desktop snapshot 的 data.tree 拍平成带父指针的节点表。"""
    nodes: list[AxNode] = []

    def walk(n: Any, parent: int, depth: int) -> None:
        if not isinstance(n, dict):
            return
        idx = len(nodes)
        b = n.get("bounds")
        bounds = None
        if isinstance(b, dict):
            try:
                bounds = {k: float(b[k]) for k in ("x", "y", "width", "height") if k in b}
            except (TypeError, ValueError):
                bounds = None
        nodes.append(AxNode(
            idx=idx, parent=parent, depth=depth,
            role=str(n.get("role") or ""),
            name=str(n.get("name") or ""),
            value=str(n.get("value") or ""),
            ref=str(n.get("ref_id") or ""),
            states=tuple(str(s) for s in (n.get("states") or [])),
            bounds=bounds,
        ))
        kids = n.get("children") or []
        if isinstance(kids, list):
            for c in kids:
                walk(c, idx, depth + 1)

    if isinstance(tree, dict):
        walk(tree, -1, 0)
    elif isinstance(tree, list):
        for it in tree:
            walk(it, -1, 0)
    return nodes


# ---------------------------------------------------------------------------
# PNG 采样（标准库最小解码，判断今日格底色；有 PIL 则走 PIL）
# ---------------------------------------------------------------------------
def _is_teal(rgb: Any) -> bool:
    try:
        r, g, b = (int(v) for v in rgb)
    except (TypeError, ValueError):
        return False
    return g >= 200 and r <= 150 and 140 <= b <= 235


def _decode_png_raw(path: str | Path) -> tuple[int, int, int, list[bytearray]]:
    """最小 PNG 解码（8-bit RGB/RGBA、非隔行）→ (w, h, bpp, 每行原始字节)。

    agent-desktop 的截图是 RGBA 8-bit 非隔行，纯标准库即可解码，
    不依赖 Pillow（run.sh 用的 Homebrew Python 未必装了 PIL）。
    """
    data = Path(path).read_bytes()
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("not a PNG")
    pos = 8
    idat = bytearray()
    width = height = 0
    ctype = 0
    while pos + 8 <= len(data):
        ln = int.from_bytes(data[pos:pos + 4], "big")
        typ = data[pos + 4:pos + 8]
        chunk = data[pos + 8:pos + 8 + ln]
        pos += 12 + ln
        if typ == b"IHDR":
            width = int.from_bytes(chunk[0:4], "big")
            height = int.from_bytes(chunk[4:8], "big")
            depth, ctype, _comp, _filt, interlace = chunk[8], chunk[9], chunk[10], chunk[11], chunk[12]
            if depth != 8 or ctype not in (2, 6) or interlace != 0:
                raise ValueError(f"unsupported PNG: depth={depth} ctype={ctype} interlace={interlace}")
        elif typ == b"IDAT":
            idat += chunk
        elif typ == b"IEND":
            break
    raw = zlib.decompress(bytes(idat))
    bpp = 4 if ctype == 6 else 3
    stride = width * bpp
    rows: list[bytearray] = []
    prev = bytearray(stride)
    p = 0
    for _ in range(height):
        f = raw[p]
        p += 1
        line = bytearray(raw[p:p + stride])
        p += stride
        if f == 1:  # Sub
            for i in range(bpp, stride):
                line[i] = (line[i] + line[i - bpp]) & 0xFF
        elif f == 2:  # Up
            for i in range(stride):
                line[i] = (line[i] + prev[i]) & 0xFF
        elif f == 3:  # Average
            for i in range(stride):
                left = line[i - bpp] if i >= bpp else 0
                line[i] = (line[i] + ((left + prev[i]) >> 1)) & 0xFF
        elif f == 4:  # Paeth
            for i in range(stride):
                a = line[i - bpp] if i >= bpp else 0
                b = prev[i]
                c = prev[i - bpp] if i >= bpp else 0
                pa = abs(b - c)
                pb = abs(a - c)
                pc = abs(a + b - 2 * c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                line[i] = (line[i] + pr) & 0xFF
        rows.append(line)
        prev = line
    return width, height, bpp, rows


def decode_png(path: str | Path) -> tuple[int, int, list[bytearray]]:
    """最小 PNG 解码 → (w, h, 每行 RGB 字节)。"""
    width, height, bpp, rows = _decode_png_raw(path)
    if bpp == 3:
        return width, height, rows
    rgb_rows: list[bytearray] = []
    for line in rows:
        out = bytearray(width * 3)
        out[0::3] = line[0::4]
        out[1::3] = line[1::4]
        out[2::3] = line[2::4]
        rgb_rows.append(out)
    return width, height, rgb_rows


def png_opaque_bbox(path: str | Path) -> tuple[int, int, int, int] | None:
    """截图内「完全不透明」像素的包围盒 (left, top, right, bottom)，右/下开区间。

    窗口内容（含标题栏）alpha=255；窗口阴影是半透明黑（alpha<255，且窗口周围
    的阴影边距上下/左右不对称，例如左 56 右 56、上 38 下 74），所以不能按
    (shot - window)/2 对称推算。RGB 截图（无 alpha 通道）返回 None。
    """
    try:
        from PIL import Image  # type: ignore
    except ImportError:
        Image = None  # type: ignore
    if Image is not None:
        try:
            with Image.open(path) as im:
                if "A" not in im.getbands():
                    return None
                mask = im.getchannel("A").point(lambda v: 255 if v == 255 else 0)
                box = mask.getbbox()
                return tuple(int(v) for v in box) if box else None  # type: ignore[return-value]
        except Exception:  # noqa: BLE001 - 回退到标准库解码
            pass
    width, height, bpp, rows = _decode_png_raw(path)
    if bpp != 4:
        return None
    left, right, top, bottom = width, -1, height, -1
    for y, row in enumerate(rows):
        a = row[3::4]
        try:
            l = a.index(255)
        except ValueError:
            continue
        r = a.rindex(255)
        if y < top:
            top = y
        bottom = y + 1
        if l < left:
            left = l
        if r + 1 > right:
            right = r + 1
    if right < 0:
        return None
    return (left, top, right, bottom)


def sample_png_points(path: str | Path, points: list[tuple[int, int]]) -> list[tuple[int, int, int] | None]:
    """按像素坐标取样 PNG 颜色；越界返回 None。"""
    try:
        from PIL import Image  # type: ignore
    except ImportError:
        Image = None  # type: ignore
    if Image is not None:
        try:
            with Image.open(path) as im:
                rgb = im.convert("RGB")
                w, h = rgb.size
                out: list[tuple[int, int, int] | None] = []
                for x, y in points:
                    if 0 <= x < w and 0 <= y < h:
                        out.append(tuple(int(v) for v in rgb.getpixel((x, y))))
                    else:
                        out.append(None)
                return out
        except Exception:  # noqa: BLE001 - 回退到标准库解码
            pass
    w, h, rows = decode_png(path)
    out = []
    for x, y in points:
        if 0 <= x < w and 0 <= y < h:
            row = rows[y]
            out.append((row[x * 3], row[x * 3 + 1], row[x * 3 + 2]))
        else:
            out.append(None)
    return out


# ---------------------------------------------------------------------------
# 公共 CLI 客户端
# ---------------------------------------------------------------------------
@dataclass
class ClickResult:
    ok: bool
    code: str = ""
    message: str = ""
    retry_safe: bool = False


class _AxClient:
    """agent-desktop CLI 的薄封装：严格 headless、只读取窗口画面。"""

    def __init__(self, cfg: dict, runner: Callable[..., Any] | None = None,
                 screenshot_dir: str | Path | None = None) -> None:
        desk = cfg.get("desktop", {}) or {}
        bin_cfg = desk.get("agent_desktop_bin") or DEFAULT_BIN
        bp = Path(str(bin_cfg)).expanduser()
        if not bp.is_absolute():
            project_root = Path(__file__).resolve().parents[3]  # .../buddy-web-checkin
            local = project_root / "tools" / str(bin_cfg)
            self.bin = str(local) if local.exists() else str(bin_cfg)
        else:
            self.bin = str(bp)
        self.app = str(desk.get("app", "WorkBuddy"))
        self.session = str(desk.get("agent_desktop_session") or "buddy-checkin")
        self.login_wait_sec = float(desk.get("login_wait_sec", 0))
        self.menu_wait = float(desk.get("menu_wait_sec", 2.5))
        self.screenshot_dir = Path(screenshot_dir or desk.get(
            "screenshot_dir", "~/.local/share/buddy-web-checkin/screenshots")).expanduser()
        self.runner = runner or subprocess.run
        self.commands: list[list[str]] = []
        self.nodes: list[AxNode] = []
        self.last_env: dict = {}
        self.window_id: str = ""
        self.snapshot_id: str = ""
        self.sleep = time.sleep

    # ---- 权限/错误提示 -------------------------------------------------------
    def permission_hint(self) -> str:
        """macOS 辅助功能（TCC）被拒时的授权指引。

        授权是绑在「启动 agent-desktop 的 App」上的：终端里跑 → 终端 App；
        daemon 由 launchd 拉起，没有 GUI App 身份 → 必须给 agent-desktop 本体授权。
        """
        try:
            real = str(Path(self.bin).resolve())
        except Exception:
            real = self.bin
        return (
            "请在「系统设置 → 隐私与安全性 → 辅助功能」（macOS 27 为「设备控制与数据访问」）里授权："
            f"① 启动本命令的终端 App（iTerm2 / Ghostty / WorkBuddy）；② agent-desktop 本体 {real}；"
            "或运行 `agent-desktop permissions --guide` 按系统引导授权"
        )

    def _snap_fail(self, prefix: str = "snapshot failed") -> str:
        code, msg, _ = _env_err(self.last_env)
        if code in ("PERM_DENIED", "AUTHORIZATION", "POLICY_DENIED"):
            return f"{prefix}: {code}: {msg}；{self.permission_hint()}"
        if code:
            return f"{prefix}: {code}: {msg}"
        return prefix

    def wait_for(self, pred: Callable[["_AxClient"], bool],
                 timeout: float | None = None, interval: float = 0.35) -> bool:
        """轮询 snapshot 直到 pred(self) 命中（点击菜单后 UI 出现有延迟，固定 sleep 会漏）。

        命中时 self.nodes 为最新快照；超时返回 False 且 self.nodes 保留最后一次快照。
        """
        deadline = time.time() + (self.menu_wait if timeout is None else timeout)
        while True:
            if self.snapshot() and pred(self):
                return True
            if time.time() >= deadline:
                return False
            self.sleep(interval)

    # ---- 底层 CLI -----------------------------------------------------------
    def _run(self, *args: str, timeout: int = 40) -> dict:
        cmd = [self.bin, *args]
        _assert_headless(cmd)
        self.commands.append(cmd)
        try:
            proc = self.runner(cmd, capture_output=True, text=True, timeout=timeout)
        except (OSError, subprocess.SubprocessError) as exc:
            return {"ok": False, "error": {"code": "EXEC_FAILED", "message": str(exc)}}
        raw = (getattr(proc, "stdout", "") or "").strip()
        err = (getattr(proc, "stderr", "") or "").strip()
        payload = raw or err
        i = payload.find("{")
        if i < 0:
            return {"ok": False, "error": {"code": "BAD_OUTPUT", "message": payload[:300]}}
        try:
            return json.loads(payload[i:])
        except ValueError:
            return {"ok": False, "error": {"code": "BAD_JSON", "message": payload[:300]}}

    def snapshot(self, include_bounds: bool = False, timeout_ms: int = SNAP_TIMEOUT_MS) -> bool:
        args = ["snapshot", "--app", self.app, "--session", self.session,
                "--max-depth", str(MAX_DEPTH), "--timeout-ms", str(timeout_ms)]
        if include_bounds:
            args.append("--include-bounds")
        env = self._run(*args, timeout=max(30, timeout_ms // 1000 + 20))
        self.last_env = env
        if not env.get("ok"):
            return False
        data = env.get("data") or {}
        if not isinstance(data, dict):
            return False
        self.nodes = parse_tree(data.get("tree"))
        self.snapshot_id = str(data.get("snapshot_id") or "")
        w = data.get("window")
        if isinstance(w, dict) and w.get("id"):
            self.window_id = str(w["id"])
        return True

    def click_ref(self, ref: str, timeout_ms: int = CLICK_TIMEOUT_MS) -> ClickResult:
        if not ref:
            return ClickResult(False, "NO_REF", "empty ref")
        env = self._run("click", ref, "--session", self.session,
                        "--timeout-ms", str(timeout_ms), timeout=max(20, timeout_ms // 1000 + 15))
        if env.get("ok"):
            return ClickResult(True)
        code, msg, safe = _env_err(env)
        return ClickResult(False, code, msg, safe)

    def scroll_to(self, ref: str, timeout_ms: int = 6000) -> bool:
        if not ref:
            return False
        env = self._run("scroll-to", ref, "--session", self.session,
                        "--timeout-ms", str(timeout_ms), timeout=max(15, timeout_ms // 1000 + 10))
        return bool(env.get("ok"))

    def window_pid(self) -> int | None:
        """目标窗口所属进程 pid（list-windows 的 pid 字段，带缓存）。"""
        if getattr(self, "_pid", None):
            return self._pid
        env = self._run("list-windows", "--app", self.app, timeout=15)
        if env.get("ok"):
            data = env.get("data")
            items = data if isinstance(data, list) else (data or {}).get("windows") if isinstance(data, dict) else None
            if isinstance(items, list):
                pick = next((it for it in items if isinstance(it, dict) and it.get("id") == self.window_id), None)
                if pick is None:
                    pick = next((it for it in items if isinstance(it, dict) and it.get("pid")), None)
                if pick and pick.get("pid"):
                    try:
                        self._pid = int(pick["pid"])
                        return self._pid
                    except (TypeError, ValueError):
                        return None
        return None

    def press_escape(self) -> bool:
        """向目标进程发 Escape（headless：只发键到该窗口进程，不抢焦点）。

        仅用于关掉「卡片/弹窗空壳」这类只剩 AX 壳、没有可点关闭按钮的模态。
        先走 agent-desktop press（--app 不带 --headed 不聚焦）；失败则退回
        CGEventPostToPid 直接向 pid 投递（同样不抢焦点、不动光标）。
        """
        args = ["press", "escape", "--app", self.app]
        if self.window_id:
            args += ["--window-id", self.window_id]
        env = self._run(*args, timeout=20)
        if env.get("ok"):
            return True
        pid = self.window_pid()
        return bool(pid and _cg_post_escape(pid))

    def _shot(self, path: str | Path) -> tuple[bool, dict | str]:
        if not self.window_id:
            self.snapshot()
        if not self.window_id:
            return False, "no_window_id"
        env = self._run("screenshot", "--window-id", self.window_id, str(path),
                        "--session", self.session, timeout=30)
        if env.get("ok"):
            d = env.get("data") or {}
            return True, d if isinstance(d, dict) else {}
        code, msg, _ = _env_err(env)
        return False, f"{code}: {msg}"

    def take_screenshot(self, tag: str = "shot") -> str | None:
        self.screenshot_dir.mkdir(parents=True, exist_ok=True)
        path = self.screenshot_dir / f"{tag}-{int(time.time())}.png"
        ok, _meta = self._shot(path)
        return str(path) if ok and path.exists() else None

    def window_bounds(self) -> dict[str, float] | None:
        """窗口矩形（逻辑点）：优先 list-windows，其次 snapshot 里的 webarea bounds。"""
        env = self._run("list-windows", "--app", self.app, timeout=15)
        if env.get("ok"):
            data = env.get("data")
            items = data if isinstance(data, list) else (data or {}).get("windows") if isinstance(data, dict) else None
            if isinstance(items, list):
                pick = next((it for it in items if isinstance(it, dict) and it.get("id") == self.window_id), None)
                if pick is None:
                    pick = next((it for it in items if isinstance(it, dict) and it.get("bounds")), None)
                if pick and isinstance(pick.get("bounds"), dict):
                    b = pick["bounds"]
                    return {"x": float(b.get("x", 0)), "y": float(b.get("y", 0)),
                            "width": float(b.get("width", 0)), "height": float(b.get("height", 0))}
        for n in self.nodes:
            if n.role == "webarea" and n.name == self.app and n.bounds and n.bounds.get("width"):
                return dict(n.bounds)
        return None

    # ---- 节点查询 -----------------------------------------------------------
    @property
    def texts(self) -> list[str]:
        return [n.text for n in self.nodes if n.text]

    def find_node(self, pred: Callable[[AxNode], bool]) -> AxNode | None:
        for n in self.nodes:
            try:
                if pred(n):
                    return n
            except Exception:  # noqa: BLE001
                continue
        return None

    def find_button(self, name: str, exact: bool = True, enabled_only: bool = False) -> AxNode | None:
        want = _norm(name)
        for n in self.nodes:
            if n.role != "button" or not n.ref or (enabled_only and n.disabled):
                continue
            t = _norm(n.text)
            if (t == want) if exact else (want in t):
                return n
        return None

    def joined_text(self) -> str:
        return " ".join(self.texts)


# ---------------------------------------------------------------------------
# 签到通道：主窗口左下角「Buddy加油站」卡片
# ---------------------------------------------------------------------------
class AgentDesktopSigner(_AxClient, DesktopAdapter):
    """agent-desktop 引擎的签到通道（严格 headless，不抢焦点/光标）。"""

    def __init__(self, cfg: dict, runner: Callable[..., Any] | None = None,
                 screenshot_dir: str | Path | None = None) -> None:
        super().__init__(cfg, runner=runner, screenshot_dir=screenshot_dir)

    # ---- 文案读取 -----------------------------------------------------------
    @staticmethod
    def today_iso() -> str:
        return day_key()

    def _needs_login(self) -> bool:
        text = self.joined_text()
        return any(m in text for m in LOGIN_MARKERS)

    def _action_button(self) -> AxNode | None:
        """加油站卡片上的动作按钮（立即领取 / 今日已领取）。"""
        for n in self.nodes:
            if n.role != "button" or not n.ref:
                continue
            t = _norm(n.text)
            if t in ALREADY_LABELS or t in CHECKIN_LABELS:
                return n
        return None

    def _avatar(self) -> AxNode | None:
        combos = [n for n in self.nodes if n.role == "combobox" and n.ref and n.text]
        for n in combos:
            t = _norm(n.text)
            if any(b in t for b in _BLOCK_COMBO):
                continue
            parts = t.split(" ")
            if len(parts) >= 2 and parts[0] == parts[-1]:
                return n
        for n in combos:
            t = _norm(n.text)
            if not any(b in t for b in _BLOCK_COMBO):
                return n
        return None

    def _open_fuel_card(self) -> tuple[bool, AxNode | None, str]:
        """把加油站卡片唤到当前轮播位，返回其动作按钮。

        路径：已在位直接读 → 点卡片标题「Buddy加油站」→ 头像菜单 →「Buddy加油站 …」。
        全部是 AXPress 语义点击，不碰光标/焦点。
        """
        if not self.snapshot():
            return False, None, self._snap_fail()
        btn = self._action_button()
        if btn is not None:
            return True, btn, "visible"
        # 成长中心弹窗（模态）开着时，侧栏卡片不在 AX 树里：先关掉它（只关 agent
        # 自己或残留的弹窗，否则签到永远读不到油卡）
        if self._dialog_present() and self._dismiss_blocking_dialog():
            if not self.snapshot():
                return False, None, self._snap_fail("snapshot failed after closing growth dialog")
            btn = self._action_button()
            if btn is not None:
                return True, btn, "after closing growth dialog"

        # A) 卡片标题按钮
        title = next((n for n in self.nodes
                      if n.role == "button" and n.ref and _norm(n.text) == FUEL_CARD_TITLE), None)
        if title is not None:
            r = self.click_ref(title.ref)
            if r.ok:
                self.sleep(0.8)
                if self.snapshot():
                    btn = self._action_button()
                    if btn is not None:
                        return True, btn, "via card title"

        # B) 头像菜单 →「Buddy加油站 …」
        if self.snapshot():
            item = self._fuel_menu_item()  # 菜单可能已经开着：直接读，再点头像会把它收起
            if item is None:
                av = self._avatar()
                if av is not None:
                    r = self.click_ref(av.ref)
                    if r.ok:
                        self.sleep(0.2)
                        if self.wait_for(lambda s: s._fuel_menu_item() is not None):
                            item = self._fuel_menu_item()
            if item is not None:
                r2 = self.click_ref(item.ref)
                if r2.ok:
                    self.sleep(0.2)
                    if self.wait_for(lambda s: s._action_button() is not None):
                        return True, self._action_button(), "via avatar menu"
        return False, None, "fuel card action button not found"

    def _fuel_menu_item(self) -> AxNode | None:
        return next((n for n in self.nodes
                     if n.role == "button" and n.ref
                     and "Buddy加油站" in _norm(n.text)
                     and _norm(n.text) != FUEL_CARD_TITLE), None)

    def _dialog_present(self) -> bool:
        return self.find_node(lambda n: n.role == "dialog" and "成长计划" in n.text) is not None

    def _dismiss_blocking_dialog(self) -> bool:
        """关掉挡在主界面前的成长中心弹窗（其关闭按钮与「奖品」同父；空壳态退回 Escape）。"""
        if not self.snapshot() or not self._dialog_present():
            return False
        prize = self.find_node(lambda n: n.role == "button" and _norm(n.text) == "奖品")
        btn = None
        if prize is not None:
            btn = next((n for n in self.nodes
                        if n.parent == prize.parent and n.role == "button"
                        and _norm(n.text) == "关闭" and n.ref), None)
        if btn is not None:
            self.click_ref(btn.ref)
            self.sleep(0.7)
            if self.snapshot() and not self._dialog_present():
                return True
        if self.press_escape():
            self.sleep(0.8)
            if self.snapshot() and not self._dialog_present():
                return True
        return False

    def _wait_claim_toast(self, timeout: float) -> bool:
        """点击后等「领取成功」toast；卡片可能已轮播走，读到就返回。"""
        deadline = time.time() + max(1.0, timeout)
        seen = False
        while time.time() < deadline:
            self.sleep(0.7)
            if not self.snapshot():
                continue
            if "领取成功" in self.joined_text():
                seen = True
                break
            btn = self._action_button()
            if btn is not None and _norm(btn.text) in ALREADY_LABELS:
                return True
        return seen

    def _confirmed_result(self, clicked: bool, toast: bool, label: str, how: str) -> ActionResult:
        return ActionResult(
            True, "checkin",
            (f"claimed: fuel card now shows {label}" if clicked
             else f"already checked in today (fuel card shows {label})"),
            {"confirmed": True, "already": not clicked, "source": "agent-desktop",
             "judge": "bool_fallback", "clicked": bool(clicked), "toast": bool(toast),
             "button": label, "how": how, "checked_date": self.today_iso()},
        )

    # ---- 登录兜底 -----------------------------------------------------------
    def _login_result(self) -> ActionResult:
        shot = self.take_screenshot("login-required")
        detail = "登录/验证页检测到（不自动登录、不绕验证码）"
        if shot:
            detail += f"；截图: {shot}"
        if self.login_wait_sec > 0:
            detail += f"；等待人工最多 {int(self.login_wait_sec)}s"
            deadline = time.time() + self.login_wait_sec
            while time.time() < deadline:
                self.sleep(min(3, max(0.5, deadline - time.time())))
                if self.snapshot() and not self._needs_login():
                    return ActionResult(True, "desktop.checkin", "登录后已恢复，可继续签到",
                                        {"login_resolved": True, "screenshot": shot})
        return ActionResult(False, "desktop.checkin", detail, {
            "block": "login_required", "screenshot": shot, "confirmed": False,
            "source": "agent-desktop", "judge": "no_data", "state": "pending",
        })

    # ---- DesktopAdapter 契约 ------------------------------------------------
    def probe(self) -> ActionResult:
        if not self.snapshot():
            code, msg, _ = _env_err(self.last_env)
            detail = f"{code}: {msg}"
            if code in ("PERM_DENIED", "AUTHORIZATION", "POLICY_DENIED"):
                detail += f"；{self.permission_hint()}"
            return ActionResult(False, "desktop.probe", detail,
                                {"backend": "agent-desktop", "error_code": code})
        return ActionResult(True, "desktop.probe", "snapshot ok", {
            "backend": "agent-desktop", "needs_login": self._needs_login(),
            "window": self.window_id, "nodes": len(self.nodes),
        })

    def claim_daily(self, texts: list[str] | None = None) -> ActionResult:
        """兼容旧接口：忽略 texts，走 claim()。"""
        return self.claim()

    def claim(self, wait_sec: float = 25.0, skip_already: bool = False) -> ActionResult:
        """签到一轮（严格 headless）：唤出加油站卡片 → 点「立即领取」→ 重唤复核。"""
        ok, btn, how = self._open_fuel_card()
        if not ok or btn is None:
            if self._needs_login():
                return self._login_result()
            err = self.last_env.get("error") if not self.last_env.get("ok") else None
            if isinstance(err, dict) and err.get("code") in ("PERM_DENIED", "AUTHORIZATION", "POLICY_DENIED"):
                return ActionResult(False, "checkin",
                                    f"agent-desktop 被拒({err.get('code')}): {err.get('message', '')}；"
                                    f"{self.permission_hint()}",
                                    {"confirmed": False, "source": "agent-desktop", "block": "permission",
                                     "error_code": err.get("code"), "state": "pending"})
            return ActionResult(False, "checkin", f"fuel card unavailable: {how}",
                                {"confirmed": False, "source": "agent-desktop",
                                 "judge": "no_data", "state": "pending"})

        attempts = 0
        while True:
            label = _norm(btn.text)
            if label in ALREADY_LABELS:
                # 已签（含 skip_already：AX 的「今日已领取」按钮不可再点，交给
                # 上层日历交叉验证决定是否采信）
                return self._confirmed_result(clicked=False, toast=False, label=label, how=how)
            if label not in CHECKIN_LABELS:
                return ActionResult(False, "checkin", f"unexpected fuel button: {label!r}",
                                    {"confirmed": False, "source": "agent-desktop",
                                     "judge": "no_data", "button": label, "state": "pending"})
            if attempts >= 2:
                return ActionResult(False, "checkin",
                                    f"clicked {attempts} time(s) but fuel card still shows {label!r}",
                                    {"confirmed": False, "source": "agent-desktop",
                                     "judge": "no_data", "clicked": True, "button": label,
                                     "state": "pending"})
            r = self.click_ref(btn.ref)
            attempts += 1
            if not r.ok:
                if not r.retry_safe:
                    # 非 safe 失败（可能已投递）：绝不二次点击，交给下轮按真状态重试
                    return ActionResult(False, "checkin",
                                        f"click {label!r} failed: {r.code} {r.message}".strip(),
                                        {"confirmed": False, "source": "agent-desktop",
                                         "judge": "no_data", "clicked": True, "state": "pending"})
                self.sleep(0.8)
                ok, btn, how = self._open_fuel_card()
                if not ok or btn is None:
                    return ActionResult(False, "checkin", "fuel card vanished after safe-retry click",
                                        {"confirmed": False, "state": "pending"})
                continue

            toast = self._wait_claim_toast(min(8.0, max(3.0, wait_sec)))
            ok2, btn2, how2 = self._open_fuel_card()
            if ok2 and btn2 is not None and _norm(btn2.text) in ALREADY_LABELS:
                return self._confirmed_result(clicked=True, toast=toast,
                                              label=_norm(btn2.text), how=how2)
            if not ok2 or btn2 is None:
                return ActionResult(False, "checkin",
                                    "clicked; fuel card not re-readable after click",
                                    {"confirmed": False, "clicked": True, "toast": toast,
                                     "source": "agent-desktop", "judge": "no_data",
                                     "state": "pending"})
            btn = btn2
            how = how2
            # btn 若仍是「立即领取」→ 循环再点一次（最多 2 次）


def _cg_post_escape(pid: int) -> bool:
    """向指定 pid 投递 Escape（CGEventPostToPid）：不激活窗口、不动光标、不抢焦点。"""
    try:
        import ctypes

        cg = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        cf = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        cg.CGEventCreateKeyboardEvent.restype = ctypes.c_void_p
        cg.CGEventCreateKeyboardEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint16, ctypes.c_bool]
        cg.CGEventPostToPid.restype = None
        cg.CGEventPostToPid.argtypes = [ctypes.c_int32, ctypes.c_void_p]
        cf.CFRelease.argtypes = [ctypes.c_void_p]
        posted = False
        for down in (True, False):
            ev = cg.CGEventCreateKeyboardEvent(None, 53, down)  # 53 = kVK_Escape
            if not ev:
                continue
            cg.CGEventPostToPid(int(pid), ev)
            cf.CFRelease(ev)
            posted = True
        return posted
    except Exception:  # noqa: BLE001
        return False


# ---------------------------------------------------------------------------
# 成长中心通道：在成长计划 dialog 上完成 日历/补签/兑换/抽奖/旅行
# ---------------------------------------------------------------------------
def _ax_auto_close(method: Callable) -> Callable:
    """任务级收尾：最外层方法结束后收内部子页；本次自己开的弹窗才关闭。"""
    @functools.wraps(method)
    def wrapper(self: "AgentDesktopGrowth", *args: Any, **kwargs: Any) -> Any:
        depth = getattr(self, "_depth", 0)
        self._depth = depth + 1
        if depth == 0:
            self._opened_this_run = False
        try:
            return method(self, *args, **kwargs)
        finally:
            self._depth = depth
            if depth == 0:
                self._wrap_up_session()
    return wrapper


class AgentDesktopGrowth(_AxClient):
    """agent-desktop 引擎的成长中心适配器（与 GrowthBrowser 同契约）。"""

    def __init__(self, cfg: dict, state: Any = None,
                 runner: Callable[..., Any] | None = None,
                 screenshot_dir: str | Path | None = None) -> None:
        super().__init__(cfg, runner=runner, screenshot_dir=screenshot_dir)
        g = cfg.get("growth", {}) or {}
        self.cfg = cfg
        self.state = state
        self.scene = str(g.get("scene") or "").strip()
        self.offset_sec = float(g.get("claim_offset_sec", 3))
        self.close_after = bool(g.get("close_page_after_action", True))
        self.ready_wait = float(g.get("dialog_ready_wait_sec", 3.0))
        self.open_attempts = int(g.get("open_attempts", 4))
        self._depth = 0
        self._opened_this_run = False
        self.last_close_ok: bool | None = None

    # ---- 页面开合 -----------------------------------------------------------
    def _dialog_node(self) -> AxNode | None:
        return self.find_node(lambda n: n.role == "dialog" and "成长计划" in n.text)

    def _dialog_open(self) -> bool:
        return self._dialog_node() is not None

    def _dialog_ready(self) -> bool:
        for n in self.nodes:
            if n.text == "兑换奖励":
                return True
            if n.role == "heading" and "活跃地图" in n.text:
                return True
        return False

    def _wait_dialog_ready(self, timeout: float = 5.0) -> bool:
        deadline = time.time() + timeout
        while True:
            if not self.snapshot():
                if time.time() >= deadline:
                    return False
                self.sleep(0.5)
                continue
            if self._dialog_open() and self._dialog_ready():
                return True
            if time.time() >= deadline:
                return False
            self.sleep(0.6)

    def _try_go_button(self) -> bool:
        """点卡片上的「立即前往」，等 dialog 就绪。"""
        if not self.snapshot():
            return False
        btn = self.find_button("立即前往")
        if btn is None:
            return False
        r = self.click_ref(btn.ref)
        if not r.ok:
            return False
        self.sleep(1.0)
        return self._wait_dialog_ready(self.ready_wait)

    def _dismiss_stuck_dialog(self) -> bool:
        """dialog 开着但内容树缺失（AX 空壳）时尝试关掉，便于重开自愈。"""
        if not self.snapshot():
            return False
        btn = self._dialog_close_button()
        if btn is not None:
            self.click_ref(btn.ref)
            self.sleep(0.7)
            if self.snapshot() and not self._dialog_open():
                return True
        if self.press_escape():
            self.sleep(0.8)
            if self.snapshot() and not self._dialog_open():
                return True
        return False

    def _growth_menu_item(self) -> AxNode | None:
        return next((n for n in self.nodes
                     if n.role == "button" and n.ref
                     and _norm(n.text).startswith("成长计划")
                     and len(_norm(n.text)) > 4), None)

    def _open_once(self) -> tuple[str, str]:
        """走一次入口（立即前往 → 成长计划标题 → 头像菜单）。

        返回 (status, entry)：status ∈ ready / shell / no_entry。
        shell = 弹窗开了但内容 AX 子树没挂上（空壳）。
        """
        # A) 当前卡片就是成长计划：直接点「立即前往」
        if self._try_go_button():
            return "ready", "立即前往"
        if self._dialog_open():
            return "shell", "立即前往"

        # B) 轮播标题按钮「成长计划」
        if self.snapshot():
            title = self.find_button("成长计划")
            if title is not None:
                r = self.click_ref(title.ref)
                if r.ok:
                    self.sleep(0.2)
                    if self.wait_for(lambda s: s.find_button("立即前往") is not None):
                        if self._try_go_button():
                            return "ready", "成长计划"
                    if self._dialog_open():
                        return "shell", "成长计划"

        # C) 头像菜单 →「成长计划 连登抽取 Buddy 周边」
        if not self._dialog_open() and self.snapshot():
            item = self._growth_menu_item()  # 菜单可能已经开着
            if item is None:
                av = self._avatar()
                if av is not None:
                    r = self.click_ref(av.ref)
                    if r.ok:
                        self.sleep(0.2)
                        if self.wait_for(lambda s: s._growth_menu_item() is not None):
                            item = self._growth_menu_item()
            if item is not None:
                r2 = self.click_ref(item.ref)
                if r2.ok:
                    self.sleep(0.3)
                    if self.wait_for(lambda s: s.find_button("立即前往") is not None):
                        if self._try_go_button():
                            return "ready", "growth-menu"
                    if self._dialog_open() and self._wait_dialog_ready(self.ready_wait):
                        return "ready", "growth-menu"
                    if self._dialog_open():
                        return "shell", "growth-menu"
        return "no_entry", ""

    def _open_page(self) -> ActionResult:
        """打开成长中心 dialog：立即前往 → 成长计划标题 → 头像菜单，失败有界重试。

        实测 5.14.1 的成长中心 iframe（独立 renderer 进程）挂进 AX 树不可靠：
        同样点「立即前往」，有时首次就完整（45 refs），有时永远只有空壳
        （11 refs：dialog/group/group，等 15s+ 也不恢复）；关掉重开有约一半
        概率恢复。所以「打开→等就绪→空壳就关掉重来」做成有界重试。
        """
        attempts = max(1, int(getattr(self, "open_attempts", 4)))
        opened_any = False
        fails: list[str] = []
        for attempt in range(attempts):
            if not self.snapshot():
                return ActionResult(False, "growth_open", self._snap_fail())
            if self._dialog_open():
                if self._wait_dialog_ready(self.ready_wait):
                    detail = ("page already open" if attempt == 0 and not opened_any
                              else f"dialog ready after retry (attempt {attempt + 1})")
                    return ActionResult(True, "growth_open", detail,
                                        {"opened": opened_any, "ready": True,
                                         "attempts": attempt + 1})
                if not self._dismiss_stuck_dialog():
                    return ActionResult(False, "growth_open",
                                        "growth dialog open but content not exposed (empty AX shell)")
                fails.append("closed stuck dialog (empty AX shell)")
                continue
            status, entry = self._open_once()
            if status == "ready":
                return ActionResult(True, "growth_open", f"opened via {entry}",
                                    {"opened": True, "entry": entry, "ready": True,
                                     "attempts": attempt + 1})
            if status == "shell":
                opened_any = True
                fails.append(f"opened via {entry} but content not exposed (empty AX shell)")
                if not self._dismiss_stuck_dialog():
                    return ActionResult(False, "growth_open",
                                        "growth dialog open but content not exposed (empty AX shell)")
                continue
            fails.append("no growth entry found")
            break
        if opened_any:
            detail = f"growth dialog opened but content not exposed (empty AX shell) after {attempts} attempt(s)"
        elif any("empty AX shell" in f for f in fails):
            detail = "growth dialog open but content not exposed (empty AX shell)"
        else:
            detail = "opened entry but growth dialog never appeared"
        return ActionResult(False, "growth_open", detail)

    def ensure_page(self) -> ActionResult:
        if not self.snapshot():
            return ActionResult(False, "growth_open", self._snap_fail())
        if self._dialog_open() and self._dialog_ready():
            return ActionResult(True, "growth_open", "page already open",
                                {"opened": False, "ready": True})
        res = self._open_page()
        if res.ok and (res.data or {}).get("opened"):
            self._opened_this_run = True
        return res

    # ---- 关闭 ---------------------------------------------------------------
    def _dialog_close_button(self) -> AxNode | None:
        prize = self.find_node(lambda n: n.role == "button" and _norm(n.text) == "奖品")
        if prize is not None:
            for n in self.nodes:
                if n.parent == prize.parent and n.role == "button" and _norm(n.text) == "关闭" and n.ref:
                    return n
        dlg = self._dialog_node()
        if dlg is not None:
            cands = [n for n in self.nodes
                     if n.role == "button" and n.ref and _norm(n.text) == "关闭" and n.idx > dlg.idx]
            if cands:
                return cands[-1]
        return None

    def _subpage_open(self) -> bool:
        for n in self.nodes:
            t = n.text
            if t in ("选择奖励", "福利抽奖"):
                return True
            if n.role == "button" and "START" in t:
                return True
        return False

    def _close_subpage(self) -> bool:
        """退回成长中心主面板（只点「返回」，绝不点整窗关闭）。"""
        closed_any = False
        for _ in range(2):
            back = next((n for n in self.nodes
                         if n.role == "button" and n.ref and _norm(n.text) in ("返回", "Back")), None)
            if back is None:
                break
            r = self.click_ref(back.ref)
            if not r.ok:
                break
            closed_any = True
            self.sleep(0.8)
            if not self.snapshot():
                break
            if not self._subpage_open():
                break
        return closed_any

    def close_page(self, attempts: int = 2) -> bool:
        """关闭成长中心整个 dialog（外部打开时调用）。"""
        for _ in range(attempts):
            if not self.snapshot():
                continue
            if not self._dialog_open():
                self.last_close_ok = True
                return True
            if self._subpage_open():
                self._close_subpage()
                if not self.snapshot():
                    continue
            if not self._dialog_open():
                self.last_close_ok = True
                return True
            btn = self._dialog_close_button()
            if btn is not None:
                self.click_ref(btn.ref)
                self.sleep(0.7)
        # 空壳态没有可点的关闭按钮（AX 树里只有 dialog 节点）：退回 Escape
        if self.snapshot() and self._dialog_open():
            if self.press_escape():
                self.sleep(0.8)
        closed = bool(self.snapshot() and not self._dialog_open())
        self.last_close_ok = closed
        return closed

    def _wrap_up_session(self) -> None:
        try:
            if self.snapshot() and self._dialog_open() and self._subpage_open():
                self._close_subpage()
        except Exception:  # noqa: BLE001
            pass
        if not getattr(self, "_opened_this_run", False):
            self.last_close_ok = False
            return
        if not self.close_after:
            return
        self.close_page()

    @contextlib.contextmanager
    def session(self):
        """多个任务合并到同一次打开里（补签/兑换/抽奖/派遣共用一页）。"""
        self._depth = getattr(self, "_depth", 0) + 1
        if self._depth == 1:
            self._opened_this_run = False
        try:
            yield self
        finally:
            self._depth -= 1
            if self._depth == 0:
                self._wrap_up_session()

    # ---- 展示刷新 -----------------------------------------------------------
    def refresh_display(self, force: bool = False) -> bool:
        """签到成功后让成长中心展示与新数据一致（等价 CDP 版的 reload）。

        AX 版的 dialog 关掉即卸载、重开即重新拉数据：
        - 已打开：关掉重开（用户自己的弹窗保持打开状态不变）；
        - 未打开：force=True 才打开一次取新鲜数据；不在 session 里就顺手关掉。
        """
        if not self.snapshot():
            return False
        if self._dialog_open():
            was_mine = self._opened_this_run
            self.close_page()
            res = self._open_page()
            if res.ok:
                self._opened_this_run = was_mine
                # 自己为了刷新而开的弹窗用完就收，不留给用户；用户自己的弹窗保持打开
                if was_mine and getattr(self, "_depth", 0) == 0:
                    self._wrap_up_session()
            return res.ok
        if not force:
            return False
        res = self._open_page()
        if not res.ok:
            return False
        self._opened_this_run = True
        if getattr(self, "_depth", 0) == 0:
            self._wrap_up_session()
        return True

    # ---- 页面状态读取 -------------------------------------------------------
    def read_state(self) -> dict:
        btns = [n for n in self.nodes if n.role == "button" and n.text]
        body = _norm(" ".join(self.texts))[:2000]
        cd = next((b for b in btns if "旅行倒计时" in b.text and COUNTDOWN_RE.search(b.text)), None)
        if cd is None:
            cd = next((b for b in btns if COUNTDOWN_RE.search(b.text)), None)
        if cd is not None:
            state = "traveling"
        elif any("领取" in b.text and "积分" in b.text and "已领取" not in b.text for b in btns):
            state = "gift_dialog"
        elif any(b.text == "领取礼物" for b in btns):
            state = "claimable"
        elif any("确定派出" in b.text for b in btns):
            state = "scene_dialog"
        elif any("派猫猫旅行" in b.text for b in btns):
            state = "idle"
        else:
            state = "unknown"
        remaining = None
        if cd is not None:
            m = COUNTDOWN_RE.search(cd.text)
            if m:
                remaining = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3))
        return {
            "state": state,
            "remaining_sec": remaining,
            "raw": body,
            "buttons": [{"t": b.text, "dis": b.disabled, "aria": ""} for b in btns],
        }

    def _avatar(self) -> AxNode | None:
        combos = [n for n in self.nodes if n.role == "combobox" and n.ref and n.text]
        for n in combos:
            t = _norm(n.text)
            if any(b in t for b in _BLOCK_COMBO):
                continue
            parts = t.split(" ")
            if len(parts) >= 2 and parts[0] == parts[-1]:
                return n
        for n in combos:
            t = _norm(n.text)
            if not any(b in t for b in _BLOCK_COMBO):
                return n
        return None

    def _exhausted_marker(self) -> str | None:
        for n in self.nodes:
            if n.role not in ("button", "statictext"):
                continue
            t = n.text
            if not t or len(t) > 40:
                continue
            for m in DISPATCH_EXHAUSTED_MARKERS:
                if m in t:
                    return m
        return None

    # ---- 日历解析 -----------------------------------------------------------
    def _today_node(self) -> AxNode | None:
        return self.find_node(lambda n: n.text == "今日" and n.role in ("statictext", "button"))

    def _calendar_cells_nodes(self) -> list[AxNode]:
        today = self._today_node()
        if today is None:
            return []
        p = today.parent
        return [n for n in self.nodes
                if n.parent == p and n.role in ("statictext", "button")
                and (n.text == "今日" or re.fullmatch(r"\d{1,2}", n.text or ""))]

    @staticmethod
    def _cell_dict(n: AxNode, year: int, month: int, day: int, today_num: int) -> dict:
        is_btn = n.role == "button"
        future = day > today_num
        return {
            "date": f"{year:04d}-{month:02d}-{day:02d}",
            "day": day,
            "text": n.text,
            "today": False,
            "future": future,
            "checked": False if (future or is_btn) else True,
            "clickable": bool(is_btn and not future),
            "disabled": n.disabled if is_btn else False,
            "ref": n.ref,
            "bounds": n.bounds,
        }

    def _parse_calendar(self) -> dict:
        nodes = self.nodes
        mh = next((n for n in nodes if n.role in ("heading", "statictext")
                   and _MONTH_HEADING_RE.match(n.text or "")), None)
        if mh is None:
            return {"ok": False, "reason": "no_month_heading"}
        month_num = int(_MONTH_HEADING_RE.match(mh.text).group(1))
        today_date = day_key()
        cur_year = int(today_date[:4])
        cur_month = int(today_date[5:7])
        today_num = int(today_date.rsplit("-", 1)[-1])
        if month_num != cur_month:
            return {"ok": False, "reason": f"month_mismatch:{month_num}!={cur_month}"}

        today_node = self._today_node()
        if today_node is None:
            return {"ok": False, "reason": "no_today_cell"}
        kids = [n for n in nodes
                if n.parent == today_node.parent and n.role in ("statictext", "button")
                and (n.text == "今日" or re.fullmatch(r"\d{1,2}", n.text or ""))]
        try:
            ci = next(i for i, n in enumerate(kids) if n.text == "今日")
        except StopIteration:
            return {"ok": False, "reason": "today_not_in_grid"}

        days_in_month = _calendar.monthrange(cur_year, month_num)[1]
        by_day: dict[int, dict] = {}
        switched = True
        expected = today_num - 1
        for n in reversed(kids[:ci]):
            if expected < 1:
                break  # 上月溢出格
            if re.fullmatch(r"\d{1,2}", n.text or "") and int(n.text) == expected:
                by_day[expected] = self._cell_dict(n, cur_year, month_num, expected, today_num)
                expected -= 1
            else:
                switched = False
                break
        expected = today_num + 1
        for n in kids[ci + 1:]:
            if expected > days_in_month:
                break  # 下月溢出格
            if re.fullmatch(r"\d{1,2}", n.text or "") and int(n.text) == expected:
                by_day[expected] = self._cell_dict(n, cur_year, month_num, expected, today_num)
                expected += 1
            else:
                switched = False
                break

        today_cell = {
            "date": today_date, "day": today_num, "text": "今日", "today": True,
            "future": False, "checked": None, "clickable": False, "disabled": False,
            "ref": today_node.ref, "bounds": today_node.bounds,
        }
        cells = [by_day[d] for d in sorted(by_day) if d != today_num]
        cells.append(today_cell)
        cells.sort(key=lambda c: c["day"])

        missing = [d for d in range(1, days_in_month + 1) if d not in by_day and d != today_num]
        render_ok = bool(switched and not missing)
        reason = ""
        if not switched:
            reason = "day_sequence_mismatch"
        elif missing and not reason:
            reason = f"missing_days={missing[:5]}"

        joined = " ".join(self.texts)
        streak = None
        m = re.search(r"当前连续登录\s*(\d+)\s*天", joined)
        if not m:
            m = re.search(r"本月已连登\s*(\d+)\s*天", joined)
        if m:
            streak = int(m.group(1))
        card_text = next((t for t in self.texts if "补登卡" in t and "本月已兑" in t), "")
        balance = None
        mb = re.search(r"补登卡\s*[×xX]\s*(\d+)", card_text or " ".join(self.texts))
        if mb:
            balance = int(mb.group(1))

        return {
            "ok": True, "cells": cells, "today_cell": today_cell,
            "month": f"{cur_year:04d}-{cur_month:02d}", "today": today_date,
            "day_of_month": today_num, "streak_days": streak,
            "card_text": card_text, "card_balance": balance,
            "render_ok": render_ok, "render_reason": reason,
        }

    def _cell_visible(self, node: AxNode, dlg: AxNode | None) -> bool:
        b = node.bounds
        if not b or dlg is None or not dlg.bounds:
            return False
        db = dlg.bounds
        return (b.get("height", 0) >= 6
                and b.get("y", 0) >= db.get("y", 0)
                and b.get("y", 0) + b.get("height", 0) <= db.get("y", 0) + db.get("height", 0))

    def _scroll_calendar_into_view(self) -> bool:
        """把日历滚进视口：优先滚到 disabled 可补登格；否则先下后上锚定兑换奖励。"""
        if not self.snapshot():
            return False
        cal = self._calendar_cells_nodes()
        dis = next((n for n in cal if n.role == "button" and n.ref), None)
        if dis is not None and self.scroll_to(dis.ref):
            self.sleep(0.5)
            return True
        # 没有可补登按钮：先滚到日历下方的「查看活动规则」，再滚回「兑换奖励」
        rule = self.find_button("查看活动规则")
        if rule is not None and self.scroll_to(rule.ref):
            self.sleep(0.5)
            if self.snapshot():
                ex = self.find_button("兑换奖励")
                if ex is not None and self.scroll_to(ex.ref):
                    self.sleep(0.5)
                    return True
        return False

    def _pixel_today_checked(self) -> tuple[bool | None, str]:
        """截图像素判今日格底色：亮青绿=已签，白/浅灰=未签。"""
        if not self.snapshot(include_bounds=True):
            return None, "snapshot_failed"
        t = self._today_node()
        dlg = self._dialog_node()
        if t is None or dlg is None:
            return None, "no_today_or_dialog"
        if not self._cell_visible(t, dlg):
            scrolled = self._scroll_calendar_into_view()
            if not self.snapshot(include_bounds=True):
                return None, "snapshot_failed"
            t = self._today_node()
            dlg = self._dialog_node()
            if t is None or dlg is None or not self._cell_visible(t, dlg):
                return None, f"today_not_visible(scrolled={scrolled})"
        b = t.bounds or {}
        fd, tmp = tempfile.mkstemp(prefix="wb-ax-shot-", suffix=".png")
        Path(tmp).unlink(missing_ok=True)
        try:
            ok, meta = self._shot(tmp)
            if not ok or not isinstance(meta, dict):
                return None, f"screenshot_failed:{meta}"
            win = self.window_bounds()
            if not win:
                return None, "no_window_bounds"
            if not (isinstance(b, dict) and b.get("width") and b.get("height")):
                return None, "no_geometry"
            scale = float(meta.get("scale_factor") or 1.0) or 1.0
            shot_w = float(meta.get("width") or 0)
            # 像素原点 = 窗口内容左上角在截图里的位置（alpha=255 包围盒）。
            # 阴影边距上下/左右不对称（实测左56右56、上38下74），不能对称推算。
            obox = png_opaque_bbox(tmp)
            if obox is not None:
                off_x, off_y = float(obox[0]), float(obox[1])
            else:
                ww = float(win.get("width") or 0)
                if not ww:
                    return None, "no_geometry"
                off_x = off_y = (shot_w / scale - ww) / 2.0

            def to_px(xl: float, yl: float) -> tuple[int, int]:
                return (int(round(off_x + (xl - float(win["x"])) * scale)),
                        int(round(off_y + (yl - float(win["y"])) * scale)))

            x, y, w, h = b["x"], b["y"], b["width"], b["height"]
            cx, cy = x + w / 2.0, y + h / 2.0
            # 「今日」文字只是格内小标签（~25x18），底是 106x31 的圆角胶囊；
            # 取文字左右两侧远离字形的固定偏移（避开「今/日」字形与中间空隙）。
            logical_pts = [
                (cx - 42, cy - 6), (cx - 42, cy), (cx - 42, cy + 6),
                (cx + 42, cy - 6), (cx + 42, cy), (cx + 42, cy + 6),
                (cx - 34, cy), (cx + 34, cy),
            ]
            pts = [to_px(px_, py_) for px_, py_ in logical_pts]
            colors = sample_png_points(tmp, pts)
            votes = sum(1 for c in colors if c is not None and _is_teal(c))
            if votes >= 5:
                return True, f"teal {votes}/{len(pts)}"
            if votes == 0:
                return False, f"not_teal {colors}"
            return None, f"ambiguous {votes}/{len(pts)} {colors}"
        except Exception as exc:  # noqa: BLE001
            return None, f"pixel_error:{exc}"
        finally:
            Path(tmp).unlink(missing_ok=True)

    def calendar_scan(self, pixel: bool = True) -> dict:
        """读本月日历：已打卡/未打卡/可补/今日；今日已签用截图像素判定。"""
        base: dict[str, Any] = {
            "ok": False, "cells": [], "items": [], "past_unchecked": [],
            "clickable": [], "card_balance": None, "card_text": "",
            "streak_days": None, "today_checked": None, "render_ok": False,
            "render_reason": "", "checked_days": [], "month": "", "today": "",
            "day_of_month": 0,
        }
        if not self.snapshot():
            return {**base, "detail": "snapshot failed", "render_reason": "snapshot_failed"}
        if not (self._dialog_open() and self._dialog_ready()):
            res = self.ensure_page()
            if not res.ok:
                return {**base, "detail": res.detail, "render_reason": "page_not_open"}
            if not self.snapshot():
                return {**base, "detail": "snapshot failed", "render_reason": "snapshot_failed"}
        info = self._parse_calendar()
        if not info.get("ok"):
            return {**base, "detail": info.get("reason"), "render_reason": info.get("reason") or "parse_failed"}

        cells = info["cells"]
        today_cell = info["today_cell"]
        today_checked: bool | None = None
        pixel_note = ""
        if pixel and info.get("render_ok"):
            chk, pixel_note = self._pixel_today_checked()
            if chk is not None:
                today_checked = chk
                today_cell["checked"] = chk
        cell_list = list(cells)
        if today_checked is None and not pixel:
            pixel_note = "pixel_skipped"
        past_unchecked = [c for c in cell_list
                          if c.get("clickable") and not c.get("future")
                          and str(c.get("date")) < info["today"]]
        clickable = list(past_unchecked)
        checked_days = [c.get("date") for c in cell_list if c.get("checked") is True]
        items = [{"date": c.get("date"), "balance": info["card_balance"],
                  "label": c.get("text")} for c in clickable]
        return {
            "ok": True,
            "cells": cell_list,
            "items": items,
            "past_unchecked": past_unchecked,
            "clickable": clickable,
            "today_checked": today_checked,
            "today_cell": today_cell,
            "today_pixel": pixel_note,
            "checked_days": checked_days,
            "card_balance": info["card_balance"],
            "card_text": info["card_text"],
            "streak_days": info["streak_days"],
            "month": info["month"], "today": info["today"],
            "day_of_month": info["day_of_month"],
            "render_ok": info["render_ok"], "render_reason": info.get("render_reason") or "",
        }

    def makeup_scan(self) -> dict:
        scan = self.calendar_scan()
        if not scan.get("ok"):
            return {"ok": False, "detail": scan.get("detail"), "items": [],
                    "card_balance": None}
        return {
            "ok": True, "items": scan["items"],
            "card_balance": scan["card_balance"],
            "card_text": scan["card_text"], "streak_days": scan["streak_days"],
            "today_checked": scan["today_checked"], "render_ok": scan["render_ok"],
            "render_reason": scan.get("render_reason"),
            "day_of_month": scan.get("day_of_month"),
            "checked_days": scan.get("checked_days") or [],
            "past_unchecked": scan.get("past_unchecked") or [],
        }

    def _makeup_one(self, date: str) -> tuple[bool, str]:
        day = str(int(str(date).rsplit("-", 1)[-1]))
        if not self.snapshot():
            return False, f"{date}: snapshot failed"
        cell = next((n for n in self._calendar_cells_nodes()
                     if n.role == "button" and _norm(n.text) == day), None)
        if cell is None:
            return False, f"{date}: makeup cell not found"
        if cell.disabled:
            return False, f"{date}: makeup cell disabled (补登卡不足?)"
        r = self.click_ref(cell.ref)
        if not r.ok:
            return False, f"{date}: click cell failed ({r.code}: {r.message})"
        self.sleep(0.8)
        if not self.snapshot():
            return False, f"{date}: snapshot failed after cell click"
        use = next((n for n in self.nodes
                    if n.role == "button" and n.ref
                    and any(k in n.text for k in ("使用", "补登"))
                    and "未打卡" not in n.text), None)
        if use is None:
            return False, f"{date}: makeup tip not shown"
        r2 = self.click_ref(use.ref)
        if not r2.ok:
            return False, f"{date}: click {use.text!r} failed ({r2.code})"
        self.sleep(1.8)
        if not self.snapshot():
            return False, f"{date}: snapshot failed after use click"
        still = next((n for n in self._calendar_cells_nodes()
                      if n.role == "button" and _norm(n.text) == day), None)
        if still is not None:
            return False, f"{date}: still broken after 使用"
        return True, f"{date} 补签成功"

    @_ax_auto_close
    def makeup(self, max_cards: int | None = None) -> ActionResult:
        """把当天能补的漏签都补掉（状态口径同 CDP 版：done/impossible/pending）。"""
        opened = self.ensure_page()
        if not opened.ok:
            return ActionResult(False, "makeup", opened.detail, {"state": "pending"})
        self._close_subpage()
        scan = self.calendar_scan()
        if not scan.get("ok"):
            return ActionResult(False, "makeup",
                                f"scan failed: {scan.get('detail') or scan.get('render_reason')}",
                                {"state": "pending"})
        items = scan.get("items") or []
        balance = scan.get("card_balance")
        today_checked = scan.get("today_checked")
        streak = scan.get("streak_days")
        past_days = int(scan.get("day_of_month") or 0)
        checked_n = len(scan.get("checked_days") or [])
        gap = max(0, past_days - checked_n) if past_days else 0
        cross = {"past_days": past_days, "checked": checked_n, "gap": gap,
                 "streak": streak, "today_checked": today_checked,
                 "render_ok": scan.get("render_ok")}
        if scan.get("render_ok") is False:
            return ActionResult(False, "makeup",
                                f"calendar not fully rendered ({scan.get('render_reason')}); retry",
                                {"state": "pending", "cross_check": cross})
        if today_checked is False:
            return ActionResult(False, "makeup",
                                "today not checked in yet (calendar cell not solid); wait for checkin",
                                {"state": "pending", "cross_check": cross})
        if today_checked is None:
            return ActionResult(False, "makeup",
                                f"today check state unknown ({scan.get('today_pixel')}); retry",
                                {"state": "pending", "cross_check": cross})
        if streak and past_days and checked_n < min(int(streak), past_days):
            return ActionResult(False, "makeup",
                                f"inconsistent calendar: {checked_n}/{past_days} checked but streak={streak}d",
                                {"state": "pending", "cross_check": cross})
        if not items:
            if gap <= 0:
                return ActionResult(True, "makeup", "no missed day",
                                    {"state": "done", "broken": [], "gap": 0,
                                     "card_balance": balance, "cross_check": cross})
            return ActionResult(True, "makeup",
                                f"{gap} day(s) missing this month but none is make-up-able",
                                {"state": "impossible", "broken": [], "gap": gap,
                                 "card_balance": balance, "cross_check": cross})
        if balance == 0:
            return ActionResult(True, "makeup",
                                f"no makeup card left (missed={','.join(str(i.get('date')) for i in items)})",
                                {"state": "impossible",
                                 "broken": [i.get("date") for i in items],
                                 "card_balance": balance, "gap": gap, "cross_check": cross})
        limit = len(items) if max_cards is None else min(len(items), int(max_cards))
        if balance is not None:
            limit = min(limit, int(balance))
        done_days: list[str] = []
        errors: list[str] = []
        for item in items[:limit]:
            date = str(item.get("date") or item.get("label") or "")
            if not date:
                continue
            ok, detail = self._makeup_one(date)
            if ok:
                done_days.append(date)
            else:
                errors.append(detail)

        after = self.calendar_scan()
        left = after.get("items") or []
        balance_after = after.get("card_balance")
        checked_after = len(after.get("checked_days") or [])
        gap_after = max(0, past_days - checked_after) if past_days else 0
        data: dict[str, Any] = {
            "made_up": done_days, "errors": errors,
            "broken_left": [i.get("date") for i in left],
            "card_balance": balance_after, "gap": gap_after,
            "cross_check": {**cross, "checked_after": checked_after},
        }
        if not left:
            if gap_after <= 0:
                data["state"] = "done"
                return ActionResult(True, "makeup",
                                    f"made up {len(done_days)} day(s): {','.join(done_days) or '-'}", data)
            data["state"] = "impossible"
            return ActionResult(True, "makeup",
                                f"made up {len(done_days)}; {gap_after} day(s) still missing but not make-up-able", data)
        if balance_after == 0:
            data["state"] = "impossible"
            return ActionResult(True, "makeup",
                                f"made up {len(done_days)}; no card left for "
                                f"{','.join(str(i.get('date')) for i in left)}", data)
        data["state"] = "pending"
        return ActionResult(False, "makeup",
                            f"made up {len(done_days)}; still broken "
                            f"{','.join(str(i.get('date')) for i in left)}; errors={'; '.join(errors)[:200]}", data)

    # ---- 礼物 / 旅行 --------------------------------------------------------
    def _gift_btn(self) -> AxNode | None:
        return next((n for n in self.nodes
                     if n.role == "button" and n.ref and "领取" in n.text
                     and "积分" in n.text and "已领取" not in n.text), None)

    @_ax_auto_close
    def claim_gift(self) -> ActionResult:
        opened = self.ensure_page()
        if not opened.ok:
            return ActionResult(False, "gift", opened.detail)
        if self._subpage_open():
            self._close_subpage()
        if not self.snapshot():
            return ActionResult(False, "gift", "snapshot failed")
        st = self.read_state()
        state = st["state"]
        if state == "gift_dialog":
            btn = self._gift_btn()
            if btn is None:
                return ActionResult(False, "gift", "gift dialog button not found")
            r = self.click_ref(btn.ref)
            if not r.ok:
                return ActionResult(False, "gift", f"click {btn.text!r} failed: {r.code}")
            self.sleep(1.2)
            self.snapshot()
            after = self.read_state()
            confirmed = "已领取" in after["raw"] or after["state"] in ("idle", "traveling")
            return ActionResult(confirmed, "gift", f"claimed {btn.text}",
                                {"confirmed": confirmed, "label": btn.text})
        if state != "claimable":
            return ActionResult(True, "gift", f"nothing claimable (state={state})", {"state": state})
        btn = self.find_button("领取礼物", enabled_only=True)
        if btn is None:
            return ActionResult(False, "gift", "领取礼物 button not found")
        r = self.click_ref(btn.ref)
        if not r.ok:
            return ActionResult(False, "gift", f"click 领取礼物 failed: {r.code}")
        self.sleep(1.0)
        if not self.snapshot():
            return ActionResult(False, "gift", "snapshot failed after 领取礼物")
        btn2 = self._gift_btn()
        if btn2 is None:
            return ActionResult(False, "gift", "gift dialog: 领取N积分 button not found")
        r2 = self.click_ref(btn2.ref)
        if not r2.ok:
            return ActionResult(False, "gift", f"click {btn2.text!r} failed: {r2.code}")
        self.sleep(1.2)
        self.snapshot()
        after = self.read_state()
        confirmed = "已领取" in after["raw"] or after["state"] in ("idle", "traveling")
        return ActionResult(confirmed, "gift", f"claimed {btn2.text}",
                            {"confirmed": confirmed, "label": btn2.text})

    @_ax_auto_close
    def dispatch(self) -> ActionResult:
        opened = self.ensure_page()
        if not opened.ok:
            return ActionResult(False, "travel_dispatch", opened.detail)
        if self._subpage_open():
            self._close_subpage()
        if not self.snapshot():
            return ActionResult(False, "travel_dispatch", "snapshot failed")
        st = self.read_state()
        state = st["state"]
        hit = self._exhausted_marker()
        if hit:
            return ActionResult(False, "travel_dispatch",
                                f"dispatch exhausted today (page shows {hit})",
                                {"dispatch_blocked": "exhausted", "evidence": hit})
        dispatched_now = False
        if state == "idle":
            btn = next((n for n in self.nodes
                        if n.role == "button" and n.ref and "派猫猫旅行" in n.text), None)
            if btn is None:
                return ActionResult(False, "travel_dispatch", "派猫猫旅行 button not found")
            r = self.click_ref(btn.ref)
            if not r.ok:
                self.snapshot()
                hit = self._exhausted_marker()
                return ActionResult(False, "travel_dispatch",
                                    f"click 派猫猫旅行 failed: {r.code}",
                                    {"dispatch_blocked": "exhausted" if hit else None})
            self.sleep(1.5)
            dispatched_now = True
            if not self.snapshot():
                return ActionResult(False, "travel_dispatch", "snapshot failed after 派猫猫旅行")
            st = self.read_state()
            state = st["state"]
        if state == "scene_dialog":
            if self.scene:
                sc = next((n for n in self.nodes
                           if n.role == "button" and n.ref
                           and "切换到" in n.text and self.scene in n.text), None)
                if sc is not None:
                    self.click_ref(sc.ref)
                    self.sleep(0.8)
                    if not self.snapshot():
                        return ActionResult(False, "travel_dispatch", "snapshot failed after scene switch")
            btn = next((n for n in self.nodes
                        if n.role == "button" and n.ref and "确定派出" in n.text), None)
            if btn is None:
                return ActionResult(False, "travel_dispatch", "确定派出 button not found")
            r = self.click_ref(btn.ref)
            if not r.ok:
                return ActionResult(False, "travel_dispatch", f"click 确定派出 failed: {r.code}")
            self.sleep(1.2)
        info = st
        for _ in range(4):
            if not self.snapshot():
                break
            info = self.read_state()
            if info["state"] == "traveling" and info["remaining_sec"] is not None:
                break
            self.sleep(1.2)
        if info["state"] != "traveling" or info["remaining_sec"] is None:
            hit = self._exhausted_marker()
            return ActionResult(False, "travel_dispatch",
                                f"dispatch not confirmed (state={info['state']})",
                                {"state": info["state"],
                                 "dispatch_blocked": "exhausted" if hit else None})
        due = time.time() + float(info["remaining_sec"]) + self.offset_sec
        return ActionResult(
            True, "travel_dispatch",
            (f"dispatched; real duration {info['remaining_sec']}s" if dispatched_now
             else f"already traveling; real duration {info['remaining_sec']}s"),
            {"remaining_sec": info["remaining_sec"], "due_at": due,
             "scene": self.scene or "default", "dispatched": dispatched_now})

    @_ax_auto_close
    def tick(self, force: bool = False) -> ActionResult:
        """一轮：旅行中→记录真实到期；可领→领奖并再派遣；空闲→派遣。"""
        opened = self.ensure_page()
        if not opened.ok:
            return ActionResult(False, "travel", opened.detail)
        if self._subpage_open():
            self._close_subpage()
        if not self.snapshot():
            return ActionResult(False, "travel", "snapshot failed")
        info = self.read_state()
        state = info["state"]
        if state == "traveling" and not force:
            if info["remaining_sec"] is None:
                return ActionResult(False, "travel", "countdown unreadable", info)
            due = time.time() + float(info["remaining_sec"]) + self.offset_sec
            return ActionResult(True, "travel",
                                f"traveling; due from real countdown ({info['remaining_sec']}s)",
                                {"state": state, "due_at": due,
                                 "remaining_sec": info["remaining_sec"]})
        claimed = self.claim_gift()
        dispatched = self.dispatch()
        data: dict[str, Any] = {
            "state": state, "due_at": dispatched.data.get("due_at"),
            "claim": claimed.as_dict(), "dispatch": dispatched.as_dict(),
        }
        if dispatched.data.get("dispatch_blocked"):
            data["dispatch_blocked"] = dispatched.data["dispatch_blocked"]
        ok = dispatched.ok and (claimed.ok or claimed.data.get("state") == "traveling")
        return ActionResult(ok, "travel", f"claim={claimed.detail}; dispatch={dispatched.detail}", data)

    # ---- 抽奖 ---------------------------------------------------------------
    def lottery_tickets(self, st: dict | None = None) -> tuple[int, str]:
        for n in self.nodes:
            if n.role != "button":
                continue
            t = _norm(n.text)
            m = re.search(r"抽奖\s*\((\d+)\)", t)
            if m:
                return int(m.group(1)), t
        return 0, ""

    def _lottery_remaining(self) -> int | None:
        """抽奖子页「当前剩余 N 次」里的 N。"""
        for i, n in enumerate(self.nodes):
            if n.text == "当前剩余" or n.text.startswith("当前剩余"):
                for nxt in self.nodes[i + 1:i + 6]:
                    t = _norm(nxt.text)
                    if re.fullmatch(r"\d+", t):
                        return int(t)
                m = re.search(r"当前剩余\s*(\d+)", n.text)
                if m:
                    return int(m.group(1))
        return None

    def _wait_lottery_result(self, before: int | None, timeout: float = 12.0) -> int | None:
        deadline = time.time() + timeout
        last: int | None = None
        while time.time() < deadline:
            self.sleep(1.0)
            if not self.snapshot():
                continue
            left = self._lottery_remaining()
            start = next((n for n in self.nodes
                          if n.role == "button" and "START" in n.text), None)
            if left is not None:
                last = left
                if before is None or left < before:
                    return left
                if start is not None and start.disabled and left == 0:
                    return 0
        return last

    @_ax_auto_close
    def lottery(self, max_draws: int = 10) -> ActionResult:
        opened = self.ensure_page()
        if not opened.ok:
            return ActionResult(False, "lottery", opened.detail, {"state": "pending"})
        if self._subpage_open():
            self._close_subpage()
        if not self.snapshot():
            return ActionResult(False, "lottery", "snapshot failed", {"state": "pending"})
        tickets, label = self.lottery_tickets()
        if tickets <= 0:
            return ActionResult(True, "lottery", "no lottery ticket",
                                {"state": "done", "tickets": 0})
        btn = self.find_button(label, enabled_only=True)
        if btn is None:
            return ActionResult(False, "lottery", f"lottery button not found: {label}",
                                {"state": "pending", "tickets": tickets})
        r = self.click_ref(btn.ref)
        if not r.ok:
            return ActionResult(False, "lottery", f"open lottery page failed: {r.code}",
                                {"state": "pending", "tickets": tickets})
        self.sleep(1.5)
        if not self.snapshot():
            return ActionResult(False, "lottery", "snapshot failed after open lottery",
                                {"state": "pending", "tickets": tickets})
        draws = 0
        errors: list[str] = []
        for _ in range(min(tickets, max_draws)):
            before = self._lottery_remaining()
            start = next((n for n in self.nodes
                          if n.role == "button" and n.ref and "START" in n.text), None)
            if start is None:
                errors.append("wheel button not found")
                break
            if start.disabled:
                break
            r2 = self.click_ref(start.ref)
            if not r2.ok:
                errors.append(f"START click failed: {r2.code}")
                break
            draws += 1
            after = self._wait_lottery_result(before)
            if after is None:
                errors.append("draw result not readable")
                break
            if after <= 0:
                break
        if self._subpage_open():
            self._close_subpage()
        if self.snapshot():
            left_tickets, left_label = self.lottery_tickets()
        else:
            left_tickets, left_label = tickets, label
        data = {"draws": draws, "tickets_left": left_tickets,
                "errors": errors, "label": left_label}
        if left_tickets <= 0:
            data["state"] = "done"
            return ActionResult(True, "lottery", f"drew {draws} time(s), no ticket left", data)
        data["state"] = "pending"
        return ActionResult(False, "lottery",
                            f"drew {draws}, {left_tickets} ticket(s) left; {('; '.join(errors))[:200]}",
                            data)

    # ---- 兑换 ---------------------------------------------------------------
    def scan_exchanges(self) -> list[tuple[str, str]]:
        """扫描可兑项：里程碑、抽奖>0、能量满的盲盒。补签卡永不自动消耗。"""
        found: list[tuple[str, str]] = []
        for n in self.nodes:
            if n.role != "button" or n.disabled:
                continue
            label = _norm(n.text)
            if label == "兑换奖励":
                found.append((label, "milestone"))
                continue
            m = re.search(r"抽奖\s*\((\d+)\)", label)
            if m and int(m.group(1)) > 0:
                found.append((label, "lottery"))
                continue
            m = re.search(r"开启盲盒\s*(\d+)\s*/\s*(\d+)", label)
            if m and int(m.group(1)) >= int(m.group(2)):
                found.append((label, "blindbox"))
        return found

    def _subpage_text(self) -> str:
        """子页区域（dialog 顶栏关闭键之后）的拼接文案。"""
        dlg = self._dialog_node()
        start = 0
        prize = self.find_node(lambda n: n.role == "button" and _norm(n.text) == "奖品")
        header_close = None
        if prize is not None:
            header_close = next((n for n in self.nodes
                                 if n.parent == prize.parent and n.role == "button"
                                 and _norm(n.text) == "关闭"), None)
        if header_close is not None:
            start = header_close.idx + 1
        elif dlg is not None:
            start = dlg.idx
        parts = [_norm(n.text) for n in self.nodes[start:] if n.text]
        return " ".join(parts)

    def _subpage_unlocked_rewards(self) -> list[AxNode]:
        prize = self.find_node(lambda n: n.role == "button" and _norm(n.text) == "奖品")
        header_close = None
        if prize is not None:
            header_close = next((n for n in self.nodes
                                 if n.parent == prize.parent and n.role == "button"
                                 and _norm(n.text) == "关闭"), None)
        start = header_close.idx + 1 if header_close is not None else 0
        out = []
        for n in self.nodes[start:]:
            if n.role != "button" or n.disabled or not n.ref:
                continue
            t = _norm(n.text)
            if "还差" in t or "已兑换" in t:
                continue
            if is_claimable_exchange_reward(t):
                out.append(n)
        return out

    def _click_exchange_confirm(self) -> bool:
        """兑换后若弹出确认框（如「补登卡已满，仍要兑换？」），点确认继续。

        补登卡/补签卡持有量已满不影响同档位里的积分、能量、抽奖券发放，
        所以这里必须继续兑换而不是探测到上限就放弃。
        """
        if not self.snapshot():
            return False
        btn = next((n for n in self.nodes
                    if n.role == "button" and n.ref and not n.disabled
                    and _norm(n.text) in EXCHANGE_CONFIRM_LABELS), None)
        if btn is None:
            return False
        r = self.click_ref(btn.ref)
        self.sleep(1.0)
        self.snapshot()
        return r.ok

    @_ax_auto_close
    def claim_exchanges(self, claimed_before: Callable[[str], bool] | None = None) -> list[ActionResult]:
        opened = self.ensure_page()
        if not opened.ok:
            return [ActionResult(False, "exchange", opened.detail)]
        if self._subpage_open():
            self._close_subpage()
        if not self.snapshot():
            return [ActionResult(False, "exchange", "snapshot failed")]
        candidates = self.scan_exchanges()
        if not candidates:
            return [ActionResult(True, "exchange", "nothing exchangeable", {"count": 0})]
        results: list[ActionResult] = []
        for label, kind in candidates:
            key = f"{kind}:{label}"
            if claimed_before is not None and claimed_before(key):
                results.append(ActionResult(
                    True, "exchange", f"already claimed today: {key}",
                    {"kind": kind, "label": label, "key": key, "skipped": True}))
                continue
            btn = self.find_button(label, enabled_only=True)
            if btn is None:
                results.append(ActionResult(False, "exchange", f"{kind}: button not found: {label}",
                                            {"kind": kind, "key": key}))
                continue
            r = self.click_ref(btn.ref)
            self.sleep(1.2)
            if not r.ok:
                results.append(ActionResult(False, "exchange",
                                            f"{kind}: click failed ({r.code})",
                                            {"kind": kind, "key": key}))
                continue
            if not self.snapshot():
                results.append(ActionResult(False, "exchange", f"{kind}: snapshot failed",
                                            {"kind": kind, "key": key}))
                continue

            if kind == "milestone":
                if not self._subpage_open():
                    self.sleep(1.0)
                    if not self.snapshot():
                        results.append(ActionResult(False, "exchange", "milestone: snapshot failed",
                                                    {"kind": kind, "key": key}))
                        continue
                unlocked = self._subpage_unlocked_rewards()
                if not unlocked:
                    sub_text = self._subpage_text()
                    no_more = next((m for m in EXCHANGE_NO_MORE_MARKERS if m in sub_text), None)
                    self._close_subpage()
                    results.append(ActionResult(
                        True, "exchange",
                        (f"exchange concluded: {no_more}" if no_more
                         else "milestone: no unlocked reward yet"),
                        {"kind": kind, "key": key, "skipped": True,
                         "conclusive": bool(no_more)}))
                    continue
                target = unlocked[0]
                before_n = len(unlocked)
                r2 = self.click_ref(target.ref)
                self.sleep(1.4)
                if not self.snapshot():
                    self._close_subpage()
                    results.append(ActionResult(False, "exchange", "milestone: snapshot failed after click",
                                                {"kind": kind, "key": key}))
                    continue
                # 点击「兑换」后弹二次确认框（补登卡/补签卡已满时）：
                # 真机实测原档位按钮会整个被「取消 / 继续兑换」替换，
                # 所以不能只靠「档位还在」判断，看到确认按钮就点继续。
                conf = next((n for n in self.nodes
                             if n.role == "button" and n.ref and not n.disabled
                             and _norm(n.text) in EXCHANGE_CONFIRM_LABELS
                             and _norm(n.text) != _norm(target.text)), None)
                if conf is not None:
                    self.click_ref(conf.ref)
                    self.sleep(1.0)
                    self.snapshot()
                elif any(_norm(n.text) == _norm(target.text)
                         for n in self._subpage_unlocked_rewards()):
                    # 档位还在 → 可能弹了确认框（补登卡已满等）：继续兑换，拿积分/抽奖券
                    self._click_exchange_confirm()
                after_unlocked = self._subpage_unlocked_rewards()
                consumed = len(after_unlocked) < before_n
                self._close_subpage()
                if not r2.ok and any(m in (r2.code + " " + target.text) for m in EXCHANGE_NO_MORE_MARKERS):
                    results.append(ActionResult(True, "exchange", f"exchange concluded: {target.text}",
                                                {"kind": kind, "key": key, "skipped": True, "conclusive": True}))
                    continue
                results.append(ActionResult(
                    r2.ok and consumed, "exchange",
                    f"milestone claimed: {target.text}" if consumed
                    else f"milestone click had no effect: {target.text}",
                    {"kind": kind, "key": key, "label": target.text,
                     "consumed": consumed, "unlocked_before": before_n,
                     "unlocked_after": len(after_unlocked)}))
                continue

            # lottery / blindbox：点了之后看页面变化，再回主面板读按钮
            if kind == "lottery":
                changed = self._subpage_open()
                self._close_subpage()
            else:
                after = self.read_state()
                still = any(_norm(b.get("t")) == label for b in after.get("buttons", []))
                changed = not still
            if self.snapshot() and kind == "blindbox":
                pass
            results.append(ActionResult(
                bool(changed), "exchange",
                f"{kind}: {'clicked' if changed else 'no visible change'}: {label}",
                {"kind": kind, "label": label, "key": key, "changed": bool(changed)}))

        if self._subpage_open():
            self._close_subpage()
        return results
