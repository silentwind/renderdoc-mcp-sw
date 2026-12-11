"""
Parse utility functions for RenderDoc data types.
"""

import renderdoc as rd


class Parsers:
    """Parse utility functions (static methods)"""

    @staticmethod
    def parse_stage(stage_str):
        """Convert stage string to ShaderStage enum"""
        stage_map = {
            "vertex": rd.ShaderStage.Vertex,
            "hull": rd.ShaderStage.Hull,
            "domain": rd.ShaderStage.Domain,
            "geometry": rd.ShaderStage.Geometry,
            "pixel": rd.ShaderStage.Pixel,
            "compute": rd.ShaderStage.Compute,
        }
        stage_lower = stage_str.lower()
        if stage_lower not in stage_map:
            raise ValueError("Unknown shader stage: %s" % stage_str)
        return stage_map[stage_lower]

    _ctx = None

    @staticmethod
    def set_context(ctx):
        """CaptureContext used to resolve resource id strings."""
        Parsers._ctx = ctx

    @staticmethod
    def parse_resource_id(resource_id_str):
        """Resolve "ResourceId::123" (or "123") to the capture's ResourceId.

        rd.ResourceId has no settable id from Python (assigning .id is silently
        ignored and leaves a null id), so look the id up among the capture's
        resources instead.
        """
        text = str(resource_id_str).strip()
        num = text.split("::")[-1]
        wanted = "ResourceId::" + num
        ctx = Parsers._ctx
        if ctx is not None:
            pools = []
            for getter in ("GetResources", "GetTextures", "GetBuffers"):
                try:
                    pools.append(getattr(ctx, getter)())
                except Exception:
                    pass
            for pool in pools:
                for res in pool:
                    rid = getattr(res, "resourceId", None)
                    if rid is not None and str(rid) == wanted:
                        return rid
        raise ValueError("Unknown resource id %s in the open capture" % wanted)

    @staticmethod
    def extract_numeric_id(resource_id_str):
        """Extract numeric ID from resource ID string"""
        if "::" in resource_id_str:
            return int(resource_id_str.split("::")[-1])
        return int(resource_id_str)
