"""
File logger for the RenderDoc MCP bridge extension.

RenderDoc's Python has no console we can see, so every operation writes to
%TEMP%/renderdoc_mcp/extension.log. The MCP server can read that file back
(get_extension_log), which makes failures diagnosable without guessing.
"""

import os
import tempfile
import time
import traceback

LOG_DIR = os.path.join(tempfile.gettempdir(), "renderdoc_mcp")
LOG_FILE = os.path.join(LOG_DIR, "extension.log")
MAX_BYTES = 2 * 1024 * 1024


def _ensure_dir():
    try:
        if not os.path.isdir(LOG_DIR):
            os.makedirs(LOG_DIR)
    except OSError:
        pass


def _rotate():
    try:
        if os.path.isfile(LOG_FILE) and os.path.getsize(LOG_FILE) > MAX_BYTES:
            backup = LOG_FILE + ".1"
            if os.path.isfile(backup):
                os.remove(backup)
            os.rename(LOG_FILE, backup)
    except OSError:
        pass


def log(message):
    """Append a timestamped line to the extension log."""
    line = "%s %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), message)

    _ensure_dir()
    _rotate()

    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass

    try:
        print("[MCP] " + line)
    except Exception:
        pass


def log_exception(prefix, exc):
    """Log an exception with its traceback."""
    log("%s: %s: %s" % (prefix, type(exc).__name__, str(exc)))
    try:
        log(traceback.format_exc())
    except Exception:
        pass


def read_tail(lines=300):
    """Return the last N lines of the log (used by the MCP server)."""
    try:
        with open(LOG_FILE, "r", encoding="utf-8", errors="replace") as f:
            content = f.read().splitlines()
    except Exception as e:
        return {"error": "Could not read %s: %s" % (LOG_FILE, str(e))}

    return {
        "path": LOG_FILE,
        "total_lines": len(content),
        "lines": content[-int(lines):],
    }
