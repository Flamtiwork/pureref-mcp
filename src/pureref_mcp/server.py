"""pureref — local MCP server for PureRef 2.1 (stdio transport).

PureRef has no API. Two channels are combined here:

1. Headless CLI (documented): a separate PureRef process runs `-c` commands and exits.
   Commands: load, clearScene, save, exportScene, exportImages, exit.
   Tools board_* use it: build a board from a folder, add images, export, preview.
   Quirk: after `load;<file.pur>` PureRef can only `save` back to that same path,
   so "save as" is done by copying the file first.

2. Live window control: every PureRef action (menu, keyboard shortcuts page) gets an
   extra alias shortcut on F13-F24 written to PureRef.ini [Key_Bindings]
   (`<Action_Id>1Shortcut=Ctrl+F13`). Keys F13-F24 do not exist on keyboards, so they never
   clash with the user's shortcuts. The server focuses the PureRef window and sends the
   alias. PureRef reads the ini on start, so a window must be (re)started after setup.
   Tools live_* use it, plus mouse, keys, clipboard paste and Windows file dialogs.

Never print to stdout: it carries the MCP protocol. Logs go to stderr.
"""
import ctypes
import io
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time

import win32api
import win32clipboard as cb
import win32con
import win32gui
import win32process
from PIL import Image as PILImage, ImageDraw, ImageFont, ImageGrab
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.utilities.types import Image

try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)  # physical pixels for mouse and screenshots
except Exception:
    pass

from pywinauto import keyboard, mouse  # noqa: E402  (after DPI awareness)
from pywinauto.controls.hwndwrapper import HwndWrapper  # noqa: E402

PUREREF = os.environ.get("PUREREF_EXE", r"C:\Program Files\PureRef\PureRef.exe")
INI = os.path.expandvars(r"%APPDATA%\PureRef\PureRef.ini")
WORK = os.path.join(tempfile.gettempdir(), "pureref_mcp")
os.makedirs(WORK, exist_ok=True)
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".bmp", ".webp", ".tif", ".tiff", ".gif", ".heic", ".avif", ".tga"}

mcp = MCPServer("pureref")


def _log(*a):
    print(*a, file=sys.stderr, flush=True)


# --------------------------------------------------------------------------------------------
# Action catalog. Ids are PureRef's own [Key_Bindings] ids (validated against PureRef 2.1.3).
# The order fixes the alias shortcut of each action — append new ids at the end only.
# --------------------------------------------------------------------------------------------
ACTIONS = [
    # general
    ("Cancel_Progress", "Cancel the running load/save"),
    ("Help", "Help dialog"),
    ("About", "About dialog"),
    ("Hierarchy", "Hierarchy panel (tree of all items)"),
    ("Undo", "Undo"),
    ("Redo", "Redo"),
    ("Settings", "Settings dialog"),
    ("Command_Palette", "Command palette"),
    # mode / window
    ("Transparent_To_Mouse", "Mode: window transparent to mouse"),
    ("Overlay_Selection", "Mode: overlay selection"),
    ("Always_On_Top", "Mode: always on top"),
    ("Always_On_Bottom", "Mode: always on bottom"),
    ("Resize_To_Selection", "Window: resize to selection"),
    ("Lock_Window", "Window: lock position"),
    ("New_Window", "Window: new PureRef window"),
    ("Maximize", "Window: maximize"),
    ("Minimize", "Window: minimize"),
    ("Increase_Master_Opacity", "Window: less transparent"),
    ("Decrease_Master_Opacity", "Window: more transparent"),
    # canvas
    ("Lock_Canvas", "Canvas: lock"),
    ("Grid_none", "Canvas: no grid"),
    ("Grid_lines", "Canvas: line grid"),
    ("Grid_dots", "Canvas: dot grid"),
    ("Snap_to_grid", "Canvas: snap to grid"),
    ("Reset_Camera", "Camera: back to (0,0)"),
    ("Reset_Camera_Zoom", "Camera: zoom 100%"),
    ("Zoom_in", "Camera: zoom in 10%"),
    ("Zoom_out", "Camera: zoom out 10%"),
    ("Focus_Canvas", "Camera: fit whole canvas"),
    ("Focus_Image", "Camera: fit selection (repeat = back)"),
    ("Focus_Next_Image", "Camera: next image in hierarchy"),
    ("Focus_Previous_Image", "Camera: previous image in hierarchy"),
    ("Grayscale", "Canvas: grayscale (toggle)"),
    ("Optimize", "Canvas: fit snugly around all images"),
    # file
    ("Save", "Save scene (new scene: dialog)"),
    ("Save_As", "Save as… (dialog)"),
    ("Load", "Open .pur (dialog)"),
    ("Load_Images", "Add images (dialog)"),
    ("New_Scene", "New scene"),
    ("Open_scene_location", "Show scene file in Explorer"),
    ("Scene", "Export: whole scene as one image (dialog)"),
    ("Selected_as_Scene", "Export: selection as one image (dialog)"),
    ("All_Images", "Export: all images separately (dialog)"),
    ("Selected_Images", "Export: selected images separately (dialog)"),
    ("Close", "Close PureRef"),
    # edit
    ("Copy", "Copy"),
    ("Copy_as_file", "Copy as file"),
    ("Paste", "Paste at cursor"),
    ("Note", "Note at cursor (starts text editing)"),
    ("Draw", "Pen drawing"),
    ("Edit_item", "Edit selected note/drawing"),
    # selection
    ("Select_All", "Select all"),
    ("Clear_Selection", "Clear selection"),
    ("Delete", "Delete selection"),
    ("Group", "Group"),
    ("Ungroup", "Ungroup"),
    ("Parent", "Parent selection to the first selected item"),
    ("Reset_Cropping", "Reset cropping"),
    ("Reset_Transform", "Reset size and rotation"),
    ("Open_Source", "Open image source"),
    ("Toggle_Bilinear_Sampling", "Toggle bilinear sampling"),
    ("Toggle_Grayscale", "Selection grayscale (toggle)"),
    ("Toggle_Locked", "Lock/unlock selection"),
    ("Gizmo_crop", "Gizmo crop"),
    ("Comment", "Comment on selection"),
    ("Flip_Image_Horizontally", "Flip horizontally"),
    ("Flip_Image_Vertically", "Flip vertically"),
    ("Send_To_Back", "Send to back"),
    ("Send_To_Front", "Send to front"),
    ("Slideshow", "Slideshow of selection"),
    # arrange
    ("Optimal", "Arrange: optimal"),
    ("By_Name", "Arrange: by name"),
    ("By_Path", "Arrange: by file path"),
    ("By_Order", "Arrange: by hierarchy order"),
    ("By_Addition", "Arrange: by time added"),
    ("Arrange_Randomly", "Arrange: randomly"),
    ("Pack_All_And_Optimize", "Arrange: pack all to window and optimize"),
    # align
    ("Left", "Align left"),
    ("Right", "Align right"),
    ("Top", "Align top"),
    ("Bottom", "Align bottom"),
    ("Stack", "Stack in a pile"),
    ("Distribute_Horizontal", "Distribute in a horizontal row"),
    ("Distribute_Vertical", "Distribute in a vertical row"),
    # normalize
    ("Height", "Normalize: same height"),
    ("Width", "Normalize: same width"),
    ("Size", "Normalize: same longest side"),
    ("Normalize_Area", "Normalize: same area"),
    ("Normalize_Scale", "Normalize: same scale"),
    # images
    ("Manage_images", "Manage images"),
    ("Replace_image", "Replace image (dialog)"),
    ("Relink_Missing_Images", "Relink missing images"),
    ("Show_Color_Code", "Color picker (hold)"),
]
ACTION_IDS = [a for a, _ in ACTIONS]
_MODS = ["", "Ctrl+", "Shift+", "Alt+", "Ctrl+Shift+", "Ctrl+Alt+", "Alt+Shift+", "Ctrl+Alt+Shift+"]
_COMBOS = [m + f"F{k}" for m in _MODS for k in range(13, 25)]
assert len(ACTIONS) <= len(_COMBOS)
ALIAS = {a: _COMBOS[i] for i, a in enumerate(ACTION_IDS)}
_OUR_COMBOS = set(_COMBOS)


def _resolve_action(name: str) -> str:
    key = re.sub(r"[\s_]+", "_", name.strip()).lower()
    for a in ACTION_IDS:
        if a.lower() == key:
            return a
    hits = [a for a in ACTION_IDS if key in a.lower()]
    if len(hits) == 1:
        return hits[0]
    raise ValueError(f"Unknown action '{name}'" + (f"; candidates: {hits}" if hits else "; see live_actions"))


def _combo_to_keys(combo: str) -> str:
    parts = combo.split("+")
    mods = {"Ctrl": "^", "Shift": "+", "Alt": "%"}
    return "".join(mods[p] for p in parts[:-1]) + "{" + parts[-1] + "}"


# --------------------------------------------------------------------------------------------
# PureRef.ini key bindings
# --------------------------------------------------------------------------------------------
def _read_ini():
    if not os.path.exists(INI):
        return []
    with open(INI, encoding="utf-8-sig") as f:
        return f.read().splitlines()


def _bindings_state():
    """Returns (present, missing) of our aliases in the ini."""
    lines = _read_ini()
    vals = {}
    sec = None
    for ln in lines:
        if ln.startswith("["):
            sec = ln.strip()
            continue
        if sec == "[Key_Bindings]" and "=" in ln:
            k, v = ln.split("=", 1)
            vals[k.lower()] = v
    present, missing = [], []
    for a in ACTION_IDS:
        ok = any(vals.get(f"{a}{n}shortcut".lower()) == ALIAS[a] for n in range(1, 10))
        (present if ok else missing).append(a)
    return present, missing


def _write_bindings():
    lines = _read_ini()
    out, kb, sec = [], [], None
    for ln in lines:
        if ln.startswith("["):
            sec = ln.strip()
            if sec != "[Key_Bindings]":
                out.append(ln)
            continue
        (kb if sec == "[Key_Bindings]" else out).append(ln)
    # drop our previous aliases (recognized by their F13-F24 combo) with their Buttons/Context keys
    ours = set()
    for ln in kb:
        m = re.match(r"(.+?)(\d+)Shortcut=(.*)$", ln)
        if m and m.group(3) in _OUR_COMBOS:
            ours.add((m.group(1), m.group(2)))
    kept = []
    for ln in kb:
        m = re.match(r"(.+?)(\d+)(Shortcut|Buttons|Context)=", ln)
        if m and (m.group(1), m.group(2)) in ours:
            continue
        if ln.strip():
            kept.append(ln)
    used = set()
    for ln in kept:
        m = re.match(r"(.+?)(\d+)Shortcut=", ln)
        if m:
            used.add((m.group(1).lower(), int(m.group(2))))
    for a in ACTION_IDS:
        n = 1
        while (a.lower(), n) in used:  # user's own aliases keep their slots, ours takes the next
            n += 1
        kept += [f"{a}{n}Shortcut={ALIAS[a]}", f"{a}{n}Buttons=0"]
    if lines and not os.path.exists(INI + ".pureref_mcp.bak"):
        shutil.copy2(INI, INI + ".pureref_mcp.bak")
    text = "\n".join(out).rstrip("\n")
    text += "\n\n[Key_Bindings]\n" + "\n".join(kept) + "\n"
    os.makedirs(os.path.dirname(INI), exist_ok=True)
    with open(INI, "w", encoding="utf-8") as f:
        f.write(text)


# --------------------------------------------------------------------------------------------
# Headless CLI
# --------------------------------------------------------------------------------------------
def _startupinfo():
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 7  # SW_SHOWMINNOACTIVE: no focus stealing
    return si


_RECENT_RE = re.compile(r"^(RecentFiles\d+|Last_Browse_Path)=")


def _recent_snapshot():
    return [ln for ln in _read_ini() if _RECENT_RE.match(ln)]


def _recent_restore(snapshot):
    """Headless runs must not push their files into the user's Recent list."""
    lines = _read_ini()
    if [ln for ln in lines if _RECENT_RE.match(ln)] == snapshot:
        return
    out, done = [], False
    for ln in lines:
        if _RECENT_RE.match(ln):
            if not done:
                out += snapshot
                done = True
            continue
        out.append(ln)
    with open(INI, "w", encoding="utf-8") as f:
        f.write("\n".join(out) + "\n")


def _cli(cmds, cwd=None, timeout=1800):
    recent = _recent_snapshot()
    try:
        return _cli_run(cmds, cwd, timeout)
    finally:
        _recent_restore(recent)


def _cli_run(cmds, cwd=None, timeout=1800):
    if not cmds or cmds[-1].split(";")[0] != "exit":
        cmds = list(cmds) + ["exit"]
    args = [PUREREF]
    for c in cmds:
        args += ["-c", c]
    r = subprocess.run(args, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                       timeout=timeout, startupinfo=_startupinfo())
    out = (r.stdout or "") + (r.stderr or "")
    problems = [ln.strip() for ln in out.splitlines() if ln.startswith(("[Warning]", "[Critical]", "[Fatal]", "\t"))]
    return dict(exit_code=r.returncode, problems=problems[-30:])


def _q(path: str) -> str:
    """Escapes a path for the load command (comma list)."""
    if ";" in path:
        raise ValueError(f"PureRef CLI cannot take ';' in a path: {path}")
    return path.replace(",", ",,")


def _cli_chunked(load_cmds, out_pur, cwd, tail=(), limit=28000):
    """Runs load commands in several PureRef processes when the command line would be too long."""
    chunks, cur, size = [], [], 0
    for c in load_cmds:
        if cur and size + len(c) + 8 > limit:
            chunks.append(cur)
            cur, size = [], 0
        cur.append(c)
        size += len(c) + 8
    chunks.append(cur)
    results = []
    for i, ch in enumerate(chunks):
        pre = [f"load;{_q(out_pur)}"] if i > 0 else []
        post = [f"save;{out_pur}"] + (list(tail) if i == len(chunks) - 1 else [])
        results.append(_cli(pre + ch + post, cwd=cwd))
    return dict(runs=len(chunks), exit_codes=[r["exit_code"] for r in results],
                problems=[p for r in results for p in r["problems"]])


def _rel(path, base):
    try:
        r = os.path.relpath(path, base)
        return r if len(r) < len(path) else path
    except ValueError:
        return path


def _image_size(path):
    try:
        with PILImage.open(path) as im:
            return im.size
    except Exception:
        return None


def _card(text, path, w=4000, h=500):
    im = PILImage.new("RGB", (w, h), (40, 40, 40))
    d = ImageDraw.Draw(im)
    try:
        font = ImageFont.truetype("arialbd.ttf", int(h * 0.42))
    except OSError:
        font = ImageFont.load_default()
    d.text((40, int(h * 0.2)), text, fill=(255, 215, 0), font=font)
    im.save(path)


def _layout_rows(files, x0, y0, row_width, gap, cwd):
    """Places images in rows of at most row_width px (native size). Returns (cmds, bottom_y, right_x)."""
    cmds, x, y, row_h, right = [], 0, y0, 0, x0
    for f in files:
        sz = _image_size(f)
        if not sz:
            continue
        w, h = sz
        if x > 0 and x + w > row_width:
            y += row_h + gap
            x, row_h = 0, 0
        cmds.append(f"load;{_q(_rel(f, cwd))};{x0 + x + w // 2};{y + h // 2}")
        right = max(right, x0 + x + w)
        x += w + gap
        row_h = max(row_h, h)
    return cmds, y + row_h, right


def _list_images(folder):
    return [os.path.join(folder, f) for f in sorted(os.listdir(folder))
            if os.path.splitext(f)[1].lower() in IMAGE_EXT and os.path.isfile(os.path.join(folder, f))]


def _preview_image(png, max_size):
    with PILImage.open(png) as im:
        im = im.convert("RGB")
        k = min(1.0, max_size / max(im.size))
        if k < 1:
            im = im.resize((int(im.width * k), int(im.height * k)), PILImage.LANCZOS)
        jpg = os.path.splitext(png)[0] + ".jpg"
        im.save(jpg, quality=85)
    return jpg


@mcp.tool()
def pureref_cli(commands: list[str], cwd: str = "", timeout_s: int = 1800) -> dict:
    """Runs raw PureRef CLI commands in a separate headless PureRef process ('exit' is appended).
    Commands (`[]` optional, `()` default):
      load;<paths comma-separated, commas doubled>;[x(0)];[y(0)]   — .pur or images; x,y = centre
      clearScene
      save;<path.pur>          (after load of a .pur only the same path can be saved)
      exportScene;<png>;[w(-1)];[h(-1)];[background(true)];[borders(true)];[children(true)]
      exportImages;<existing dir>;[cropping(true)];[name template: %0 name %1 seq %2 seq0 %3 scene]
    Relative paths resolve against `cwd`."""
    return _cli(commands, cwd=cwd or None, timeout=timeout_s)


@mcp.tool()
def board_build(source: str, out_pur: str, title: str = "", row_width_px: int = 16000, gap_px: int = 80,
                section_cards: bool = True, preview: bool = True) -> dict:
    """Builds a new PureRef board from a folder. Images in the folder root come first; every
    subfolder becomes a section (gold title card, then its images in rows). Images keep native
    size, rows wrap at row_width_px. Overwrites out_pur. Writes <board>.preview.jpg if preview."""
    source = os.path.abspath(source)
    cards = os.path.join(os.path.dirname(os.path.abspath(out_pur)), "_cards")
    os.makedirs(cards, exist_ok=True)
    cmds, y, n_img = [], 0, 0
    if title:
        p = os.path.join(cards, "00_title.png")
        _card(title, p, 6000, 700)
        cmds.append(f"load;{_q(_rel(p, source))};3000;350")
        y = 700 + gap_px * 4
    sections = [("", source)] + [(d, os.path.join(source, d)) for d in sorted(os.listdir(source))
                                 if os.path.isdir(os.path.join(source, d)) and not d.startswith("_")]
    for name, folder in sections:
        files = _list_images(folder)
        if not files:
            continue
        if name and section_cards:
            label = re.sub(r"^\d+_", "", name).replace("_", " ").upper()
            p = os.path.join(cards, f"{name}.png")
            _card(f"{label}  ({len(files)})", p)
            cmds.append(f"load;{_q(_rel(p, source))};2000;{y + 250}")
            y += 500 + gap_px
        c, bottom, _ = _layout_rows(files, 0, y, row_width_px, gap_px, source)
        cmds += c
        n_img += len(c)
        y = bottom + gap_px * 6
    if not cmds:
        return dict(error=f"no images in {source}")
    out_pur = os.path.abspath(out_pur)
    if os.path.exists(out_pur):
        os.remove(out_pur)
    res = _cli_chunked(cmds, out_pur, cwd=source)
    res.update(ok=os.path.exists(out_pur), board=out_pur, images=n_img)
    if preview and res["ok"]:
        res["preview"] = _export_preview(out_pur, 2400)
    return res


def _work_copy(pur, out_pur):
    """PureRef saves a loaded .pur only to the same path: copy first when the target differs."""
    pur, out_pur = os.path.abspath(pur), os.path.abspath(out_pur or pur)
    if out_pur != pur:
        shutil.copy2(pur, out_pur)
    return out_pur


@mcp.tool()
def board_add_images(pur: str, images: list[str], x: int = 0, y: int = 0, row_width_px: int = 8000,
                     gap_px: int = 80, out_pur: str = "") -> dict:
    """Adds images (files or folders) to an existing board in rows starting at the top-left
    corner (x, y) in scene pixels. Saves to out_pur (default: in place). Scene coordinates of the
    existing items are unknown to the CLI — check with board_preview / live_screenshot."""
    files = []
    for p in images:
        files += _list_images(p) if os.path.isdir(p) else [os.path.abspath(p)]
    target = _work_copy(pur, out_pur)
    cwd = os.path.dirname(target)
    cmds, bottom, right = _layout_rows(files, x, y, row_width_px, gap_px, cwd)
    res = _cli_chunked([f"load;{_q(target)}"] + cmds, target, cwd=cwd)
    res.update(board=target, added=len(cmds), placed_bbox=[x, y, right, bottom])
    return res


@mcp.tool()
def board_export(pur: str, out_png: str, width: int = -1, height: int = -1, background: bool = True,
                 borders: bool = True, children: bool = True) -> dict:
    """Exports the whole board as one image (exportScene). width/height 1..20000 or -1 = scene size."""
    b = lambda v: "true" if v else "false"
    r = _cli([f"load;{_q(os.path.abspath(pur))}",
              f"exportScene;{os.path.abspath(out_png)};{width};{height};{b(background)};{b(borders)};{b(children)}"])
    r.update(ok=os.path.exists(out_png), out=os.path.abspath(out_png))
    return r


@mcp.tool()
def board_export_images(pur: str, out_dir: str, cropping: bool = True, name_template: str = "") -> dict:
    """Exports every image of the board as a separate PNG (exportImages). Template:
    %0 original name, %1 sequence, %2 sequence with zeros, %3 scene name; '' = original names."""
    os.makedirs(out_dir, exist_ok=True)
    cmd = f"exportImages;{os.path.abspath(out_dir)};{'true' if cropping else 'false'}"
    if name_template:
        cmd += f";{name_template}"
    r = _cli([f"load;{_q(os.path.abspath(pur))}", cmd])
    r.update(files=len(os.listdir(out_dir)), out_dir=os.path.abspath(out_dir))
    return r


def _export_preview(pur, max_size):
    png = os.path.splitext(os.path.abspath(pur))[0] + ".preview.png"
    _cli([f"load;{_q(os.path.abspath(pur))}", f"exportScene;{png};{min(max_size * 2, 20000)};-1"])
    if not os.path.exists(png):
        return None
    jpg = _preview_image(png, max_size)
    os.remove(png)
    return jpg


@mcp.tool()
def board_preview(pur: str, max_size: int = 1600):
    """Renders the board headlessly and returns a preview image (also saved as <board>.preview.jpg)."""
    jpg = _export_preview(pur, max_size)
    if not jpg:
        return "export failed"
    return [json.dumps(dict(preview=jpg)), Image(path=jpg)]


@mcp.tool()
def board_merge(boards: list[str], out_pur: str, offsets: list[list[int]] | None = None) -> dict:
    """Merges several boards into one by exporting each board's images and loading them back.
    Loses notes, crops and transforms (only image files survive). offsets: [[x,y], ...] per board,
    default — boards stacked vertically by their exported scene height."""
    tmp_root = tempfile.mkdtemp(dir=WORK, prefix="merge_")
    cmds, y = [], 0
    for i, b in enumerate(boards):
        d = os.path.join(tmp_root, f"b{i}")
        os.makedirs(d)
        _cli([f"load;{_q(os.path.abspath(b))}", f"exportImages;{d};true"])
        files = _list_images(d)
        ox, oy = (offsets[i] if offsets and i < len(offsets) else (0, y))
        c, bottom, _ = _layout_rows(files, ox, oy, 16000, 80, tmp_root)
        cmds += c
        y = bottom + 600
    out_pur = os.path.abspath(out_pur)
    if os.path.exists(out_pur):
        os.remove(out_pur)
    res = _cli_chunked(cmds, out_pur, cwd=tmp_root)
    res.update(ok=os.path.exists(out_pur), board=out_pur, note="images are embedded copies from " + tmp_root)
    return res


# --------------------------------------------------------------------------------------------
# Live window
# --------------------------------------------------------------------------------------------
STATE = dict(hwnd=None, pid=None, owned=False, proc=None, log=None, shot=None)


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
    STATE.update(pid=proc.pid, proc=proc, owned=True, log=log, hwnd=None, shot=None)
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
    STATE.update(hwnd=w["hwnd"], pid=w["pid"], owned=False, proc=None, log=None, shot=None)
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
def live_save(path: str = "", restore_focus: bool = True) -> dict:
    """Saves the live board: to its current file (Save) or, with path, via Save As + file dialog."""
    pid = STATE["pid"]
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
    time.sleep(1.0)
    return dict(ok=r in ("ok", "confirmation answered: yes"), result=r, log_tail=_log_tail(5))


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
        STATE.update(hwnd=None, pid=None, proc=None, owned=False, shot=None)
        return dict(ok=True, closed=pid)
    with _Focused(False):
        _send_keys(_combo_to_keys(ALIAS["Close"]))
    time.sleep(1.0)
    alive = any(w["pid"] == pid for w in _pureref_windows())
    return dict(ok=not alive, still_open=alive, dialogs=_dialog_report() if alive else [],
                note="PureRef asks about unsaved changes — see live_screenshot" if alive else "")


def main():
    if not os.path.exists(PUREREF):
        _log(f"PureRef not found at {PUREREF}; set PUREREF_EXE")
    mcp.run()


if __name__ == "__main__":
    main()
