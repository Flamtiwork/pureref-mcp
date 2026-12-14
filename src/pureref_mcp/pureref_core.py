"""pureref — shared part of the local MCP server for PureRef 2.1 (stdio transport): Windows and Linux.

Files: pureref_core.py (this: CLI, .pur file, board_* tools, key aliases), live_windows.py (live_* on Windows:
Win32 + pywinauto), live_linux.py (live_* on Linux: xdotool / xclip / ImageMagick, PureRef under X11 or
XWayland), server.py (entry: picks the live module of this OS).

PureRef has no API. Three channels are combined here:

1. Headless CLI (documented): a separate PureRef process runs `-c` commands and exits.
   Commands: load, clearScene, save, exportScene, exportImages, exit.
   Tools board_* use it: build a board from a folder, add images, export, preview.
   Quirks: after `load;<file.pur>` PureRef can only `save` back to that same path,
   so "save as" is done by copying the file first. `save` runs in the background: a process
   ended right after it loses the write, so runs with `save` wait for the file (_wait_saved).

2. The .pur file itself (SQLite inside, see _PurDB): hierarchy, groups, names — board_tree,
   board_group, board_group_sections, board_ungroup, board_rename. No PureRef process.

3. Live window control: every PureRef action (menu, keyboard shortcuts page) gets an
   extra alias shortcut on F13-F24 written to PureRef.ini [Key_Bindings]
   (`<Action_Id>1Shortcut=Ctrl+F13`). Keys F13-F24 do not exist on keyboards, so they never
   clash with the user's shortcuts. The server focuses the PureRef window and sends the
   alias. PureRef reads the ini on start, so a window must be (re)started after setup.
   Tools live_* use it, plus mouse, keys, clipboard paste and file dialogs (live_windows / live_linux).

Never print to stdout: it carries the MCP protocol. Logs go to stderr.
"""
import glob
import hashlib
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

from PIL import Image as PILImage, ImageDraw, ImageFont
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.utilities.types import Image

WINDOWS = os.name == "nt"


def _find_pureref():
    """PureRef executable: PUREREF_EXE (or PUREREF) env -> standard place of this OS -> PATH.
    Linux: the AUR package (pureref), an AppImage in ~/Apps or ~/Applications, /opt/PureRef."""
    for p in (os.environ.get("PUREREF_EXE", ""), os.environ.get("PUREREF", "")):
        if p and os.path.isfile(p):
            return p
    if WINDOWS:
        cands = [os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "PureRef", "PureRef.exe")]
    else:
        home = os.path.expanduser("~")
        cands = (glob.glob(os.path.join(home, "Apps", "PureRef*")) + glob.glob(os.path.join(home, "Applications", "PureRef*"))
                 + ["/opt/PureRef/PureRef", "/opt/pureref/PureRef", "/usr/bin/PureRef", "/usr/bin/pureref"])
    for p in cands:
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return shutil.which("PureRef") or shutil.which("pureref") or cands[0]


PUREREF = _find_pureref()
# QSettings IniFormat, organisation and application "PureRef": %APPDATA% on Windows, ~/.config on Linux
INI = (os.path.join(os.environ.get("APPDATA", ""), "PureRef", "PureRef.ini") if WINDOWS else
       os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config"),
                    "PureRef", "PureRef.ini"))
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
def _cli_kw():
    """Popen arguments of a headless CLI run. Windows: minimized, no focus stealing. Linux: Qt offscreen
    platform, so no window appears at all (PUREREF_MCP_QPA overrides, e.g. xcb if offscreen fails)."""
    if WINDOWS:
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 7  # SW_SHOWMINNOACTIVE: no focus stealing
        return dict(startupinfo=si)
    return dict(env=dict(os.environ, QT_QPA_PLATFORM=os.environ.get("PUREREF_MCP_QPA", "offscreen")))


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


def _problems(out):
    return [ln.strip() for ln in out.splitlines() if ln.startswith(("[Warning]", "[Critical]", "[Fatal]", "\t"))]


def _file_state(path):
    try:
        st = os.stat(path)
        return st.st_mtime, st.st_size
    except OSError:
        return None


def _file_free(path):
    """True when no process holds the file open. Windows: an exclusive open succeeds. Linux: no /proc/<pid>/fd
    of this user points to the file."""
    if WINDOWS:
        import win32con
        import win32file
        try:
            h = win32file.CreateFile(path, win32con.GENERIC_READ, 0, None, win32con.OPEN_EXISTING, 0, None)
            h.Close()
            return True
        except Exception:
            return False
    real = os.path.realpath(path)
    for fd in glob.glob("/proc/[0-9]*/fd/*"):
        try:
            if os.readlink(fd) == real:
                return False
        except OSError:
            continue
    return True


def _wait_saved(path, before, timeout, proc=None, settle=2.0):
    """Waits until PureRef has finished writing `path`: the file changed against `before`
    ((mtime, size) or None), its size is stable for `settle` s and nobody holds it open.
    PureRef 2 saves in the background: `exit` right after `save`, or killing the window, cuts the
    write off (a 460 MB board silently stays unchanged). Returns (ok, seconds, reason)."""
    t0 = time.time()
    last, since = None, None
    while time.time() - t0 < timeout:
        st = _file_state(path)
        if st and st != before:
            if st != last:
                last, since = st, time.time()
            elif time.time() - since >= settle and _file_free(path):
                return True, round(time.time() - t0, 1), "saved"
        if proc is not None and proc.poll() is not None and (not st or st == before):
            return False, round(time.time() - t0, 1), f"PureRef exited ({proc.returncode}) without saving"
        time.sleep(0.5)
    return False, round(time.time() - t0, 1), "timeout: file not written"


def _cli_run(cmds, cwd=None, timeout=1800):
    """Runs commands in one headless process. A `save` splits the run: the process is kept alive
    until the file is completely written (see _wait_saved), then ended; later commands run in a
    new process that loads the saved board."""
    cmds = [c for c in cmds if c.split(";")[0] != "exit"]
    saves = [i for i, c in enumerate(cmds) if c.split(";")[0] == "save"]
    if not saves:
        return _cli_plain(cmds + ["exit"], cwd, timeout)
    i = saves[0]
    target = cmds[i].split(";", 1)[1]
    target_abs = target if os.path.isabs(target) else os.path.join(cwd or os.getcwd(), target)
    before = _file_state(target_abs)
    args = [PUREREF]
    for c in cmds[:i + 1]:
        args += ["-c", c]
    log = tempfile.NamedTemporaryFile(dir=WORK, prefix="cli_", suffix=".log", delete=False)
    proc = subprocess.Popen(args, cwd=cwd, stdout=log, stderr=subprocess.STDOUT, **_cli_kw())
    ok, secs, why = _wait_saved(target_abs, before, timeout, proc)
    if proc.poll() is None:
        proc.kill()
        proc.wait(10)
    log.close()
    with open(log.name, encoding="utf-8", errors="replace") as f:
        out = f.read()
    for _ in range(10):  # the killed process may hold the log a moment longer
        try:
            os.remove(log.name)
            break
        except OSError:
            time.sleep(0.5)
    res = dict(exit_code=0 if ok else 1, problems=_problems(out)[-30:], saved=dict(file=target_abs, ok=ok, seconds=secs, result=why))
    rest = cmds[i + 1:]
    if ok and rest:
        nxt = _cli_run([f"load;{_q(target_abs)}"] + rest, cwd, timeout)
        res["exit_code"] = nxt["exit_code"]
        res["problems"] += nxt["problems"]
        if "saved" in nxt:
            res["saved_more"] = nxt["saved"]
    return res


def _cli_plain(cmds, cwd=None, timeout=1800):
    args = [PUREREF]
    for c in cmds:
        args += ["-c", c]
    r = subprocess.run(args, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                       timeout=timeout, **_cli_kw())
    out = (r.stdout or "") + (r.stderr or "")
    return dict(exit_code=r.returncode, problems=_problems(out)[-30:])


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
        r = _cli(pre + ch + post, cwd=cwd)
        results.append(r)
        if not r.get("saved", {}).get("ok"):
            break  # the next chunk would load a board that was not written
    saves = [r.get("saved", {}) for r in results]
    return dict(ok=len(results) == len(chunks) and all(s.get("ok") for s in saves), runs=len(results),
                chunks=len(chunks), exit_codes=[r["exit_code"] for r in results],
                save_seconds=[s.get("seconds") for s in saves],
                save_result=[s.get("result") for s in saves if not s.get("ok")],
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


# Bold fonts with Cyrillic, first found wins: Windows, then Linux (ttf-dejavu, ttf-liberation, noto-fonts), then macOS.
# Pillow looks a bare file name up in the system font folders (Windows Fonts, XDG data dirs on Linux).
CARD_FONTS = ("arialbd.ttf", "DejaVuSans-Bold.ttf", "LiberationSans-Bold.ttf", "NotoSans-Bold.ttf",
              "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
              "/usr/share/fonts/liberation/LiberationSans-Bold.ttf", "/usr/share/fonts/noto/NotoSans-Bold.ttf",
              "/System/Library/Fonts/Supplemental/Arial Bold.ttf")


def _card_font(size):
    for name in CARD_FONTS:
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    _log("pureref: no bold TrueType font found for title cards (install ttf-dejavu) - using Pillow's default")
    try:
        return ImageFont.load_default(size)      # Pillow 10.1+: scalable default font
    except TypeError:
        return ImageFont.load_default()


def _card(text, path, w=4000, h=500):
    im = PILImage.new("RGB", (w, h), (40, 40, 40))
    d = ImageDraw.Draw(im)
    font = _card_font(int(h * 0.42))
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


# --------------------------------------------------------------------------------------------
# .pur file access (PureRef 2.1): direct edit of the scene database, no PureRef process
# --------------------------------------------------------------------------------------------
# Layout (found 09.11.2026 on PureRef 2.1.3): a .pur is a SQLite database whose first H bytes are
# moved to the end of the file; their place at the start holds the PureRef header (QDataStream):
#   QString "2.1" | uint32 | qint64 database length | QString app version | QString hash |
#   uint32 n + n bytes JPEG thumbnail                                      (H = header length)
#   file = header + db[H:] + db[:H]
# Tables: items (parent -1 = top level, id, name, transform, sort_order, z, opacity, locked,
# comment), items_images / images, items_notes, items_drawings, items_groups (id,
# background_color, lock_mode). A group is an `items` row + an `items_groups` row; children point
# to it through `parent`, their transforms are local to the group. Binary Qt values are stored as
# TEXT made of latin-1 characters: QVariant(type uint32, null flag byte, payload).
# The hash is the MD5 (hex, UTF-16 QString) of everything after it in the file — thumbnail
# block and database; PureRef refuses big boards with a wrong one ("Checksum mismatch"), so
# _write recomputes it. The thumbnail is left as is (PureRef refreshes it on its next save).
_QT_TRANSFORM = 80   # QMetaType id of QTransform in a QVariant


def _pur_split(pur):
    """Returns (header bytes, db length) of a .pur, validating the layout."""
    size = os.path.getsize(pur)
    with open(pur, "rb") as f:
        head = f.read(22)
        n = struct.unpack(">I", head[:4])[0]
        if head[4:4 + n] != "2.1".encode("utf-16-be"):
            raise ValueError(f"{pur}: not a PureRef 2.1 board (version {head[4:4 + n]!r})")
        dblen = struct.unpack(">q", head[14:22])[0]
        h = size - dblen
        f.seek(dblen)
        if h <= 22 or f.read(16) != b"SQLite format 3\x00":
            raise ValueError(f"{pur}: unknown .pur layout")
        f.seek(0)
        return f.read(h), dblen


def _copy_range(src, dst, start, length, chunk=1 << 24):
    src.seek(start)
    while length > 0:
        b = src.read(min(chunk, length))
        if not b:
            raise IOError("unexpected end of file")
        dst.write(b)
        length -= len(b)


class _PurDB:
    """with _PurDB(pur, out_pur) as db: ... — db is a sqlite3 connection to a temporary copy of the
    scene; on a clean exit with db.dirty set the board is written to out_pur (default: in place)
    through a temporary file + replace, so the board is never half-written."""

    def __init__(self, pur, out_pur=""):
        self.pur = os.path.abspath(pur)
        self.out = os.path.abspath(out_pur or pur)
        self.dirty = False

    def __enter__(self):
        import sqlite3
        if not _file_free(self.pur):
            raise RuntimeError(f"{self.pur} is open for writing by another process (PureRef still saving?)")
        self.header, dblen = _pur_split(self.pur)
        h = len(self.header)
        self.tmp = os.path.join(WORK, f"scene_{os.getpid()}_{int(time.time() * 1000)}.db")
        with open(self.pur, "rb") as f, open(self.tmp, "wb") as o:
            _copy_range(f, o, dblen, h)
            _copy_range(f, o, h, dblen - h)
        self.con = sqlite3.connect(self.tmp)
        self.con.text_factory = bytes
        self.con.execute("PRAGMA journal_mode=MEMORY")
        return self

    def __exit__(self, et, ev, tb):
        try:
            if et is None and self.dirty:
                self.con.commit()
                self.con.close()
                self._write()
            else:
                self.con.close()
        finally:
            if os.path.exists(self.tmp):
                os.remove(self.tmp)

    def _write(self):
        h = len(self.header)
        dblen = os.path.getsize(self.tmp)
        header = self.header[:14] + struct.pack(">q", dblen) + self.header[22:]
        # header: QString version | uint32 | qint64 dblen | QString app version | QString hash | rest
        o1 = 4 + struct.unpack(">I", header[:4])[0] + 12
        o2 = o1 + 4 + struct.unpack(">I", header[o1:o1 + 4])[0]
        n_hash = struct.unpack(">I", header[o2:o2 + 4])[0]
        o3 = o2 + 4 + n_hash
        if n_hash != 64:
            raise ValueError(f"unexpected .pur header (hash field {n_hash} bytes)")
        md5 = hashlib.md5()
        part = self.out + ".pureref_mcp.part"
        with open(self.tmp, "rb") as f, open(part, "w+b") as o:
            o.write(header)
            md5.update(header[o3:])
            for start, length in ((h, dblen - h), (0, h)):
                f.seek(start)
                while length > 0:
                    b = f.read(min(1 << 24, length))
                    o.write(b)
                    md5.update(b)
                    length -= len(b)
            o.seek(o2 + 4)
            o.write(md5.hexdigest().encode("utf-16-be"))
        os.replace(part, self.out)

    # ---- values ------------------------------------------------------------------------------
    @staticmethod
    def raw(v):
        return v.decode("utf-8").encode("latin-1") if isinstance(v, bytes) else b""

    @staticmethod
    def text(v):
        """TEXT column value read as bytes -> str to write back as TEXT (not BLOB)."""
        return v.decode("utf-8") if isinstance(v, bytes) else v

    @staticmethod
    def txt(raw):
        return raw.decode("latin-1")

    @classmethod
    def transform(cls, v):
        """QTransform -> (m11, m12, m21, m22, dx, dy) (Qt row-vector convention)."""
        r = cls.raw(v)
        if len(r) < 77:
            return (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
        m = struct.unpack(">9d", r[5:77])
        return (m[0], m[1], m[3], m[4], m[6], m[7])

    @classmethod
    def pack_transform(cls, t):
        m11, m12, m21, m22, dx, dy = t
        return cls.txt(struct.pack(">IB9d", _QT_TRANSFORM, 0, m11, m12, 0.0, m21, m22, 0.0, dx, dy, 1.0))

    @staticmethod
    def compose(a, b):
        """Apply a, then b."""
        a11, a12, a21, a22, ax, ay = a
        b11, b12, b21, b22, bx, by = b
        return (a11 * b11 + a12 * b21, a11 * b12 + a12 * b22,
                a21 * b11 + a22 * b21, a21 * b12 + a22 * b22,
                ax * b11 + ay * b21 + bx, ax * b12 + ay * b22 + by)

    @staticmethod
    def apply(t, x, y):
        m11, m12, m21, m22, dx, dy = t
        return m11 * x + m21 * y + dx, m12 * x + m22 * y + dy

    # ---- scene ---------------------------------------------------------------------------------
    def items(self):
        """{id: dict(id, parent, name, kind, local, world, bbox, children, source, z, sort)}"""
        c = self.con
        kinds = {}
        for t, k in (("items_images", "image"), ("items_notes", "note"), ("items_drawings", "drawing"),
                     ("items_groups", "group")):
            for (i,) in c.execute(f"SELECT id FROM {t}"):
                kinds[i] = k
        imgs = {i: (self.transform(it), w, h, (src or org or b"").decode("utf-8", "replace"))
                for i, it, w, h, src, org in c.execute(
                    "SELECT ii.id, ii.image_transform, im.width, im.height, im.source, im.origin "
                    "FROM items_images ii JOIN images im ON im.id = ii.image")}
        out = {}
        for parent, i, name, tr, sort, z in c.execute("SELECT parent, id, name, transform, sort_order, z FROM items"):
            out[i] = dict(id=i, parent=parent, name=(name or b"").decode("utf-8", "replace"),
                          kind=kinds.get(i, "item"), local=self.transform(tr), sort=sort, z=z or 0.0,
                          children=[], source=imgs[i][3] if i in imgs else "")
        for i, it in out.items():
            if it["parent"] in out:
                out[it["parent"]]["children"].append(i)

        def world(i, seen=()):
            it = out[i]
            if "world" not in it:
                p = it["parent"]
                it["world"] = (self.compose(it["local"], world(p, seen + (i,))) if p in out and p not in seen
                               else it["local"])
            return it["world"]

        def bbox(i):
            it = out[i]
            if "bbox" in it:
                return it["bbox"]
            pts = []
            if i in imgs:
                t, w, h, _ = imgs[i]
                full = self.compose(t, world(i))
                pts = [self.apply(full, x, y) for x, y in ((0, 0), (w, 0), (w, h), (0, h))]
            else:
                pts = [self.apply(world(i), 0, 0)]
            boxes = [[min(p[0] for p in pts), min(p[1] for p in pts), max(p[0] for p in pts), max(p[1] for p in pts)]]
            boxes += [bbox(ch) for ch in it["children"]]
            it["bbox"] = [round(min(b[0] for b in boxes)), round(min(b[1] for b in boxes)),
                          round(max(b[2] for b in boxes)), round(max(b[3] for b in boxes))]
            return it["bbox"]

        for i in out:
            world(i)
            bbox(i)
        return out

    def make_group(self, ids, name, items=None):
        """Groups items that share one parent into a new named group (PureRef's own Group: the group
        sits at the centre of the children, children keep their place on the canvas)."""
        items = items or self.items()
        ids = [i for i in dict.fromkeys(ids) if i in items]
        if not ids:
            raise ValueError("nothing to group")
        parents = {items[i]["parent"] for i in ids}
        if len(parents) != 1:
            raise ValueError(f"items have different parents {sorted(parents)} — group siblings only")
        parent = parents.pop()
        pw = items[parent]["world"] if parent in items else (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
        boxes = [items[i]["bbox"] for i in ids]
        cx = (min(b[0] for b in boxes) + max(b[2] for b in boxes)) / 2
        cy = (min(b[1] for b in boxes) + max(b[3] for b in boxes)) / 2
        # centre in the parent's frame (parents are translation-only in practice; general inverse)
        m11, m12, m21, m22, dx, dy = pw
        det = m11 * m22 - m12 * m21 or 1.0
        px, py = cx - dx, cy - dy
        gx, gy = (m22 * px - m21 * py) / det, (-m12 * px + m11 * py) / det
        c = self.con
        gid = (c.execute("SELECT MAX(id) FROM items").fetchone()[0] or 0) + 1
        ztop = (c.execute("SELECT MAX(z) FROM items").fetchone()[0] or 0) + 1
        first = min(ids, key=lambda i: (items[i]["sort"] or b"", items[i]["z"]))
        c.execute("INSERT INTO items (parent, id, name, transform, sort_order, z, opacity, locked, comment) "
                  "VALUES (?, ?, ?, ?, ?, ?, 1.0, 0, NULL)",
                  (parent, gid, name or None,
                   self.pack_transform((1.0, 0.0, 0.0, 1.0, gx, gy)), _PurDB.text(items[first]["sort"]), ztop))
        c.execute("INSERT INTO items_groups (id, background_color, lock_mode) VALUES (?, NULL, 1)", (gid,))
        for i in ids:
            m11, m12, m21, m22, dx, dy = items[i]["local"]
            c.execute("UPDATE items SET parent = ?, transform = ? WHERE id = ?",
                      (gid, self.pack_transform((m11, m12, m21, m22, dx - gx, dy - gy)), i))
        self.dirty = True
        return gid

    def ungroup(self, gid, items=None):
        """Dissolves a group: children go to the group's parent, keeping their place."""
        items = items or self.items()
        g = items.get(gid)
        if not g or g["kind"] != "group":
            raise ValueError(f"{gid} is not a group")
        gl = g["local"]
        c = self.con
        for i in g["children"]:
            t = self.compose(items[i]["local"], gl)
            c.execute("UPDATE items SET parent = ?, transform = ? WHERE id = ?",
                      (g["parent"], self.pack_transform(t), i))
        c.execute("DELETE FROM items_groups WHERE id = ?", (gid,))
        c.execute("DELETE FROM items WHERE id = ?", (gid,))
        self.dirty = True
        return len(g["children"])

    def unparent(self, i, items=None):
        """Moves an item to the top level keeping its place (undoes PureRef's Parent action)."""
        items = items or self.items()
        self.con.execute("UPDATE items SET parent = -1, transform = ? WHERE id = ?",
                         (self.pack_transform(items[i]["world"]), i))
        self.dirty = True


def _section_label(path_or_name):
    stem = os.path.splitext(os.path.basename(path_or_name.replace("\\", "/")))[0]
    return re.sub(r"^\d+_", "", stem).replace("_", " ").upper()


def _card_ids(items, cards_dir="_cards"):
    """Section cards: images loaded from a `_cards` folder, except the board title (00_title)."""
    key = "/" + cards_dir.strip("/\\").lower() + "/"
    return [i for i, it in items.items() if it["kind"] == "image"
            and key in ("/" + it["source"].replace("\\", "/").lower())
            and not os.path.basename(it["source"]).lower().startswith("00_title")]


def _group_sections(db, cards_dir="_cards"):
    """One group per section: the card + every item of the section. A section is the card's
    children (PureRef Parent) and the top-level items between this card and the next one by y.
    Cards already inside a group are skipped."""
    items = db.items()
    cards = sorted((i for i in _card_ids(items, cards_dir) if items[i]["kind"] == "image"),
                   key=lambda i: items[i]["bbox"][1])
    done, skipped = [], []
    for n, cid in enumerate(cards):
        card = items[cid]
        label = _section_label(card["source"])
        if card["parent"] in items and items[card["parent"]]["kind"] == "group":
            skipped.append(dict(card=cid, name=label, reason="already in a group"))
            continue
        top = card["bbox"][1]
        bottom = items[cards[n + 1]]["bbox"][1] if n + 1 < len(cards) else float("inf")
        members = [cid]
        for i, it in items.items():
            if i in cards or it["parent"] != card["parent"] or i == cid:
                continue
            b = it["bbox"]
            if top <= (b[1] + b[3]) / 2 < bottom and not (it["kind"] == "image" and "00_title" in it["source"]):
                members.append(i)
        # the card's own children are moved out of the card into the group (siblings of the card)
        kids = list(card["children"])
        for k in kids:
            db.unparent(k, items)
        if kids:
            items = db.items()
        gid = db.make_group(members + kids, label, items)
        done.append(dict(group=gid, name=label, card=cid, items=len(members) + len(kids) - 1))
        items = db.items()
    return done, skipped


def _board_bottom(pur):
    with _PurDB(pur) as db:
        items = db.items()
    tops = [it["bbox"] for it in items.values() if it["parent"] not in items]
    return (min(b[0] for b in tops), max(b[3] for b in tops)) if tops else (0, 0)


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
                section_cards: bool = True, group_sections: bool = True, preview: bool = True) -> dict:
    """Builds a new PureRef board from a folder. Images in the folder root come first; every
    subfolder becomes a section (gold title card, then its images in rows). Images keep native
    size, rows wrap at row_width_px. group_sections: each section becomes a named group in the
    Hierarchy panel (card + images). Overwrites out_pur. Writes <board>.preview.jpg if preview."""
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
    res.update(ok=res["ok"] and os.path.exists(out_pur), board=out_pur, images=n_img)
    if group_sections and section_cards and res["ok"]:
        with _PurDB(out_pur) as db:
            res["groups"], _ = _group_sections(db)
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
def board_add_images(pur: str, images: list[str], x: int = 0, y: int = -1, row_width_px: int = 16000,
                     gap_px: int = 80, section: str = "", group: str = "", out_pur: str = "") -> dict:
    """Adds images (files or folders) to an existing board in rows from the top-left corner (x, y)
    in scene pixels; y=-1 puts them below everything on the board (x=0 then = board's left edge).
    section: e.g. '21_headlamp_housing' — a gold card '<LABEL>  (N)' (<board dir>/_cards/<section>.png,
    reused if present) goes first, like board_build sections. group: name of a new group for the
    added items (card included); with section and no group the group is named after the section.
    Saves to out_pur (default: in place) and waits until PureRef has finished writing."""
    files = []
    for p in images:
        files += _list_images(p) if os.path.isdir(p) else [os.path.abspath(p)]
    target = _work_copy(pur, out_pur)
    cwd = os.path.dirname(target)
    with _PurDB(target) as db:
        items = db.items()
    last_id = max(items) if items else -1
    if y < 0:
        tops = [it["bbox"] for it in items.values() if it["parent"] not in items]
        if tops and x == 0:
            x = min(b[0] for b in tops)
        y = (max(b[3] for b in tops) + gap_px * 6) if tops else 0
    cmds, y0 = [], y
    if section:
        cards = os.path.join(cwd, "_cards")
        os.makedirs(cards, exist_ok=True)
        card = os.path.join(cards, f"{section}.png")
        if not os.path.exists(card):
            _card(f"{_section_label(section)}  ({len(files)})", card)
        cw, ch = _image_size(card)
        cmds.append(f"load;{_q(_rel(card, cwd))};{x + cw // 2};{y + ch // 2}")
        y0 = y + ch + gap_px
    c, bottom, right = _layout_rows(files, x, y0, row_width_px, gap_px, cwd)
    cmds += c
    res = _cli_chunked([f"load;{_q(target)}"] + cmds, target, cwd=cwd)
    res.update(board=target, added=len(cmds), placed_bbox=[x, y, right, bottom])
    name = group or (_section_label(section) if section else "")
    if name and res["ok"]:
        with _PurDB(target) as db:
            items = db.items()
            new = [i for i, it in items.items() if i > last_id and it["parent"] not in items]
            if new:
                res["group"] = dict(id=db.make_group(new, name, items), name=name, items=len(new))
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
    res.update(ok=res["ok"] and os.path.exists(out_pur), board=out_pur, note="images are embedded copies from " + tmp_root)
    return res


@mcp.tool()
def board_tree(pur: str, depth: int = 1, kind: str = "") -> dict:
    """Hierarchy of a board read straight from the .pur (no PureRef): top-level items with id,
    kind (image/group/note/drawing), name, bbox [x0,y0,x1,y1] in scene px (children included) and
    children count; depth 2+ lists children too. kind filters the listed top level, e.g. 'group'."""
    with _PurDB(pur) as db:
        items = db.items()

    def node(i, d):
        it = items[i]
        n = dict(id=i, kind=it["kind"], name=it["name"], bbox=it["bbox"], children=len(it["children"]))
        if it["kind"] == "image":
            n["source"] = it["source"]
        if d > 1 and it["children"]:
            n["items"] = [node(c, d - 1) for c in sorted(it["children"], key=lambda c: items[c]["bbox"][1])]
        return n

    top = sorted((i for i, it in items.items() if it["parent"] not in items and (not kind or it["kind"] == kind)),
                 key=lambda i: (items[i]["bbox"][1], items[i]["bbox"][0]))
    allb = [it["bbox"] for it in items.values() if it["parent"] not in items]
    return dict(items=len(items), groups=sum(it["kind"] == "group" for it in items.values()),
                scene_bbox=[min(b[0] for b in allb), min(b[1] for b in allb), max(b[2] for b in allb),
                            max(b[3] for b in allb)] if allb else None,
                top=[node(i, depth) for i in top])


@mcp.tool()
def board_group(pur: str, name: str, ids: list[int] | None = None, region: list[int] | None = None,
                out_pur: str = "") -> dict:
    """Creates a named group (shown in PureRef's Hierarchy panel) right in the .pur, no PureRef.
    Members: ids (from board_tree; siblings only) and/or every top-level item whose bbox centre lies
    in region [x0,y0,x1,y1] (scene px). Items keep their place on the canvas. A PureRef window with
    this board open and unsaved changes would overwrite the edit on its next save."""
    target = _work_copy(pur, out_pur)
    with _PurDB(target) as db:
        items = db.items()
        sel = list(ids or [])
        if region:
            x0, y0, x1, y1 = region
            sel += [i for i, it in items.items() if it["parent"] not in items
                    and x0 <= (it["bbox"][0] + it["bbox"][2]) / 2 <= x1
                    and y0 <= (it["bbox"][1] + it["bbox"][3]) / 2 <= y1]
        gid = db.make_group(sel, name, items)
        bbox = db.items()[gid]["bbox"]
    return dict(ok=True, board=target, group=gid, name=name, items=len(set(sel)), bbox=bbox)


@mcp.tool()
def board_ungroup(pur: str, group_id: int, out_pur: str = "") -> dict:
    """Dissolves a group in the .pur; its children go to the group's parent and keep their place."""
    target = _work_copy(pur, out_pur)
    with _PurDB(target) as db:
        n = db.ungroup(group_id)
    return dict(ok=True, board=target, released=n)


@mcp.tool()
def board_rename(pur: str, item_id: int, name: str, out_pur: str = "") -> dict:
    """Renames an item or group (the name shown in the Hierarchy panel)."""
    target = _work_copy(pur, out_pur)
    with _PurDB(target) as db:
        if not db.con.execute("SELECT 1 FROM items WHERE id = ?", (item_id,)).fetchone():
            return dict(ok=False, error=f"no item {item_id}")
        db.con.execute("UPDATE items SET name = ? WHERE id = ?", (name, item_id))
        db.dirty = True
    return dict(ok=True, board=target, id=item_id, name=name)


@mcp.tool()
def board_group_sections(pur: str, out_pur: str = "", cards_dir: str = "_cards") -> dict:
    """Turns every section of a board (gold card from `cards_dir` + its images, as made by
    board_build / board_add_images) into a named group: card + all items below it up to the next
    card. Images bound to the card with PureRef's Parent are moved into the group too. Cards that
    are already in a group are skipped. Edits the .pur directly."""
    target = _work_copy(pur, out_pur)
    with _PurDB(target) as db:
        done, skipped = _group_sections(db, cards_dir)
    return dict(ok=True, board=target, groups=done, skipped=skipped)


# --------------------------------------------------------------------------------------------
# Live window
# --------------------------------------------------------------------------------------------
