"""pureref — local MCP server for PureRef 2.1 (stdio transport). Entry point: Windows and Linux.

pureref_core.py — shared tools (headless CLI, the .pur file, board_*), the same on every OS.
live_windows.py / live_linux.py — live window tools (live_*, setup_bindings), a separate version per OS.
Run: the `pureref-mcp` console script, or <venv python> -m pureref_mcp.server
Never print to stdout: it carries the MCP protocol. Logs go to stderr.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import pureref_core  # noqa: E402

if os.name == "nt":
    import live_windows  # noqa: E402,F401  (registers live_* tools)
elif sys.platform.startswith("linux"):
    import live_linux  # noqa: E402,F401
else:
    pureref_core._log("pureref: live_* tools are not available on", sys.platform, "- board_* only")



def main():
    pureref_core.mcp.run()


if __name__ == "__main__":
    main()
