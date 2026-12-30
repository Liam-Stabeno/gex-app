"""
GEX Dash desktop: a control panel that pops the dashboard's panels out into their own
Windows windows.

GEXDash.exe opens the control panel only. Its buttons open a panel of the dashboard page
(?panel=price | gex | rolling | ddoi, or the whole page), or one chart (gex0: the 0DTE GEX,
gexlater: the dated one with its slider, charm, flow: the /flow page of 0DTE contracts
bought / sold by strike, big: the /big_picture page of daily candles and the areas where past
days line up) in its own window, or bring that window to the
front when it's already open; ✕ closes one. '+ Rolling chart' opens one more single rolling
profile chart every click (?panel=rp1&inst=N: its own time frame and Volume / Flow GEX,
kept per number). Closing the control panel closes them all. Each window (the control panel
too) has a pin, KEEP ON TOP, that keeps it above every other window, remembered with its place. A second GEXDash.exe brings the open control panel forward instead of starting
another. Each window's place and size (and maximized) are remembered, per panel, in
%APPDATA%\\GEXDash\\windows.json; a place on a monitor that's gone falls back to the default.

The windows show the dashboard server that is already running (Task Scheduler starts it at
6:14 AM PT): closing them stops nothing, and page changes show on a refresh (F5). When it
isn't running the control panel shows Start server, which runs that same scheduled task.

  GEXDash.exe               the control panel
  GEXDash.exe price gex     the control panel, and those opened
  GEXDash.exe --selftest out.json   all of it off-screen (no focus taken, places not saved):
                                    click every button, check each window drew its panel,
                                    write the result, close. A check after a build, safe
                                    mid-session

Build the .exe: desktop\\build.bat  ->  desktop\\dist\\GEXDash.exe
From source:    desktop\\.venv\\Scripts\\python.exe desktop\\gexdash.py
"""
import ctypes
import json
import os
import subprocess
import sys
import threading
import time
import urllib.request

import webview

SERVER = os.environ.get('GEXDASH_URL', 'http://127.0.0.1:5000')
CONTROL = 'control'
CONTROL_TITLE = 'GEX Dash'      # found by a second GEXDash.exe, to bring it forward
PANELS = {   # panel: (window title, default x, y, width, height); 'all' = the whole page
    'price':   ('GEX Dash · Price',           40,  40, 1400, 820),
    'gex':     ('GEX Dash · GEX',             80,  80, 1400, 820),
    'rolling': ('GEX Dash · Rolling profile', 120, 120, 1400, 760),
    'ddoi':    ('GEX Dash · Dealer OI',       160, 160, 1100, 760),
    'all':     ('GEX Dash · Dashboard',       200, 60, 1500, 900),
    'gex0':    ('GEX Dash · 0DTE GEX',        60, 100, 760, 820),
    'gexlater': ('GEX Dash · Later GEX',      120, 100, 760, 820),
    'charm':   ('GEX Dash · Charm map',       180, 100, 620, 760),
    'flow':    ('GEX Dash · 0DTE flow',       100, 60, 1500, 900),
    'big':     ('GEX Dash · Big picture',     140, 60, 1500, 900),
}
PAGES = {'all': '/', 'flow': '/flow', 'big': '/big_picture'}   # a panel that's its own page; the rest are /?panel=<name>
LABELS = {'price': 'Price', 'gex': 'GEX', 'rolling': 'Rolling profile', 'ddoi': 'Dealer OI', 'all': 'Whole dashboard',
          'gex0': '0DTE GEX', 'gexlater': 'Later GEX (date slider)', 'charm': 'Charm map',
          'flow': '0DTE flow (bought / sold)', 'big': 'Big picture'}
SINGLES = ('big', 'gex0', 'gexlater', 'charm', 'flow')  # under SINGLE CHARTS in the panel; 'Open all' opens the first four
SOLO = 'rp1'                    # single rolling profile charts: windows 'rp1-1', 'rp1-2', ...
SOLO_TITLE = 'GEX Dash · Rolling chart {n}'
SOLO_PLACE = lambda n: (240 + 30 * (n - 1), 80 + 30 * (n - 1), 520, 760)
CONTROL_PLACE = (1500, 40, 300, 600)
HOME = os.path.join(os.environ.get('APPDATA') or os.path.expanduser('~'), 'GEXDash')
STATE = os.path.join(HOME, 'windows.json')
SAVE_EVERY_SEC = 1.0
BACKGROUND = '#0a0a0f'          # the page's own, so a window never flashes white
MUTEX = 'Local\\GEXDashControlPanel'
START_TASK = 'GEXDashboard'     # the 6:14 scheduled task (start.bat runs it too)
START_WAIT_SEC = 60             # Start server waits this long for the server to answer
LOGIN_CHECK_SEC = 30            # the control panel's Schwab login note: read this often
# the app's own folder: GEXDash.exe sits in <app>\desktop\dist, gexdash.py in <app>\desktop
PROJECT = os.path.dirname(os.path.dirname(os.path.dirname(sys.executable)) if getattr(sys, 'frozen', False)
                          else os.path.dirname(os.path.abspath(__file__)))
user32 = ctypes.windll.user32
_mutex = None                  # held while the control panel is open (already_running)

# shown while the server isn't up yet (before 6:14 AM, or mid-restart); loads the panel
# as soon as it answers
WAITING = """<html><body style="background:#0a0a0f;color:#9a9aac;font:14px 'Courier New',monospace;
display:flex;align-items:center;justify-content:center;height:100vh;margin:0">
<div>Waiting for the dashboard server at {server} &hellip;<br><small>(Task Scheduler starts it at 6:14 AM PT)</small></div>
<script>
setInterval(() => fetch('{server}/api/rtd/status', {{mode: 'no-cors'}})
    .then(() => location.replace('{url}')).catch(() => {{}}), 3000);
</script></body></html>"""

PANEL_HTML = """<!doctype html><html><head><meta charset="utf-8"><style>
  body { background: #0a0a0f; color: #e0e0e0; font: 12px 'Courier New', monospace; margin: 0; padding: 14px;
         user-select: none; }
  h1 { font-size: 15px; letter-spacing: 4px; color: #00d4ff; margin: 0 0 2px; display: flex; align-items: center; }
  #pin { margin-left: auto; background: #12121a; color: #6f6f82; border: 1px solid #2a2a3e; border-radius: 5px;
         font: 11px 'Courier New', monospace; padding: 3px 7px; cursor: pointer; letter-spacing: 0; }
  #pin.on { color: #00d4ff; border-color: #00d4ff; }
  .srv { font-size: 10px; color: #8a8a9c; margin-bottom: 12px; overflow-wrap: anywhere; }
  .srv b { color: #ff4466; }  .srv b.up { color: #00ff88; }
  .row { display: flex; gap: 6px; margin-bottom: 7px; }
  .open { flex: 1; text-align: left; background: #12121a; color: #d8d8e4; border: 1px solid #2a2a3e; border-radius: 5px;
          font: 13px 'Courier New', monospace; padding: 9px 10px; cursor: pointer; display: flex; align-items: center; gap: 8px; }
  .open:hover { border-color: #00d4ff; color: #fff; }
  .dot { width: 8px; height: 8px; border-radius: 50%; background: #2a2a3a; flex-shrink: 0; }
  .on .dot { background: #00ff88; box-shadow: 0 0 6px #00ff8899; }
  .on .open { border-color: #1f5c40; }
  .x { width: 30px; background: #12121a; color: #6f6f82; border: 1px solid #2a2a3e; border-radius: 5px; cursor: pointer;
       font: 13px 'Courier New', monospace; visibility: hidden; }
  .on .x { visibility: visible; }  .x:hover { color: #ff4466; border-color: #ff4466; }
  .all { display: flex; gap: 6px; margin-top: 12px; }
  .all button { flex: 1; background: #0d1b24; color: #00d4ff; border: 1px solid #00d4ff66; border-radius: 5px;
                font: 12px 'Courier New', monospace; padding: 7px; cursor: pointer; }
  .all button:hover { border-color: #00d4ff; }
  #start { display: none; width: 100%; background: #0d2418; color: #00ff88; border: 1px solid #00ff8866; border-radius: 5px;
           font: 12px 'Courier New', monospace; padding: 7px; cursor: pointer; margin: -4px 0 12px; }
  #start.show { display: block; }  #start:hover:enabled { border-color: #00ff88; }
  #start:disabled { color: #6f6f82; border-color: #2a2a3e; background: #12121a; cursor: default; }
  #login { width: 100%; background: #24180d; color: #ffb347; border: 1px solid #ffb34766; border-radius: 5px;
           font: 12px 'Courier New', monospace; padding: 7px; cursor: pointer; margin: 0 0 6px; }
  #login:hover { border-color: #ffb347; }
  #login-note { color: #ff4466; font-size: 10px; line-height: 1.4; margin: 0 0 10px; }
  #login-note:empty { display: none; }
  .hint { color: #6f6f82; font-size: 10px; line-height: 1.5; margin-top: 12px; }
  .sec { color: #6f6f82; font-size: 10px; letter-spacing: 2px; margin: 14px 0 6px; }
  .spawn .open { color: #00d4ff; }
  .count { color: #00ff88; margin-left: auto; font-size: 11px; }
</style></head><body>
  <h1>GEX DASH<button id="pin" title="Keep this panel above every other window">&#128204; ON TOP</button></h1>
  <div class="srv">server <b id="srv">checking&hellip;</b></div>
  <button id="start">&#9654; Start server</button>
  <button id="login" title="Open the Schwab login window (the same as reauth.bat)">&#128273; Schwab login</button>
  <div id="login-note"></div>
  <div id="rows">%ROWS%</div>
  <div class="all"><button id="open-all">Open all</button><button id="close-all">Close all</button></div>
  <div class="sec">SINGLE CHARTS</div>
  <div id="singles">%SINGLES%</div>
  <div class="row spawn" data-panel="rp1"><button class="open" id="spawn"><span class="dot"></span>+ Rolling chart
    <span class="count" id="solo-count"></span></button><button class="x" id="close-solos" title="Close every rolling chart">&#10005;</button></div>
  <div class="hint">A button opens that chart in its own window, or brings it to the front.
    + Rolling chart opens another every click, each with its own time frame and Volume / Flow GEX.
    &#10005; closes. Closing this panel closes them all.</div>
<script>
  const api = () => window.pywebview && window.pywebview.api;
  // a click before the Python side is connected waits for it instead of doing nothing
  const ready = new Promise(r => api() ? r() : window.addEventListener('pywebviewready', r));
  const call = (fn, ...a) => ready.then(() => api()[fn](...a)).then(refresh);
  document.querySelectorAll('[data-open]').forEach(b => b.onclick = () => call('open', b.dataset.open));
  document.querySelectorAll('[data-close]').forEach(b => b.onclick = () => call('close', b.dataset.close));
  document.getElementById('open-all').onclick = () => call('open_all');
  document.getElementById('close-all').onclick = () => call('close_all');
  document.getElementById('spawn').onclick = () => call('spawn');
  const pin = document.getElementById('pin');
  const showPin = on => pin.classList.toggle('on', !!on);
  pin.onclick = () => ready.then(() => api().toggle_on_top()).then(showPin);
  ready.then(() => api().on_top()).then(showPin);
  document.getElementById('close-solos').onclick = () => call('close_solos');
  const start = document.getElementById('start');
  const showStarting = () => { start.disabled = true; start.textContent = 'Starting…'; };
  start.onclick = () => { showStarting(); call('start_server'); };
  const login = document.getElementById('login');
  login.onclick = () => ready.then(() => api().schwab_login()).then(err => {
    login.textContent = err ? err : 'Login window opened: log in there';
    setTimeout(() => { login.innerHTML = '&#128273; Schwab login'; }, 8000);
  });
  async function refresh() {
    const x = api();
    if (!x) return;
    const s = await x.status();
    const solos = s.open.filter(n => n.startsWith('rp1-')).length;
    document.querySelectorAll('.row').forEach(r => r.classList.toggle('on', r.dataset.panel === 'rp1' ? solos > 0 : s.open.includes(r.dataset.panel)));
    document.getElementById('solo-count').textContent = solos ? `${solos} open` : '';
    const srv = document.getElementById('srv');
    srv.textContent = s.server ? 'running' : s.starting ? 'starting…' : s.start_error || 'not answering (starts 6:14 AM PT)';
    srv.className = s.server ? 'up' : '';
    start.classList.toggle('show', !s.server);
    document.getElementById('login-note').textContent = s.login || '';
    if (s.starting) showStarting();
    else { start.disabled = false; start.textContent = '▶ Start server'; }
  }
  window.addEventListener('pywebviewready', refresh);
  setInterval(refresh, 2000);
</script></body></html>"""


def load_state() -> dict:
    try:
        with open(STATE, encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(state: dict) -> None:
    os.makedirs(HOME, exist_ok=True)
    tmp = STATE + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(state, f, indent=1)
    os.replace(tmp, STATE)


def on_a_screen(x, y, w, h) -> bool:
    """at least a 100 x 60 corner of the window's title bar area is on some monitor"""
    try:
        screens = webview.screens() if callable(webview.screens) else webview.screens
    except Exception:
        return True
    for s in screens:
        if x + w - 100 > s.x and x + 100 < s.x + s.width and y + 60 > s.y and y < s.y + s.height - 60:
            return True
    return False


# ── keeping every window where it can be reached ─────────────────────────────────
# 2026-12-11: after a crash and two restarts the control panel came back minimized, and
# restoring it put it at x 3728 with the screens ending at 2560: nothing on screen to click.
# Once a second each window's restore place (minimized or maximized ones too) is checked
# against the monitors Windows has now; one whose title bar can't be reached is moved to
# its default place on the main monitor.

class _RECT(ctypes.Structure):
    _fields_ = [('left', ctypes.c_long), ('top', ctypes.c_long), ('right', ctypes.c_long), ('bottom', ctypes.c_long)]


class _POINT(ctypes.Structure):
    _fields_ = [('x', ctypes.c_long), ('y', ctypes.c_long)]


class _PLACEMENT(ctypes.Structure):
    _fields_ = [('length', ctypes.c_uint), ('flags', ctypes.c_uint), ('showCmd', ctypes.c_uint),
                ('ptMin', _POINT), ('ptMax', _POINT), ('rcNormal', _RECT)]


class _MONITORINFO(ctypes.Structure):
    _fields_ = [('cbSize', ctypes.c_ulong), ('rcMonitor', _RECT), ('rcWork', _RECT), ('dwFlags', ctypes.c_ulong)]


_MONITOR_PROC = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(_RECT), ctypes.c_void_p)


def work_areas() -> list:
    """(left, top, right, bottom, primary) of each monitor's work area (less the taskbar), now"""
    out = []

    def one(hmon, _hdc, _rect, _data):
        mi = _MONITORINFO()
        mi.cbSize = ctypes.sizeof(mi)
        if user32.GetMonitorInfoW(ctypes.c_void_p(hmon), ctypes.byref(mi)):
            r = mi.rcWork
            out.append((r.left, r.top, r.right, r.bottom, bool(mi.dwFlags & 1)))
        return 1
    user32.EnumDisplayMonitors(None, None, _MONITOR_PROC(one), 0)
    return out


def title_bar_reachable(left, top, right, bottom, areas) -> bool:
    """100 px of the window's title bar (its top 30 px) are on some monitor: enough to drag it"""
    return any(min(right, r) - max(left, l) >= 100 and min(top + 30, b) - max(top, t) >= 20
               for l, t, r, b, _ in areas)


def reachable_place(left, top, right, bottom, areas, default_xy):
    """None when the window can be reached where it is; else (left, top, right, bottom) at its
    default place on the main monitor, shrunk to fit it"""
    if not areas or title_bar_reachable(left, top, right, bottom, areas):
        return None
    l, t, r, b, _ = next((a for a in areas if a[4]), areas[0])
    w, h = min(right - left, r - l - 40), min(bottom - top, b - t - 40)
    x = min(max(l + default_xy[0], l + 20), r - w - 20)
    y = min(max(t + default_xy[1], t + 20), b - h - 20)
    return x, y, x + w, y + h


def keep_reachable(h, default_xy) -> bool:
    """move window `h` onto the main monitor when its title bar is on none (its restore
    place, so a minimized or maximized window comes back on screen too); True if moved"""
    if not h or not user32.IsWindowVisible(h):
        return False
    wp = _PLACEMENT()
    wp.length = ctypes.sizeof(wp)
    if not user32.GetWindowPlacement(h, ctypes.byref(wp)):
        return False
    rc = wp.rcNormal
    new = reachable_place(rc.left, rc.top, rc.right, rc.bottom, work_areas(), default_xy)
    if new is None:
        return False
    wp.rcNormal = _RECT(*new)
    wp.flags = 0
    # the same state, without taking the focus: minimized 2 -> 7, normal 1 -> 4 (maximized stays)
    wp.showCmd = {2: 7, 1: 4}.get(wp.showCmd, wp.showCmd)
    return bool(user32.SetWindowPlacement(h, ctypes.byref(wp)))


def default_xy(name: str) -> tuple:
    if name == CONTROL:
        return CONTROL_PLACE[:2]
    if name in PANELS:
        return PANELS[name][1:3]
    if name.startswith(SOLO + '-'):
        return SOLO_PLACE(int(name.split('-')[1]))[:2]
    return 100, 100


def server_up() -> bool:
    try:
        urllib.request.urlopen(SERVER + '/api/rtd/status', timeout=2).close()
        return True
    except Exception:
        return False


def hwnd(win):
    return ctypes.c_void_p(win.native.Handle.ToInt64())


def to_front(win) -> None:
    try:
        h = hwnd(win)
        user32.ShowWindow(h, 9 if user32.IsIconic(h) else 5)     # SW_RESTORE / SW_SHOW
        user32.SetForegroundWindow(h)
    except Exception:
        pass


def set_top(win, on: bool) -> None:
    """TopMost on the window's own UI thread, without waiting for it. The pin's click calls in
    here while that UI thread waits for the answer, and pywebview's on_top setter (TopMost
    from this thread) needs the same UI thread: the window froze."""
    from System import Action                      # pythonnet, loaded by pywebview's WinForms
    form = win.native
    form.BeginInvoke(Action(lambda: setattr(form, 'TopMost', on)))


class App:
    """test: off-screen, never taking the keyboard focus, places not saved (the self-test
    runs while trading)"""

    def __init__(self, test: bool = False):
        self.test = test
        self.state = {} if test else load_state()
        self.windows = {}                 # name -> pywebview window, the control panel too
        self.lock = threading.Lock()
        self.opened = 0                   # for the self-test's off-screen places
        self.events_log = {}              # self-test: name -> its window's events
        self.start_at = 0                 # when Start server last ran its task
        self.start_error = ''

    def place(self, name, x, y, w, h):
        saved = self.state.get(name) or {}
        if {'x', 'y', 'w', 'h'} <= saved.keys() and on_a_screen(saved['x'], saved['y'], saved['w'], saved['h']):
            x, y, w, h = saved['x'], saved['y'], saved['w'], saved['h']
        if self.test:                     # rows of 6: Windows' coordinates stop near -32768
            x, y = -20000 - 1600 * (self.opened % 6), 1000 * (self.opened // 6)
            self.opened += 1
        self.state[name] = dict(x=x, y=y, w=w, h=h, max=bool(saved.get('max')), top=bool(saved.get('top')))
        return x, y, w, h, bool(saved.get('max')), bool(saved.get('top'))

    def track(self, name, win):
        self.windows[name] = win
        win.events.closed += lambda: self.windows.pop(name, None)
        if self.test:                     # what each window did, for the self-test's report
            t0 = time.time()
            log = self.events_log.setdefault(name, [])
            for ev in ('shown', 'loaded', 'closed'):
                getattr(win.events, ev).__iadd__(lambda ev=ev: log.append(f'{ev} {time.time() - t0:.1f}s'))

    def control(self):
        row = lambda p: (f'<div class="row" data-panel="{p}"><button class="open" data-open="{p}"><span class="dot"></span>{LABELS[p]}</button>'
                         f'<button class="x" data-close="{p}" title="Close it">&#10005;</button></div>')
        rows = ''.join(row(p) for p in PANELS if p not in SINGLES)
        html = PANEL_HTML.replace('%ROWS%', rows).replace('%SINGLES%', ''.join(row(p) for p in SINGLES))
        x, y, w, h, mx, top = self.place(CONTROL, *CONTROL_PLACE)
        win = webview.create_window(CONTROL_TITLE, html=html, js_api=Api(self),
                                    x=x, y=y, width=w, height=h, min_size=(260, 300), maximized=mx,
                                    background_color=BACKGROUND, focus=not self.test, on_top=top)
        self.track(CONTROL, win)
        win.events.closed += self.close_all       # no control panel: nothing to open more with
        return win

    def open(self, name):
        """open that panel's window, or bring it to the front when it's open"""
        if name not in PANELS:
            return
        with self.lock:
            win = self.windows.get(name)
            if win is None:
                title, *place = PANELS[name]
                x, y, w, h, mx, top = self.place(name, *place)
                url = SERVER + PAGES.get(name, f'/?panel={name}')
                up = server_up()
                win = webview.create_window(
                    title, url=url if up else None, html=None if up else WAITING.format(server=SERVER, url=url),
                    x=x, y=y, width=w, height=h, min_size=(480, 320), maximized=mx,
                    background_color=BACKGROUND, focus=not self.test, on_top=top, js_api=WindowApi(self, name))
                win.gexdash_url = url
                self.track(name, win)
                return
        to_front(win)

    def spawn(self):
        """one more single rolling profile chart: the lowest number not open, so its place and
        settings (the page keeps them per number) come back with it"""
        with self.lock:
            n = next(i for i in range(1, 100) if f'{SOLO}-{i}' not in self.windows)
            name = f'{SOLO}-{n}'
            x, y, w, h, mx, top = self.place(name, *SOLO_PLACE(n))
            url = f'{SERVER}/?panel={SOLO}&inst={n}'
            up = server_up()
            win = webview.create_window(
                SOLO_TITLE.format(n=n), url=url if up else None, html=None if up else WAITING.format(server=SERVER, url=url),
                x=x, y=y, width=w, height=h, min_size=(320, 320), maximized=mx,
                background_color=BACKGROUND, focus=not self.test, on_top=top, js_api=WindowApi(self, name))
            win.gexdash_url = url
            self.track(name, win)

    def start_server(self):
        """run the scheduled task, hidden like the 6:14 run; a click while one is starting does
        nothing (the task itself also ignores a second run, and the server a second copy)"""
        with self.lock:
            if time.time() - self.start_at < START_WAIT_SEC:
                return
            self.start_at, self.start_error = time.time(), ''
            try:
                r = subprocess.run(['schtasks', '/Run', '/TN', START_TASK], capture_output=True, text=True,
                                   timeout=15, creationflags=subprocess.CREATE_NO_WINDOW)
                failed = r.returncode != 0 and (r.stderr or r.stdout).strip()
            except (OSError, subprocess.SubprocessError) as e:
                failed = str(e)
            if failed:
                self.start_at, self.start_error = 0, f'could not start: {failed}'

    def schwab_login(self) -> str:
        """the control panel's Schwab login: reauth.bat in its own window (auth.py: with a
        login window already open it shows the Schwab login page again)"""
        bat = os.path.join(PROJECT, 'reauth.bat')
        if not os.path.exists(bat):
            return f'reauth.bat not found in {PROJECT}'
        try:
            subprocess.Popen(['cmd.exe', '/c', bat], cwd=PROJECT, creationflags=subprocess.CREATE_NEW_CONSOLE)
        except OSError as e:
            return f'could not open the login window: {e}'
        self.login_at = 0                                 # read the note again soon after
        return ''

    def login_note(self) -> str:
        """the server's Schwab login warning (it lapses before the next session ends), read
        every LOGIN_CHECK_SEC; '' while it's fine or the server is down"""
        if time.time() - getattr(self, 'login_at', 0) >= LOGIN_CHECK_SEC:
            self.login_at, text = time.time(), ''
            try:
                with urllib.request.urlopen(SERVER + '/api/login_warning', timeout=2) as r:
                    text = json.loads(r.read()).get('text') or ''
            except Exception:
                pass
            self.login_text = text
        return getattr(self, 'login_text', '')

    def server_status(self) -> dict:
        """server: it answers; starting: Start server is waiting for that; start_error: why it
        failed, or that it never answered"""
        up = server_up()
        if up:
            self.start_at, self.start_error = 0, ''
        elif self.start_at and time.time() - self.start_at >= START_WAIT_SEC:
            self.start_at, self.start_error = 0, f'no answer in {START_WAIT_SEC}s: see logs folder'
        return {'server': up, 'starting': not up and bool(self.start_at), 'start_error': self.start_error}

    def is_top(self, name) -> bool:
        return name in self.windows and bool(self.state.get(name, {}).get('top'))

    def toggle_top(self, name) -> bool:
        """keep that window above every other one, or stop; remembered with its place"""
        win = self.windows.get(name)
        if win is None:
            return False
        on = not self.is_top(name)
        self.state.setdefault(name, {})['top'] = on
        set_top(win, on)
        if not self.test:
            try:
                save_state(self.state)
            except OSError:
                pass
        return on

    def close(self, name):
        win = self.windows.get(name)
        if win is not None and name != CONTROL:
            win.destroy()

    def close_solos(self):
        for name in [n for n in self.windows if n.startswith(SOLO + '-')]:
            self.close(name)

    def close_all(self):
        for name in [n for n in self.windows if n != CONTROL]:
            self.close(name)

    # Once a second, each open window as it is now: its place and size only while it's a
    # normal window (maximized / minimized it keeps the last normal one, plus 'max'). Read
    # from the window itself: pywebview runs each event handler on its own thread, so
    # 'maximized' and the resize it causes arrive in either order.
    def saver(self):
        while True:
            time.sleep(SAVE_EVERY_SEC)
            changed = False
            for name, win in list(self.windows.items()):
                try:
                    form = win.native
                    if form is None:
                        continue
                    if not self.test and keep_reachable(hwnd(win), default_xy(name)):
                        continue                          # moved: its new place is saved next round
                    mode = str(form.WindowState)          # Normal / Maximized / Minimized
                    now = dict(self.state.get(name, {}))
                    if mode == 'Normal':
                        now.update(x=win.x, y=win.y, w=win.width, h=win.height, max=False)
                    elif mode == 'Maximized':
                        now['max'] = True
                except Exception:                          # closing: the form is gone
                    continue
                if now != self.state.get(name):
                    self.state[name] = now
                    changed = True
            if changed and not self.test:
                try:
                    save_state(self.state)
                except OSError:
                    pass


class Api:
    """what the control panel's buttons call (window.pywebview.api.*)"""

    def __init__(self, app):
        self._app = app

    def open(self, name):
        self._app.open(name)

    def close(self, name):
        self._app.close(name)

    def open_all(self):
        for name in PANELS:
            if name != 'all' and name not in SINGLES:
                self._app.open(name)

    def spawn(self):
        self._app.spawn()

    def close_solos(self):
        self._app.close_solos()

    def close_all(self):
        self._app.close_all()

    def start_server(self):
        self._app.start_server()

    def on_top(self):
        return self._app.is_top(CONTROL)

    def toggle_on_top(self):
        return self._app.toggle_top(CONTROL)

    def status(self):
        return {'open': [n for n in self._app.windows if n != CONTROL], **self._app.server_status(),
                'login': self._app.login_note()}

    def schwab_login(self):
        return self._app.schwab_login()


class WindowApi:
    """what a chart window's page calls (window.pywebview.api.*): its KEEP ON TOP pin"""

    def __init__(self, app, name):
        self._app, self._name = app, name

    def on_top(self):
        return self._app.is_top(self._name)

    def toggle_on_top(self):
        return self._app.toggle_top(self._name)


def already_running() -> bool:
    """another GEXDash.exe holds the mutex: bring its control panel forward instead"""
    global _mutex
    _mutex = ctypes.windll.kernel32.CreateMutexW(None, False, MUTEX)
    if ctypes.windll.kernel32.GetLastError() != 183:           # ERROR_ALREADY_EXISTS
        return False
    h = user32.FindWindowW(None, CONTROL_TITLE)
    if h:
        user32.ShowWindow(h, 9 if user32.IsIconic(h) else 5)
        keep_reachable(h, CONTROL_PLACE[:2])
        user32.SetForegroundWindow(h)
    return True


def selftest(app: App, out: str) -> None:
    """click every button, check each window drew its panel, a second click opens no copy,
    ✕ closes one; then close it all"""
    control = app.windows[CONTROL]
    control.events.loaded.wait(60)
    for _ in range(100):                            # the buttons reach Python once its api is in
        if control.evaluate_js("!!(window.pywebview && window.pywebview.api && window.pywebview.api.open)"):
            break
        time.sleep(0.2)
    click = lambda sel: control.evaluate_js(f"document.querySelector('{sel}').click()")
    for name in PANELS:
        click(f'[data-open="{name}"]')
        time.sleep(0.5)
    for _ in range(2):                              # two single rolling charts
        click('#spawn')
        time.sleep(0.5)
    for win in list(app.windows.values()):
        win.events.loaded.wait(60)
    time.sleep(8)                                   # the pages' own data loads
    results = {'opened': sorted(n for n in app.windows if n != CONTROL)}
    # (shown only while the server is down; never clicked here, a test must not start it)
    results['start_button'] = {'server': server_up(), 'shown': control.evaluate_js(
        "document.getElementById('start').offsetHeight > 0")}
    for name in [*PANELS, f'{SOLO}-1', f'{SOLO}-2']:   # (charm: its chart only once the live 0DTE runs)
        win = app.windows.get(name)
        if win is None:
            results[name] = 'not opened'
            continue
        # (with nine windows loading at once, pywebview's own bridge into a page, which
        # evaluate_js needs, can miss: the page shows, the read fails. Reload it once.)
        for attempt in range(2):
            try:
                results[name] = win.evaluate_js(
                    "(() => { const p = document.querySelector('.grid > .chart-div');"
                    " return {panel: typeof PANEL === 'undefined' ? null : PANEL, title: document.title,"
                    " size: p ? [p.offsetWidth, p.offsetHeight] : null,"
                    " canvases: [...document.querySelectorAll('canvas')].filter(c => c.offsetHeight > 50).length}; })()")
                break
            except Exception as e:
                results[name] = {'error': repr(e)}
                if attempt == 0 and getattr(win, 'gexdash_url', None):
                    win.load_url(win.gexdash_url)
                    win.events.loaded.wait(60)
                    time.sleep(6)
    gex = app.windows.get('gex')                    # the pin, clicked in the window's own page
    if gex:
        gex.evaluate_js("document.getElementById('pin-top').click()")
        time.sleep(1)
        results['pin'] = [bool(gex.native.TopMost), gex.evaluate_js("document.getElementById('pin-top').textContent")]
        gex.evaluate_js("document.getElementById('pin-top').click()")
        time.sleep(1)
        results['pin'].append(bool(gex.native.TopMost))
    click('[data-open="gex"]')                      # open already: no second window
    time.sleep(1)
    results['after_second_click'] = sorted(n for n in app.windows if n != CONTROL)
    click('[data-close="ddoi"]')
    time.sleep(2)
    results['after_close_ddoi'] = sorted(n for n in app.windows if n != CONTROL)
    results['dots_on'] = control.evaluate_js("[...document.querySelectorAll('.row.on')].map(r => r.dataset.panel)")
    results['solo_count'] = control.evaluate_js("document.getElementById('solo-count').textContent")
    click('#close-solos')
    time.sleep(2)
    results['after_close_solos'] = sorted(n for n in app.windows if n != CONTROL)
    results['events'] = app.events_log
    with open(out, 'w', encoding='utf-8') as f:
        json.dump(results, f, indent=1)
    control.destroy()                               # closes the rest


def main(argv: list) -> None:
    test_out = None
    if '--selftest' in argv:
        i = argv.index('--selftest')
        test_out = argv[i + 1] if i + 1 < len(argv) else 'gexdash_selftest.json'
        argv = argv[:i] + argv[i + 2:]
    if not test_out and already_running():
        return
    app = App(test=bool(test_out))
    app.control()
    threading.Thread(target=app.saver, daemon=True).start()
    first = [a for a in argv if a in PANELS]
    os.makedirs(HOME, exist_ok=True)

    def started():
        for name in first:
            app.open(name)
        if test_out:
            selftest(app, test_out)

    # private_mode off + a storage folder: the page's own settings (GEX unit, zone view,
    # strikes slider...) are kept between runs, shared by the windows
    # (the self-test has its own: it runs beside an open GEXDash.exe)
    webview.start(started, private_mode=False,
                  storage_path=os.path.join(HOME, 'webview-selftest' if test_out else 'webview'))


if __name__ == '__main__':
    main(sys.argv[1:])
