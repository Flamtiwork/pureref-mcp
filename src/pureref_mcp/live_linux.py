"""pureref MCP — live window control on Linux (tools live_*, setup_bindings): the Linux version of live_windows.py.

The same tools and arguments as on Windows. How it works on Linux:
  * PureRef is driven through X11: xdotool (windows, focus, keys, mouse), xclip (clipboard), ImageMagick `import`
    (screenshots). On a Wayland desktop (KDE Plasma, GNOME) this works for X11 clients, so live_open starts PureRef
    with QT_QPA_PLATFORM=xcb — it runs under XWayland. A user's window started natively on Wayland cannot be driven:
    live_attach says so; the user restarts PureRef with QT_QPA_PLATFORM=xcb (or uses live_open).
  * Actions use the same alias shortcuts F13-F24 in ~/.config/PureRef/PureRef.ini (setup_bindings).
  * File dialogs are Qt dialogs: the path is pasted into the focused name field and confirmed with Enter.
  * live_keys takes the pywinauto syntax of the Windows version (^ Ctrl, + Shift, % Alt, {ENTER}, {ESC},
    '{VK_CONTROL down}') and translates it into xdotool.
Packages: pacman -S xdotool xclip imagemagick. Checks of the key translation — live_linux_test.py.
Never print to stdout: it carries the MCP protocol.
"""
import io
import json
import os
import re
import shutil
import signal
import subprocess
import time
import urllib.parse

from pureref_core import (  # noqa: F401
    ACTIONS, ALIAS, INI, PUREREF, WORK, Image,
    PILImage, mcp, board_export, _bindings_state, _combo_to_keys, _file_state,
    _list_images, _q, _recent_restore, _recent_snapshot, _resolve_action, _wait_saved,
    _write_bindings, _log)

STATE = dict(win=None, pid=None, owned=False, proc=None, log=None, shot=None, file=None, recent=None)
NEED = ("xdotool", "xclip", "import")       # import — ImageMagick
FILE_DIALOG_RX = re.compile(r"(?i)save|open|load|select|choose|export|import|сохран|откр|загруз|выбра|экспорт|импорт")


# --------------------------------------------------------------------------------------------
# X11 helpers
# --------------------------------------------------------------------------------------------
def _missing():
    return [p for p in NEED if not shutil.which(p)]


def _x(*args, timeout=10, check=True):
    """xdotool <args> -> stdout text"""
    if not shutil.which("xdotool"):
        raise RuntimeError("xdotool not installed: pacman -S xdotool xclip imagemagick")
    r = subprocess.run(["xdotool", *map(str, args)], capture_output=True, text=True, timeout=timeout)
    if check and r.returncode and args and args[0] not in ("search",):
        raise RuntimeError(f"xdotool {' '.join(map(str, args))}: {r.stderr.strip() or r.returncode}")
    return r.stdout.strip()


def _ids(out):
    return [int(x) for x in out.split() if x.isdigit()]


def _name(w):
    return _x("getwindowname", w, check=False)


def _rect(w):
    """[left, top, right, bottom] in screen pixels"""
    g = dict(ln.split("=", 1) for ln in _x("getwindowgeometry", "--shell", w).splitlines() if "=" in ln)
    x, y, wd, ht = (int(g.get(k, 0)) for k in ("X", "Y", "WIDTH", "HEIGHT"))
    return [x, y, x + wd, y + ht]


def _pid_of(w):
    try:
        return int(_x("getwindowpid", w, check=False) or 0)
    except ValueError:
        return 0


def _is_pureref_pid(pid):
    try:
        exe = os.path.basename(os.readlink(f"/proc/{pid}/exe")).lower()
        cmd = open(f"/proc/{pid}/cmdline", "rb").read().decode("utf-8", "replace").lower()
    except OSError:
        return False
    return "pureref" in exe or "pureref" in cmd


def _pureref_windows():
    """main PureRef windows visible to X11 (also XWayland): their title carries "PureRef"."""
    res = []
    for w in _ids(_x("search", "--onlyvisible", "--name", "PureRef", check=False)):
        pid = _pid_of(w)
        title = _name(w)
        if pid and "PureRef" in title and _is_pureref_pid(pid):
            try:
                r = _rect(w)
            except RuntimeError:
                continue
            if r[2] - r[0] > 100 and r[3] - r[1] > 100:
                res.append(dict(hwnd=w, pid=pid, title=title, rect=r))
    return res


def _process_dialogs(pid):
    """visible windows of the PureRef process other than its main windows: its Qt dialogs and file dialogs"""
    if not pid:
        return []
    main = {w["hwnd"] for w in _pureref_windows()}
    res = []
    for w in _ids(_x("search", "--onlyvisible", "--pid", pid, check=False)):
        if w in main:
            continue
        try:
            r = _rect(w)
        except RuntimeError:
            continue
        if r[2] - r[0] > 30 and r[3] - r[1] > 30:
            t = _name(w)
            res.append(dict(hwnd=w, title=t, cls="file" if FILE_DIALOG_RX.search(t) else "pureref", rect=r))
    return res


def _dialog_report():
    return [dict(title=d["title"], kind=d["cls"]) for d in _process_dialogs(STATE["pid"])]


def _win():
    w = STATE["win"]
    if w and w in {x["hwnd"] for x in _pureref_windows()}:
        return w
    if STATE["pid"]:
        for x in _pureref_windows():
            if x["pid"] == STATE["pid"]:
                STATE["win"] = x["hwnd"]
                return x["hwnd"]
    raise RuntimeError("No PureRef window tracked: call live_open or live_attach")


def _active():
    try:
        return int(_x("getactivewindow", check=False) or 0)
    except ValueError:
        return 0


def _activate(w):
    """best effort: a Qt popup (context menu) cannot be activated, and `--sync` then waits forever — so a timeout
    is not an error (it is already on top and has the input)"""
    for cmd in ("windowactivate", "windowfocus"):
        try:
            _x(cmd, "--sync", w, check=False, timeout=3)
        except subprocess.TimeoutExpired:
            pass
        if _active() == w:
            break
    time.sleep(0.2)


def _focus():
    """brings PureRef forward; an open dialog of it gets the focus, since it is modal"""
    w = _win()
    dl = _process_dialogs(STATE["pid"])
    target = dl[0]["hwnd"] if dl else w
    if _active() != target:
        _activate(target)
    return w


class _Focused:
    """focuses PureRef for the operation and gives focus back to the previous window"""

    def __init__(self, restore=True):
        self.restore = restore

    def __enter__(self):
        self.prev = _active()
        return _focus()

    def __exit__(self, *a):
        if self.restore and self.prev and self.prev != STATE["win"]:
            try:
                _activate(self.prev)
            except Exception:
                pass


def _to_screen(x, y):
    """screenshot frame (last live_screenshot) -> screen pixels"""
    if STATE["shot"]:
        l, t = STATE["shot"]["rect"][:2]
        k = STATE["shot"]["scale"]
    else:
        l, t = _rect(_win())[:2]
        k = 1.0
    return int(l + x / k), int(t + y / k)


def _grab_one(w):
    """one X window by id (ImageMagick `import -window <id>`); works under XWayland, where the root window is not
    readable (KDE Plasma on Wayland: root crop fails with 'missing an image filename' / X get_image error 8)"""
    p = subprocess.run(["import", "-silent", "-window", str(w), "png:-"], capture_output=True, timeout=20)
    if p.returncode or not p.stdout:
        raise RuntimeError("import -window %s failed: %s" % (w, p.stderr.decode(errors="replace").strip()[:200]))
    return PILImage.open(io.BytesIO(p.stdout)).convert("RGB")


def _grab_root(l, t, r, b):
    """crop of the X root window: plain X11 sessions; under XWayland usually unreadable"""
    if shutil.which("import"):
        p = subprocess.run(["import", "-silent", "-window", "root", "-crop", f"{r - l}x{b - t}+{l}+{t}", "+repage",
                            "png:-"], capture_output=True, timeout=20)
        if p.returncode or not p.stdout:
            raise RuntimeError("import -window root failed: %s" % p.stderr.decode(errors="replace").strip()[:200])
        return PILImage.open(io.BytesIO(p.stdout)).convert("RGB")
    from PIL import ImageGrab
    return ImageGrab.grab(bbox=(l, t, r, b), xdisplay=os.environ.get("DISPLAY"))


def _grab_window(max_width):
    """grabs the main window plus any PureRef dialog sticking out of it. Each window is grabbed by id and pasted at
    its screen offset (works on Wayland through XWayland); the X root crop is the fallback"""
    main = _win()
    parts = [(main, _rect(main))] + [(d["hwnd"], d["rect"]) for d in _process_dialogs(STATE["pid"])]
    l, t = min(p[1][0] for p in parts), min(p[1][1] for p in parts)
    r, b = max(p[1][2] for p in parts), max(p[1][3] for p in parts)
    l, t = max(l, 0), max(t, 0)
    try:
        if not shutil.which("import"):
            raise RuntimeError("no ImageMagick import")
        im = PILImage.new("RGB", (r - l, b - t), (30, 30, 30))
        for w, (wl, wt, _, _) in parts:          # main first, dialogs on top
            im.paste(_grab_one(w), (wl - l, wt - t))
    except RuntimeError as e:
        try:
            im = _grab_root(l, t, r, b)
        except Exception as e2:
            raise RuntimeError("screenshot failed: %s; root crop: %s" % (e, e2))
    k = min(1.0, max_width / im.width)
    if k < 1:
        im = im.resize((int(im.width * k), int(im.height * k)), PILImage.LANCZOS)
    STATE["shot"] = dict(scale=k, rect=[l, t, r, b])
    return im, k


# --------------------------------------------------------------------------------------------
# keys: pywinauto syntax (the Windows tools' documented syntax) -> xdotool
# --------------------------------------------------------------------------------------------
_MOD = {"^": "ctrl", "+": "shift", "%": "alt"}
_VK = {"VK_CONTROL": "ctrl", "VK_LCONTROL": "ctrl", "VK_RCONTROL": "ctrl", "VK_SHIFT": "shift", "VK_LSHIFT": "shift",
       "VK_RSHIFT": "shift", "VK_MENU": "alt", "VK_LMENU": "alt", "VK_RMENU": "alt", "VK_LWIN": "super"}
_NAMED = {"ENTER": "Return", "ESC": "Escape", "ESCAPE": "Escape", "DEL": "Delete", "DELETE": "Delete",
          "BACKSPACE": "BackSpace", "BKSP": "BackSpace", "BS": "BackSpace", "TAB": "Tab", "SPACE": "space",
          "LEFT": "Left", "RIGHT": "Right", "UP": "Up", "DOWN": "Down", "HOME": "Home", "END": "End",
          "PGUP": "Prior", "PGDN": "Next", "INSERT": "Insert", "INS": "Insert", "CAPSLOCK": "Caps_Lock",
          "APPS": "Menu", "PRTSC": "Print", "BREAK": "Break", "NUMLOCK": "Num_Lock", "SCROLLLOCK": "Scroll_Lock"}
_CHAR = {" ": "space", "+": "plus", "^": "asciicircum", "%": "percent", "~": "asciitilde", "{": "braceleft",
         "}": "braceright", "(": "parenleft", ")": "parenright", "[": "bracketleft", "]": "bracketright",
         "\n": "Return", "\t": "Tab", "-": "minus", "=": "equal", ",": "comma", ".": "period", "/": "slash",
         "\\": "backslash", ";": "semicolon", "'": "apostrophe", "`": "grave"}


def _keysym(name):
    n = name.upper()
    if n in _NAMED:
        return _NAMED[n]
    if re.fullmatch(r"F([1-9]|1[0-9]|2[0-4])", n):
        return n
    if n.startswith("VK_") and len(n) == 4:
        return n[3].lower()
    if len(name) == 1:
        return _CHAR.get(name, name)
    return name


def pywinauto_to_xdotool(keys):
    """'^v{ENTER}' -> [('key', 'ctrl+v'), ('key', 'Return')]; plain text -> ('type', text);
    '{VK_CONTROL down}' -> ('keydown', 'ctrl'). Modifiers ^ + % apply to the next key or to a ( ) group."""
    out, mods, group, i = [], [], None, 0
    buf = []

    def flush():
        if buf:
            out.append(("type", "".join(buf)))
            buf.clear()

    def emit(sym, n=1):
        held = mods + (group or [])
        if not held and len(sym) == 1 and sym.isprintable():
            buf.extend([sym] * n)
            return
        flush()
        for _ in range(n):
            out.append(("key", "+".join(held + [_keysym(sym) if len(sym) == 1 else sym])))

    while i < len(keys):
        c = keys[i]
        if c in _MOD:
            flush()
            mods.append(_MOD[c])
            i += 1
            continue
        if c == "(":
            group, mods = mods, []
            i += 1
            continue
        if c == ")":
            group = None
            i += 1
            continue
        if c == "~":
            emit("Return")
        elif c == "{":
            j = keys.find("}", i + 2 if keys[i + 1:i + 2] == "}" else i + 1)
            if j < 0:
                raise ValueError(f"unclosed {{ in {keys!r}")
            body = keys[i + 1:j]
            parts = body.split(" ")
            name = parts[0] if body.strip() else " "
            arg = parts[1].lower() if len(parts) > 1 else ""
            if arg in ("down", "up"):
                flush()
                out.append(("keydown" if arg == "down" else "keyup", _VK.get(name.upper(), _keysym(name))))
            else:
                n = int(arg) if arg.isdigit() else 1
                sym = _VK.get(name.upper()) or (_keysym(name) if len(name) > 1 else name)
                emit(sym, n)
            i = j
        else:
            emit(c)
        if group is None:
            mods = []
        i += 1
    flush()
    return out


def _send_keys(keys, pause=0.05):
    for kind, arg in pywinauto_to_xdotool(keys):
        if kind == "type":
            _x("type", "--delay", int(pause * 1000), arg, timeout=60)
        else:
            _x(kind, "--delay", int(pause * 1000), arg)


def _alias_keys(action):
    """alias combo 'Ctrl+Shift+F13' -> xdotool 'ctrl+shift+F13'"""
    return "+".join(p.lower() if p in ("Ctrl", "Shift", "Alt") else p for p in ALIAS[action].split("+"))


def _send_alias(action):
    _x("key", _alias_keys(action))


# --------------------------------------------------------------------------------------------
# clipboard (X11 CLIPBOARD selection; KDE and GNOME sync it with Wayland)
# --------------------------------------------------------------------------------------------
def _clip_set(data: bytes, mime="text/plain;charset=utf-8"):
    if shutil.which("xclip"):
        p = subprocess.Popen(["xclip", "-selection", "clipboard", "-t", mime, "-i"], stdin=subprocess.PIPE,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    elif shutil.which("wl-copy"):
        p = subprocess.Popen(["wl-copy", "--type", mime], stdin=subprocess.PIPE)
    else:
        raise RuntimeError("no clipboard tool: pacman -S xclip")
    p.communicate(data, timeout=10)
    time.sleep(0.1)


def _set_clipboard_text(text):
    _clip_set(text.encode("utf-8"), "UTF8_STRING" if shutil.which("xclip") else "text/plain;charset=utf-8")


def _get_clipboard_text():
    for cmd in (["xclip", "-selection", "clipboard", "-o"], ["wl-paste", "--no-newline"]):
        if shutil.which(cmd[0]):
            r = subprocess.run(cmd, capture_output=True, timeout=10)
            return r.stdout.decode("utf-8", "replace") if r.returncode == 0 else None
    return None


def _set_clipboard_files(paths):
    uris = "".join("file://" + urllib.parse.quote(os.path.abspath(p)) + "\r\n" for p in paths)
    _clip_set(uris.encode("utf-8"), "text/uri-list")


# --------------------------------------------------------------------------------------------
# Qt file dialogs
# --------------------------------------------------------------------------------------------
def _file_dialogs(pid):
    return [d for d in _process_dialogs(pid) if d["cls"] == "file"]


def _wait_dialog(pid, timeout, exclude=()):
    end = time.time() + timeout
    while time.time() < end:
        d = [x["hwnd"] for x in _process_dialogs(pid) if x["hwnd"] not in exclude]
        if d:
            return d[0]
        time.sleep(0.2)
    return None


def _fill_file_dialog(dlg, path, pid, overwrite=True):
    """the file name field of a Qt file dialog has the focus: select all, paste the path, Enter"""
    _activate(dlg)
    old = _get_clipboard_text()
    _set_clipboard_text(os.path.normpath(path))
    _x("key", "ctrl+a")
    _x("key", "ctrl+v")
    time.sleep(0.2)
    if old is not None:
        _set_clipboard_text(old)
    _x("key", "Return")
    time.sleep(0.8)
    conf = _wait_dialog(pid, 1.5, exclude=(dlg,))
    alive = dlg in {d["hwnd"] for d in _process_dialogs(pid)}
    if not conf and alive and os.path.isdir(path):
        _activate(dlg)                       # folder pickers enter the folder first; the second Enter selects it
        _x("key", "Return")
        time.sleep(0.8)
        conf = _wait_dialog(pid, 1.0, exclude=(dlg,))
    if conf:
        title = _name(conf)
        _activate(conf)
        _x("key", "alt+y" if overwrite else "alt+n")   # Qt "replace existing file?": &Yes / &No
        time.sleep(0.6)
        if conf in {d["hwnd"] for d in _process_dialogs(pid)}:
            return f"confirmation '{title}' still open — answer it with live_screenshot + live_mouse"
        return "confirmation answered: " + ("yes" if overwrite else "no")
    return "ok"


def _log_tail(n=15):
    if STATE["log"] and os.path.exists(STATE["log"]):
        with open(STATE["log"], encoding="utf-8", errors="replace") as f:
            return f.read().splitlines()[-n:]
    return []


def _x11_note():
    st = os.environ.get("XDG_SESSION_TYPE", "")
    m = _missing()
    return dict(session=st or "unknown", display=os.environ.get("DISPLAY", ""),
                missing_packages=m, install=("pacman -S " + " ".join("imagemagick" if x == "import" else x for x in m)) if m else "")


# --------------------------------------------------------------------------------------------
# tools (same names and arguments as live_windows.py)
# --------------------------------------------------------------------------------------------
@mcp.tool()
def setup_bindings() -> dict:
    """Writes the alias shortcuts (F13-F24) of all actions into ~/.config/PureRef/PureRef.ini. Safe to repeat;
    the user's own shortcuts are kept. Takes effect for PureRef windows started afterwards.
    A backup of the original ini is kept as PureRef.ini.pureref_mcp.bak."""
    _write_bindings()
    present, missing = _bindings_state()
    running = _pureref_windows() if shutil.which("xdotool") else []
    return dict(ini=INI, aliases=len(present), missing=missing,
                note=("restart running PureRef windows to apply" if running else "applies on next start"))


@mcp.tool()
def live_open(files: list[str] | None = None, x: int = 0, y: int = 0) -> dict:
    """Starts a new PureRef window (own process, tracked by this server; on Linux under X11/XWayland:
    QT_QPA_PLATFORM=xcb) and optionally loads a .pur or images. Aliases are set up first."""
    if _missing():
        return dict(ok=False, error="missing programs for live control", **_x11_note())
    present, missing = _bindings_state()
    if missing:
        _write_bindings()
    log = os.path.join(WORK, f"live_{int(time.time())}.log")
    args = [PUREREF]
    if files:
        args += ["-c", f"load;{','.join(_q(os.path.abspath(f)) for f in files)};{x};{y}"]
    before = {w["hwnd"] for w in _pureref_windows()}
    lf = open(log, "w", encoding="utf-8")
    proc = subprocess.Popen(args, stdout=lf, stderr=subprocess.STDOUT, start_new_session=True,
                            env=dict(os.environ, QT_QPA_PLATFORM="xcb"))
    purs = [os.path.abspath(f) for f in (files or []) if f.lower().endswith(".pur")]
    STATE.update(pid=proc.pid, proc=proc, owned=True, log=log, win=None, shot=None,
                 file=purs[0] if len(purs) == 1 else None, recent=_recent_snapshot())
    end = time.time() + 20
    while time.time() < end:
        ws = [w for w in _pureref_windows() if w["hwnd"] not in before and
              (w["pid"] == proc.pid or os.getpgid(w["pid"]) == proc.pid if _alive(w["pid"]) else False)]
        if ws:
            STATE.update(win=ws[0]["hwnd"], pid=ws[0]["pid"])      # an AppImage runs PureRef as a child process
            time.sleep(1.0)
            return dict(ok=True, pid=ws[0]["pid"], hwnd=ws[0]["hwnd"], rect=ws[0]["rect"], log=log)
        time.sleep(0.3)
    return dict(ok=False, pid=proc.pid, log_tail=_log_tail(), **_x11_note())


def _alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


@mcp.tool()
def live_attach(pid: int = 0) -> dict:
    """Tracks an already running PureRef window (the user's). It must run under X11 or XWayland
    (QT_QPA_PLATFORM=xcb on a Wayland desktop). Aliases work only if it was started after setup_bindings."""
    ws = _pureref_windows()
    if pid:
        ws = [w for w in ws if w["pid"] == pid]
    if not ws:
        return dict(ok=False, error="no PureRef window found via X11. On Wayland PureRef must be started with "
                                    "QT_QPA_PLATFORM=xcb (or use live_open)", **_x11_note())
    w = ws[0]
    STATE.update(win=w["hwnd"], pid=w["pid"], owned=False, proc=None, log=None, shot=None, file=None)
    present, missing = _bindings_state()
    return dict(ok=True, window=w, others=ws[1:], aliases_in_ini=len(present),
                note="if live_action has no effect, PureRef was started before the aliases were written")


@mcp.tool()
def live_status() -> dict:
    """PureRef windows, the tracked one, alias setup state, X11 / packages state and the tail of the process log."""
    present, missing = _bindings_state()
    tracked, windows = None, []
    if not _missing():
        windows = _pureref_windows()
        try:
            w = _win()
            tracked = dict(hwnd=w, pid=STATE["pid"], owned=STATE["owned"], title=_name(w), rect=_rect(w),
                           foreground=_active() == w)
        except RuntimeError:
            pass
    return dict(windows=windows, tracked=tracked, aliases=len(present), missing_aliases=missing,
                dialogs=_dialog_report() if tracked else [], log_tail=_log_tail(), linux=_x11_note())


@mcp.tool()
def live_actions(query: str = "") -> list[dict]:
    """Lists PureRef actions available to live_action (id, description, alias shortcut)."""
    q = query.lower()
    return [dict(id=a, description=d, alias=ALIAS[a]) for a, d in ACTIONS
            if not q or q in a.lower() or q in d.lower()]


@mcp.tool()
def live_action(action: str, at_x: int = -1, at_y: int = -1, repeat: int = 1, restore_focus: bool = True) -> dict:
    """Runs a PureRef action by id (see live_actions), e.g. Select_All, Optimal, Flip_Image_Horizontally,
    Normalize_Area, Grayscale. Actions working on the selection need a selection first.
    at_x/at_y (last screenshot frame) put the cursor there first — Paste and Note use the cursor."""
    a = _resolve_action(action)
    with _Focused(restore_focus):
        if at_x >= 0 and at_y >= 0:
            _x("mousemove", *_to_screen(at_x, at_y))
            time.sleep(0.1)
        for _ in range(max(1, repeat)):
            _send_alias(a)
            time.sleep(0.3)
    time.sleep(0.3)
    return dict(ok=True, action=a, alias=ALIAS[a], dialogs=_dialog_report())


@mcp.tool()
def live_keys(keys: str, restore_focus: bool = True) -> dict:
    """Sends raw keys to PureRef (pywinauto syntax, as on Windows: ^ Ctrl, + Shift, % Alt, {ENTER}, {ESC}, {DEL},
    {LEFT}, {F2}; '{VK_CONTROL down}' / 'up' to hold). Translated to xdotool. Default PureRef shortcuts work too."""
    with _Focused(restore_focus):
        _send_keys(keys)
        time.sleep(0.3)
    return dict(ok=True, dialogs=_dialog_report())


@mcp.tool()
def live_type(text: str, restore_focus: bool = True) -> dict:
    """Types text into the focused PureRef field (note being edited, search box, dialog field).
    Uses the clipboard (Ctrl+V), so Cyrillic and long text work; the clipboard text is restored."""
    with _Focused(restore_focus):
        old = _get_clipboard_text()
        _set_clipboard_text(text)
        _x("key", "ctrl+v")
        time.sleep(0.3)
        if old is not None:
            _set_clipboard_text(old)
    return dict(ok=True, chars=len(text))


@mcp.tool()
def live_mouse(action: str, x: int, y: int, x2: int = -1, y2: int = -1, button: str = "left",
               modifiers: str = "", wheel: int = 0, restore_focus: bool = True) -> dict:
    """Mouse in the PureRef window, coordinates in the frame of the last live_screenshot.
    action: click | double | down | up | move | drag (x,y -> x2,y2) | scroll (wheel +up/-down).
    modifiers: e.g. 'ctrl', 'shift', 'alt', 'ctrl+shift' held during the action.
    Default PureRef mouse: left = select/move, drag on empty = box select, right click = menu,
    middle drag = pan, wheel = zoom, Ctrl+drag on image = crop, Alt+drag = scale."""
    btn = {"left": 1, "middle": 2, "right": 3}[button]
    mods = [m.strip().lower() for m in modifiers.split("+") if m.strip()]
    p = _to_screen(x, y)
    with _Focused(restore_focus):
        for m in mods:
            _x("keydown", m)
        try:
            _x("mousemove", *p)
            if action == "click":
                _x("click", btn)
            elif action == "double":
                _x("click", "--repeat", 2, "--delay", 80, btn)
            elif action == "down":
                _x("mousedown", btn)
            elif action == "up":
                _x("mouseup", btn)
            elif action == "move":
                pass
            elif action == "scroll":
                _x("click", "--repeat", abs(wheel) or 1, "--delay", 30, 4 if wheel >= 0 else 5)
            elif action == "drag":
                q = _to_screen(x2, y2)
                _x("mousedown", btn)
                for i in range(1, 11):
                    _x("mousemove", p[0] + (q[0] - p[0]) * i // 10, p[1] + (q[1] - p[1]) * i // 10)
                    time.sleep(0.02)
                _x("mouseup", btn)
            else:
                raise ValueError(f"unknown action {action}")
            time.sleep(0.25)
        finally:
            for m in reversed(mods):
                _x("keyup", m, check=False)
    return dict(ok=True, screen=p, dialogs=_dialog_report())


@mcp.tool()
def live_screenshot(max_width: int = 1400, save_to: str = ""):
    """Screenshot of the tracked PureRef window (it is brought to front). Coordinates of later
    live_mouse / at_x,at_y calls are in this image's pixels."""
    with _Focused(True):
        time.sleep(0.15)
        im, k = _grab_window(max_width)
    path = save_to or os.path.join(WORK, "live_screenshot.jpg")
    im.save(path, quality=85)
    return [json.dumps(dict(size=im.size, scale=round(k, 4), path=path)), Image(path=path)]


@mcp.tool()
def live_add_images(paths: list[str], at_x: int = -1, at_y: int = -1, restore_focus: bool = True) -> dict:
    """Pastes image files into the live board at the cursor (clipboard file list text/uri-list + Paste).
    at_x/at_y in the last screenshot frame; default — window centre."""
    files = []
    for p in paths:
        files += _list_images(p) if os.path.isdir(p) else [os.path.abspath(p)]
    with _Focused(restore_focus):
        if at_x < 0:
            l, t, r, b = _rect(_win())
            pos = ((l + r) // 2, (t + b) // 2)
        else:
            pos = _to_screen(at_x, at_y)
        _x("mousemove", *pos)
        _set_clipboard_files(files)
        _send_alias("Paste")
        time.sleep(0.5 + 0.05 * len(files))
    return dict(ok=True, pasted=len(files))


@mcp.tool()
def live_note(text: str, at_x: int = -1, at_y: int = -1, restore_focus: bool = True) -> dict:
    """Creates a text note at the cursor and fills it (clipboard paste, Cyrillic is fine).
    PureRef may parent the note to the last selected image. Editing ends with Esc."""
    with _Focused(restore_focus):
        if at_x >= 0:
            _x("mousemove", *_to_screen(at_x, at_y))
        _send_alias("Note")
        time.sleep(0.6)
        old = _get_clipboard_text()
        _set_clipboard_text(text)
        _x("key", "ctrl+v")
        time.sleep(0.3)
        if old is not None:
            _set_clipboard_text(old)
        _x("key", "Escape")
        time.sleep(0.2)
    return dict(ok=True)


@mcp.tool()
def live_file_dialog(path: str, overwrite: bool = True, timeout_s: float = 8) -> dict:
    """Fills an open file dialog of the tracked PureRef (after Save_As, Load, Load_Images, Scene, All_Images,
    Replace_image …): pastes the file name / folder and confirms. overwrite answers 'replace existing file?'."""
    pid = STATE["pid"]
    dlg = _wait_dialog(pid, timeout_s)
    if not dlg:
        return dict(ok=False, error="no file dialog open")
    title = _name(dlg)
    res = _fill_file_dialog(dlg, path, pid, overwrite)
    return dict(ok=True, dialog=title, result=res, still_open=bool(_file_dialogs(pid)))


@mcp.tool()
def live_save(path: str = "", restore_focus: bool = True, timeout_s: int = 900) -> dict:
    """Saves the live board: to its current file (Save) or, with path, via Save As + file dialog.
    Returns only when PureRef has finished writing the file — or after timeout_s with ok=False."""
    pid = STATE["pid"]
    target = os.path.abspath(path) if path else _live_file()
    before = _file_state(target) if target else None
    with _Focused(restore_focus):
        if path:
            _send_alias("Save_As")
            dlg = _wait_dialog(pid, 8)
            if not dlg:
                return dict(ok=False, error="Save As dialog did not open", dialogs=_dialog_report())
            r = _fill_file_dialog(dlg, os.path.abspath(path), pid, True)
        else:
            _send_alias("Save")
            time.sleep(0.8)
            dlg = _wait_dialog(pid, 0.5)
            r = "Save opened a dialog: the scene has no file yet, pass a path" if dlg else "ok"
            if dlg:
                _activate(dlg)
                _x("key", "Escape")
    ok = r in ("ok", "confirmation answered: yes")
    res = dict(ok=ok, result=r)
    if ok and target:
        saved, secs, why = _wait_saved(target, before, timeout_s)
        res.update(ok=saved, file=target, seconds=secs, wait=why)
        if saved:
            STATE["file"] = target
    elif ok:
        time.sleep(1.0)
        res["wait"] = "board file unknown — not waited; check the file before closing the window"
    res["log_tail"] = _log_tail(5)
    return res


def _live_file():
    """the .pur of the tracked window: remembered from live_open/live_load/live_save, else a path in the title"""
    if STATE.get("file"):
        return STATE["file"]
    try:
        m = re.search(r"(/[^*?\"<>|]+?\.pur)", _name(_win()))
        return os.path.abspath(m.group(1)) if m else None
    except Exception:
        return None


@mcp.tool()
def live_load(path: str, restore_focus: bool = True) -> dict:
    """Opens a .pur in the live window (Load + file dialog). If the current scene has unsaved
    changes PureRef asks first — check with live_screenshot and answer with live_mouse."""
    pid = STATE["pid"]
    with _Focused(restore_focus):
        _send_alias("Load")
        dlg = _wait_dialog(pid, 4)
        if not dlg:
            return dict(ok=False, error="no file dialog opened (unsaved-changes question?) — see live_screenshot",
                        dialogs=_dialog_report())
        r = _fill_file_dialog(dlg, os.path.abspath(path), pid)
    STATE["file"] = os.path.abspath(path)
    time.sleep(1.5)
    return dict(ok=True, result=r, log_tail=_log_tail(5))


@mcp.tool()
def live_export(out_png: str, width: int = -1, save_first_to: str = "") -> dict:
    """Exports the live board to PNG: saves it (to its file or save_first_to), then renders the
    saved file headlessly (exportScene). Selected-only export: live_action Selected_as_Scene +
    live_file_dialog."""
    r = live_save(save_first_to)
    if not r["ok"]:
        return r
    pur = os.path.abspath(save_first_to) if save_first_to else _live_file()
    if not pur:
        return dict(ok=False, error="current board file unknown — pass save_first_to", title=_name(_win()))
    return board_export(pur, out_png, width)


@mcp.tool()
def live_close(save: bool = False, force: bool = False) -> dict:
    """Closes the tracked PureRef window. save=True saves to its file first. A window started by
    live_open is ended directly; the user's own window (live_attach) gets the Close action and
    may ask about unsaved changes — it is never killed unless force=True."""
    if save:
        r = live_save("")
        if not r["ok"]:
            return dict(ok=False, error="save failed, window left open", save=r)
    pid = STATE["pid"]
    if STATE["owned"] or force:
        try:
            if STATE["owned"] and STATE["proc"] is not None:
                os.killpg(os.getpgid(STATE["proc"].pid), signal.SIGTERM)
            else:
                os.kill(pid, signal.SIGTERM)
        except OSError as e:
            if _alive(pid):
                return dict(ok=False, error=str(e))
        if STATE.get("recent") is not None:  # own windows must not leave their files in Recent
            time.sleep(0.5)
            _recent_restore(STATE["recent"])
        STATE.update(win=None, pid=None, proc=None, owned=False, shot=None, file=None, recent=None)
        return dict(ok=True, closed=pid)
    with _Focused(False):
        _send_alias("Close")
    time.sleep(1.0)
    alive = any(w["pid"] == pid for w in _pureref_windows())
    return dict(ok=not alive, still_open=alive, dialogs=_dialog_report() if alive else [],
                note="PureRef asks about unsaved changes — see live_screenshot" if alive else "")
