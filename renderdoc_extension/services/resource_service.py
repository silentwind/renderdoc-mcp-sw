"""
Resource information service for RenderDoc.
"""

import base64

import renderdoc as rd

from ..utils import Parsers


_COMPRESSED = ("BC1", "BC2", "BC3", "BC4", "BC5", "BC6", "BC7", "ETC2", "EAC", "ASTC", "PVRTC")
_PACKED = ("R10G10B10A2", "R11G11B10", "R5G6B5", "R5G5B5A1", "R9G9B9E5", "R4G4B4A4", "R4G4", "A8")
_DEPTH = ("D16S8", "D24S8", "D32S8", "S8")
_USAGE_FLAGS = ("ShaderRead", "ColorTarget", "DepthTarget", "ShaderReadWrite", "SwapBuffer")


def _enum_name(v):
    return str(v).split(".")[-1]


def format_description(fmt):
    """Format details from RenderDoc's ResourceFormat (not parsed from the name,
    except the ASTC block size, which the format struct doesn't carry)."""
    import re
    ftype = _enum_name(fmt.type)
    name = fmt.Name()
    info = {"name": name, "type": ftype}
    compressed = ftype.startswith(_COMPRESSED)
    info["compressed"] = compressed
    if compressed:
        info["family"] = "BC" if ftype.startswith("BC") else ftype
        m = re.search(r"(\d+)x(\d+)", name) if ftype == "ASTC" else None
        info["block"] = [int(m.group(1)), int(m.group(2))] if m else [4, 4]
    elif ftype.startswith(_PACKED):
        info["family"] = "packed"
    elif ftype.startswith(_DEPTH) or _enum_name(fmt.compType) == "Depth":
        info["family"] = "depth_stencil"
    else:
        info["family"] = "regular" if ftype == "Regular" else ftype.lower()
    try:
        info["srgb"] = bool(fmt.SRGBCorrected())
    except Exception:
        info["srgb"] = "SRGB" in name.upper()
    try:
        info["bgra_order"] = bool(fmt.BGRAOrder())
    except Exception:
        pass
    info["channels"] = fmt.compCount
    if info["family"] == "regular":
        # Packed / block / depth formats don't have a per-channel byte width.
        info["channel_bytes"] = fmt.compByteWidth
    info["channel_type"] = _enum_name(fmt.compType)
    return info


def texture_description(ctx, tex):
    """Metadata of one TextureDescription."""
    info = {"resource_id": str(tex.resourceId)}
    try:
        info["name"] = ctx.GetResourceName(tex.resourceId)
    except Exception:
        pass
    info.update({
        "width": tex.width, "height": tex.height, "depth": tex.depth,
        "array_size": tex.arraysize, "mip_levels": tex.mips,
        "dimension": _enum_name(tex.type), "cubemap": bool(getattr(tex, "cubemap", False)),
        "msaa_samples": tex.msSamp, "byte_size": tex.byteSize,
        "format": tex.format.Name(),
        "format_info": format_description(tex.format),
    })
    flags = []
    for f in _USAGE_FLAGS:
        bit = getattr(rd.TextureCategory, f, None)
        if bit is not None and tex.creationFlags & bit:
            flags.append(f)
    info["usage_flags"] = flags
    info["mip_sizes"] = [[max(1, tex.width >> i), max(1, tex.height >> i)]
                         for i in range(min(int(tex.mips), 16))]
    return info


class ResourceService:
    """Resource information service"""

    def __init__(self, ctx, invoke_fn):
        self.ctx = ctx
        self._invoke = invoke_fn

    def _find_texture_by_id(self, controller, resource_id):
        """Find texture by resource ID"""
        target_id = Parsers.extract_numeric_id(resource_id)
        for tex in controller.GetTextures():
            tex_id_str = str(tex.resourceId)
            tex_id = Parsers.extract_numeric_id(tex_id_str)
            if tex_id == target_id:
                return tex
        return None

    def get_buffer_contents(self, resource_id, offset=0, length=0, out_path=None):
        """Get buffer data. out_path: write the raw bytes to this file instead of
        returning them base64-encoded."""
        if not self.ctx.IsCaptureLoaded():
            raise ValueError("No capture loaded")

        result = {"data": None, "error": None}

        def callback(controller):
            # Parse resource ID
            try:
                rid = Parsers.parse_resource_id(resource_id)
            except Exception:
                result["error"] = "Invalid resource ID: %s" % resource_id
                return

            # Find buffer
            buf_desc = None
            for buf in controller.GetBuffers():
                if buf.resourceId == rid:
                    buf_desc = buf
                    break

            if not buf_desc:
                result["error"] = "Buffer not found: %s" % resource_id
                return

            # Get data
            actual_length = length if length > 0 else buf_desc.length
            data = controller.GetBufferData(rid, offset, actual_length)

            result["data"] = {
                "resource_id": resource_id,
                "length": len(data),
                "total_size": buf_desc.length,
                "offset": offset,
            }
            if out_path:
                import os
                path = os.path.abspath(out_path)
                folder = os.path.dirname(path)
                if folder and not os.path.isdir(folder):
                    os.makedirs(folder)
                with open(path, "wb") as fh:
                    fh.write(bytes(data))
                result["data"]["path"] = path
            else:
                result["data"]["content_base64"] = base64.b64encode(data).decode("ascii")

        self._invoke(callback)

        if result["error"]:
            raise ValueError(result["error"])
        return result["data"]

    def get_texture_info(self, resource_id=None, event_id=None, render_target=0, depth=False):
        """Texture metadata: size, mips, format details (compressed, sRGB, channels),
        usage flags and name. Give resource_id, or event_id (+ render_target / depth)
        to pick a target bound at that event."""
        if not self.ctx.IsCaptureLoaded():
            raise ValueError("No capture loaded")
        if resource_id is None and event_id is None:
            raise ValueError("Pass resource_id, or event_id (with render_target or depth=True)")
        out = {}

        def callback(controller):
            from ..utils import Helpers
            if event_id is not None:
                controller.SetFrameEvent(int(event_id), True)
                rid = Helpers.resolve_target(controller, event_id, resource_id,
                                             render_target, depth)
            else:
                rid = Parsers.parse_resource_id(resource_id)
            tex = next((t for t in controller.GetTextures() if t.resourceId == rid), None)
            if tex is None:
                if any(b.resourceId == rid for b in controller.GetBuffers()):
                    raise ValueError("%s is a buffer, not a texture; use get_buffer_contents"
                                     % rid)
                raise ValueError("Texture not found: %s" % rid)
            out["result"] = texture_description(self.ctx, tex)

        self._invoke(callback)
        res = out["result"]
        if event_id is not None:
            res["event_id"] = int(event_id)
        return res

    def get_texture_data(self, resource_id, mip=0, slice=0, sample=0, depth_slice=None):
        """Get texture pixel data."""
        if not self.ctx.IsCaptureLoaded():
            raise ValueError("No capture loaded")

        result = {"data": None, "error": None}

        def callback(controller):
            tex_desc = self._find_texture_by_id(controller, resource_id)

            if not tex_desc:
                result["error"] = "Texture not found: %s" % resource_id
                return

            # Validate mip level
            if mip < 0 or mip >= tex_desc.mips:
                result["error"] = "Invalid mip level %d (texture has %d mips)" % (
                    mip,
                    tex_desc.mips,
                )
                return

            # Validate slice for array/cube textures
            max_slices = tex_desc.arraysize
            if tex_desc.cubemap:
                max_slices = tex_desc.arraysize * 6
            if slice < 0 or (max_slices > 1 and slice >= max_slices):
                result["error"] = "Invalid slice %d (texture has %d slices)" % (
                    slice,
                    max_slices,
                )
                return

            # Validate sample for MSAA
            if sample < 0 or (tex_desc.msSamp > 1 and sample >= tex_desc.msSamp):
                result["error"] = "Invalid sample %d (texture has %d samples)" % (
                    sample,
                    tex_desc.msSamp,
                )
                return

            # Calculate dimensions at this mip level
            mip_width = max(1, tex_desc.width >> mip)
            mip_height = max(1, tex_desc.height >> mip)
            mip_depth = max(1, tex_desc.depth >> mip)

            # Validate depth_slice for 3D textures
            is_3d = tex_desc.depth > 1
            if depth_slice is not None:
                if not is_3d:
                    result["error"] = "depth_slice can only be used with 3D textures"
                    return
                if depth_slice < 0 or depth_slice >= mip_depth:
                    result["error"] = "Invalid depth_slice %d (texture has %d depth at mip %d)" % (
                        depth_slice,
                        mip_depth,
                        mip,
                    )
                    return

            # Create subresource specification
            sub = rd.Subresource()
            sub.mip = mip
            sub.slice = slice
            sub.sample = sample

            # Get texture data
            try:
                data = controller.GetTextureData(tex_desc.resourceId, sub)
            except Exception as e:
                result["error"] = "Failed to get texture data: %s" % str(e)
                return

            # Extract depth slice for 3D textures if requested
            output_depth = mip_depth
            if is_3d and depth_slice is not None:
                total_size = len(data)
                bytes_per_slice = total_size // mip_depth
                slice_start = depth_slice * bytes_per_slice
                slice_end = slice_start + bytes_per_slice
                data = data[slice_start:slice_end]
                output_depth = 1

            result["data"] = {
                "resource_id": resource_id,
                "width": mip_width,
                "height": mip_height,
                "depth": output_depth,
                "mip": mip,
                "slice": slice,
                "sample": sample,
                "depth_slice": depth_slice,
                "format": str(tex_desc.format.Name()),
                "dimension": str(tex_desc.type),
                "is_3d": is_3d,
                "total_depth": mip_depth if is_3d else 1,
                "data_length": len(data),
                "content_base64": base64.b64encode(data).decode("ascii"),
            }

        self._invoke(callback)

        if result["error"]:
            raise ValueError(result["error"])
        return result["data"]
