"""Configuration for RenderDoc MCP Server"""

import os


class Settings:
    """Server settings"""

    def __init__(self):
        # Legacy values: the bridge uses file-based IPC, not TCP. Kept only so
        # existing error messages can still name the bridge endpoint.
        self.renderdoc_host = os.environ.get("RENDERDOC_MCP_HOST", "127.0.0.1")
        self.renderdoc_port = int(os.environ.get("RENDERDOC_MCP_PORT", "19876"))
        # Seconds to wait for the RenderDoc extension to answer a request.
        # Replaying an OpenGL ES capture on a device is slow, so this is generous.
        self.timeout = float(os.environ.get("RENDERDOC_MCP_TIMEOUT", "300"))


settings = Settings()
