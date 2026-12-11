"""
RenderDoc MCP Bridge Extension
Provides socket server for external MCP server communication.
"""

from . import socket_server
from . import request_handler
from . import renderdoc_facade

# Global state
_context = None
_server = None
_version = ""

# Try to import qrenderdoc for UI integration (only available in RenderDoc)
try:
    import qrenderdoc as qrd

    _has_qrenderdoc = True
except ImportError:
    _has_qrenderdoc = False


def register(version, ctx):
    """
    Called when extension is loaded.

    Args:
        version: RenderDoc version string (e.g., "1.20")
        ctx: CaptureContext handle
    """
    global _context, _server, _version
    _version = version
    _context = ctx

    # Create facade and handler
    facade = renderdoc_facade.RenderDocFacade(ctx)
    handler = request_handler.RequestHandler(facade)

    # Start socket server
    _server = socket_server.MCPBridgeServer(
        host="127.0.0.1", port=19876, handler=handler
    )
    _server.reload_hook = _reload
    _server.start()

    # Register menu item if UI is available
    if _has_qrenderdoc:
        try:
            ctx.Extensions().RegisterWindowMenu(
                qrd.WindowMenu.Tools, ["MCP Bridge", "Status"], _show_status
            )
        except Exception as e:
            print("[MCP Bridge] Could not register menu: %s" % str(e))

    print("[MCP Bridge] Extension loaded (RenderDoc %s)" % version)
    print("[MCP Bridge] Server listening on 127.0.0.1:19876")


def unregister():
    """Called when extension is unloaded"""
    global _server
    if _server:
        _server.stop()
        _server = None
    print("[MCP Bridge] Extension unloaded")


def _reload():
    """
    Reload the extension's Python modules from disk and swap in a new handler.

    Toggling the extension in RenderDoc does not re-import its submodules, so
    code changes otherwise need a RenderDoc restart. Server state (kept device,
    current target, shader edits made through the old code) starts fresh; the
    RenderDoc UI itself (replay context, Live Capture windows, open capture,
    registered replacements) is untouched.
    """
    import importlib
    import sys

    package = __name__
    prefix = package + "."

    # Leaves first, then the modules that import them. Every utils/services
    # module on disk is picked up, so new service files need no list edit.
    import os
    here = os.path.dirname(os.path.abspath(__file__))

    def submodules(pkg):
        names = []
        for f in sorted(os.listdir(os.path.join(here, pkg))):
            if f.endswith(".py") and f != "__init__.py":
                names.append("%s.%s" % (pkg, f[:-3]))
        return names

    order = (["utils.mcp_log"] + [m for m in submodules("utils") if m != "utils.mcp_log"]
             + ["utils"] + submodules("services") + ["services",
             "renderdoc_facade", "request_handler"])

    reloaded = []
    for name in order:
        full = prefix + name
        module = sys.modules.get(full)
        if module is None:
            module = importlib.import_module(full)
        else:
            module = importlib.reload(module)
        reloaded.append(name)

    facade_module = sys.modules[prefix + "renderdoc_facade"]
    handler_module = sys.modules[prefix + "request_handler"]

    facade = facade_module.RenderDocFacade(_context)
    _server.handler = handler_module.RequestHandler(facade)

    version = None
    try:
        version = sys.modules[prefix + "services.device_service"].EXTENSION_VERSION
    except Exception:
        pass

    print("[MCP Bridge] Reloaded %d modules (version %s)" % (len(reloaded), version))
    return {"reloaded": reloaded, "extension_version": version}


def _show_status(ctx, data):
    """Show status dialog"""
    if _server and _server.is_running():
        ctx.Extensions().MessageDialog(
            "MCP Bridge is running on port 19876", "MCP Bridge Status"
        )
    else:
        ctx.Extensions().ErrorDialog("MCP Bridge is not running", "MCP Bridge Status")
