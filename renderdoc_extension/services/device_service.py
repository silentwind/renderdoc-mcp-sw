"""
Device handling for the RenderDoc MCP bridge.

Everything here goes through RenderDoc's own UI state. The extension never opens
its own remote-server connection and never starts the device-side server
(renderdoccmd) on its own:

  - "connected to a device" means RenderDoc's replay context is that device
    (the "Replay Context: ..." chooser in the main window)
  - connecting / reconnecting asks RenderDoc to switch its replay context, the
    same thing the UI does when you pick the device there
  - status checks use RemoteHost.CheckStatus(), which pings without taking a
    connection

A second remote-server connection competes with RenderDoc's and kicks it, and
starting the server brings renderdoccmd to the foreground on the device, so
neither happens unless the caller explicitly passes start_server=True.
"""

import time

import renderdoc as rd

from ..utils.mcp_log import log, log_exception


# Bump when the extension changes, so get_device_status proves which build is
# actually loaded in the running RenderDoc.
EXTENSION_VERSION = "2026-11-11.1-mesh-patch-sampling"


class DeviceManager:
    """Keeps RenderDoc's replay context on a device, using only the UI's paths."""

    RECONNECT_BASE = 5.0
    RECONNECT_MAX = 60.0

    def __init__(self, ctx, invoke_fn, pump_fn):
        self.ctx = ctx
        self._invoke = invoke_fn
        self._pump = pump_fn

        self._wanted_url = None      # device we keep the replay context on
        self._last_attempt = 0.0
        self._backoff = self.RECONNECT_BASE
        self._last_error = None
        self._reconnects = 0

        # After an extension reload, keep the device RenderDoc is already on.
        try:
            self._wanted_url = self.current_url()
        except Exception:
            self._wanted_url = None

    # ==================== RenderDoc UI state ====================

    def _config(self):
        return self.ctx.Config()

    def _refresh_hosts(self):
        """Same refresh the Remote Manager does before listing devices."""
        try:
            self._config().UpdateEnumeratedProtocolDevices()
        except Exception as e:
            log_exception("device: UpdateEnumeratedProtocolDevices failed", e)

    def _host(self, url):
        """RemoteHost for a url, from RenderDoc's own host list."""
        if not url:
            return None

        try:
            host = self._config().GetRemoteHost(str(url))
            if host is not None and host.IsValid():
                return host
        except Exception:
            pass

        try:
            for host in self._config().GetRemoteHosts():
                try:
                    if host.IsValid() and str(host.Hostname()) == str(url):
                        return host
                except Exception:
                    continue
        except Exception:
            pass

        return None

    def current_remote(self):
        """RenderDoc's current replay-context host, or None for local."""
        try:
            host = self.ctx.Replay().CurrentRemote()
            if host is not None and host.IsValid():
                return host
        except Exception:
            pass
        return None

    def current_url(self):
        host = self.current_remote()
        if host is None:
            return None
        try:
            return str(host.Hostname())
        except Exception:
            return None

    def is_connected_to(self, url):
        host = self.current_remote()
        if host is None or not url:
            return False
        try:
            return str(host.Hostname()) == str(url) and bool(host.IsConnected())
        except Exception:
            return False

    def _host_info(self, host, check=True):
        info = {}
        try:
            info["url"] = str(host.Hostname())
        except Exception:
            return info
        try:
            info["name"] = str(host.Name())
        except Exception:
            pass

        if check:
            try:
                # Pings without taking a connection, so it can't kick anyone.
                host.CheckStatus()
            except Exception as e:
                info["check_error"] = str(e)

        for key, getter in (
            ("server_running", "IsServerRunning"),
            ("connected", "IsConnected"),
            ("busy", "IsBusy"),
            ("version_mismatch", "IsVersionMismatch"),
        ):
            try:
                info[key] = bool(getattr(host, getter)())
            except Exception:
                pass

        return info

    def _running_targets(self, url):
        """
        Idents of programs listening for capture on the host.

        EnumerateRemoteTargets only probes the ports; it doesn't claim the
        target-control connection.
        """
        idents = []
        try:
            ident = int(rd.EnumerateRemoteTargets(str(url), 0))
            while ident and len(idents) < 8:
                idents.append(ident)
                ident = int(rd.EnumerateRemoteTargets(str(url), ident))
        except Exception as e:
            log_exception("device: EnumerateRemoteTargets(%s) failed" % url, e)
        return idents

    # ==================== Public API ====================

    def list_devices(self):
        """List RenderDoc's remote hosts with their status and running targets."""
        self._refresh_hosts()

        hosts = []
        try:
            for host in self._config().GetRemoteHosts():
                try:
                    if not host.IsValid():
                        continue
                    url = str(host.Hostname())
                except Exception:
                    continue

                if url == "localhost":
                    continue

                info = self._host_info(host)
                if info.get("server_running"):
                    info["running_target_idents"] = self._running_targets(url)
                else:
                    info["running_target_idents"] = []
                hosts.append(info)
        except Exception as e:
            log_exception("device: listing hosts failed", e)

        return {
            "devices": hosts,
            "count": len(hosts),
            "replay_context": self.current_url(),
            "kept_connected": self._wanted_url,
            # Programs on this PC that can be attached to (host "localhost").
            "local_running_target_idents": self._running_targets("localhost"),
        }

    def use_local(self, timeout_seconds=30.0):
        """
        Switch RenderDoc's replay context back to Local and stop keeping a device.

        Triggers the "Local" entry of RenderDoc's Replay Context menu, which is
        how the UI does it (the Python API has no direct call: connecting to the
        "localhost" host would mean a local remote server, not Local). RenderDoc
        closes the open capture and the Live Capture windows of other hosts
        while switching; prompts it raises are closed and reported.
        """
        from .capture_manager import _DialogGuard

        steps = {"previous_context": self.current_url(), "kept_before": self._wanted_url}
        self._wanted_url = None
        self._reset_backoff()
        log("device: use_local from %s" % steps["previous_context"])

        if self.current_url() is None:
            steps["already_local"] = True
            return self._status(steps)

        action = self._local_context_action()
        if action is None:
            raise ValueError("Could not find the 'Local' entry of RenderDoc's Replay Context menu.")

        with _DialogGuard(steps):
            action.trigger()
            deadline = time.time() + float(timeout_seconds)
            while time.time() < deadline and self.current_url() is not None:
                self._pump()
                time.sleep(0.2)

        steps["replay_context"] = self.current_url()
        if self.current_url() is not None:
            log("device: FAILED to switch to Local, steps=%s" % steps)
            raise ValueError(
                "RenderDoc stayed on '%s'. If a prompt was closed (dialogs_closed), an "
                "unsaved capture or snapshot blocked the switch; save or close it first. "
                "Steps: %s" % (self.current_url(), steps)
            )
        log("device: replay context now Local")
        return self._status(steps)

    def _local_context_action(self):
        """The Replay Context menu's "Local" QAction (data -1)."""
        try:
            from PySide2.QtWidgets import QApplication, QToolButton
        except Exception:
            return None
        for widget in QApplication.allWidgets():
            if not isinstance(widget, QToolButton):
                continue
            try:
                if not str(widget.text()).startswith("Replay Context"):
                    continue
                menu = widget.menu()
                if menu is None:
                    continue
                menu.aboutToShow.emit()  # RenderDoc rebuilds the entries here
                for action in menu.actions():
                    if str(action.text()) == "Local":
                        return action
                    try:
                        if int(action.data()) == -1:
                            return action
                    except Exception:
                        continue
            except Exception as e:
                log_exception("device: inspecting Replay Context menu failed", e)
        return None

    def connect(self, url=None, start_server=False, timeout_seconds=60.0):
        """
        Make RenderDoc's replay context the given device and keep it there.

        Uses RenderDoc's own context switch (what picking the device in the
        "Replay Context" chooser does). It does not start renderdoccmd on the
        device unless start_server=True; if the server isn't running it reports
        that instead.
        """
        self._refresh_hosts()

        if url is None:
            url = self.current_url()
            if url is None:
                devices = self.list_devices().get("devices", [])
                running = [d for d in devices if d.get("server_running")]
                if len(running) == 1:
                    url = running[0]["url"]
        if not url:
            raise ValueError(
                "No device url given and none could be chosen. Call list_devices() "
                "and pass the url, e.g. 'adb://<serial>'."
            )

        url = str(url)
        steps = {"url": url}
        log("device: connect url=%s start_server=%s" % (url, start_server))

        if self.is_connected_to(url):
            self._wanted_url = url
            self._reset_backoff()
            steps["already_connected"] = True
            log("device: replay context already on %s" % url)
            return self._status(steps)

        host = self._host(url)
        if host is None:
            raise ValueError(
                "RenderDoc does not know host '%s'. Known hosts: %s"
                % (url, [d.get("url") for d in self.list_devices().get("devices", [])])
            )

        info = self._host_info(host)
        steps["host_status"] = info

        if not info.get("server_running") and not start_server:
            raise ValueError(
                "The RenderDoc server is not running on '%s', so RenderDoc can't "
                "switch to it. Connect the device in RenderDoc first, or call "
                "connect_device(url, start_server=True) to let RenderDoc start "
                "it (this brings renderdoccmd to the foreground on the device). "
                "Status: %s" % (url, info)
            )

        if info.get("busy") and not info.get("connected"):
            raise ValueError(
                "Another RenderDoc instance is connected to '%s' (busy). "
                "Status: %s" % (url, info)
            )

        self._wanted_url = url
        self._request_switch(host)
        steps["switch_requested"] = True

        deadline = time.time() + float(timeout_seconds)
        while time.time() < deadline:
            self._pump()
            if self.is_connected_to(url):
                self._reset_backoff()
                steps["connected"] = True
                log("device: replay context now on %s" % url)
                return self._status(steps)
            time.sleep(0.2)

        steps["connected"] = False
        steps["replay_context"] = self.current_url()
        log("device: FAILED to switch replay context to %s, steps=%s" % (url, steps))
        raise ValueError(
            "RenderDoc did not switch its replay context to '%s' within %ss. "
            "Steps: %s" % (url, timeout_seconds, steps)
        )

    def disconnect(self):
        """Stop keeping the replay context on the device (RenderDoc is left as is)."""
        url = self._wanted_url
        self._wanted_url = None
        log("device: stopped keeping replay context on %s" % url)
        return {
            "kept_connected": None,
            "replay_context": self.current_url(),
            "note": "Auto-reconnect stopped; RenderDoc's replay context was not changed.",
        }

    def status(self):
        return self._status({})

    def tick(self):
        """
        Reconnect RenderDoc's replay context if it dropped.

        Runs from the bridge timer while no request is in progress. It never
        starts the device server: if the server is gone it just waits for it.
        """
        url = self._wanted_url
        if not url or self.is_connected_to(url):
            return

        now = time.time()
        if now - self._last_attempt < self._backoff:
            return
        self._last_attempt = now
        self._backoff = min(self._backoff * 2.0, self.RECONNECT_MAX)

        host = self._host(url)
        if host is None:
            self._last_error = "host %s not known to RenderDoc" % url
            log("device: reconnect skipped, %s" % self._last_error)
            return

        info = self._host_info(host)
        if not info.get("server_running"):
            self._last_error = "server not running on %s" % url
            log("device: reconnect waiting, %s" % self._last_error)
            return

        self._reconnects += 1
        log("device: replay context dropped, asking RenderDoc to reconnect to %s "
            "(attempt %d)" % (url, self._reconnects))
        self._request_switch(host)

    # ==================== Internals ====================

    def _request_switch(self, host):
        """Ask RenderDoc's main window to switch the replay context (async)."""
        try:
            self.ctx.ConnectToRemoteServer(host)
        except Exception as e:
            self._last_error = str(e)
            log_exception("device: ConnectToRemoteServer failed", e)
            raise ValueError("RenderDoc refused to switch replay context: %s" % str(e))

    def _reset_backoff(self):
        self._backoff = self.RECONNECT_BASE
        self._last_attempt = 0.0
        self._last_error = None

    def _status(self, steps):
        url = self._wanted_url
        return {
            "connected": bool(url) and self.is_connected_to(url),
            "url": url,
            "replay_context": self.current_url(),
            "status": (
                "disconnected" if not url
                else "connected" if self.is_connected_to(url)
                else "reconnecting"
            ),
            "last_error": self._last_error,
            "reconnects": self._reconnects,
            "steps": steps,
            "extension_version": EXTENSION_VERSION,
        }
