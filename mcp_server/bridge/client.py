"""
RenderDoc Bridge Client
Communicates with the RenderDoc extension via file-based IPC.
"""

import json
import os
import tempfile
import threading
import time
import uuid
from typing import Any


# IPC directory (must match renderdoc_extension/socket_server.py)
IPC_DIR = os.path.join(tempfile.gettempdir(), "renderdoc_mcp")
REQUEST_FILE = os.path.join(IPC_DIR, "request.json")
RESPONSE_FILE = os.path.join(IPC_DIR, "response.json")
LOCK_FILE = os.path.join(IPC_DIR, "lock")
# Held by the client that owns the single request/response slot. Other clients
# (other threads, other MCP server processes / sessions) wait for it.
CLIENT_LOCK_FILE = os.path.join(IPC_DIR, "client.lock")

# Written by long-running extension requests (utils/progress.py).
PROGRESS_FILE = os.path.join(IPC_DIR, "progress.json")
CANCEL_FILE = os.path.join(IPC_DIR, "cancel")

_thread_lock = threading.Lock()


def read_progress() -> dict:
    """Progress of the running (or last) long request; never blocks on the bridge."""
    try:
        with open(PROGRESS_FILE, "r", encoding="utf-8") as f:
            info = json.load(f)
    except FileNotFoundError:
        return {"state": "none", "note": "No long-running request has reported progress yet."}
    except Exception as e:
        return {"state": "unknown", "note": "progress file unreadable (being written?): %s" % e}
    t = info.get("updated")
    if isinstance(t, (int, float)):
        info["seconds_since_update"] = round(time.time() - t, 1)
    info["bridge_busy"] = os.path.exists(CLIENT_LOCK_FILE)
    return info


def request_cancel() -> dict:
    """Ask the running long request to stop at its next step."""
    if not os.path.isdir(IPC_DIR):
        return {"requested": False, "note": "Bridge IPC directory missing; nothing is running."}
    busy = os.path.exists(CLIENT_LOCK_FILE)
    with open(CANCEL_FILE, "w") as f:
        f.write(str(time.time()))
    prog = read_progress()
    return {
        "requested": True,
        "bridge_busy": busy,
        "running": prog.get("state") == "running",
        "progress": prog,
        "note": ("Cancel requested; the request stops at its next step and returns partial "
                 "results." if prog.get("state") == "running" else
                 "No progress-reporting request is running; the flag is cleared at the next call."),
    }


def _pid_alive(pid: int) -> bool:
    try:
        if os.name == "nt":
            import ctypes
            handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
            if not handle:
                return False
            code = ctypes.c_ulong()
            ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            ctypes.windll.kernel32.CloseHandle(handle)
            return code.value == 259  # STILL_ACTIVE
        os.kill(pid, 0)
        return True
    except Exception:
        return False


class _SlotLock:
    """Cross-process lock on the bridge's request slot (O_EXCL lock file)."""

    def __init__(self, wait: float, stale_after: float):
        self.wait = wait
        self.stale_after = stale_after
        self.acquired = False

    def __enter__(self):
        deadline = time.time() + self.wait
        while True:
            try:
                fd = os.open(CLIENT_LOCK_FILE, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, json.dumps({"pid": os.getpid(), "t": time.time()}).encode())
                os.close(fd)
                self.acquired = True
                return self
            except FileExistsError:
                if self._is_stale():
                    try:
                        os.remove(CLIENT_LOCK_FILE)
                    except OSError:
                        pass
                    continue
            if time.time() > deadline:
                raise RenderDocBridgeError(
                    "Another RenderDoc MCP request (another session?) has held the bridge "
                    "for over %.0fs; try again later." % self.wait
                )
            time.sleep(0.1)

    def _is_stale(self) -> bool:
        try:
            with open(CLIENT_LOCK_FILE, "r") as f:
                info = json.load(f)
        except Exception:
            # Being written right now, or garbage: stale only if old.
            try:
                return time.time() - os.path.getmtime(CLIENT_LOCK_FILE) > 5
            except OSError:
                return False
        if not _pid_alive(int(info.get("pid", 0))):
            return True
        return time.time() - float(info.get("t", 0)) > self.stale_after

    def __exit__(self, *exc):
        if self.acquired:
            try:
                os.remove(CLIENT_LOCK_FILE)
            except OSError:
                pass


class RenderDocBridgeError(Exception):
    """Error communicating with RenderDoc bridge"""

    pass


class RenderDocBridge:
    """Client for communicating with RenderDoc extension via file-based IPC"""

    def __init__(
        self, host: str = "127.0.0.1", port: int = 19876, timeout: float = 60.0
    ):
        # host/port are kept for API compatibility but not used
        self.host = host
        self.port = port
        self.timeout = timeout  # seconds

    def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> Any:
        """Call a method on the RenderDoc extension"""
        call_timeout = self.timeout if timeout is None else timeout

        # Check if IPC directory exists
        if not os.path.exists(IPC_DIR):
            raise RenderDocBridgeError(
                f"RenderDoc MCP Bridge is not running (no IPC directory at {IPC_DIR}). "
                "Start RenderDoc, open a capture, and make sure the 'RenderDoc MCP Bridge' "
                "extension is enabled in Tools > Manage Extensions."
            )

        # One request in flight at a time: the extension has a single
        # request/response slot, and overlapping calls used to delete each
        # other's files and leave RenderDoc stuck.
        with _thread_lock, _SlotLock(wait=call_timeout, stale_after=call_timeout + 30):
            return self._call_locked(method, params, call_timeout)

    def _call_locked(self, method: str, params: dict[str, Any] | None,
                     call_timeout: float) -> Any:
        request = {
            "id": str(uuid.uuid4()),
            "method": method,
            "params": params or {},
        }

        try:
            # Clean up any stale response file
            if os.path.exists(RESPONSE_FILE):
                os.remove(RESPONSE_FILE)

            # Drop a request left behind by an earlier call that timed out, so the
            # extension doesn't spend time on it and write a late response.
            if os.path.exists(REQUEST_FILE) and not os.path.exists(LOCK_FILE):
                try:
                    os.remove(REQUEST_FILE)
                except OSError:
                    pass

            # A cancel flag left from an earlier request must not stop this one.
            try:
                os.remove(CANCEL_FILE)
            except OSError:
                pass

            # Create lock file to signal we're writing
            with open(LOCK_FILE, "w") as f:
                f.write("lock")

            # Write request
            with open(REQUEST_FILE, "w", encoding="utf-8") as f:
                json.dump(request, f)

            # Remove lock file to signal write complete
            os.remove(LOCK_FILE)

            # Wait for response
            start_time = time.time()
            while True:
                if os.path.exists(RESPONSE_FILE):
                    # Small delay to ensure file is fully written
                    time.sleep(0.01)

                    # Read response
                    with open(RESPONSE_FILE, "r", encoding="utf-8") as f:
                        response = json.load(f)

                    # Clean up response file
                    os.remove(RESPONSE_FILE)

                    # There is a single response slot, so a handler that finished
                    # late can drop the answer to an earlier request in here.
                    # Only accept the reply that matches this request's id.
                    if response.get("id") != request["id"]:
                        time.sleep(0.05)
                        continue

                    if "error" in response:
                        error = response["error"]
                        raise RenderDocBridgeError(f"[{error['code']}] {error['message']}")

                    return response.get("result")

                # Check timeout
                if time.time() - start_time > call_timeout:
                    # Stop a progress-reporting request so RenderDoc frees up
                    # instead of finishing work nobody will read.
                    prog = read_progress()
                    running = prog.get("state") == "running" and prog.get("method")
                    if running:
                        try:
                            with open(CANCEL_FILE, "w") as f:
                                f.write(str(time.time()))
                        except OSError:
                            pass
                    detail = ""
                    if running:
                        detail = (" It was at %s/%s (%s); a cancel was sent so RenderDoc stops "
                                  "at the next step." % (prog.get("done"), prog.get("total"),
                                                         prog.get("note", "")))
                    raise RenderDocBridgeError(
                        f"RenderDoc did not answer '{method}' within {call_timeout:.0f}s.{detail} "
                        "RenderDoc may be busy or blocked on a modal dialog; narrow the request "
                        "(event range / marker filter) or raise RENDERDOC_MCP_TIMEOUT."
                    )

                # Poll interval
                time.sleep(0.05)

        except RenderDocBridgeError:
            raise
        except Exception as e:
            raise RenderDocBridgeError(f"Communication error: {e}")
