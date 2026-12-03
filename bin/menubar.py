#!/usr/bin/env python3
"""macOS 菜单栏状态 + Kindle 页面预览弹窗。

菜单栏文字形如 `📟🟢3m`：
    🟢  一切正常     后面的数字 = Kindle 上次拉图距今分钟
    🟡  有异常       端口在、但 Kindle 太久没拉图 / 渲染停了 / 某页渲染失败
    🔴  图床没起来    :8077 无人监听，Kindle 拉不到图
    🌙  夜间休眠     21:00–09:00 Kindle 按设计放睡，不拉图属正常

点图标弹出的是一个 NSPopover，里面**直接是看板本身**：四页 PNG 等比缩放显示，
底部一排页签切换，右上角图标按需重新读取 / 更多操作。不再用一堆「X 分钟前」
的文字代替内容——那些信息对「看数据」没有帮助，只在页面本身有问题时
用一句话 + 橙色页签提示。

依赖 PyObjC（pip install pyobjc-framework-Cocoa），install.sh 会自动装。
为什么用 Python：本项目位于 ~/Downloads 下，macOS TCC 会把 /bin/sh、/bin/bash
当作 "Platform Binary" 直接 Deny；Python.framework 的 python3 不受此限。

状态判定全部来自现有产物（不额外打扰设备，避免把 Kindle 的 WiFi 从休眠拽起来）：
  - 图床：TCP 连 127.0.0.1:8077（只连端口，不请求 /quota.png，否则会推进轮播）
  - Kindle：data/server.log 里最后一条 "<ip> <- <page>" 的时间
  - 渲染：data/pages/*.png 的最新 mtime + /tmp/kindle-render.log 的失败行
"""

import os
import re
import socket
import subprocess
import sys
import time
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BASE = os.path.join(ROOT, "data")
PAGES_DIR = os.path.join(BASE, "pages")
SERVER_LOG = os.path.join(BASE, "server.log")
RENDER_LOG = "/tmp/kindle-render.log"
PID_FILE = os.path.join(BASE, ".menubar.pid")

sys.path.insert(0, os.path.join(ROOT, "render"))
try:
    from dash_paths import DASH_PORT
except Exception:                                   # 极端情况下也能跑
    DASH_PORT = int(os.environ.get("DASH_PORT", "8077") or 8077)

REFRESH_SEC = 30          # 菜单栏 / 弹窗刷新节拍
PULL_OK_MIN = 12          # Kindle 每 5 分钟拉一次，12 分钟内有动作算在线
RENDER_OK_MIN = 20        # 渲染调度每 5 分钟，20 分钟内更新过算正常
NIGHT_START, NIGHT_END = 21, 9     # 与设备端 dash.sh 的放睡时段一致

PAGE_ORDER = ["01-quota.png", "02-schedule.png", "03-todo.png", "04-timeline.png"]
PAGE_LABEL = {
    "01-quota.png": "额度",
    "02-schedule.png": "日程",
    "03-todo.png": "待办",
    "04-timeline.png": "时间线",
}

# ── 弹窗几何 ────────────────────────────────────────────
# 页面源图固定 1072×1348。面板宽度按「源图在目标屏上的物理像素」反推：
#   2x 屏：1072/2 = 536pt → 正好 1072 设备像素，页面图 1:1 不经任何重采样
#   1x 屏：1072pt 会超出 1440pt 屏宽，退到 432pt（0.4 倍，Lanczos 预缩）
# 这样竖屏（Retina）上每个字形都落在真实像素格上，不会因为缩放发糊。
PAGE_W, PAGE_H = 1072, 1348
PAD = 14
HEAD_H = 36
FOOT_H = 48
TAB_W, TAB_H = 64, 30
TAB_FONT = 13          # 与标题同号：1x 屏上 12pt 中文笔画会糊
TAB_LABEL_H = 18
ICON = 26


class Geo(object):
    """一次布局的全部尺寸；按屏幕缩放生成，随屏幕切换重建面板。"""

    def __init__(self, scale, max_h=None):
        self.scale = 1.0 if scale < 1.5 else 2.0
        if self.scale >= 2.0:
            self.IMG_W = PAGE_W // 2                    # 536 → 1072 设备像素
        else:
            self.IMG_W = 432
        # 屏幕太矮时按高度回缩，避免面板顶出屏幕
        if max_h:
            room = max_h - HEAD_H - FOOT_H - 8
            if room > 200:
                by_h = int(room * PAGE_W / float(PAGE_H))
                self.IMG_W = min(self.IMG_W, by_h)
        self.IMG_H = int(round(self.IMG_W * PAGE_H / float(PAGE_W)))
        self.POP_W = self.IMG_W + PAD * 2
        self.FOOT_Y = HEAD_H + self.IMG_H
        self.POP_H = self.FOOT_Y + FOOT_H
        self.TAB_Y = self.FOOT_Y + (FOOT_H - TAB_H) // 2
        self.ICON_Y = self.FOOT_Y + (FOOT_H - ICON) // 2

    def key(self):
        return (self.IMG_W, self.IMG_H)


# 默认几何：主屏（启动时）
GEO = Geo(1.0)

# ── 状态采集（纯本地，无副作用）──────────────────────────


def port_open(port, timeout=0.8):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout):
            return True
    except OSError:
        return False


def server_pid():
    """图床进程 PID（launchd 里也可能显示为 -，所以直接 pgrep）。"""
    try:
        r = subprocess.run(["pgrep", "-f", os.path.join(ROOT, "bin", "serve.py")],
                           capture_output=True, text=True, timeout=3)
        pids = [p for p in (r.stdout or "").split() if p.strip()]
        return pids[0] if pids else ""
    except Exception:
        return ""


PULL_RE = re.compile(r"^(\d{2})/(\d{2}) (\d{2}):(\d{2}):(\d{2}) (\d+\.\d+\.\d+\.\d+) <-", re.M)


def last_pull(myip=""):
    """返回 (ip, 距今分钟) 或 (None, None)。

    回环和本机 IP 的请求来自 install.sh 的健康检查与浏览器预览，
    不能当成「Kindle 拉过图」，否则会误报在线。
    """
    try:
        size = os.path.getsize(SERVER_LOG)
        with open(SERVER_LOG, "rb") as f:
            f.seek(max(0, size - 16384))
            text = f.read().decode("utf-8", "replace")
    except OSError:
        return None, None
    hits = PULL_RE.findall(text)
    now = datetime.now()
    for mo, dy, hh, mi, ss, ip in reversed(hits):
        if ip.startswith("127.") or (myip and ip == myip):
            continue
        try:
            dt = datetime(now.year, int(mo), int(dy), int(hh), int(mi), int(ss))
        except ValueError:
            return ip, None
        if dt > now:
            dt = dt.replace(year=now.year - 1)      # 跨年时的旧记录
        return ip, (now - dt).total_seconds() / 60
    return None, None


def page_state():
    """返回 [(name, mtime or None)]，按固定顺序。"""
    out = []
    for name in PAGE_ORDER:
        p = os.path.join(PAGES_DIR, name)
        try:
            out.append((name, os.path.getmtime(p)))
        except OSError:
            out.append((name, None))
    return out


def newest_mtime(pages):
    ts = [t for _, t in pages if t]
    return max(ts) if ts else None


RENDER_LINE_RE = re.compile(
    r"^(\d\d/\d\d \d\d:\d\d:\d\d) (ok|fail|error) (\S+?\.png):? ?(.*)$")


def render_results():
    """每页最后一次渲染结果：{page: ("ok"|"fail"|"error", 详情)}。"""
    try:
        size = os.path.getsize(RENDER_LOG)
        with open(RENDER_LOG, "rb") as f:
            f.seek(max(0, size - 32768))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return {}
    last = {}
    for line in lines:
        m = RENDER_LINE_RE.match(line.strip())
        if m:
            last[m.group(3)] = (m.group(2), m.group(4).strip())
    return last


def local_ip():
    for iface in ("en0", "en1"):
        try:
            r = subprocess.run(["ipconfig", "getifaddr", iface],
                               capture_output=True, text=True, timeout=3)
            ip = (r.stdout or "").strip()
            if ip:
                return ip
        except Exception:
            continue
    return ""


def is_night(now=None):
    h = (now or datetime.now()).hour
    return h >= NIGHT_START or h < NIGHT_END


def derive_state(up, render_ok, pull_age, night):
    """四态判定（纯函数，方便单测）：

    🔴 down  图床没监听 —— Kindle 一定拉不到图，看板是停的
    🟡 warn  图床在但渲染停了/有页面渲染失败/Kindle 白天没拉图
    🟢 ok    图床 + 渲染 + Kindle 拉图都在正常节拍上
    🌙 sleep 夜间放睡（dash.sh 21:00–09:00 不拉图是设计要求）
    """
    if not up:
        return "down"
    if not render_ok:
        return "warn"
    if pull_age is not None and pull_age <= PULL_OK_MIN:
        return "ok"
    if night:
        return "sleep"
    return "warn"


def collect():
    now = time.time()
    up = port_open(DASH_PORT)
    pid = server_pid() if up else ""
    myip = local_ip()
    kip, pull_age = last_pull(myip)
    pages = page_state()
    newest = newest_mtime(pages)
    render_age = (now - newest) / 60 if newest else None
    results = render_results()
    failed = {p: r[1] for p, r in results.items() if r[0] != "ok"}

    render_ok = render_age is not None and render_age <= RENDER_OK_MIN and not failed
    state = derive_state(up, render_ok, pull_age, is_night())

    return {
        "state": state, "up": up, "pid": pid,
        "kip": kip, "pull_age": pull_age,
        "pages": pages, "render_age": render_age, "failed": failed,
        "myip": myip,
    }


DOT = {"ok": "🟢", "warn": "🟡", "down": "🔴", "sleep": "🌙"}
VERDICT = {
    "ok": "正常",
    "warn": "有异常",
    "down": "图床未运行",
    "sleep": "夜间休眠",
}


def title_text(st):
    """菜单栏文字：图标 + 状态点 + 上次拉图距今分钟。"""
    state = st["state"]
    dot = DOT[state]
    age = st["pull_age"]
    if state in ("down", "sleep"):          # 夜间不显示大数字，避免图标变宽
        return f"📟{dot}"
    if age is None:
        return f"📟{dot}—"
    if age < 1:
        return f"📟{dot}"
    if age < 60:
        return f"📟{dot}{int(age)}m"
    return f"📟{dot}{int(age // 60)}h"


def short_reason(msg):
    """把渲染失败的技术原因压成一句人话（弹窗里只占十几个字）。"""
    m = msg or ""
    if "API_KEY" in m or "请设置" in m:
        return "额度页缺 API key"
    if "超时" in m:
        return "数据源超时"
    if "JSON" in m or "退出码" in m:
        return "飞书数据异常"
    if "权限" in m:
        return "权限不足"
    if "未找到" in m:
        return "找不到命令"
    return "数据源异常"


def page_mtime(name):
    try:
        return os.path.getmtime(os.path.join(PAGES_DIR, name))
    except OSError:
        return None


def status_line(st, page_name):
    """弹窗顶部的一句话状态 + 当前页的生成时刻（绝对时间，不用「X 分钟前」）。"""
    state = st["state"]
    fails = st.get("failed") or {}
    reason = fails.get(page_name)
    if reason:
        word = short_reason(reason)
        dot = "🟡"
    elif state == "down":
        word, dot = "图床未运行", "🔴"
    elif state == "warn":
        word, dot = "渲染未更新", "🟡"
    elif state == "sleep":
        word, dot = "夜间休眠", "🌙"
    else:
        word, dot = "正常", "🟢"

    ts = page_mtime(page_name)
    clock = datetime.fromtimestamp(ts).strftime("%H:%M") if ts else "未生成"
    return f"{dot} {word}　·　{clock}"


CACHE_DIR = os.path.join(BASE, ".menubar-cache")


def scaled_page_png(path, w_pt, h_pt, scale):
    """把 1072×1348 的页面图按显示尺寸做一次 Lanczos 缩放，返回可 1:1 绘制的路径。

    为什么需要：页面图 1072px 直接交给 NSImageView 缩放时，插值内核不可控，
    中文笔画容易糊成一团。这里先用 Pillow 精确缩到目标设备像素尺寸
    （1x 屏 432×543；2x 屏 536×674pt = 1072×1348px，与源图完全一致、直接复用原图），
    视图拿到的永远是像素级 1:1，不再有任何重采样。

    返回 None 表示缩放失败（缺 Pillow 等），调用方回落到原图。
    """
    try:
        from PIL import Image
    except ImportError:
        return None
    tw, th = max(1, int(round(w_pt * scale))), max(1, int(round(h_pt * scale)))
    try:
        stamp = int(os.path.getmtime(path))
        with Image.open(path) as im:
            if im.size == (tw, th):
                return path          # 已经是目标像素尺寸：连一次拷贝都不做
    except OSError:
        return None
    out = os.path.join(CACHE_DIR, "%s-%dx%d-%d.png" % (
        os.path.splitext(os.path.basename(path))[0], tw, th, stamp))
    if os.path.exists(out):
        return out
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        with Image.open(path) as im:
            im.convert("L").resize((tw, th), Image.LANCZOS).save(out, optimize=True)
        # 只留当前这几张，避免缓存越攒越多
        for f in os.listdir(CACHE_DIR):
            fp = os.path.join(CACHE_DIR, f)
            if os.path.isfile(fp) and fp != out:
                try:
                    os.unlink(fp)
                except OSError:
                    pass
        return out
    except Exception as e:
        dbg("scale failed: %s" % e)
        return None


def dbg(msg):
    """MB_DEBUG=1 时写 /tmp/mb-debug.log。stderr 会被 AppKit 吞掉，不能靠它。"""
    if os.environ.get("MB_DEBUG") != "1":
        return
    try:
        with open("/tmp/mb-debug.log", "a") as f:
            f.write("%s %s\n" % (time.strftime("%H:%M:%S"), msg))
    except OSError:
        pass


# ── GUI ──────────────────────────────────────────────────
def main():
    try:
        import AppKit
        from AppKit import (
            NSApplication, NSApplicationActivationPolicyAccessory, NSBackingStoreBuffered,
            NSButton, NSColor, NSEvent, NSFont, NSImage, NSImageView, NSMenu, NSMenuItem,
            NSPanel, NSScreen, NSStatusBar, NSTextField, NSVariableStatusItemLength,
            NSWindowStyleMaskBorderless, NSWorkspace, NSBezierPath, NSMakeRect, NSMakeSize,
        )
        from Foundation import NSAttributedString, NSURL, NSObject, NSTimer
    except ImportError:
        print("缺少 PyObjC：pip install pyobjc-framework-cocoa", file=sys.stderr)
        return 2

    # 单实例：launchd 重载或手动重跑时不出现两个图标。
    # 直接扫进程而不是只看 PID 文件——文件在崩溃/并发启动时会留下脏数据，
    # 而两个实例同时存在会让菜单栏出现两个 📟、各自弹各自的窗口。
    try:
        if os.path.exists(PID_FILE):
            with open(PID_FILE) as f:
                old = int(f.read().strip() or 0)
        else:
            old = 0
    except (OSError, ValueError):
        old = 0
    if old and old != os.getpid():
        try:
            os.kill(old, 0)
            print(f"已有实例在运行（PID {old}），退出", file=sys.stderr)
            return 0
        except OSError:
            pass
    try:
        r = subprocess.run(["pgrep", "-f", os.path.join(ROOT, "bin", "menubar.py")],
                           capture_output=True, text=True, timeout=3)
        others = [int(p) for p in (r.stdout or "").split()
                  if p.strip().isdigit() and int(p) != os.getpid()]
        if others:
            print(f"已有实例在运行（PID {others[0]}），退出", file=sys.stderr)
            return 0
    except Exception:
        pass
    try:
        with open(PID_FILE, "w") as f:
            f.write(str(os.getpid()))
    except OSError:
        pass

    # 对齐常量必须从 AppKit 取符号值：macOS 27 上 NSTextAlignmentCenter=1、
    # Right=2，与经典 AppKit 的 right=1 / center=2 正好相反。
    # 之前硬编码 2 想居中，实际得到右对齐——页签文字因此整体贴右。
    ALIGN = {
        "left": int(getattr(AppKit, "NSTextAlignmentLeft", 0)),
        "center": int(getattr(AppKit, "NSTextAlignmentCenter", 2)),
        "right": int(getattr(AppKit, "NSTextAlignmentRight", 1)),
    }

    def label(text, rect, size, bold=False, align="left", color=None):
        lab = NSTextField.alloc().initWithFrame_(rect)
        lab.setBezeled_(False)
        lab.setDrawsBackground_(False)
        lab.setEditable_(False)
        lab.setSelectable_(False)
        lab.setStringValue_(text)
        lab.setFont_(NSFont.boldSystemFontOfSize_(size) if bold
                     else NSFont.systemFontOfSize_(size))
        lab.setTextColor_(color or NSColor.labelColor())
        lab.setAlignment_(ALIGN[align])
        return lab

    class FirstMouseButton(NSButton):
        """未激活窗口里的第一次点击也要生效。

        否则 macOS 会把这一下当成「激活窗口」吞掉，用户要点两次才有反应。
        """

        def acceptsFirstMouse_(self, _event):
            return True

    class PanelView(AppKit.NSView):
        """无边框面板的内容：圆角背景 + 图片细边 + 页脚分隔线 + 页签。

        页签的文字与选中线都在这里画，不用 NSButton 的 title：
        `setAttributedTitle_` 会忽略按钮的 setAlignment_，改用字符串自带的段落样式
        （未设置即左对齐），于是文字靠左、高亮靠按钮中心，必然错位。
        自己画时两者都用同一个 rect 的中心，不可能再歪。
        """

        tab_rects = None
        selected = 0
        geo = None

        def isFlipped(self):
            return True                      # 坐标从左上角算，写布局更直观

        def acceptsFirstMouse_(self, _event):
            return True

        def drawRect_(self, rect):
            card = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                self.bounds(), 14, 14)
            NSColor.windowBackgroundColor().set()
            card.fill()
            NSColor.separatorColor().set()
            card.setLineWidth_(1.0)
            card.stroke()

            g = self.geo or GEO

            # 图片周围一圈细边，浅色背景下不至于糊在一起
            NSColor.separatorColor().set()
            NSBezierPath.strokeRect_(NSMakeRect(PAD - 0.5, HEAD_H - 0.5,
                                                g.IMG_W + 1, g.IMG_H + 1))

            # 页脚分隔线（两端各让 1px，避开圆角）
            NSBezierPath.fillRect_(NSMakeRect(1, g.FOOT_Y, g.POP_W - 2, 1))

            # 页签只在这里画选中线；文字是 NSTextField（见 build_panel）。
            #
            # 为什么文字不自己画：手绘要走 drawAtPoint，落笔坐标很难正好落在
            # 设备像素上（居中算出来的 x 天然带小数），叠加 12.5pt 这种非整数
            # 字号，字形会被撑到亚像素上，1x 屏看起来就是一圈灰边。系统标签
            # 走 Core Text 的正常排版路径，和标题、状态行同一套渲染，锐利度一致。
            rects = self.tab_rects or []
            if 0 <= self.selected < len(rects):
                x, y, w, h = rects[self.selected]
                line_w = 16.0
                cx = round(x + w / 2.0)               # 对齐到整点，避免线本身发虚
                NSColor.controlAccentColor().set()
                NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                    NSMakeRect(cx - line_w / 2.0, y + h - 4, line_w, 3),
                    1.5, 1.5).fill()

    class DashPanel(NSPanel):
        """无边框面板：能以 key window 身份接收点击，Esc 关闭。"""

        app = None

        def canBecomeKeyWindow(self):
            return True

        def cancelOperation_(self, _event):
            if self.app is not None:
                self.app.hide_panel()

    class MenubarApp(NSObject):
        def applicationDidFinishLaunching_(self, _note):
            self.state = {"state": "warn", "failed": {}, "pull_age": None}
            self.page_index = int(os.environ.get("MENUBAR_PAGE", "0") or 0)
            self.page_index = max(0, min(self.page_index, len(PAGE_ORDER) - 1))
            self.panel_open = False
            self._last_title = None
            self._img_path = None
            self._img_mtime = None
            self._img_scale = None
            self._pending_reloads = 0
            self._reload_timer = None
            self._watch_timer = None
            self._mouse_down = False
            self._backing_scale = 1.0
            self.tab_buttons = []
            self.tab_labels = []

            self.status_item = NSStatusBar.systemStatusBar() \
                .statusItemWithLength_(NSVariableStatusItemLength)
            self.status_item.retain()
            button = self.status_item.button()
            if button is not None:
                try:
                    button.setFont_(button.font().fontWithSize_(13))
                except Exception:
                    pass
                button.setTarget_(self)
                button.setAction_("handleClick:")
                button.sendActionOn_(
                    int(AppKit.NSEventMaskLeftMouseUp) | int(AppKit.NSEventMaskRightMouseUp))

            self.build_panel()
            self.refresh()
            NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
                float(REFRESH_SEC), self, "tick:", None, True)

            # 排障用：MENUBAR_SELFTEST=1 时自动弹窗，便于截图核对
            if os.environ.get("MENUBAR_SELFTEST") == "1":
                NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
                    2.0, self, "selftest:", None, False)

        def selftest_(self, _timer):
            self.show_panel()

        # ── 面板构建 ──────────────────────────
        def build_panel(self, geo=None):
            g = geo or GEO
            old = getattr(self, "panel", None)
            if old is not None:
                try:
                    old.orderOut_(None)
                    old.close()
                except Exception:
                    pass
            self._img_mtime = None       # 几何变了，必须按新尺寸重新解码
            # 不用 NSPopover：它的位置取决于状态项窗口的 frame 缓存，
            # 而按钮标题每刷新一次就会让缓存失效，弹窗会飘到屏幕角落
            # （本项目两次踩到同一类问题）。改成自己算位置的自绘面板，
            # 锚点直接从鼠标位置取，不依赖任何缓存。
            # 用普通无边框面板（不要 NonactivatingPanel）：
            # 后者不会激活本 App，而「未授权激活」的窗口第一次点击只会
            # 让窗口前置、不会把点击交给按钮，等于每次都要点两下。
            mask = NSWindowStyleMaskBorderless
            panel = DashPanel.alloc().initWithContentRect_styleMask_backing_defer_(
                NSMakeRect(0, 0, g.POP_W, g.POP_H), mask, NSBackingStoreBuffered, False)
            panel.app = self
            panel.setOpaque_(False)
            panel.setBackgroundColor_(NSColor.clearColor())
            panel.setHasShadow_(True)
            panel.setMovable_(False)
            # NSPanel 默认 hidesOnDeactivate=YES：accessory app 抢不到激活时
            # 面板会被系统藏起来，表现为「点不动」。必须显式关掉。
            panel.setHidesOnDeactivate_(False)
            panel.setLevel_(int(getattr(AppKit, "NSStatusWindowLevel", 25)))
            panel.setCollectionBehavior_(
                int(getattr(AppKit, "NSWindowCollectionBehaviorCanJoinAllSpaces", 1))
                | int(getattr(AppKit, "NSWindowCollectionBehaviorFullScreenAuxiliary", 1 << 8)))

            view = PanelView.alloc().initWithFrame_(NSMakeRect(0, 0, g.POP_W, g.POP_H))
            view.tab_rects = []
            view.selected = self.page_index
            view.geo = g

            self.title_label = label("Kindle 看板", NSMakeRect(PAD, 9, 120, 18), 13, bold=True)
            self.status_label = label("", NSMakeRect(g.POP_W - PAD - 250, 10, 250, 17),
                                      11, align="right",
                                      color=NSColor.secondaryLabelColor())
            view.addSubview_(self.title_label)
            view.addSubview_(self.status_label)

            self.image_view = NSImageView.alloc().initWithFrame_(
                NSMakeRect(PAD, HEAD_H, g.IMG_W, g.IMG_H))
            self.image_view.setImageScaling_(
                int(getattr(AppKit, "NSImageScaleProportionallyUpOrDown", 3)))
            view.addSubview_(self.image_view)

            self.empty_label = label("这一页还没有生成",
                                     NSMakeRect(PAD, HEAD_H + g.IMG_H // 2 - 10,
                                                g.IMG_W, 20),
                                     13, align="center",
                                     color=NSColor.tertiaryLabelColor())
            self.empty_label.setHidden_(True)
            view.addSubview_(self.empty_label)

            # 页签：先放文字标签，再把透明按钮盖在上面。
            #
            # z 序很关键：NSTextField 虽然不可编辑/不可选，仍然会吃掉 hitTest，
            # 点上去落不到下面的按钮（实测 hitTest 返回 NSTextField，页签点不动）。
            # 反过来放——按钮在上层且透明（不画任何东西），标签在下面照常显示，
            # 点击就稳定落在按钮上。
            self.tab_labels = []
            self.tab_buttons = []
            rects = [NSMakeRect(PAD + i * (TAB_W + 2), g.TAB_Y, TAB_W, TAB_H)
                     for i in range(len(PAGE_ORDER))]

            for i, name in enumerate(PAGE_ORDER):
                r = rects[i]
                lh = TAB_LABEL_H
                lab = label(PAGE_LABEL[name],
                            NSMakeRect(r.origin.x, round(r.origin.y + (TAB_H - lh) / 2) - 2,
                                       r.size.width, lh),
                            TAB_FONT, align="center")
                lab.setFocusRingType_(1)
                view.addSubview_(lab)
                self.tab_labels.append(lab)

            for i, name in enumerate(PAGE_ORDER):
                r = rects[i]
                b = FirstMouseButton.alloc().initWithFrame_(r)
                b.setBordered_(False)
                b.setFocusRingType_(1)      # NSFocusRingTypeNone：不要系统焦点框
                b.setTransparent_(True)     # 只做热区，不画任何东西
                b.setTarget_(self)
                b.setAction_("tabClicked:")
                b.setTag_(i)
                view.addSubview_(b)         # 最后添加 → 位于标签之上
                self.tab_buttons.append(b)
                view.tab_rects.append((r.origin.x, r.origin.y, r.size.width, r.size.height))

            # 右下角两个图标按钮：重新读取 / 更多
            self.reload_button = self.make_icon_button(
                "arrow.clockwise",
                NSMakeRect(g.POP_W - PAD - ICON * 2 - 6, g.ICON_Y, ICON, ICON),
                "actReload:")
            self.more_button = self.make_icon_button(
                "ellipsis", NSMakeRect(g.POP_W - PAD - ICON, g.ICON_Y, ICON, ICON), "actMore:")
            view.addSubview_(self.reload_button)
            view.addSubview_(self.more_button)

            panel.setContentView_(view)
            self.panel = panel
            self.content_view = view
            self.geo = g

        def make_icon_button(self, symbol, rect, action):
            b = FirstMouseButton.alloc().initWithFrame_(rect)
            b.setBordered_(False)
            b.setFocusRingType_(1)
            img = NSImage.imageWithSystemSymbolName_accessibilityDescription_(symbol, None)
            if img is not None:
                img.setSize_(NSMakeSize(14, 14))
                b.setImage_(img)
                try:
                    b.setImagePosition_(1)                 # 只显示图标
                except Exception:
                    pass
            b.setTarget_(self)
            b.setAction_(action)
            try:
                b.setContentTintColor_(NSColor.secondaryLabelColor())
            except Exception:
                pass
            b.setToolTip_({"arrow.clockwise": "重新读取页面",
                           "ellipsis": "更多"}.get(symbol, ""))
            return b

        # ── 显示 / 隐藏 ───────────────────────
        def handleClick_(self, sender):
            if self.panel_open:
                self.hide_panel()
            else:
                self.show_panel()

        def show_panel(self):
            mouse = NSEvent.mouseLocation()          # 全局坐标，左下角原点
            # 排障用的虚拟锚点：MENUBAR_SELFTEST_AT="x,y"（全局坐标，
            # 与 NSEvent.mouseLocation 同一坐标系），用于无人点击时核对位置
            fake = os.environ.get("MENUBAR_SELFTEST_AT", "")
            if fake and "," in fake:
                try:
                    fx, fy = [float(v) for v in fake.split(",", 1)]
                    mouse = type("Anchor", (), {"x": fx, "y": fy})()
                except ValueError:
                    pass
            scr = NSScreen.mainScreen()
            for s in NSScreen.screens():
                f = s.frame()
                if (f.origin.x <= mouse.x <= f.origin.x + f.size.width and
                        f.origin.y <= mouse.y <= f.origin.y + f.size.height):
                    scr = s
                    break
            # 缩放因子必须在「生成缩略图之前」确定：缩略图按设备像素生成，
            # 用错屏幕的 scale 会得到「1x 图在 2x 屏上被放大 2 倍」——正是发虚的原因。
            self._backing_scale = float(scr.backingScaleFactor())

            # 几何随屏幕重建：2x 屏用 536pt 让页面图 1:1 落在 1072 设备像素上，
            # 1x 屏用 432pt。尺寸变化必须重建视图，否则子视图还按旧几何摆放。
            g = Geo(self._backing_scale, max_h=scr.visibleFrame().size.height)
            if (self.content_view.geo is None
                    or self.content_view.geo.key() != g.key()):
                self.build_panel(g)

            self.refresh()
            self.update_popover(force_image=True)

            vf = scr.visibleFrame()
            POP_W, POP_H = g.POP_W, g.POP_H
            # 取整：窗口落在半像素上时，里面所有文字都会被重采样成灰边
            x = round(mouse.x - POP_W / 2.0)
            x = max(round(vf.origin.x + 8), min(x, round(vf.origin.x + vf.size.width - POP_W - 8)))
            y = round(mouse.y - 6 - POP_H)
            y = max(round(vf.origin.y + 8), y)

            # 先激活 App 再上窗口：顺序反过来的话点击不会落到控件上
            app = NSApplication.sharedApplication()
            try:
                app.activateIgnoringOtherApps_(True)
            except Exception:
                pass
            self.panel.setFrame_display_(NSMakeRect(x, y, POP_W, POP_H), True)
            self.panel.makeKeyAndOrderFront_(None)
            # 兜底：抢不到 App 激活时（accessory + 后台启动），至少保证窗口可见
            self.panel.orderFrontRegardless()
            try:
                self.panel.makeKeyWindow()
            except Exception:
                pass
            self.panel_open = True
            if os.environ.get("MB_CLICKTEST"):
                NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
                    1.0, self, "clickTest:", None, False)
            dbg("panel xy=%.0f,%.0f screen=%.0fx%.0f scale=%.1f" % (
                x, y, scr.frame().size.width, scr.frame().size.height,
                self._backing_scale))
            self.start_outside_watch()

        # ── 点击面板外关闭 ────────────────────
        # 面板是普通窗口，App 未必能抢到焦点（macOS 对后台进程激活有限制），
        # 所以不依赖 applicationDidResignActive，改为轻量轮询鼠标按键：
        # 只在面板打开期间每 150ms 查一次，按下时指针在面板外就收起。
        def start_outside_watch(self):
            # MENUBAR_KEEP_OPEN=1 时不自动收起：仅供截图/验收使用
            if os.environ.get("MENUBAR_KEEP_OPEN") == "1":
                return
            if self._watch_timer is None:
                self._mouse_down = False
                self._watch_timer = NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
                    0.15, self, "tickOutside:", None, True)

        def stop_outside_watch(self):
            if self._watch_timer is not None:
                self._watch_timer.invalidate()
                self._watch_timer = None

        def tickOutside_(self, _timer):
            if not self.panel_open:
                self.stop_outside_watch()
                return
            down = int(NSEvent.pressedMouseButtons()) != 0
            if down and not self._mouse_down:
                m = NSEvent.mouseLocation()
                f = self.panel.frame()
                inside = (f.origin.x <= m.x <= f.origin.x + f.size.width and
                          f.origin.y <= m.y <= f.origin.y + f.size.height)
                if not inside:
                    self.hide_panel("outside")
            self._mouse_down = down

        def clickTest_(self, _t=None):
            """模拟一次真实点击（走 sendEvent → hitTest → 按钮 action）。

            W1 传的是窗口坐标：hitTest 收的是父视图坐标系的点，
            直接喂视图坐标会得到错误结论（我第一版就这么误判过）。
            """
            try:
                idx = int(os.environ.get("MB_CLICKTEST", "2"))
            except ValueError:
                return
            dbg("clickTest start idx=%d" % idx)
            pt = self.content_view.tab_rects[idx]
            view_pt = (pt[0] + pt[2] / 2.0, pt[1] + pt[3] / 2.0)
            win = self.panel
            # 视图 → 窗口坐标（窗口未翻转，这里转换后 y 会变成自下而上）
            loc = self.content_view.convertPoint_toView_(view_pt, None)
            before = self.page_index
            for etype in (1, 2):        # LeftMouseDown / LeftMouseUp
                ev = AppKit.NSEvent.mouseEventWithType_location_modifierFlags_timestamp_windowNumber_context_eventNumber_clickCount_pressure_(
                    etype, loc, 0, 0.0, win.windowNumber(), None, 0, 1, 1.0)
                NSApplication.sharedApplication().sendEvent_(ev)
            dbg("clickTest idx=%d loc=%s before=%d after=%d"
                % (idx, loc, before, self.page_index))

        def hide_panel(self, why="?"):
            dbg("hide_panel reason=%s" % why)
            self.stop_outside_watch()
            if self.panel.isVisible():
                self.panel.orderOut_(None)
            self.panel_open = False
            self.refresh()

        # ── 刷新 ─────────────────────────────
        def tick_(self, _timer):
            if self.panel_open:
                scr = self.panel.screen()
                if scr is not None:
                    sc = float(scr.backingScaleFactor())
                    if sc != getattr(self, "_backing_scale", None):
                        self._backing_scale = sc
                        self.update_popover(force_image=True)
            self.refresh()

        def refresh(self):
            try:
                st = collect()
            except Exception as e:                      # 绝不让采集异常杀掉图标
                st = {"state": "warn", "up": False, "pid": "", "kip": None,
                      "pull_age": None, "pages": [], "render_age": None,
                      "failed": {"collect": str(e)}, "myip": ""}
            self.state = st

            if not self.panel_open:                     # 面板开着时不改标题，避免图标抖动
                title = title_text(st)
                if title != self._last_title:
                    self.status_item.button().setTitle_(title)
                    self._last_title = title
                self.status_item.button().setToolTip_(
                    f"Kindle 看板 · {VERDICT[st['state']]}（点开看页面）")

            self.update_popover(force_image=False)

        def update_popover(self, force_image=False):
            st = self.state or {}
            name = PAGE_ORDER[self.page_index]
            self.status_label.setStringValue_(status_line(st, name))

            # 页签：选中项加粗 + 近黑，失败页橙色，其余浅灰；下划线由 PanelView 画
            fails = st.get("failed") or {}
            for i, lab in enumerate(self.tab_labels):
                page = PAGE_ORDER[i]
                selected = (i == self.page_index)
                if page in fails:
                    color = NSColor.systemOrangeColor()
                elif selected:
                    color = NSColor.labelColor()
                else:
                    color = NSColor.tertiaryLabelColor()
                lab.setTextColor_(color)
                lab.setFont_(NSFont.boldSystemFontOfSize_(TAB_FONT) if selected
                             else NSFont.systemFontOfSize_(TAB_FONT))
            self.content_view.selected = self.page_index
            self.content_view.setNeedsDisplay_(True)

            if force_image:
                self._img_mtime = None
            self.reload_image(force=force_image)

        def reload_image(self, force=False):
            """页面 PNG 或缩放因子变了才重新解码（每 30 秒 stat 一次，开销可忽略）。"""
            name = PAGE_ORDER[self.page_index]
            path = os.path.join(PAGES_DIR, name)
            try:
                mtime = os.path.getmtime(path)
            except OSError:
                mtime = None

            # 用面板实际所在屏幕的缩放，而不是 window.backingScaleFactor：
            # 窗口先在另一块屏创建、随后移过来时，后者会停在旧值上。
            scale = getattr(self, "_backing_scale", None) or \
                float(NSScreen.mainScreen().backingScaleFactor())

            # scale 必须参与判断：否则从 1x 屏换到 2x 屏会继续复用 1x 缩略图
            if (not force and path == self._img_path
                    and mtime == self._img_mtime and scale == self._img_scale):
                return
            self._img_path, self._img_mtime, self._img_scale = path, mtime, scale

            img = None
            if mtime:
                g = getattr(self, "geo", GEO)
                target = scaled_page_png(path, g.IMG_W, g.IMG_H, scale) or path
                img = NSImage.alloc().initWithContentsOfFile_(target)
                if img is not None:
                    # 尺寸按点数声明，视图 1:1 画，不再经过第二次插值
                    img.setSize_(NSMakeSize(g.IMG_W, g.IMG_H))
            self.image_view.setImage_(img)
            self.empty_label.setHidden_(img is not None)

        # ── 交互 ─────────────────────────────
        def tabClicked_(self, sender):
            idx = int(sender.tag())
            dbg("tabClicked idx=%d" % idx)
            if 0 <= idx < len(PAGE_ORDER):
                self.page_index = idx
                self.update_popover(force_image=True)

        def actReload_(self, _sender):
            self.update_popover(force_image=True)

        def actMore_(self, sender):
            menu = NSMenu.alloc().init()
            for title, sel in (("立即重新渲染", "actRender:"),
                               ("打开项目目录", "actFolder:"),
                               ("打开日志", "actLog:"),
                               ("在浏览器中打开", "actPreview:")):
                it = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(title, sel, "")
                it.setTarget_(self)
                menu.addItem_(it)
            menu.addItem_(NSMenuItem.separatorItem())
            it = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                "退出菜单栏图标", "actQuit:", "")
            it.setTarget_(self)
            menu.addItem_(it)
            NSMenu.popUpContextMenu_withEvent_forView_(
                menu, NSApplication.sharedApplication().currentEvent(), sender)

        def actRender_(self, _sender):
            subprocess.Popen([sys.executable, os.path.join(ROOT, "bin", "render_all.py")],
                             cwd=ROOT, start_new_session=True,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            # 连读 60 秒：额度/待办/时间线几秒就好，日程页慢但也会逐步刷新
            self._pending_reloads = 12
            if self._reload_timer is None:
                self._reload_timer = NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
                    5.0, self, "tickReload:", None, True)

        def tickReload_(self, timer):
            self._pending_reloads -= 1
            self.update_popover(force_image=True)
            if self._pending_reloads <= 0:
                timer.invalidate()
                self._reload_timer = None

        def actPreview_(self, _sender):
            NSWorkspace.sharedWorkspace().openURL_(
                NSURL.URLWithString_(f"http://127.0.0.1:{DASH_PORT}/"))

        def actFolder_(self, _sender):
            NSWorkspace.sharedWorkspace().openURL_(NSURL.fileURLWithPath_(ROOT))

        def actLog_(self, _sender):
            for path in (RENDER_LOG, SERVER_LOG):
                if os.path.exists(path):
                    NSWorkspace.sharedWorkspace().openURL_(
                        NSURL.fileURLWithPath_(path))
                    break

        def actQuit_(self, _sender):
            self.hide_panel()
            try:
                os.unlink(PID_FILE)
            except OSError:
                pass
            NSApplication.sharedApplication().terminate_(None)

    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)   # 不占 Dock
    delegate = MenubarApp.alloc().init()
    app.setDelegate_(delegate)
    app.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
