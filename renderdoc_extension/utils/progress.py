"""
Progress reporting and cooperative cancellation for long requests.

The extension handles one request at a time on RenderDoc's UI/replay thread,
so a long scan can't be interrupted from outside. Long loops call
Progress.step(); it writes a small progress file (readable by the MCP server
without going through the bridge) and raises Cancelled when the cancel flag
file exists. Services catch Cancelled and return what they have so far.
"""

import json
import os
import tempfile
import time

IPC_DIR = os.path.join(tempfile.gettempdir(), "renderdoc_mcp")
PROGRESS_FILE = os.path.join(IPC_DIR, "progress.json")
CANCEL_FILE = os.path.join(IPC_DIR, "cancel")


class Cancelled(Exception):
    """Raised inside a long loop when cancel_request() was called."""

    def __init__(self, done, total):
        Exception.__init__(self, "cancelled after %s of %s" % (done, total))
        self.done = done
        self.total = total


def _write(data):
    try:
        tmp = PROGRESS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, PROGRESS_FILE)
    except Exception:
        pass


class Progress:
    """with Progress("find_draws_by_texture", total) as p: p.step(i, note)"""

    INTERVAL = 0.5

    def __init__(self, method, total=None):
        self.method = method
        self.total = total
        self.start = time.time()
        self._last = 0.0
        self.done = 0

    def __enter__(self):
        _write({"method": self.method, "done": 0, "total": self.total,
                "started": self.start, "updated": self.start, "state": "running"})
        return self

    def step(self, done, note=None):
        self.done = done
        now = time.time()
        if now - self._last >= self.INTERVAL:
            self._last = now
            _write({"method": self.method, "done": done, "total": self.total,
                    "note": note, "started": self.start, "updated": now,
                    "elapsed": round(now - self.start, 1), "state": "running"})
        if os.path.exists(CANCEL_FILE):
            try:
                os.remove(CANCEL_FILE)
            except OSError:
                pass
            raise Cancelled(done, self.total)

    def __exit__(self, exc_type, exc, tb):
        state = "cancelled" if exc_type is Cancelled else ("failed" if exc_type else "done")
        now = time.time()
        _write({"method": self.method, "done": self.done, "total": self.total,
                "started": self.start, "updated": now,
                "elapsed": round(now - self.start, 1), "state": state})
        return False
