#!/usr/bin/env python3
"""ClawdBuddy on your screen: the desk mascot in a small always-on-top window.

    python webbuddy.py                    start server + window in the screen corner
    python webbuddy.py --no-window        only the server (open http://127.0.0.1:8787)
    python webbuddy.py --christmas        Santa hat + snow (switches live if already running)
    python webbuddy.py --regular          no Christmas decorations (also switches live)
    python webbuddy.py --install-startup  start automatically when you log in (Windows)
    python webbuddy.py --uninstall-startup

It receives the same /usage and /event messages as the ESP32 (pc/deskbuddy.py
sends to both) and streams them to the page. Closing the window stops it.
Standard library only.
"""
import argparse
import json
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
PORT = int(os.environ.get("CLAWDBUDDY_WEB_PORT", "8787"))
TITLE = "ClawdBuddy"
APP_DIR = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "ClawdBuddy"
STATIC = {"/": "index.html", "/index.html": "index.html", "/buddy.js": "buddy.js", "/font.js": "font.js"}
DEFAULT_CONFIG = {
    "place": "Almaty", "latitude": 43.2295, "longitude": 76.8374,
    "night_start": 23, "night_end": 7,
    "scale": 3,                 # window size = 128x64 OLED pixels * scale
    "corner": "bottom-right",   # bottom-right | bottom-left | top-right | top-left
    "margin": 12,               # gap to the screen edge (in 100%-scale pixels)
    "margin_top": None,         # gap at the top edge; default = margin
}


THEME = {}  # live overrides from --christmas / --regular, e.g. {"christmas": True}


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    try:
        cfg.update(json.loads((HERE / "config.json").read_text(encoding="utf-8")))
    except (OSError, ValueError):
        pass
    cfg.update(THEME)
    return cfg


def log(*args):
    try:
        APP_DIR.mkdir(parents=True, exist_ok=True)
        with open(APP_DIR / "webbuddy.log", "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + " ".join(map(str, args)) + "\n")
    except OSError:
        pass


# ---------------------------------------------------------------- server
class Hub:
    """Keeps the latest usage + event and fans messages out to open pages."""

    def __init__(self):
        self.lock = threading.Lock()
        self.clients = []
        self.usage = {}
        self.last_event = None  # (time, data)

    def publish(self, kind, data):
        with self.lock:
            if kind == "usage":
                for k in ("five_hour", "seven_day"):
                    if isinstance(data.get(k), dict):
                        self.usage[k] = data[k]
            elif kind == "event":
                self.last_event = (time.time(), data)
            msg = json.dumps({"kind": kind, "data": data})
            for q in self.clients:
                q.put(msg)

    def subscribe(self):
        q = queue.Queue()
        with self.lock:
            self.clients.append(q)
            if self.usage:
                q.put(json.dumps({"kind": "usage", "data": self.usage}))
            # replay the current activity so a freshly opened page catches up
            if self.last_event and still_relevant(self.last_event[1]):
                q.put(json.dumps({"kind": "event", "data": self.last_event[1]}))
        return q

    def unsubscribe(self, q):
        with self.lock:
            if q in self.clients:
                self.clients.remove(q)


def still_relevant(ev):
    """Is a saved event still worth showing? (age from its own timestamp)"""
    age = time.time() - ev.get("ts", 0) / 1000
    if ev.get("type") == "done":
        return age < 8            # the celebration lasts 8 s
    if ev.get("type") == "idle":
        return False
    return age < 10 * 60          # working/waiting: the page times these out after 10 min


def load_snapshots(hub):
    """Catch up on what Claude Code did while no buddy was running."""
    tmp = tempfile.gettempdir()
    try:
        with open(os.path.join(tmp, "deskbuddy_last_usage.json"), encoding="utf-8") as f:
            usage = json.load(f)
        if isinstance(usage, dict):
            hub.usage.update({k: v for k, v in usage.items() if k in ("five_hour", "seven_day")})
    except (OSError, ValueError):
        pass
    try:
        with open(os.path.join(tmp, "deskbuddy_last_event.json"), encoding="utf-8") as f:
            ev = json.load(f)
        if isinstance(ev, dict):
            hub.last_event = (ev.get("ts", 0) / 1000, ev)
    except (OSError, ValueError):
        pass


HUB = Hub()
VIEWPORT = {"event": threading.Event(), "data": None}
QUIT = threading.Event()                 # set by POST /window {"cmd": "close"} (Esc, --stop)
WINDOW_CMDS = queue.Queue()              # drag / resize / grow / shrink / reset, sent by the page


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in STATIC:
            name = STATIC[path]
            ctype = "text/html; charset=utf-8" if name.endswith(".html") else "text/javascript"
            self._send(200, (HERE / name).read_bytes(), ctype)
        elif path == "/config":
            self._send(200, json.dumps(load_config()))
        elif path == "/state":
            with HUB.lock:
                ev = HUB.last_event[1] if HUB.last_event else None
                self._send(200, json.dumps({"usage": HUB.usage, "last_event": ev, "pages": len(HUB.clients)}))
        elif path == "/events":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            q = HUB.subscribe()
            try:
                while True:
                    try:
                        msg = q.get(timeout=15)
                        self.wfile.write(f"data: {msg}\n\n".encode())
                    except queue.Empty:
                        self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
            except OSError:
                pass
            finally:
                HUB.unsubscribe(q)
        else:
            self._send(404, '{"error":"not found"}')

    def do_POST(self):
        if self.path.split("?")[0] == "/window":   # window controls from the page, or --stop
            try:
                n = int(self.headers.get("Content-Length", 0))
                data = json.loads(self.rfile.read(n) or b"{}")
                cmd = data.get("cmd")
            except (ValueError, AttributeError):
                data, cmd = {}, None
            if cmd == "close":
                QUIT.set()
            elif cmd in ("drag", "resize", "grow", "shrink", "reset"):
                WINDOW_CMDS.put(data)
            self._send(200, '{"ok":true}')
            return
        path = self.path.split("?")[0]
        if path not in ("/usage", "/event", "/viewport", "/theme"):
            self._send(404, '{"error":"not found"}')
            return
        try:
            n = int(self.headers.get("Content-Length", 0))
            data = json.loads(self.rfile.read(n) or b"{}")
            if not isinstance(data, dict):
                raise ValueError
        except ValueError:
            self._send(400, '{"error":"bad json"}')
            return
        if path == "/viewport":
            VIEWPORT["data"] = data
            VIEWPORT["event"].set()
        elif path == "/theme":
            THEME.update({k: v for k, v in data.items() if k == "christmas"})
            HUB.publish("config", dict(THEME))
        elif path == "/usage":
            HUB.publish("usage", data.get("rate_limits", data))
        else:
            HUB.publish("event", data)
        self._send(200, '{"ok":true}')


class Server(ThreadingHTTPServer):
    # On Windows SO_REUSEADDR lets a second copy bind the same port, so
    # "already running" would go unnoticed. Claim the port exclusively.
    allow_reuse_address = os.name != "nt"

    def server_bind(self):
        import socket
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def start_server():
    srv = Server(("127.0.0.1", PORT), Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


# ---------------------------------------------------------------- window (Windows)
def find_browser():
    candidates = [
        os.path.expandvars(r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"),
        os.path.expandvars(r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe"),
        os.path.expandvars(r"%ProgramFiles%\Google\Chrome\Application\chrome.exe"),
        os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
    ]
    for c in candidates:
        if os.path.isfile(c):
            return c
    return shutil.which("msedge") or shutil.which("chrome") or shutil.which("google-chrome")


def reserve_autohide_taskbar(work):
    """An auto-hiding taskbar isn't excluded from the work area, so it would slide up
    over the window. Keep its space free anyway so the buddy sits just above it."""
    import ctypes
    from ctypes import wintypes

    class APPBARDATA(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("hWnd", wintypes.HWND), ("uCallbackMessage", wintypes.UINT),
                    ("uEdge", wintypes.UINT), ("rc", wintypes.RECT), ("lParam", wintypes.LPARAM)]

    abd = APPBARDATA(cbSize=ctypes.sizeof(APPBARDATA))
    shell32 = ctypes.windll.shell32
    if not shell32.SHAppBarMessage(4, ctypes.byref(abd)) & 1:       # ABM_GETSTATE, ABS_AUTOHIDE
        return
    if not shell32.SHAppBarMessage(5, ctypes.byref(abd)):           # ABM_GETTASKBARPOS
        return
    r = abd.rc
    size_v, size_h = r.bottom - r.top, r.right - r.left
    edge = abd.uEdge                     # 0 left, 1 top, 2 right, 3 bottom
    if edge == 3: work.bottom -= size_v
    elif edge == 1: work.top += size_v
    elif edge == 0: work.left += size_h
    elif edge == 2: work.right -= size_h


def run_window(cfg):
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)   # work in real pixels
    except (AttributeError, OSError):
        pass

    browser = find_browser()
    if not browser:
        import webbrowser
        log("no Edge/Chrome found, opening default browser")
        webbrowser.open(f"http://127.0.0.1:{PORT}/")
        while not QUIT.wait(1):
            pass
        return

    EnumProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def find_windows():
        found = []

        def cb(hwnd, _):
            if user32.IsWindowVisible(hwnd):
                buf = ctypes.create_unicode_buffer(256)
                user32.GetWindowTextW(hwnd, buf, 256)
                cls = ctypes.create_unicode_buffer(64)
                user32.GetClassNameW(hwnd, cls, 64)
                if buf.value == TITLE and cls.value.startswith("Chrome_WidgetWin"):
                    found.append(hwnd)
            return True

        user32.EnumWindows(EnumProc(cb), 0)
        return found

    # A window left over from an earlier run (its launcher was stopped) is
    # adopted: the page reconnects to this server by itself. Extra copies close.
    existing = find_windows()
    for extra in existing[1:]:
        user32.PostMessageW(extra, 0x0010, 0, 0)          # WM_CLOSE
    if existing:
        hwnd = existing[0]
        log("adopted existing window")             # it re-reports its size on reconnect
    else:
        # Uses your normal browser profile: a fresh profile would show first-run popups.
        subprocess.Popen([browser, f"--app=http://127.0.0.1:{PORT}/", "--window-size=420,250"])
        hwnd = None
        for _ in range(150):                  # wait up to 15 s for the window
            found = find_windows()
            if found:
                hwnd = found[0]
                break
            time.sleep(0.1)
    if not hwnd:
        log("window never appeared")
        return

    # ---- dock the browser window into our own frameless window ----
    # Edge always draws a title bar on its app windows. We put the page inside a plain
    # window of our own and push Edge's title bar above it, out of sight.
    # Controls (sent by the page to /window): drag = move, corner handles / wheel / +/- = resize,
    # Home = back to the corner, the x button / Esc / taskbar "Close window" = quit.
    LRESULT = ctypes.c_ssize_t
    WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
    user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.DefWindowProcW.restype = LRESULT
    user32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                                       ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                       wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID]
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.SetParent.argtypes = [wintypes.HWND, wintypes.HWND]
    user32.SetParent.restype = wintypes.HWND
    user32.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
    user32.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
    user32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
    user32.SendMessageTimeoutW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
                                           wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t)]
    user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.MonitorFromPoint.argtypes = [wintypes.POINT, wintypes.DWORD]
    user32.MonitorFromPoint.restype = wintypes.HMONITOR

    HWND_TOPMOST = wintypes.HWND(-1)
    SWP_NOSIZE, SWP_NOMOVE, SWP_NOZORDER, SWP_NOACTIVATE, SWP_SHOWWINDOW = 0x1, 0x2, 0x4, 0x10, 0x40
    WM_CLOSE, WM_SETFOCUS = 0x0010, 0x0007
    work = wintypes.RECT()
    user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(work), 0)   # SPI_GETWORKAREA
    reserve_autohide_taskbar(work)
    chrome = hwnd

    def rect(h):
        r = wintypes.RECT()
        user32.GetWindowRect(h, ctypes.byref(r))
        return r

    def find_page():
        pages = []

        def cb(child, _):
            buf = ctypes.create_unicode_buffer(64)
            user32.GetClassNameW(child, buf, 64)
            if buf.value == "Chrome_RenderWidgetHostHWND":
                pages.append(child)
            return True

        user32.EnumChildWindows(chrome, EnumProc(cb), 0)
        return pages[0] if pages else None

    VIEWPORT["event"].wait(10)            # page loaded
    page = None
    for _ in range(100):
        page = find_page()
        if page:
            break
        time.sleep(0.1)
    if not page:
        log("page area not found, leaving the normal window")
        while user32.IsWindow(chrome) and not QUIT.wait(1):
            pass
        return

    # where to put it: the last spot the user moved it to, else the configured corner
    state_file = APP_DIR / "window.json"
    geo = {"scale": float(cfg["scale"]), "x": None, "y": None}
    try:
        saved = json.loads(state_file.read_text(encoding="utf-8"))
        probe = wintypes.POINT(int(saved["x"]) + 20, int(saved["y"]) + 10)
        if user32.MonitorFromPoint(probe, 0):           # still on a connected screen
            geo.update(scale=float(saved["scale"]), x=int(saved["x"]), y=int(saved["y"]))
    except (OSError, ValueError, KeyError, TypeError):
        pass

    def size_for(scale, dpi):
        w = round(128 * scale * dpi / 96)
        return w, w // 2

    def corner_xy(w, h, dpi):
        m = round(cfg["margin"] * dpi / 96)
        mt = m if cfg.get("margin_top") is None else round(cfg["margin_top"] * dpi / 96)
        corner = cfg["corner"]
        x = work.left + m if "left" in corner else work.right - w - m
        y = work.top + mt if "top" in corner else work.bottom - h - m
        return x, y

    def on_message(h, msg, wp, lp):
        if msg == WM_CLOSE:               # taskbar "Close window"
            QUIT.set()
            return 0
        if msg == WM_SETFOCUS and user32.IsWindow(chrome):
            user32.SetFocus(chrome)       # keys go to the page (Esc, +/-)
            return 0
        return user32.DefWindowProcW(h, msg, wp, lp)

    proc = WNDPROC(on_message)            # keep a reference: Windows calls into it

    class WNDCLASSW(ctypes.Structure):
        _fields_ = [("style", wintypes.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
                    ("cbWndExtra", ctypes.c_int), ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HICON),
                    ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HBRUSH),
                    ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR)]

    inst = ctypes.windll.kernel32.GetModuleHandleW(None)
    ctypes.windll.gdi32.GetStockObject.restype = wintypes.HGDIOBJ
    wc = WNDCLASSW(0, proc, 0, 0, inst, None, None, ctypes.windll.gdi32.GetStockObject(4),   # BLACK_BRUSH
                   None, TITLE + "Host")
    user32.RegisterClassW(ctypes.byref(wc))

    WS_POPUP, WS_CHILD, WS_CAPTION, WS_THICKFRAME = 0x80000000, 0x40000000, 0x00C00000, 0x00040000
    host = user32.CreateWindowExW(0x8, TITLE + "Host", TITLE, WS_POPUP | 0x02000000,   # TOPMOST, CLIPCHILDREN
                                  0, 0, 10, 10, None, None, inst, None)

    def save():
        r = rect(host)
        try:
            APP_DIR.mkdir(parents=True, exist_ok=True)
            state_file.write_text(json.dumps({"x": r.left, "y": r.top, "scale": geo["scale"]}), encoding="utf-8")
        except OSError:
            pass

    def apply_geometry(anchor=""):
        """Size/move our window; anchor keeps that side ("r" right, "b" bottom) in place."""
        dpi = user32.GetDpiForWindow(host) or 96
        w, h = size_for(geo["scale"], dpi)
        if geo["x"] is None:
            geo["x"], geo["y"] = corner_xy(w, h, dpi)
        else:
            r = rect(host)
            if "r" in anchor:
                geo["x"] = r.right - w
            if "b" in anchor:
                geo["y"] = r.bottom - h
        if geo.get("docked") and user32.IsWindow(page):
            # Resize Edge in the same step. Until it has redrawn at the new size, keep the
            # old picture against the edges that stay put, so the fixed corner never wobbles.
            hr, cr, pr = rect(host), rect(chrome), rect(page)
            old_w, old_h = pr.right - pr.left, pr.bottom - pr.top
            left = w - old_w if "r" in anchor else 0
            top = h - old_h if "b" in anchor else 0
            user32.MoveWindow(chrome, left - (pr.left - cr.left), top - (pr.top - cr.top),
                              w + (cr.right - cr.left) - (hr.right - hr.left),
                              h + (cr.bottom - cr.top) - (hr.bottom - hr.top), False)
        user32.SetWindowPos(host, HWND_TOPMOST, geo["x"], geo["y"], w, h, SWP_SHOWWINDOW | SWP_NOACTIVATE)
        return w, h

    # borrow Edge's icon for our taskbar button
    icon = ctypes.c_size_t(0)
    for kind in (1, 0):                   # ICON_BIG, ICON_SMALL
        if user32.SendMessageTimeoutW(chrome, 0x007F, kind, 0, 0x2, 500, ctypes.byref(icon)) and icon.value:
            user32.SendMessageW(host, 0x0080, kind, icon.value)   # WM_SETICON

    cr, pr = rect(chrome), rect(page)
    off_x, off_y = pr.left - cr.left, pr.top - cr.top
    extra_w = (cr.right - cr.left) - (pr.right - pr.left)
    extra_h = (cr.bottom - cr.top) - (pr.bottom - pr.top)
    style = user32.GetWindowLongPtrW(chrome, -16) & 0xFFFFFFFF
    style = (style & ~(WS_POPUP | WS_CAPTION | WS_THICKFRAME)) | WS_CHILD
    user32.SetWindowLongPtrW(chrome, -16, style - (1 << 32) if style >= 1 << 31 else style)
    user32.SetWindowLongPtrW(chrome, -20, user32.GetWindowLongPtrW(chrome, -20) & ~0x8)    # not TOPMOST
    user32.SetParent(chrome, host)
    w, h = apply_geometry()
    user32.MoveWindow(chrome, -off_x, -off_y, w + extra_w, h + extra_h, True)
    geo["docked"] = True
    log(f"docked without title bar: page {w}x{h} at {geo['x']},{geo['y']}")

    def fit():
        """Keep the page exactly filling our window (Edge's title bar stays above it)."""
        nonlocal page
        if not user32.IsWindow(page):
            page = find_page()
            if not page:
                return
        hr, pr, cr = rect(host), rect(page), rect(chrome)
        dx, dy = pr.left - hr.left, pr.top - hr.top
        dw = (pr.right - pr.left) - (hr.right - hr.left)
        dh = (pr.bottom - pr.top) - (hr.bottom - hr.top)
        # At 125%/150% display scaling Edge rounds the page size by a pixel either way;
        # chasing that makes it jitter, so only fix the size when it's clearly off.
        if abs(dw) <= 2 and abs(dh) <= 2:
            dw = dh = 0
        if dx or dy or dw or dh:
            user32.MoveWindow(chrome, cr.left - hr.left - dx, cr.top - hr.top - dy,
                              (cr.right - cr.left) - dw, (cr.bottom - cr.top) - dh, True)

    msg = wintypes.MSG()

    def pump():
        while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):   # PM_REMOVE
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

    def drag(grab):
        """Follow the mouse while the left button stays down, keeping the grabbed spot under it."""
        pt, r = wintypes.POINT(), rect(host)
        user32.GetCursorPos(ctypes.byref(pt))
        try:
            gx, gy = int(grab["gx"]), int(grab["gy"])   # where it was pressed, in page pixels
        except (KeyError, TypeError, ValueError):
            gx, gy = pt.x - r.left, pt.y - r.top
        while user32.GetAsyncKeyState(0x01) & 0x8000:                  # VK_LBUTTON
            user32.GetCursorPos(ctypes.byref(pt))
            geo["x"], geo["y"] = pt.x - gx, pt.y - gy
            user32.SetWindowPos(host, None, geo["x"], geo["y"], 0, 0, SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE)
            pump()
            time.sleep(0.01)
        save()

    def resize(step):
        old = geo["scale"]
        geo["scale"] = min(10.0, max(1.0, round((old + 0.5 * step) * 2) / 2))
        if geo["scale"] == old:
            return
        r = rect(host)
        anchor = ("r" if r.left + r.right > work.left + work.right else "") + \
                 ("b" if r.top + r.bottom > work.top + work.bottom else "")
        apply_geometry(anchor)            # grow away from the nearest screen edges
        settle(0.4)
        save()

    # Resizing shows an outline and resizes the page once, on release. Resizing Edge live
    # makes it jitter: it always redraws a moment after each size change.
    user32.SetLayeredWindowAttributes.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_ubyte, wintypes.DWORD]
    ctypes.windll.gdi32.CreateSolidBrush.restype = wintypes.HBRUSH
    ghost_proc = WNDPROC(lambda h, m, w, l: user32.DefWindowProcW(h, m, w, l))
    ghost_wc = WNDCLASSW(0, ghost_proc, 0, 0, inst, None, None,
                         ctypes.windll.gdi32.CreateSolidBrush(0xF0C878),   # light blue (BGR)
                         None, TITLE + "Outline")
    user32.RegisterClassW(ctypes.byref(ghost_wc))

    def resize_drag(corner):
        """Drag a corner handle: the opposite corner stays put, the shape stays 2:1."""
        anchor = ("r" if "l" in corner else "") + ("b" if "t" in corner else "")
        r = rect(host)
        dpi = user32.GetDpiForWindow(host) or 96
        k = dpi / 96
        # LAYERED | TRANSPARENT (clicks pass through) | TOPMOST | TOOLWINDOW | NOACTIVATE
        ghost = user32.CreateWindowExW(0x80000 | 0x20 | 0x8 | 0x80 | 0x08000000, TITLE + "Outline", None,
                                       WS_POPUP, 0, 0, 1, 1, None, None, inst, None)
        user32.SetLayeredWindowAttributes(ghost, 0, 90, 0x2)               # LWA_ALPHA
        scale, pt = geo["scale"], wintypes.POINT()
        while user32.GetAsyncKeyState(0x01) & 0x8000:                  # VK_LBUTTON
            user32.GetCursorPos(ctypes.byref(pt))
            w = (r.right - pt.x) if "l" in corner else (pt.x - r.left)
            h = (r.bottom - pt.y) if "t" in corner else (pt.y - r.top)
            scale = min(10.0, max(1.0, round(max(w / (128 * k), h / (64 * k)), 1)))
            gw, gh = size_for(scale, dpi)
            gx = r.right - gw if "r" in anchor else r.left
            gy = r.bottom - gh if "b" in anchor else r.top
            user32.SetWindowPos(ghost, HWND_TOPMOST, gx, gy, gw, gh, SWP_SHOWWINDOW | SWP_NOACTIVATE)
            pump()
            time.sleep(0.01)
        if scale != geo["scale"]:
            geo["scale"] = scale
            apply_geometry(anchor)
            settle(0.4)
        user32.DestroyWindow(ghost)
        fit()
        save()

    def settle(timeout=0.15):
        """Wait until the page has been laid out at the window's new size."""
        end = time.time() + timeout
        while time.time() < end:
            pump()
            hr, pr = rect(host), rect(page) if user32.IsWindow(page) else rect(host)
            if abs((pr.right - pr.left) - (hr.right - hr.left)) <= 2 and                abs((pr.bottom - pr.top) - (hr.bottom - hr.top)) <= 2:
                fit()                     # snap the page exactly into place
                return
            time.sleep(0.001)

    last_top = 0.0
    while user32.IsWindow(chrome) and not QUIT.is_set():
        pump()
        try:
            req = WINDOW_CMDS.get_nowait()
        except queue.Empty:
            req = {}
        cmd = req.get("cmd")
        if cmd == "drag":
            drag(req)
        elif cmd == "resize":
            resize_drag(str(req.get("corner", "tl")))
        elif cmd in ("grow", "shrink"):
            try:
                steps = max(1, min(20, int(req.get("steps", 1))))
            except (TypeError, ValueError):
                steps = 1
            resize(steps if cmd == "grow" else -steps)
        elif cmd == "reset":
            geo.update(scale=float(cfg["scale"]), x=None, y=None)
            apply_geometry()
            try:
                state_file.unlink()
            except OSError:
                pass
        fit()
        if time.time() - last_top > 2:    # stay on top (some apps steal it)
            user32.SetWindowPos(host, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)
            last_top = time.time()
        QUIT.wait(0.03)

    if user32.IsWindow(chrome):           # closing: shut the Edge window, then ours
        user32.PostMessageW(chrome, WM_CLOSE, 0, 0)
        for _ in range(100):
            pump()
            if not user32.IsWindow(chrome):
                break
            time.sleep(0.02)
    user32.DestroyWindow(host)
    log("window closed, exiting")


# ---------------------------------------------------------------- autostart (Windows)
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def startup(install):
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if install:
            pyw = Path(sys.executable).with_name("pythonw.exe")
            exe = pyw if pyw.exists() else Path(sys.executable)
            winreg.SetValueEx(k, TITLE, 0, winreg.REG_SZ, f'"{exe}" "{Path(__file__).resolve()}"')
            print("ClawdBuddy will start when you log in.")
        else:
            try:
                winreg.DeleteValue(k, TITLE)
            except FileNotFoundError:
                pass
            print("ClawdBuddy removed from startup.")


def switch_theme():
    import urllib.request
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{PORT}/theme", data=json.dumps(THEME).encode(),
                                     headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=2).read()
        log(f"switched running ClawdBuddy to {THEME}")
        return True
    except OSError:
        return False


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--no-window", action="store_true")
    ap.add_argument("--stop", action="store_true", help="close a running copy")
    theme = ap.add_mutually_exclusive_group()
    theme.add_argument("--christmas", action="store_true", help="Santa hat + snow")
    theme.add_argument("--regular", action="store_true", help="no Christmas decorations")
    ap.add_argument("--install-startup", action="store_true")
    ap.add_argument("--uninstall-startup", action="store_true")
    a = ap.parse_args()

    if a.stop:                            # close a running copy
        import urllib.request
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{PORT}/window", data=b'{"cmd": "close"}', method="POST")
            urllib.request.urlopen(req, timeout=3).read()
            print(f"{TITLE} closed.")
        except OSError:
            print(f"{TITLE} isn't running.")
        return

    if a.install_startup or a.uninstall_startup:
        startup(a.install_startup)
        return

    if a.christmas or a.regular:
        THEME["christmas"] = bool(a.christmas)
    try:
        start_server()
    except OSError:
        if THEME and switch_theme():      # already running: switch it live
            return
        log(f"port {PORT} busy - is ClawdBuddy already running?")
        sys.exit(f"Port {PORT} is busy - ClawdBuddy is probably already running.")
    load_snapshots(HUB)
    log(f"server on http://127.0.0.1:{PORT} (caught up: usage={bool(HUB.usage)}, "
        f"event={HUB.last_event[1].get('type') + '/' + str(HUB.last_event[1].get('task')) if HUB.last_event else None})")

    if a.no_window or os.name != "nt":
        print(f"ClawdBuddy running at http://127.0.0.1:{PORT}/  (Ctrl+C to stop)")
        try:
            while not QUIT.wait(1):
                pass
        except KeyboardInterrupt:
            return
    run_window(load_config())


if __name__ == "__main__":
    main()
