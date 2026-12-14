"""Checks of the Linux live version of the pureref MCP that run on any OS (no X11 needed):
  * live_linux.py has the same tools with the same arguments as live_windows.py;
  * pywinauto key syntax -> xdotool translation; alias combos -> xdotool keys.
Run: <venv python> tests/live_linux_test.py. Exit code 1 on failure.
"""
import ast
import os
import sys

HERE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src", "pureref_mcp")
sys.path.insert(0, HERE)
fails = 0


def check(name, ok, info=""):
    global fails
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  [{info}]"))
    fails += not ok


def tools(fname):
    """{tool name: [argument names]} of the @mcp.tool() functions of a file"""
    tree = ast.parse(open(os.path.join(HERE, fname), encoding="utf-8").read())
    return {f.name: [a.arg for a in f.args.args] for f in tree.body if isinstance(f, ast.FunctionDef)
            and any(isinstance(d, ast.Call) and getattr(d.func, "attr", "") == "tool" for d in f.decorator_list)}


win, lin = tools("live_windows.py"), tools("live_linux.py")
check("same live tools on Windows and Linux", set(win) == set(lin), set(win) ^ set(lin))
for n in sorted(set(win) & set(lin)):
    check(f"same arguments: {n}", win[n] == lin[n], (win[n], lin[n]))

import live_linux as L  # noqa: E402

cases = [
    ("^v", [("key", "ctrl+v")]),
    ("{ENTER}", [("key", "Return")]),
    ("{ESC}{DEL}", [("key", "Escape"), ("key", "Delete")]),
    ("^+{F13}", [("key", "ctrl+shift+F13")]),
    ("%{F4}", [("key", "alt+F4")]),
    ("abc", [("type", "abc")]),
    ("ab{ENTER}c", [("type", "ab"), ("key", "Return"), ("type", "c")]),
    ("{TAB 3}", [("key", "Tab")] * 3),
    ("{VK_CONTROL down}a{VK_CONTROL up}", [("keydown", "ctrl"), ("type", "a"), ("keyup", "ctrl")]),
    ("^(ac)", [("key", "ctrl+a"), ("key", "ctrl+c")]),
    ("{+}{}}{{}", [("type", "+}{")]),
    ("~", [("key", "Return")]),
    ("^{LEFT}", [("key", "ctrl+Left")]),
]
for keys, want in cases:
    got = L.pywinauto_to_xdotool(keys)
    check(f"keys {keys!r}", got == want, got)

check("alias Ctrl+Shift+F13 -> xdotool", "+".join(
    p.lower() if p in ("Ctrl", "Shift", "Alt") else p for p in "Ctrl+Shift+F13".split("+")) == "ctrl+shift+F13")
a = next(x for x in L.ALIAS if L.ALIAS[x].startswith("Ctrl+Alt+Shift"))
check("alias of an action with three modifiers", L._alias_keys(a).startswith("ctrl+alt+shift+F"), L._alias_keys(a))
check("file dialog titles", all(L.FILE_DIALOG_RX.search(t) for t in ("Save As", "Open File", "Сохранить как", "Load images"))
      and not L.FILE_DIALOG_RX.search("PureRef - board.pur"))
import pureref_core as C  # noqa: E402
check("card fonts: Linux fonts listed", any("DejaVu" in f for f in C.CARD_FONTS) and any("Liberation" in f for f in C.CARD_FONTS))
check("card font found on this computer", hasattr(C._card_font(40), "path"), "install ttf-dejavu")

print(f"RESULT live_linux_test: {'OK' if not fails else str(fails) + ' FAIL'}")
sys.exit(1 if fails else 0)
