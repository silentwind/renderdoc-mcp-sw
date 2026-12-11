"""
Capture management service for RenderDoc.

Programs are launched and attached only through RenderDoc's own UI, and
capturing goes through the Live Capture window that the UI creates:

  launch()            Launch Application dialog (desktop, local replay context)
  android_launch()    Launch Application dialog (device replay context)
  attach_via_ui()     Tools > Attach to Running Instance > "Connect to App"
  capture()           press the Live Capture window's capture button and wait
                      for the snapshot (thumbnail) to appear
  open_live_capture() open a snapshot the way clicking it does; device captures
                      replay on the device

The Live Capture window owns the single target-control connection, so the UI
keeps its snapshots and nothing here competes with it. Each step is separate;
the caller decides the order and can run other commands in between.
"""

import os
import time

import renderdoc as rd

from ..utils.mcp_log import log, log_exception


class _DialogGuard(object):
    """
    Close modal message boxes that appear while an operation drives the UI.

    Unattended runs can't answer "Unsaved capture?" or error boxes, and those
    block the UI thread. The guard records each box's title and text and
    presses its Cancel (or Close/Ok for plain messages; never Yes/Save/No), and
    the operation then reports that text instead of hanging.
    """

    def __init__(self, steps):
        self.steps = steps
        self.seen = []
        self._timer = None

    def __enter__(self):
        try:
            from PySide2.QtCore import QTimer

            self._timer = QTimer()
            self._timer.setInterval(300)
            self._timer.timeout.connect(self._check)
            self._timer.start()
        except Exception as e:
            log_exception("guard: could not start", e)
        return self

    def __exit__(self, *exc):
        try:
            if self._timer is not None:
                self._timer.stop()
        except Exception:
            pass
        self._timer = None
        if self.seen:
            self.steps["dialogs_closed"] = list(self.seen)
        return False

    def _check(self):
        try:
            from PySide2.QtWidgets import QApplication

            widget = QApplication.activeModalWidget()
            if widget is None:
                return
            if str(widget.metaObject().className()) != "QMessageBox":
                return

            entry = {"title": str(widget.windowTitle())}
            try:
                entry["text"] = str(widget.text())
            except Exception:
                pass

            entry["answered"] = self._answer(widget)
            log("guard: closed modal dialog %r" % (entry,))
            self.seen.append(entry)
        except Exception as e:
            log_exception("guard: check failed", e)

    @staticmethod
    def _answer(box):
        """
        Press the box's cancelling button.

        RenderDoc reads the answer as standardButton(clickedButton()); closing
        the box with reject() leaves no clicked button, which its callers treat
        as "No" (e.g. discard an unsaved capture). So click a real button,
        preferring Cancel, and never Yes/Save/No.
        """
        from PySide2.QtWidgets import QMessageBox

        for which, name in ((QMessageBox.Cancel, "Cancel"), (QMessageBox.Abort, "Abort"),
                            (QMessageBox.Close, "Close"), (QMessageBox.Ok, "Ok")):
            button = box.button(which)
            if button is not None:
                button.click()
                return name
        escape = box.escapeButton()
        if escape is not None and box.standardButton(escape) not in (
                QMessageBox.Yes, QMessageBox.YesToAll, QMessageBox.Save,
                QMessageBox.No, QMessageBox.NoToAll, QMessageBox.Discard):
            escape.click()
            return "escape"
        box.reject()
        return "reject"


class CaptureManager:
    """Capture management service"""

    # How long the Remote Manager may show the host without the target before
    # attach gives up (its process list fills in asynchronously).
    ATTACH_LIST_WAIT = 20.0

    def __init__(self, ctx, invoke_fn, device=None):
        self.ctx = ctx
        self._invoke = invoke_fn
        self._device = device

        # The program whose Live Capture window this server drives:
        # {"name", "url", "via" ("launch"|"android_launch"|"attach"), ...}
        self._target = None

        # Attach driver state
        self._attach_debug = {}
        self._attach_timer = None
        self._attach_hint = ""
        self._attach_host_label = None
        self._attach_deadline = 0.0
        self._attach_tree_since = None

        # Snapshot ids handed out by capture(), and the snapshot that
        # open_live_capture() opened: {"id", "label", "filename", "target"}
        self._snapshot_seq = 0
        self._opened = None

    # ==================== Capture files ====================

    def get_capture_status(self):
        """Check if a capture is loaded and get API info"""
        if not self.ctx.IsCaptureLoaded():
            return {"loaded": False}

        result = {"loaded": True, "api": None, "filename": None}

        try:
            result["filename"] = self.ctx.GetCaptureFilename()
        except Exception:
            pass
        try:
            result["local"] = bool(self.ctx.IsCaptureLocal())
            result["temporary"] = bool(self.ctx.IsCaptureTemporary())
        except Exception:
            pass
        if self._device is not None:
            result["replay_context"] = self._device.current_url()

        # Which Live Capture snapshot this is, when open_live_capture opened it.
        opened = self._opened_snapshot()
        result["snapshot"] = dict(opened) if opened else None

        # Get API type via replay
        def callback(controller):
            try:
                props = controller.GetAPIProperties()
                result["api"] = str(props.pipelineType)
            except Exception:
                pass

        self._invoke(callback)
        return result

    def list_captures(self, directory):
        """
        List all .rdc files in the specified directory.

        Args:
            directory: Directory path to search

        Returns:
            dict with 'captures' list containing file info
        """
        import datetime

        if not os.path.isdir(directory):
            raise ValueError("Directory not found: %s" % directory)

        captures = []

        try:
            for filename in os.listdir(directory):
                if filename.lower().endswith(".rdc"):
                    filepath = os.path.join(directory, filename)
                    if os.path.isfile(filepath):
                        stat = os.stat(filepath)
                        mtime = datetime.datetime.fromtimestamp(stat.st_mtime)
                        captures.append({
                            "filename": filename,
                            "path": filepath,
                            "size_bytes": stat.st_size,
                            "modified_time": mtime.isoformat(),
                        })
        except Exception as e:
            raise ValueError("Failed to list directory: %s" % str(e))

        captures.sort(key=lambda x: x["modified_time"], reverse=True)

        return {
            "directory": directory,
            "count": len(captures),
            "captures": captures,
        }

    def open_capture(self, capture_path, keep_previous=True, timeout_seconds=600.0,
                     replay_on_device=False):
        """
        Open a capture file from this PC in RenderDoc.

        By default RenderDoc must be on its Local replay context. With
        replay_on_device=True and a device context, RenderDoc copies the file to
        the device and replays it there (as File > Open does in the UI), e.g. to
        re-open a saved GLES capture on the phone it came from.
        """
        if not os.path.isfile(capture_path):
            raise ValueError("Capture file not found: %s" % capture_path)

        if not capture_path.lower().endswith(".rdc"):
            raise ValueError("Invalid file type. Expected .rdc file: %s" % capture_path)

        device_url = self._device.current_url() if self._device is not None else None
        if replay_on_device and not device_url:
            raise ValueError(
                "replay_on_device needs RenderDoc on a device replay context; call "
                "connect_device(url) first."
            )
        if device_url and not replay_on_device:
            raise ValueError(
                "RenderDoc's replay context is '%s'; a capture file on this PC needs "
                "the Local context. Call use_local_context() first." % device_url
            )

        capture_path = os.path.abspath(capture_path)
        steps = {"path": capture_path, "replay_on": device_url or "local"}
        log("open_capture: %s" % capture_path)

        with _DialogGuard(steps):
            if keep_previous:
                self._keep_current_capture(steps)
            before = self._loaded_name()
            load_path, local = capture_path, True
            if replay_on_device:
                # Same as File > Open on a remote context in the UI: copy the file to
                # the device first (LoadCapture alone makes the device look for the
                # PC path and fail with "File not found"), then load it remotely.
                try:
                    window = self.ctx.GetMainWindow().Widget()
                    load_path = self.ctx.Replay().CopyCaptureToRemote(capture_path, window)
                except Exception as e:
                    log_exception("open_capture: CopyCaptureToRemote failed", e)
                    raise ValueError("Copying the capture to %s failed: %s" % (device_url, e))
                if not load_path:
                    raise ValueError("Copying the capture to %s failed (no remote path)"
                                     % device_url)
                steps["remote_path"] = str(load_path)
                local = False
            try:
                # Blocks behind RenderDoc's own "Loading Capture" progress dialog.
                self.ctx.LoadCapture(load_path, rd.ReplayOptions(), capture_path,
                                     False, local)
            except Exception as e:
                log_exception("open_capture: LoadCapture failed", e)
                raise ValueError("Failed to open capture: %s" % str(e))

            deadline = time.time() + float(timeout_seconds)
            while time.time() < deadline:
                try:
                    if self.ctx.IsCaptureLoaded() and not self.ctx.IsCaptureLoading():
                        break
                except Exception:
                    pass
                self._pump_events()
                time.sleep(0.2)

        if not self._capture_ready(before, steps):
            log("open_capture: FAILED steps=%s" % steps)
            raise ValueError("The capture did not open. Steps: %s" % steps)

        self._opened = {
            "id": None,
            "label": os.path.basename(capture_path),
            "frame": None,
            "filename": capture_path,
            "target": None,
            "source": "file",
        }
        status = self.get_capture_status()
        log("open_capture: OK %s" % status)
        return {
            "success": True,
            "capture_path": capture_path,
            "filename": os.path.basename(capture_path),
            "api": status.get("api"),
            "capture": status,
            "steps": steps,
        }

    # ==================== Live Capture windows ====================

    def _pump_events(self):
        try:
            from PySide2.QtWidgets import QApplication

            app = QApplication.instance()
            if app is not None:
                app.processEvents()
        except Exception:
            pass

    def _live_windows(self):
        """Every Live Capture window currently open in RenderDoc."""
        windows = []
        try:
            from PySide2.QtWidgets import QApplication, QPushButton
        except Exception:
            return windows

        try:
            for widget in QApplication.allWidgets():
                try:
                    if widget.objectName() != "LiveCapture":
                        continue
                    if widget.findChild(QPushButton, "triggerImmediateCapture") is None:
                        continue
                    windows.append(widget)
                except Exception:
                    continue
        except Exception as e:
            log_exception("live: enumerating windows failed", e)

        return windows

    def _window_state(self, window):
        """Connection status, target name and snapshot count of a window."""
        state = {}
        try:
            from PySide2.QtWidgets import QLabel, QListWidget, QPushButton
        except Exception:
            return state

        try:
            label = window.findChild(QLabel, "connectionStatus")
            state["connection"] = str(label.text()) if label is not None else None
        except Exception:
            state["connection"] = None

        try:
            label = window.findChild(QLabel, "target")
            state["target"] = str(label.text()) if label is not None else None
        except Exception:
            state["target"] = None

        try:
            button = window.findChild(QPushButton, "triggerImmediateCapture")
            state["can_capture"] = bool(button is not None and button.isEnabled())
        except Exception:
            state["can_capture"] = False

        try:
            captures = window.findChild(QListWidget, "captures")
            state["captures"] = int(captures.count()) if captures is not None else 0
        except Exception:
            state["captures"] = 0

        try:
            state["mcp_target"] = window.property("mcp_target")
        except Exception:
            pass

        return state

    def _id_role(self):
        """Item data role for the MCP snapshot id (RenderDoc uses UserRole+3)."""
        try:
            from PySide2.QtCore import Qt

            return int(Qt.UserRole) + 0x4D43
        except Exception:
            return 256 + 0x4D43

    def _snapshot_frame(self, label):
        import re

        match = re.search(r"Frame #(\d+)", label or "")
        return int(match.group(1)) if match else None

    def _snapshots(self, window):
        """The snapshot (thumbnail) entries listed in a Live Capture window."""
        entries = []
        try:
            from PySide2.QtWidgets import QListWidget

            captures = window.findChild(QListWidget, "captures")
            if captures is None:
                return entries

            role = self._id_role()
            opened = self._opened_snapshot()
            for row in range(captures.count()):
                item = captures.item(row)
                if item is None:
                    continue
                label = str(item.text()).replace("\n", " | ")
                snapshot_id = item.data(role)
                snapshot_id = str(snapshot_id) if snapshot_id else None
                entries.append({
                    "index": row,
                    "id": snapshot_id,
                    "captured_by": "mcp" if snapshot_id else "other",
                    "frame": self._snapshot_frame(label),
                    "label": label,
                    "is_open": bool(opened) and opened.get("label") == label,
                })
        except Exception as e:
            log_exception("live: reading snapshots failed", e)
        return entries

    def _opened_snapshot(self):
        """The snapshot open_live_capture() opened, if it is still the loaded capture."""
        if not self._opened:
            return None
        if self._loaded_name() != self._opened.get("filename"):
            return None
        return self._opened

    def _mark_existing_windows(self):
        for window in self._live_windows():
            try:
                window.setProperty("mcp_seen", True)
            except Exception:
                pass

    def _wait_new_window(self, timeout_seconds):
        """Wait for a Live Capture window that wasn't there before."""
        deadline = time.time() + float(timeout_seconds)
        while time.time() < deadline:
            self._pump_events()
            for window in self._live_windows():
                try:
                    if not window.property("mcp_seen"):
                        window.setProperty("mcp_seen", True)
                        return window
                except Exception:
                    continue
            time.sleep(0.3)
        return None

    def _claim_window(self, window, name):
        try:
            window.setProperty("mcp_target", str(name))
        except Exception:
            pass

    def _target_window(self):
        """The Live Capture window for the current target (connected one first)."""
        if self._target is None:
            self._restore_from_ui()
        if self._target is None:
            return None

        name = self._target.get("name")
        candidates = []
        for window in self._live_windows():
            try:
                if window.property("mcp_target") == name:
                    candidates.append(window)
            except Exception:
                continue

        if not candidates:
            return None

        for window in reversed(candidates):
            if self._window_state(window).get("can_capture"):
                return window
        return candidates[-1]

    def _restore_from_ui(self):
        """
        Pick up the target and snapshot ids from the UI after a reload.

        Live Capture windows keep the mcp_target property and snapshots keep
        their mcp-N ids, so a fresh CaptureManager can continue where the old
        one left off.
        """
        name = None
        highest = 0
        role = self._id_role()
        for window in self._live_windows():
            try:
                tagged = window.property("mcp_target")
                if tagged:
                    name = str(tagged)
                from PySide2.QtWidgets import QListWidget

                captures = window.findChild(QListWidget, "captures")
                for row in range(captures.count() if captures is not None else 0):
                    value = captures.item(row).data(role)
                    if value and str(value).startswith("mcp-"):
                        highest = max(highest, int(str(value).split("-")[-1]))
            except Exception:
                continue

        self._snapshot_seq = max(self._snapshot_seq, highest)
        if name and self._target is None:
            url = None
            for window in self._live_windows():
                if str(window.property("mcp_target") or "") == name:
                    url = self._window_host_url(window)
                    break
            self._target = {"name": name, "package": name, "url": url, "via": "restored"}
            log("capture: restored target %r (url %r) from the UI" % (name, url))

    def _window_host_url(self, window):
        """
        Host url of a Live Capture window, or None for a program on this PC.

        Remote windows show "<host name> - <target> [PID n]"; local ones show
        just "<target> [PID n]". The name is mapped back through RenderDoc's
        host list.
        """
        label = str(self._window_state(window).get("target") or "")
        if " - " not in label or self._device is None:
            return None
        prefix = label.split(" - ", 1)[0].strip()
        try:
            for host in self._device._config().GetRemoteHosts():
                try:
                    if host.IsValid() and str(host.Name()) == prefix:
                        return str(host.Hostname())
                except Exception:
                    continue
        except Exception as e:
            log_exception("capture: host lookup for %r failed" % prefix, e)
        return None

    def _matches(self, text, hint):
        if not text or not hint:
            return False
        text = str(text).lower()
        hint = str(hint).lower()
        if hint in text:
            return True
        # Desktop targets are listed without the extension ("charmap [PID 1]").
        if hint.endswith(".exe") and hint[:-4] and hint[:-4] in text:
            return True
        if "." in hint and hint.rsplit(".", 1)[-1] in text:
            return True
        return False

    # ==================== Launch ====================

    def launch(self, executable, working_directory=None, command_line=None):
        """
        Launch a desktop program through RenderDoc's Launch Application dialog.

        RenderDoc launches on its current replay context, so this requires the
        local context; use android_launch() for a device.
        """
        steps = {}

        if self._device is not None and self._device.current_url():
            raise ValueError(
                "RenderDoc's replay context is '%s', so its Launch dialog would "
                "launch on that device. Use android_launch() for the device, or "
                "call use_local_context() first."
                % self._device.current_url()
            )

        if not os.path.isfile(executable):
            raise ValueError("Executable not found: %s" % executable)

        if not working_directory:
            working_directory = os.path.dirname(os.path.abspath(executable))

        window = self._launch_via_dialog(
            executable, working_directory, command_line or "", steps
        )

        name = os.path.basename(executable)
        self._claim_window(window, name)
        self._target = {
            "name": name,
            "url": None,
            "via": "launch",
            "executable": executable,
            "command_line": command_line or "",
        }

        log("launch: OK %s" % executable)
        return {
            "success": True,
            "launched": True,
            "executable": executable,
            "working_directory": working_directory,
            "command_line": command_line or "",
            "live_capture": self._window_state(window),
            "steps": steps,
        }

    def android_launch(self, package, activity=None, intent_args=None, host=None):
        """
        Launch an Android package through RenderDoc's Launch Application dialog.

        RenderDoc launches on its current replay context, so the context must be
        the device (connect_device). Launch parameters for Android are intent
        arguments appended to `am start`, e.g. '--es level 3'.
        """
        if self._device is None:
            raise ValueError("Device support is not available")

        steps = {}
        current = self._device.current_url()
        if host is None:
            host = current or self._device.status().get("url")
        if not host:
            raise ValueError(
                "No device. Call connect_device() first; RenderDoc launches on its "
                "current replay context."
            )
        steps["host"] = host

        if not self._device.is_connected_to(host):
            raise ValueError(
                "RenderDoc's replay context is %r, not '%s'. Call "
                "connect_device('%s') first; RenderDoc's Launch dialog launches on "
                "the current replay context." % (current, host, host)
            )

        target = str(package)
        if activity:
            target = target + "/" + str(activity)

        window = self._launch_via_dialog(target, "", intent_args or "", steps)

        self._claim_window(window, target)
        self._target = {
            "name": target,
            "package": str(package),
            "url": str(host),
            "via": "android_launch",
            "intent_args": intent_args or "",
        }

        log("android_launch: OK %s on %s" % (target, host))
        return {
            "success": True,
            "launched": True,
            "host": str(host),
            "package": target,
            "intent_args": intent_args or "",
            "live_capture": self._window_state(window),
            "steps": steps,
        }

    def _launch_via_dialog(self, executable, working_directory, command_line, steps):
        """Fill in the Launch Application dialog and press Launch."""
        log("launch-dialog: exe=%r wd=%r cmd=%r" % (executable, working_directory, command_line))

        self._mark_existing_windows()

        dialog = self.ctx.GetCaptureDialog()
        try:
            dialog.SetInjectMode(False)
        except Exception:
            pass

        dialog.SetExecutableFilename(executable)
        dialog.SetWorkingDirectory(working_directory)
        dialog.SetCommandLine(command_line)

        settings = dialog.Settings()
        settings.inject = False
        settings.executable = executable
        settings.workingDir = working_directory
        settings.commandLine = command_line
        settings.autoStart = False
        settings.numQueuedFrames = 0   # launch only; capturing is a separate step
        settings.queuedFrameCap = 0
        dialog.SetSettings(settings)

        with _DialogGuard(steps):
            # Shows RenderDoc's own "Launching ..." progress; errors are message
            # boxes, which the guard records.
            dialog.TriggerCapture()
            steps["launch_pressed"] = True
            window = self._wait_new_window(60.0)

        if window is None:
            log("launch-dialog: FAILED, steps=%s" % steps)
            raise ValueError(
                "RenderDoc did not open a Live Capture window for '%s'. Steps: %s"
                % (executable, steps)
            )

        steps["live_capture_window"] = True
        return window

    # ==================== Attach ====================

    def attach_via_ui(self, host, target, timeout_seconds=90.0):
        """
        Attach to a running program through RenderDoc's UI.

        Opens Tools > Attach to Running Instance, selects the program under the
        device's entry and presses "Connect to App", which creates the Live
        Capture window. If a connected Live Capture window for the program
        already exists, that one is used instead of opening another.
        """
        if host is None and self._device is not None:
            host = self._device.status().get("url") or self._device.current_url()

        hint = str(target).split("/")[0].strip()
        steps = {"host": host, "target": hint}
        log("attach: start target=%r host=%r" % (hint, host))

        # Already have a connected window for it (ours or one opened by hand).
        # RenderDoc's attach list leaves out programs that already have a client,
        # so this is also the only way to "attach" to one that has a window.
        for window in self._live_windows():
            state = self._window_state(window)
            connected = state.get("can_capture") or state.get("connection") == "Established"
            if connected and self._matches(state.get("target"), hint):
                self._claim_window(window, hint)
                host = self._window_host_url(window) or (host if host != "localhost" else None)
                self._target = {"name": hint, "package": hint, "url": host, "via": "attach"}
                log("attach: using existing Live Capture window %s" % state)
                return {
                    "success": True,
                    "attached": True,
                    "reused_window": True,
                    "host": host,
                    "target": hint,
                    "live_capture": self._window_state(window),
                    "steps": steps,
                }

        try:
            from PySide2.QtWidgets import QAction, QApplication
        except Exception as e:
            raise ValueError("PySide2 is not available: %s" % str(e))

        action = None
        try:
            for widget in QApplication.allWidgets():
                for candidate in widget.findChildren(QAction):
                    if candidate.objectName() == "action_Attach_to_Running_Instance":
                        action = candidate
                        break
                if action is not None:
                    break
        except Exception as e:
            log_exception("attach: action search failed", e)

        if action is None:
            raise ValueError("Could not find RenderDoc's 'Attach to Running Instance' action.")

        host_label = None
        if host and self._device is not None:
            try:
                remote = self._device._host(host)
                if remote is not None:
                    host_label = str(remote.Name())
            except Exception:
                host_label = None
        steps["host_label"] = host_label

        self._mark_existing_windows()

        self._attach_debug = {"dialog": False, "tree": False, "labels": [],
                              "button_text": None, "button_enabled": None,
                              "clicked": False, "reason": None}
        self._attach_hint = hint
        self._attach_host_label = host_label
        self._attach_deadline = time.time() + float(timeout_seconds)
        self._attach_tree_since = None

        with _DialogGuard(steps):
            # RenderDoc opens the Remote Manager asynchronously: the action
            # refreshes devices on a worker thread and queues the dialog, so
            # trigger() can return before the dialog exists. The timer drives
            # the dialog from inside its own modal loop; we keep pumping until
            # it has appeared and closed.
            self._start_attach_driver()
            if self._find_remote_manager() is not None:
                steps["dialog_already_open"] = True
                log("attach: Remote Manager already open, driving it")
            else:
                log("attach: opening Attach to Running Instance")
                action.trigger()

            appear_by = time.time() + 30.0
            while time.time() < self._attach_deadline + 5.0:
                # May block inside the dialog's modal loop while the timer works.
                self._pump_events()
                open_now = self._find_remote_manager() is not None
                if self._attach_debug["dialog"] and not open_now:
                    break
                if not self._attach_debug["dialog"] and time.time() > appear_by:
                    self._attach_debug["reason"] = "Remote Manager dialog did not open within 30s"
                    break
                time.sleep(0.1)
            self._stop_attach_driver()

            steps["remote_manager"] = dict(self._attach_debug)
            log("attach: dialog closed, %s" % self._attach_debug)

            window = None
            if self._attach_debug.get("clicked"):
                window = self._wait_new_window(15.0)

        if window is None:
            reason = self._attach_debug.get("reason") or "no Live Capture window opened"
            log("attach: FAILED (%s) steps=%s" % (reason, steps))
            raise ValueError(
                "Attach to '%s' failed: %s. RenderDoc lists only programs running under "
                "RenderDoc that no other client is connected to; if it isn't running "
                "under RenderDoc, start it with android_launch() / launch(). Steps: %s"
                % (hint, reason, steps)
            )

        self._claim_window(window, hint)
        target_url = self._window_host_url(window) or (host if host != "localhost" else None)
        self._target = {"name": hint, "package": hint, "url": target_url, "via": "attach"}

        state = self._window_state(window)
        log("attach: OK %s" % state)
        return {
            "success": True,
            "attached": True,
            "reused_window": False,
            "host": host,
            "target": hint,
            "live_capture": state,
            "steps": steps,
        }

    def _start_attach_driver(self):
        try:
            from PySide2.QtCore import QTimer
        except Exception as e:
            log_exception("attach: QTimer unavailable", e)
            return

        self._attach_timer = QTimer()
        self._attach_timer.setInterval(400)
        self._attach_timer.timeout.connect(self._attach_tick)
        self._attach_timer.start()

    def _stop_attach_driver(self):
        try:
            if self._attach_timer is not None:
                self._attach_timer.stop()
        except Exception:
            pass
        self._attach_timer = None

    def _close_attach_dialog(self, dialog, reason):
        self._attach_debug["reason"] = reason
        log("attach: closing dialog (%s)" % reason)
        self._stop_attach_driver()
        try:
            dialog.reject()
        except Exception:
            pass

    def _find_remote_manager(self):
        try:
            from PySide2.QtWidgets import QApplication

            for widget in QApplication.allWidgets():
                if widget.objectName() == "RemoteManager" and widget.isVisible():
                    return widget
        except Exception:
            pass
        return None

    def _attach_tick(self):
        """
        One pass over the Remote Manager dialog.

        Runs inside the dialog's own event loop: it must not pump events or
        sleep. Only rows *under* a host are candidates, and "Connect to App" is
        the only button text it will press ("Run Server"/"Shutdown" belong to
        host rows and would act on the device-side server).
        """
        try:
            from PySide2.QtWidgets import QApplication, QPushButton, QTreeView
        except Exception:
            return

        try:
            dialog = self._find_remote_manager()
            if dialog is None:
                return

            self._attach_debug["dialog"] = True

            if time.time() > self._attach_deadline:
                self._close_attach_dialog(dialog, "timed out")
                return

            tree = dialog.findChild(QTreeView, "hosts")
            if tree is None:
                return

            if not self._attach_debug["tree"]:
                self._attach_debug["tree"] = True
                self._attach_tree_since = time.time()
                log("attach: hosts tree found")

            labels = self._tree_labels(tree)
            if labels != self._attach_debug["labels"]:
                self._attach_debug["labels"] = labels
                log("attach: tree labels=%r" % (labels,))

            index = self._find_target_row(tree, self._attach_hint, self._attach_host_label)
            if index is None:
                if time.time() - self._attach_tree_since > self.ATTACH_LIST_WAIT:
                    self._close_attach_dialog(
                        dialog,
                        "'%s' is not listed under %s (labels: %s)"
                        % (self._attach_hint, self._attach_host_label or "any host", labels),
                    )
                return

            self._select_row(tree, index)

            button = dialog.findChild(QPushButton, "connect")
            text = str(button.text()) if button is not None else ""
            enabled = bool(button.isEnabled()) if button is not None else False
            if (text, enabled) != (self._attach_debug["button_text"],
                                   self._attach_debug["button_enabled"]):
                self._attach_debug["button_text"] = text
                self._attach_debug["button_enabled"] = enabled
                log("attach: connect button text=%r enabled=%s" % (text, enabled))

            if enabled and text == "Connect to App":
                self._stop_attach_driver()
                self._attach_debug["clicked"] = True
                log("attach: clicking 'Connect to App'")
                button.click()
        except Exception as e:
            log_exception("attach: tick failed", e)

    def _tree_labels(self, tree):
        labels = []
        try:
            from PySide2.QtCore import QModelIndex

            model = tree.model()
            for row in range(min(model.rowCount(QModelIndex()), 20)):
                top = model.index(row, 0, QModelIndex())
                labels.append(str(model.data(top)))
                for child_row in range(min(model.rowCount(top), 20)):
                    child = model.index(child_row, 0, top)
                    labels.append("  " + str(model.data(child)))
        except Exception:
            pass
        return labels

    def _find_target_row(self, tree, hint, host_label):
        """Index of the program row under the right host, or None."""
        try:
            from PySide2.QtCore import QModelIndex

            model = tree.model()
            for row in range(model.rowCount(QModelIndex())):
                top = model.index(row, 0, QModelIndex())
                if host_label and str(model.data(top)) != host_label:
                    continue
                for child_row in range(model.rowCount(top)):
                    child = model.index(child_row, 0, top)
                    if self._matches(model.data(child), hint):
                        return child
        except Exception as e:
            log_exception("attach: searching tree failed", e)
        return None

    def _select_row(self, tree, index):
        try:
            from PySide2.QtCore import QItemSelectionModel

            tree.setCurrentIndex(index)
            selection = tree.selectionModel()
            if selection is not None:
                selection.select(
                    index,
                    QItemSelectionModel.ClearAndSelect | QItemSelectionModel.Rows,
                )
        except Exception as e:
            log_exception("attach: selecting row failed", e)

    # ==================== Capture ====================

    def capture(self, num_frames=1, frame_number=None, delay_seconds=None,
                timeout_seconds=60.0):
        """
        Press the Live Capture window's capture button and wait for the snapshot.

        This only captures. The snapshot shows up in RenderDoc's Live Capture
        window; open it with open_live_capture().
        """
        window = self._target_window()
        if window is None:
            raise ValueError(
                "No Live Capture window for this server. Call attach() or "
                "android_launch()/launch() first."
            )

        steps = {"window_before": self._window_state(window)}
        before = steps["window_before"].get("captures", 0)

        if not steps["window_before"].get("can_capture"):
            log("capture: window not connected %s" % steps["window_before"])
            raise ValueError(
                "The Live Capture window for '%s' is not connected (status: %r). If "
                "the program is still running call attach(), otherwise launch it "
                "again." % (self._target.get("name"), steps["window_before"].get("connection"))
            )

        with _DialogGuard(steps):
            how = self._press_capture(window, num_frames, frame_number, delay_seconds)
            steps["pressed"] = how
            log("capture: pressed %s, waiting for snapshot (had %d)" % (how, before))

            wait = float(timeout_seconds) + float(delay_seconds or 0)
            deadline = time.time() + wait
            state = None
            while time.time() < deadline:
                self._pump_events()
                state = self._window_state(window)
                if state.get("captures", 0) > before:
                    break
                if state.get("connection") in ("Closed", "Failed"):
                    break
                time.sleep(0.2)

        state = self._window_state(window)
        steps["window_after"] = state

        if state.get("captures", 0) <= before:
            log("capture: FAILED no snapshot, steps=%s" % steps)
            raise ValueError(
                "No snapshot appeared in the Live Capture window within %ss. Steps: %s"
                % (timeout_seconds, steps)
            )

        self._tag_new_snapshots(window, before)

        snapshots = self._snapshots(window)
        new = snapshots[before:]
        log("capture: OK new snapshots %s" % new)
        return {
            "success": True,
            "new_snapshots": new,
            "snapshot_id": new[-1]["id"] if new else None,
            "live_capture": state,
            "steps": steps,
            "note": (
                "Snapshot is in RenderDoc's Live Capture window; open it with "
                "open_live_capture(snapshot_id=...)."
            ),
        }

    def _tag_new_snapshots(self, window, before):
        """Give each snapshot this capture() produced a stable id (mcp-N)."""
        try:
            from PySide2.QtWidgets import QListWidget

            captures = window.findChild(QListWidget, "captures")
            role = self._id_role()
            for row in range(before, captures.count()):
                item = captures.item(row)
                if item is None or item.data(role):
                    continue
                self._snapshot_seq += 1
                item.setData(role, "mcp-%d" % self._snapshot_seq)
        except Exception as e:
            log_exception("capture: tagging snapshots failed", e)

    def _press_capture(self, window, num_frames, frame_number, delay_seconds):
        from PySide2.QtWidgets import QDoubleSpinBox, QPushButton

        frames = window.findChild(QDoubleSpinBox, "numFrames")
        if frames is not None:
            frames.setValue(float(max(1, int(num_frames))))

        if frame_number is not None:
            spin = window.findChild(QDoubleSpinBox, "captureFrame")
            button = window.findChild(QPushButton, "queueCap")
            if spin is None or button is None or not button.isEnabled():
                raise ValueError("'Capture Specific Frame(s)' is not available in this window")
            if float(frame_number) > spin.maximum():
                raise ValueError(
                    "frame_number %s is above the window's maximum %s"
                    % (frame_number, spin.maximum())
                )
            spin.setValue(float(frame_number))
            button.click()
            return "queueCap(frame=%s)" % frame_number

        if delay_seconds:
            spin = window.findChild(QDoubleSpinBox, "captureDelay")
            button = window.findChild(QPushButton, "triggerDelayedCapture")
            if spin is None or button is None or not button.isEnabled():
                raise ValueError("'Capture After Delay' is not available in this window")
            spin.setValue(float(delay_seconds))
            button.click()
            return "triggerDelayedCapture(%ss)" % delay_seconds

        button = window.findChild(QPushButton, "triggerImmediateCapture")
        if button is None or not button.isEnabled():
            raise ValueError("'Capture Frame(s) Immediately' is not available")
        button.click()
        return "triggerImmediateCapture"

    def list_live_captures(self):
        """Snapshots in every Live Capture window, plus each window's status."""
        windows = []
        current = self._target_window()
        for window in self._live_windows():
            state = self._window_state(window)
            state["snapshots"] = self._snapshots(window)
            state["is_current_target"] = window is current or (
                current is not None and state.get("mcp_target") == self._target.get("name")
            )
            windows.append(state)
        return {"windows": windows, "count": len(windows)}

    def open_live_capture(self, snapshot_id=None, index=None, keep_previous=True,
                          save_capture_path=None, timeout_seconds=300.0):
        """
        Open a snapshot from the Live Capture window, as clicking it does.

        Pick it by snapshot_id (the "mcp-N" id capture() returned), or by index.
        With neither, the latest snapshot captured by this server is opened, so a
        snapshot someone took by hand isn't picked up by accident.

        Device snapshots replay on the device (RenderDoc's replay context must
        be that device). keep_previous saves the currently open temporary
        capture to a local file first, so RenderDoc doesn't stop to ask
        "Save this capture?".
        """
        from PySide2.QtCore import QMetaObject, Qt
        from PySide2.QtWidgets import QListWidget

        window = self._target_window()
        if window is None:
            raise ValueError("No Live Capture window. Call attach() or a launch tool first.")

        captures = window.findChild(QListWidget, "captures")
        count = captures.count() if captures is not None else 0
        if count == 0:
            raise ValueError("The Live Capture window has no snapshots yet. Call capture() first.")

        snapshots = self._snapshots(window)
        row = self._resolve_snapshot(snapshots, snapshot_id, index)

        chosen = snapshots[row]
        steps = {"index": row, "id": chosen["id"], "label": chosen["label"]}

        if chosen.get("is_open"):
            log("open_live_capture: snapshot %s already open" % chosen)
            return {
                "success": True,
                "already_open": True,
                "snapshot": chosen,
                "capture": self.get_capture_status(),
                "steps": steps,
            }

        host = self._target.get("url") if self._target else None
        if self._device is not None:
            if host and host != "localhost" and not self._device.is_connected_to(host):
                raise ValueError(
                    "RenderDoc's replay context is %r, not '%s'. Device snapshots replay "
                    "on the device; call connect_device('%s') first."
                    % (self._device.current_url(), host, host)
                )
            if (not host or host == "localhost") and self._device.current_url():
                raise ValueError(
                    "This snapshot is from a program on this PC but RenderDoc's replay "
                    "context is '%s'. Call use_local_context() first."
                    % self._device.current_url()
                )

        with _DialogGuard(steps):
            if keep_previous:
                self._keep_current_capture(steps)

            before = self._loaded_name()
            captures.setCurrentRow(row)
            self._pump_events()

            log("open_live_capture: opening snapshot %d (%s)" % (row, steps["label"]))
            invoked = False
            try:
                invoked = bool(QMetaObject.invokeMethod(
                    window, "openCapture_triggered", Qt.DirectConnection
                ))
            except Exception as e:
                log_exception("open_live_capture: invokeMethod failed", e)
            if not invoked:
                captures.itemActivated.emit(captures.item(row))
                steps["opened_via"] = "itemActivated"
            else:
                steps["opened_via"] = "openCapture_triggered"

            deadline = time.time() + float(timeout_seconds)
            while time.time() < deadline:
                self._pump_events()
                try:
                    if self.ctx.IsCaptureLoaded() and not self.ctx.IsCaptureLoading():
                        break
                except Exception:
                    pass
                time.sleep(0.2)

            if save_capture_path is not None and self._capture_ready(before, steps):
                ok = False
                try:
                    ok = bool(self.ctx.SaveCaptureTo(save_capture_path))
                except Exception as e:
                    log_exception("open_live_capture: SaveCaptureTo failed", e)
                steps["saved_to"] = save_capture_path if ok and os.path.isfile(save_capture_path) else None

        if not self._capture_ready(before, steps):
            log("open_live_capture: FAILED steps=%s" % steps)
            raise ValueError("The snapshot did not open for replay. Steps: %s" % steps)

        status = self.get_capture_status()
        if save_capture_path is not None and not steps.get("saved_to"):
            raise ValueError(
                "Snapshot opened, but saving it to %s failed. Steps: %s"
                % (save_capture_path, steps)
            )

        self._opened = {
            "id": chosen["id"],
            "label": chosen["label"],
            "frame": chosen["frame"],
            "filename": self._loaded_name(),
            "target": self._target.get("name") if self._target else None,
        }
        status["snapshot"] = dict(self._opened)

        log("open_live_capture: OK %s" % status)
        return {"success": True, "snapshot": chosen, "capture": status, "steps": steps}

    def _resolve_snapshot(self, snapshots, snapshot_id, index):
        """Row of the requested snapshot; default is the newest one MCP captured."""
        if snapshot_id is not None:
            for entry in snapshots:
                if entry["id"] == str(snapshot_id):
                    return entry["index"]
            raise ValueError(
                "No snapshot with id %r. Snapshots: %s"
                % (snapshot_id, [(e["index"], e["id"], e["label"]) for e in snapshots])
            )

        if index is not None:
            row = int(index)
            if row < 0:
                row += len(snapshots)
            if row < 0 or row >= len(snapshots):
                raise ValueError(
                    "Snapshot index %s out of range (0..%d)" % (index, len(snapshots) - 1)
                )
            return row

        ours = [e for e in snapshots if e["id"]]
        if ours:
            return max(ours, key=lambda e: int(e["id"].split("-")[-1]))["index"]

        raise ValueError(
            "No snapshot captured by this server in the Live Capture window. Pass "
            "index to open one taken by hand. Snapshots: %s"
            % [(e["index"], e["label"]) for e in snapshots]
        )

    def _loaded_name(self):
        try:
            if self.ctx.IsCaptureLoaded():
                return str(self.ctx.GetCaptureFilename())
        except Exception:
            pass
        return None

    def _capture_ready(self, before, steps):
        """Loaded, finished loading, not interrupted by a dialog, and actually new."""
        if steps.get("dialogs_closed"):
            return False
        try:
            if not self.ctx.IsCaptureLoaded() or self.ctx.IsCaptureLoading():
                return False
        except Exception:
            return False
        name = self._loaded_name()
        if before is not None and name == before:
            steps["note"] = "the loaded capture did not change"
            return False
        return True

    def _keep_current_capture(self, steps):
        """Save an open temporary capture locally so closing it doesn't prompt."""
        try:
            if not self.ctx.IsCaptureLoaded() or not self.ctx.IsCaptureTemporary():
                return
        except Exception:
            return

        source = str(self.ctx.GetCaptureFilename())
        name = os.path.basename(source.replace("\\", "/")) or "capture.rdc"
        folder = os.path.join(os.environ.get("TEMP", "."), "renderdoc_mcp", "captures")
        try:
            if not os.path.isdir(folder):
                os.makedirs(folder)
        except OSError:
            pass
        dest = os.path.join(folder, name)

        log("open_live_capture: keeping previous capture %s -> %s" % (source, dest))
        ok = False
        try:
            ok = bool(self.ctx.SaveCaptureTo(dest))
        except Exception as e:
            log_exception("open_live_capture: keeping previous failed", e)

        if not ok or not os.path.isfile(dest):
            raise ValueError(
                "Could not save the currently open capture (%s) before opening the "
                "next one. Pass keep_previous=False to discard it instead." % source
            )
        steps["previous_saved_to"] = dest

    def get_launch_status(self):
        """The current target and the state of its Live Capture window."""
        if self._target is None:
            return {"target": None, "live_capture_windows": len(self._live_windows())}

        window = self._target_window()
        return {
            "target": dict(self._target),
            "live_capture": self._window_state(window) if window is not None else None,
            "snapshots": self._snapshots(window) if window is not None else [],
        }
