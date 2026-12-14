"""pureref MCP — live window control on Windows (tools live_*, setup_bindings): Win32 + pywinauto.

Loaded by server.py on Windows; the Linux version with the same tools is live_linux.py. Shared code (CLI, .pur file,
board_*, key aliases) — pureref_core.py. Never print to stdout: it carries the MCP protocol.
"""
import ctypes
import json
import os
import re
import struct
import subprocess
import time

import win32api
import win32clipboard as cb
import win32con
import win32gui
import win32process
from PIL import ImageGrab

try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)  # physical pixels for mouse and screenshots
except Exception:
    pass

from pywinauto import keyboard, mouse  # noqa: E402  (after DPI awareness)
from pywinauto.controls.hwndwrapper import HwndWrapper  # noqa: E402

from pureref_core import (  # noqa: E402
    ACTIONS, ALIAS, INI, PUREREF, WORK, Image,
    PILImage, mcp, board_export, _bindings_state, _combo_to_keys, _file_state,
    _list_images, _q, _recent_restore, _recent_snapshot, _resolve_action, _wait_saved,
    _write_bindings)

STATE = dict(hwnd=None, pid=None, owned=False, proc=None, log=None, shot=None, file=None)


def _live_file():
    """The .pur of the tracked window: remembered from live_open/live_load/live_save, else the
    full path in the window title (PureRef shows it when the board was opened from a path)."""
    if STATE.get("file"):
        return STATE["file"]
    try:
        m = re.search(r"([A-Za-z]:[\\/][^*?\"<>|]+?\.pur)", win32gui.GetWindowText(_hwnd()))
        return os.path.abspath(m.group(1)) if m else None
    except Exception:
        return None


def _pureref_windows():
    res = []

    def cb_(h, _):
        if not win32gui.IsWindowVisible(h):
            return True
        cls = win32gui.GetClassName(h)
        if not (cls.startswith("Qt") and cls.endswith("QWindowIcon")):
            return True
        _, pid = win32process.GetWindowThreadProcessId(h)
        try:
            hp = win32api.OpenProcess(0x1000, False, pid)
            exe = win32process.GetModuleFileNameEx(hp, 0)
        except Exception:
            exe = ""
        title = win32gui.GetWindowText(h)
        # PureRef's own dialogs (Export images, unsaved changes …) share the class; main windows
        # carry "PureRef" in the title
        if exe.lower().endswith("pureref.exe") and "PureRef" in title:
            res.append(dict(hwnd=h, pid=pid, title=title, rect=list(win32gui.GetWindowRect(h))))
        return True

    win32gui.EnumWindows(cb_, None)
    return res


def _process_dialogs(pid):
    """Visible top-level windows of the PureRef process other than its main windows:
    PureRef's Qt dialogs and Windows file dialogs."""
    if not pid:
        return []
    main = {w["hwnd"] for w in _pureref_windows()}
    res = []

    def cb_(h, _):
        if h not in main and win32gui.IsWindowVisible(h) and win32process.GetWindowThreadProcessId(h)[1] == pid:
            l, t, r, b = win32gui.GetWindowRect(h)
            if r - l > 30 and b - t > 30:
                res.append(dict(hwnd=h, title=win32gui.GetWindowText(h), cls=win32gui.GetClassName(h),
                                rect=[l, t, r, b]))
        return True

    win32gui.EnumWindows(cb_, None)
    return res


def _dialog_report():
    d = _process_dialogs(STATE["pid"])
    return [dict(title=x["title"], kind="file" if x["cls"] == "#32770" else "pureref") for x in d]


def _hwnd():
    h = STATE["hwnd"]
    if h and win32gui.IsWindow(h):
        return h
    if STATE["pid"]:
        for w in _pureref_windows():
            if w["pid"] == STATE["pid"]:
                STATE["hwnd"] = w["hwnd"]
                return w["hwnd"]
    raise RuntimeError("No PureRef window tracked: call live_open or live_attach")


def _focus():
    """Brings PureRef forward; an open dialog of it gets the focus, since it is modal."""
    h = _hwnd()
    if win32gui.IsIconic(h):
        win32gui.ShowWindow(h, win32con.SW_RESTORE)
    dlgs = _process_dialogs(STATE["pid"])
    target = dlgs[0]["hwnd"] if dlgs else h
    if win32gui.GetForegroundWindow() != target:
        HwndWrapper(target).set_focus()
        time.sleep(0.25)
    return h


class _Focused:
    """Focuses PureRef for the operation and gives focus back to the previous window."""

    def __init__(self, restore=True):
        self.restore = restore

    def __enter__(self):
        self.prev = win32gui.GetForegroundWindow()
        return _focus()

    def __exit__(self, *a):
        if self.restore and self.prev and self.prev != STATE["hwnd"] and win32gui.IsWindow(self.prev):
            try:
                HwndWrapper(self.prev).set_focus()
            except Exception:
                pass


def _to_screen(x, y):
    """Screenshot frame (last live_screenshot) -> screen pixels."""
    if STATE["shot"]:
        l, t = STATE["shot"]["rect"][:2]
        k = STATE["shot"]["scale"]
    else:
        l, t = win32gui.GetWindowRect(_hwnd())[:2]
        k = 1.0
    return int(l + x / k), int(t + y / k)


def _grab_window(max_width):
    """Grabs the main window plus any PureRef dialog sticking out of it."""
    l, t, r, b = win32gui.GetWindowRect(_hwnd())
    for d in _process_dialogs(STATE["pid"]):
        dl, dt, dr, db = d["rect"]
        l, t, r, b = min(l, dl), min(t, dt), max(r, dr), max(b, db)
    vx = win32api.GetSystemMetrics(76)  # SM_XVIRTUALSCREEN
    vy = win32api.GetSystemMetrics(77)
    full = ImageGrab.grab(all_screens=True)
    im = full.crop((l - vx, t - vy, r - vx, b - vy)).convert("RGB")
    k = min(1.0, max_width / im.width)
    if k < 1:
        im = im.resize((int(im.width * k), int(im.height * k)), PILImage.LANCZOS)
    STATE["shot"] = dict(scale=k, rect=[l, t, r, b])
    return im, k


def _send_keys(keys, pause=0.05):
    keyboard.send_keys(keys, pause=pause, with_spaces=True, with_tabs=True, with_newlines=True)


def _escape_text(text):
    return re.sub(r"([{}+^%~()\[\]])", r"{\1}", text)


def _set_clipboard_files(paths):
    data = ("\0".join(paths) + "\0\0").encode("utf-16le")
    hdr = struct.pack("IiiII", 20, 0, 0, 0, 1)
    cb.OpenClipboard()
    try:
        cb.EmptyClipboard()
        cb.SetClipboardData(win32con.CF_HDROP, hdr + data)
    finally:
        cb.CloseClipboard()


def _set_clipboard_text(text):
    cb.OpenClipboard()
    try:
        cb.EmptyClipboard()
        cb.SetClipboardData(win32con.CF_UNICODETEXT, text)
    finally:
        cb.CloseClipboard()


def _get_clipboard_text():
    try:
        cb.OpenClipboard()
        try:
            if cb.IsClipboardFormatAvailable(win32con.CF_UNICODETEXT):
                return cb.GetClipboardData(win32con.CF_UNICODETEXT)
        finally:
            cb.CloseClipboard()
    except Exception:
        pass
    return None


def _dialogs(pid):
    res = []

    def cb_(h, _):
        if win32gui.IsWindowVisible(h) and win32gui.GetClassName(h) == "#32770":
            if win32process.GetWindowThreadProcessId(h)[1] == pid:
                res.append(h)
        return True

    win32gui.EnumWindows(cb_, None)
    return res


def _wait_dialog(pid, timeout, exclude=()):
    end = time.time() + timeout
    while time.time() < end:
        d = [h for h in _dialogs(pid) if h not in exclude]
        if d:
            return d[0]
        time.sleep(0.2)
    return None


def _children(h):
    res = []
    win32gui.EnumChildWindows(h, lambda c, _: res.append(c) or True, None)
    return res


def _fill_file_dialog(dlg, path, pid, overwrite=True):
    edits = [c for c in _children(dlg) if win32gui.GetClassName(c) == "Edit" and win32gui.IsWindowVisible(c)]
    # the file-name box sits in a ComboBox (id 1148) in both Open and Save dialogs
    name_edit = next((c for c in edits if win32gui.GetDlgCtrlID(win32gui.GetParent(c)) == 1148
                      or win32gui.GetDlgCtrlID(c) == 1148), edits[0] if edits else None)
    if not name_edit:
        raise RuntimeError("file name field not found in the dialog")
    path = os.path.normpath(path)  # mixed slashes are rejected by the folder picker
    win32gui.SendMessage(name_edit, win32con.WM_SETTEXT, 0, path)
    time.sleep(0.2)
    ok = win32gui.GetDlgItem(dlg, 1)  # IDOK
    # PostMessage: a message box raised by the click would block SendMessage
    win32gui.PostMessage(ok, win32con.BM_CLICK, 0, 0)
    time.sleep(0.8)
    conf = _wait_dialog(pid, 1.5, exclude=(dlg,))
    if not conf and win32gui.IsWindow(dlg) and win32gui.IsWindowVisible(dlg) and os.path.isdir(path):
        # folder pickers navigate into the typed folder first; the second OK selects it
        win32gui.PostMessage(win32gui.GetDlgItem(dlg, 1), win32con.BM_CLICK, 0, 0)
        time.sleep(0.8)
        conf = _wait_dialog(pid, 1.0, exclude=(dlg,))
    if conf:
        yes = win32gui.GetDlgItem(conf, 6)  # IDYES: "replace existing file?"
        if yes:
            btn = yes if overwrite else win32gui.GetDlgItem(conf, 7)
            win32gui.PostMessage(btn, win32con.BM_CLICK, 0, 0)
            time.sleep(0.6)
            return "confirmation answered: " + ("yes" if overwrite else "no")
        text = " ".join(win32gui.GetWindowText(c) for c in _children(conf)
                        if win32gui.GetClassName(c) == "Static" and win32gui.GetWindowText(c))
        win32gui.PostMessage(conf, win32con.WM_CLOSE, 0, 0)
        return "error: " + (text or win32gui.GetWindowText(conf))
    return "ok"


def _log_tail(n=15):
    if STATE["log"] and os.path.exists(STATE["log"]):
        with open(STATE["log"], encoding="utf-8", errors="replace") as f:
            return f.read().splitlines()[-n:]
    return []


@mcp.tool()
def setup_bindings() -> dict:
    """Writes the alias shortcuts (F13-F24) of all actions into PureRef.ini. Safe to repeat;
    the user's own shortcuts are kept. Takes effect for PureRef windows started afterwards.
    A backup of the original ini is kept as PureRef.ini.pureref_mcp.bak."""
    _write_bindings()
    present, missing = _bindings_state()
    running = _pureref_windows()
    return dict(ini=INI, aliases=len(present), missing=missing,
                note=("restart running PureRef windows to apply" if running else "applies on next start"))


@mcp.tool()
def live_open(files: list[str] | None = None, x: int = 0, y: int = 0) -> dict:
    """Starts a new PureRef window (own process, tracked by this server) and optionally loads a
    .pur or images. Aliases are set up first. Other PureRef windows are not touched."""
    present, missing = _bindings_state()
    if missing:
        _write_bindings()
    log = os.path.join(WORK, f"live_{int(time.time())}.log")
    args = [PUREREF]
    if files:
        args += ["-c", f"load;{','.join(_q(os.path.abspath(f)) for f in files)};{x};{y}"]
    before = {w["hwnd"] for w in _pureref_windows()}
    lf = open(log, "w", encoding="utf-8")
    proc = subprocess.Popen(args, stdout=lf, stderr=subprocess.STDOUT)
    purs = [os.path.abspath(f) for f in (files or []) if f.lower().endswith(".pur")]
    recent = _recent_snapshot()
    STATE.update(pid=proc.pid, proc=proc, owned=True, log=log, hwnd=None, shot=None,
                 file=purs[0] if len(purs) == 1 else None, recent=recent)
    end = time.time() + 20
    while time.time() < end:
        ws = [w for w in _pureref_windows() if w["pid"] == proc.pid and w["hwnd"] not in before]
        if ws:
            STATE["hwnd"] = ws[0]["hwnd"]
            time.sleep(1.0)
            return dict(ok=True, pid=proc.pid, hwnd=ws[0]["hwnd"], rect=ws[0]["rect"], log=log)
        time.sleep(0.3)
    return dict(ok=False, pid=proc.pid, log_tail=_log_tail())


@mcp.tool()
def live_attach(pid: int = 0) -> dict:
    """Tracks an already running PureRef window (the user's). Aliases work only if that window
    was started after setup_bindings — otherwise ask the user to restart PureRef."""
    ws = _pureref_windows()
    if pid:
        ws = [w for w in ws if w["pid"] == pid]
    if not ws:
        return dict(ok=False, error="no PureRef window found", windows=_pureref_windows())
    w = ws[0]
    STATE.update(hwnd=w["hwnd"], pid=w["pid"], owned=False, proc=None, log=None, shot=None, file=None)
    present, missing = _bindings_state()
    return dict(ok=True, window=w, others=ws[1:], aliases_in_ini=len(present),
                note="if live_action has no effect, PureRef was started before the aliases were written")


@mcp.tool()
def live_status() -> dict:
    """PureRef windows, the tracked one, alias setup state and the tail of the tracked process log."""
    present, missing = _bindings_state()
    tracked = None
    try:
        h = _hwnd()
        tracked = dict(hwnd=h, pid=STATE["pid"], owned=STATE["owned"], title=win32gui.GetWindowText(h),
                       rect=list(win32gui.GetWindowRect(h)), foreground=win32gui.GetForegroundWindow() == h)
    except RuntimeError:
        pass
    return dict(windows=_pureref_windows(), tracked=tracked, aliases=len(present), missing_aliases=missing,
                dialogs=_dialog_report(),
                log_tail=_log_tail())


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
            mouse.move(coords=_to_screen(at_x, at_y))
            time.sleep(0.1)
        for _ in range(max(1, repeat)):
            _send_keys(_combo_to_keys(ALIAS[a]))
            time.sleep(0.3)
    time.sleep(0.3)
    return dict(ok=True, action=a, alias=ALIAS[a], dialogs=_dialog_report())


@mcp.tool()
def live_keys(keys: str, restore_focus: bool = True) -> dict:
    """Sends raw keys to PureRef (pywinauto syntax: ^ Ctrl, + Shift, % Alt, {ENTER}, {ESC}, {DEL},
    {LEFT}, {F2}; '{VK_CONTROL down}' / 'up' to hold). Default PureRef shortcuts work too."""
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
        _send_keys("^v")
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
    vk = {"ctrl": "VK_CONTROL", "shift": "VK_SHIFT", "alt": "VK_MENU"}
    mods = [vk[m.strip().lower()] for m in modifiers.split("+") if m.strip()]
    p = _to_screen(x, y)
    with _Focused(restore_focus):
        for m in mods:
            _send_keys("{%s down}" % m)
        try:
            if action == "click":
                mouse.click(button=button, coords=p)
            elif action == "double":
                mouse.double_click(button=button, coords=p)
            elif action == "down":
                mouse.press(button=button, coords=p)
            elif action == "up":
                mouse.release(button=button, coords=p)
            elif action == "move":
                mouse.move(coords=p)
            elif action == "scroll":
                mouse.move(coords=p)
                mouse.scroll(coords=p, wheel_dist=wheel)
            elif action == "drag":
                q = _to_screen(x2, y2)
                mouse.press(button=button, coords=p)
                for i in range(1, 11):
                    mouse.move(coords=(p[0] + (q[0] - p[0]) * i // 10, p[1] + (q[1] - p[1]) * i // 10))
                    time.sleep(0.02)
                mouse.release(button=button, coords=q)
            else:
                raise ValueError(f"unknown action {action}")
            time.sleep(0.25)
        finally:
            for m in reversed(mods):
                _send_keys("{%s up}" % m)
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
    """Pastes image files into the live board at the cursor (clipboard file list + Paste).
    at_x/at_y in the last screenshot frame; default — window centre."""
    files = []
    for p in paths:
        files += _list_images(p) if os.path.isdir(p) else [os.path.abspath(p)]
    with _Focused(restore_focus):
        if at_x < 0:
            l, t, r, b = win32gui.GetWindowRect(_hwnd())
            pos = ((l + r) // 2, (t + b) // 2)
        else:
            pos = _to_screen(at_x, at_y)
        mouse.move(coords=pos)
        _set_clipboard_files(files)
        _send_keys(_combo_to_keys(ALIAS["Paste"]))
        time.sleep(0.5 + 0.05 * len(files))
    return dict(ok=True, pasted=len(files))


@mcp.tool()
def live_note(text: str, at_x: int = -1, at_y: int = -1, restore_focus: bool = True) -> dict:
    """Creates a text note at the cursor and fills it (clipboard paste, Cyrillic is fine).
    PureRef may parent the note to the last selected image. Editing ends with Esc."""
    with _Focused(restore_focus):
        h = _hwnd()
        if at_x >= 0:
            mouse.move(coords=_to_screen(at_x, at_y))
        _send_keys(_combo_to_keys(ALIAS["Note"]))
        time.sleep(0.6)
        old = _get_clipboard_text()
        _set_clipboard_text(text)
        _send_keys("^v")
        time.sleep(0.3)
        if old is not None:
            _set_clipboard_text(old)
        _send_keys("{ESC}")
        time.sleep(0.2)
    return dict(ok=True)


@mcp.tool()
def live_file_dialog(path: str, overwrite: bool = True, timeout_s: float = 8) -> dict:
    """Fills an open Windows file dialog of the tracked PureRef (after Save_As, Load, Load_Images,
    Scene, All_Images, Replace_image …): sets the file name / folder and confirms.
    overwrite answers the 'replace existing file?' question."""
    pid = STATE["pid"]
    dlg = _wait_dialog(pid, timeout_s)
    if not dlg:
        return dict(ok=False, error="no file dialog open")
    res = _fill_file_dialog(dlg, path, pid, overwrite)
    return dict(ok=True, dialog=win32gui.GetWindowText(dlg), result=res, still_open=bool(_dialogs(pid)))


@mcp.tool()
def live_save(path: str = "", restore_focus: bool = True, timeout_s: int = 900) -> dict:
    """Saves the live board: to its current file (Save) or, with path, via Save As + file dialog.
    Returns only when PureRef has finished writing the file (big boards are saved in the
    background and take a while) — or after timeout_s with ok=False."""
    pid = STATE["pid"]
    target = os.path.abspath(path) if path else _live_file()
    before = _file_state(target) if target else None
    with _Focused(restore_focus):
        if path:
            _send_keys(_combo_to_keys(ALIAS["Save_As"]))
            dlg = _wait_dialog(pid, 8)
            if not dlg:
                return dict(ok=False, error="Save As dialog did not open", dialogs=_dialog_report())
            r = _fill_file_dialog(dlg, os.path.abspath(path), pid, True)
        else:
            _send_keys(_combo_to_keys(ALIAS["Save"]))
            time.sleep(0.8)
            dlg = _wait_dialog(pid, 0.5)
            r = "Save opened a dialog: the scene has no file yet, pass a path" if dlg else "ok"
            if dlg:
                win32gui.PostMessage(dlg, win32con.WM_CLOSE, 0, 0)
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


@mcp.tool()
def live_load(path: str, restore_focus: bool = True) -> dict:
    """Opens a .pur in the live window (Load + file dialog). If the current scene has unsaved
    changes PureRef asks first — check with live_screenshot and answer with live_mouse."""
    pid = STATE["pid"]
    with _Focused(restore_focus):
        _send_keys(_combo_to_keys(ALIAS["Load"]))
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
    title = win32gui.GetWindowText(_hwnd())
    pur = os.path.abspath(save_first_to) if save_first_to else None
    if not pur:
        m = re.search(r"([A-Za-z]:[\\/][^*?\"<>|]+\.pur)", title)
        pur = m.group(1) if m else None
    if not pur:
        return dict(ok=False, error="current board file unknown — pass save_first_to", title=title)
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
            h = win32api.OpenProcess(win32con.PROCESS_TERMINATE, False, pid)
            win32api.TerminateProcess(h, 0)
        except Exception as e:
            return dict(ok=False, error=str(e))
        if STATE.get("recent") is not None:  # own windows must not leave their files in Recent
            time.sleep(0.5)
            _recent_restore(STATE["recent"])
        STATE.update(hwnd=None, pid=None, proc=None, owned=False, shot=None, file=None, recent=None)
        return dict(ok=True, closed=pid)
    with _Focused(False):
        _send_keys(_combo_to_keys(ALIAS["Close"]))
    time.sleep(1.0)
    alive = any(w["pid"] == pid for w in _pureref_windows())
    return dict(ok=not alive, still_open=alive, dialogs=_dialog_report() if alive else [],
                note="PureRef asks about unsaved changes — see live_screenshot" if alive else "")
