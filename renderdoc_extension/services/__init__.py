"""
Service classes for RenderDoc operations.
"""

# Service modules added after the running extension's reload list was fixed
# are not reloaded by it; refresh them here (this package is always reloaded).
import importlib as _importlib
import sys as _sys

for _name in ("analysis_service", "state_service", "draw_service", "texture_service"):
    _mod = _sys.modules.get(__name__ + "." + _name)
    if _mod is not None:
        _importlib.reload(_mod)

from .capture_manager import CaptureManager
from .device_service import DeviceManager
from .edit_service import EditService
from .action_service import ActionService
from .search_service import SearchService
from .resource_service import ResourceService
from .pipeline_service import PipelineService
from .analysis_service import AnalysisService
from .state_service import StateService
from .draw_service import DrawService
from .texture_service import TextureService

__all__ = [
    "CaptureManager",
    "DeviceManager",
    "EditService",
    "ActionService",
    "SearchService",
    "ResourceService",
    "PipelineService",
    "AnalysisService",
    "StateService",
    "DrawService",
    "TextureService",
]
