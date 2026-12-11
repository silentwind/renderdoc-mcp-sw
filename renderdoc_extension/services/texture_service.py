"""
Texture statistics: value range, per-channel histogram, mean and NaN/Inf
counts, without returning pixel data.
"""

import math
import struct

import renderdoc as rd

from ..utils import Helpers, Progress, Cancelled


# Decodable "Regular" formats: (component byte width, component type) -> struct code
_CODES = {
    (1, "UNorm"): ("B", 255.0), (1, "UNormSRGB"): ("B", 255.0), (1, "UInt"): ("B", None),
    (1, "SNorm"): ("b", 127.0), (1, "SInt"): ("b", None),
    (2, "Float"): ("e", None), (2, "UNorm"): ("H", 65535.0), (2, "UInt"): ("H", None),
    (2, "SNorm"): ("h", 32767.0), (2, "SInt"): ("h", None),
    (4, "Float"): ("f", None), (4, "UInt"): ("I", None), (4, "SInt"): ("i", None),
}


def _enum(v):
    return str(v).split(".")[-1]


def _decode_r11g11b10(word):
    def unpack(bits, mant_bits):
        exp = (bits >> mant_bits) & 0x1F
        mant = bits & ((1 << mant_bits) - 1)
        if exp == 0:
            return mant / float(1 << mant_bits) * 2.0 ** -14
        if exp == 31:
            return float("inf") if mant == 0 else float("nan")
        return (1.0 + mant / float(1 << mant_bits)) * 2.0 ** (exp - 15)
    return (unpack(word & 0x7FF, 6), unpack((word >> 11) & 0x7FF, 6),
            unpack((word >> 22) & 0x3FF, 5))


class TextureService:
    """get_texture_stats"""

    def __init__(self, ctx, invoke_fn):
        self.ctx = ctx
        self._invoke = invoke_fn

    def get_texture_stats(self, event_id, resource_id=None, render_target=0, depth=False,
                          mip=0, slice=0, sample=0, region=None, bins=16,
                          max_samples=262144):
        if not self.ctx.IsCaptureLoaded():
            raise ValueError("No capture loaded")
        out = {}

        def callback(controller):
            controller.SetFrameEvent(int(event_id), True)
            tex = Helpers.resolve_target(controller, event_id, resource_id, render_target, depth)
            desc = next((t for t in controller.GetTextures() if t.resourceId == tex), None)
            if desc is None:
                raise ValueError("%s is not a texture in this capture" % tex)
            w = max(1, desc.width >> int(mip))
            h = max(1, desc.height >> int(mip))
            fmt = desc.format
            result = {
                "event_id": int(event_id), "resource_id": str(tex),
                "name": self.ctx.GetResourceName(tex), "format": fmt.Name(),
                "size": [w, h], "mip": int(mip), "slice": int(slice),
            }
            sub = rd.Subresource(int(mip), int(slice), int(sample))
            cast = rd.CompType.Typeless
            nchan = max(1, fmt.compCount)

            # GPU-side range and histogram (whole subresource)
            try:
                lo, hi = controller.GetMinMax(tex, sub, cast)
                lo_v = list(lo.floatValue)[:nchan]
                hi_v = list(hi.floatValue)[:nchan]
                result["min"] = [round(v, 6) for v in lo_v]
                result["max"] = [round(v, 6) for v in hi_v]
                hist = {}
                names = "rgba"
                for c in range(nchan):
                    lo_c, hi_c = lo_v[c], hi_v[c]
                    if not (math.isfinite(lo_c) and math.isfinite(hi_c)) or hi_c <= lo_c:
                        hist[names[c]] = {"constant": lo_c} if lo_c == hi_c else {
                            "skipped": "non-finite range"}
                        continue
                    mask = tuple(i == c for i in range(4))
                    buckets = list(controller.GetHistogram(tex, sub, cast, lo_c, hi_c, mask))
                    step = max(1, len(buckets) // int(bins))
                    merged = [sum(buckets[i:i + step]) for i in range(0, len(buckets), step)]
                    hist[names[c]] = {"range": [round(lo_c, 6), round(hi_c, 6)],
                                      "counts": merged}
                result["histogram"] = hist
                result["histogram_scope"] = "whole subresource (min/max too); region applies to mean and NaN/Inf"
            except Exception as e:
                result["range_error"] = "%s: %s" % (type(e).__name__, e)

            # CPU-side mean and NaN/Inf over the region (sampled)
            try:
                result.update(self._cpu_stats(controller, tex, sub, fmt, w, h, region,
                                              int(max_samples)))
            except Cancelled as c:
                result["cpu_stats"] = "cancelled after %s rows" % c.done
            except Exception as e:
                result["cpu_stats_error"] = "%s: %s" % (type(e).__name__, e)
            out["result"] = result

        self._invoke(callback)
        return out["result"]

    def _cpu_stats(self, controller, tex, sub, fmt, w, h, region, max_samples):
        ftype = _enum(fmt.type)
        ctype = _enum(fmt.compType)
        nchan = max(1, fmt.compCount)
        if ftype == "R11G11B10":
            bpp, decode = 4, None
        elif ftype == "Regular" and (fmt.compByteWidth, ctype) in _CODES:
            code, scale = _CODES[(fmt.compByteWidth, ctype)]
            bpp = fmt.compByteWidth * nchan
            decode = (code, scale)
        else:
            return {"cpu_stats": "mean/NaN check not supported for %s (%s %s; block-compressed "
                                 "and packed formats are not decoded on the CPU); min/max and "
                                 "histogram above still apply. Format details: get_texture_info."
                                 % (fmt.Name(), ftype, ctype)}

        x0, y0, rw, rh = (0, 0, w, h)
        if region:
            x0, y0, rw, rh = [int(v) for v in region]
            if x0 < 0 or y0 < 0 or rw <= 0 or rh <= 0 or x0 + rw > w or y0 + rh > h:
                raise ValueError("region %s outside texture %dx%d" % (region, w, h))
        data = controller.GetTextureData(tex, sub)
        if len(data) < w * h * bpp:
            return {"cpu_stats": "unexpected data size %d for %dx%d x %d bytes" % (
                len(data), w, h, bpp)}
        stride = max(1, int(math.ceil(math.sqrt(rw * rh / float(max_samples)))))
        sums = [0.0] * (3 if decode is None else nchan)
        nan = inf = count = 0
        unpack = None if decode is None else struct.Struct("<%d%s" % (nchan, decode[0])).unpack_from
        with Progress("get_texture_stats", rh) as prog:
            for y in range(y0, y0 + rh, stride):
                prog.step(y - y0)
                row = y * w * bpp
                for x in range(x0, x0 + rw, stride):
                    off = row + x * bpp
                    if decode is None:
                        vals = _decode_r11g11b10(struct.unpack_from("<I", data, off)[0])
                    else:
                        vals = unpack(data, off)
                        if decode[1]:
                            vals = [v / decode[1] for v in vals]
                    count += 1
                    for i, v in enumerate(vals):
                        if v != v:
                            nan += 1
                        elif v in (float("inf"), float("-inf")):
                            inf += 1
                        else:
                            sums[i] += v
        return {
            "region": [x0, y0, rw, rh],
            "sample_stride": stride,
            "sampled_pixels": count,
            "mean": [round(s / count, 6) for s in sums] if count else None,
            "nan_components": nan,
            "inf_components": inf,
        }
