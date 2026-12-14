# pureref-mcp

An [MCP](https://modelcontextprotocol.io) server that lets an AI assistant (Claude Code, Claude Desktop or any MCP client) work with [PureRef](https://www.pureref.com) 2.x on **Windows and Linux**. It can build reference boards from folders, group and rename items in a `.pur` file, export boards, and drive a live PureRef window: every menu action, the mouse, notes, pasting files and dialogs.

PureRef has no API. Its command line has six commands (`load`, `clearScene`, `save`, `exportScene`, `exportImages`, `exit`), and the `.pur` format is undocumented. This server combines three channels to get the rest: the CLI, reading and editing the `.pur` file directly, and driving the live window.

> Unofficial project, not affiliated with PureRef / Idyllic Pixel. Tested with PureRef 2.1.3 on Windows 10. The Linux version passes its offline checks but has not yet been tested against a live PureRef window.

## Files

| File | What |
| --- | --- |
| `src/pureref_mcp/server.py` | entry point: picks the live-window module for the OS |
| `src/pureref_mcp/pureref_core.py` | shared by every OS: CLI, the `.pur` file, `board_*`, alias shortcuts |
| `src/pureref_mcp/live_windows.py` | live window on Windows: Win32 + pywinauto |
| `src/pureref_mcp/live_linux.py` | live window on Linux: `xdotool`, `xclip` / `wl-copy`, ImageMagick `import`; PureRef under X11 or XWayland |
| `tests/live_linux_test.py` | offline check of the Linux version (no X11 needed): same tools and arguments as on Windows, key translation |

## Install

Requires Python 3.11+ and PureRef 2.x.

### Windows

```
git clone https://github.com/Flamtiwork/pureref-mcp
cd pureref-mcp
uv venv .venv
uv pip install --python .venv\Scripts\python.exe -e .
claude mcp add pureref -s user -- "C:\path\to\pureref-mcp\.venv\Scripts\pureref-mcp.exe"
```

### Linux (tested on Arch)

```
sudo pacman -S xdotool xclip imagemagick      # wl-clipboard is used too if present
paru -S pureref                               # or an AppImage in ~/Apps, or /opt/PureRef
git clone https://github.com/Flamtiwork/pureref-mcp
cd pureref-mcp
uv venv .venv
uv pip install --python .venv/bin/python -e .
claude mcp add pureref -s user -- "$PWD/.venv/bin/pureref-mcp"
.venv/bin/python tests/live_linux_test.py     # offline check
```

On Linux the CLI runs with `QT_QPA_PLATFORM=offscreen` (no window at all; `PUREREF_MCP_QPA` overrides the platform), and `live_open` starts PureRef with `QT_QPA_PLATFORM=xcb`: on a Wayland desktop PureRef then runs under XWayland, where `xdotool` can drive it. A window you started natively under Wayland cannot be driven; `live_attach` says so. `live_keys` accepts the same pywinauto key syntax on Linux and translates it for `xdotool`. File dialogs are Qt dialogs: the path is pasted into the name field, and the "replace?" question is answered with Alt+Y / Alt+N.

### Configuration

The PureRef executable is found in this order: the `PUREREF_EXE` (or `PUREREF`) environment variable, the standard install location of the OS (`%ProgramFiles%\PureRef\PureRef.exe`; on Linux `~/Apps/PureRef*`, `~/Applications/PureRef*`, `/opt/PureRef`, `/usr/bin`), then `PATH`.

```json
{
  "mcpServers": {
    "pureref": {
      "command": "C:\\path\\to\\pureref-mcp\\.venv\\Scripts\\pureref-mcp.exe",
      "env": { "PUREREF_EXE": "D:\\Apps\\PureRef\\PureRef.exe" }
    }
  }
}
```

## 1. Headless boards (CLI)

These tools run a separate PureRef process that runs the commands and exits. No focus is stolen.

| Tool | What it does |
|---|---|
| `board_build` | New board from a folder: root images first, then each subfolder as a section with a title card, laid out in rows of `row_width_px`; each section becomes a named group (`group_sections`) |
| `board_add_images` | Add images or folders to an existing board starting at (x, y); `y=-1` puts them under the whole board; `section` adds a title card and a group with that name; `group` puts them in a group of your own |
| `board_export` | Whole board as one image (`exportScene`) |
| `board_export_images` | Every image of the board as a separate file (`exportImages`) |
| `board_preview` | Render the board and return a preview image (also saved as `<board>.preview.jpg`) |
| `board_merge` | Merge several boards (only image files carry over) |
| `pureref_cli` | Raw CLI commands |

PureRef quirks handled for you:
- **saving runs in the background.** If the process ends right after `save` (`exit` or closing the window), the write is cut off and a large board silently stays as it was. So a run with `save` has no `exit`: the server waits until the file has changed, its size has been stable for 2 s and no process holds it open, and only then ends the process. The result is reported in `saved` / `save_seconds`. `live_save` and `live_close(save=True)` wait the same way;
- after `load;<file.pur>` PureRef can only `save` back to the same path, so "save as" copies the file first;
- the CLI places an image centred on (x, y), at its native size;
- long command lists are split across several runs (the Windows command line has a length limit);
- headless runs restore PureRef's Recent files list afterwards.

## 2. The `.pur` file directly (groups, hierarchy)

The PureRef 2.1 format (worked out on 2.1.3): a `.pur` file is an SQLite database whose first H bytes are moved to the end of the file, with a PureRef header in their place (version, database length as `qint64` at offset 14, a hash, a JPEG thumbnail). Tables: `items` (parent, id, name, transform, sort_order, z вЂ¦), `items_images` + `images`, `items_notes`, `items_drawings`, `items_groups`. A group is a row in `items` plus a row in `items_groups`; its children have `parent` = the group id, and their `transform` is relative to the group. Qt binary values (`QTransform` and others) are stored as TEXT of latin-1 characters.

Edits are made on a copy of the database in a temporary folder; the file is then rebuilt through a temporary file and `replace`, so a board is never left half-written. PureRef updates the header hash and thumbnail on its next save. PureRef itself is not needed for these tools.

| Tool | What it does |
|---|---|
| `board_tree` | Hierarchy: top-level items (id, type, name, bbox in scene pixels, number of children); `depth=2+` includes children |
| `board_group` | New named group from `ids` and/or every top-level item inside `region` [x0,y0,x1,y1]; items stay where they are |
| `board_group_sections` | Put each section of a board (a title card from `_cards` plus the images up to the next card) into a group named after the section; images parented to the card move into the group |
| `board_ungroup` | Dissolve a group (children stay in place) |
| `board_rename` | Rename an item or a group |

If the board is open in a PureRef window with unsaved changes, that window's next save overwrites the edit: save or close the window first.

## 3. Live window

The server gives every PureRef action (93 of them: the whole context menu and the Keyboard shortcuts page) an extra alias shortcut on **F13вЂ“F24** with modifiers. No physical keyboard has these keys, so the aliases never clash with your own shortcuts.

The aliases are written to `PureRef.ini` (`%APPDATA%\PureRef\` on Windows, `~/.config/PureRef/` on Linux), section `[Key_Bindings]`, as `<Action_Id>1Shortcut=Ctrl+F13`:
- a backup of the original file is kept as `PureRef.ini.pureref_mcp.bak`;
- they show up in PureRef's settings as extra aliases;
- PureRef reads the ini only at startup, so restart any window that was open before `setup_bindings`.

To run an action, the server brings PureRef to the front, presses the alias and gives focus back to the window you were in.

| Tool | What it does |
|---|---|
| `setup_bindings` | Write the alias shortcuts (done automatically by `live_open`) |
| `live_open` | Start a new PureRef window (own process), optionally with files |
| `live_attach` | Attach to a PureRef window that is already open |
| `live_status` | Windows, open dialogs, alias state |
| `live_actions` / `live_action` | List actions / run one by id: `Select_All`, `Optimal`, `Normalize_Area`, `Flip_Image_Horizontally`, `Grayscale`, `Stack`, `Group`, `Toggle_Locked`, `Focus_Canvas`, `Undo` and others |
| `live_screenshot` | Screenshot of the window with any open dialogs; mouse coordinates use this image |
| `live_mouse` | Click, double-click, drag, wheel, with Ctrl/Shift/Alt held |
| `live_keys` / `live_type` | Raw keys (pywinauto syntax on both OSes) / type text through the clipboard (any language) |
| `live_add_images` | Paste image files at the cursor |
| `live_note` | Text note at the cursor |
| `live_save` / `live_load` | Save (also save as) / open a `.pur` |
| `live_file_dialog` | Fill an open file or folder dialog and confirm |
| `live_export` | Save, then render the board to PNG headlessly |
| `live_close` | Close: a window started by the server ends at once; a window you opened yourself gets PureRef's Close action, which asks about unsaved changes |

PureRef's own dialogs (Export images, unsaved changes) are Qt windows with no accessibility. After each call the server lists them in the `dialogs` field, and the assistant handles them from a screenshot with `live_mouse` and `live_type`.

What did not work, and why the design looks like this:
- the **Command Palette** (Ctrl+Shift+P) closes without running the command on synthetic input, so aliases are used instead;
- a **"System global"** binding (`Context=4`) does not fire these actions while PureRef is unfocused, so the window is focused for each action.

## Notes

- Live tools move the mouse and focus for a moment. Don't type into other apps while an assistant is driving PureRef.
- On macOS only the `board_*` tools are available.
- Action ids were checked against PureRef 2.1.3. Other versions may rename some actions: if an action has no effect, look for its alias in PureRef's Settings в†’ Keyboard shortcuts.

## License

MIT
