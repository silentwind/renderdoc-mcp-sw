"""
Analysis service: per-vertex shader outputs and pixel history.

Both replay to a single event, so they stay cheap on a device replay.
"""

import csv
import json
import os
import struct

import renderdoc as rd

from ..utils import Parsers


def _comp_fmt(comp_type):
    kind = str(comp_type).split(".")[-1].lower()
    if kind in ("sint", "sscaled", "snorm", "sshort", "sbyte"):
        return "i"
    if kind in ("uint", "uscaled", "unorm", "ushort", "ubyte", "bool"):
        return "I"
    return "f"


def _minmax(read, total, off, n, f):
    lo = [float("inf")] * n
    hi = [float("-inf")] * n
    for v in range(total):
        vals = read(v, off, n, f)
        for k in range(n):
            if vals[k] < lo[k]:
                lo[k] = vals[k]
            if vals[k] > hi[k]:
                hi[k] = vals[k]
    return {"min": [round(x, 5) for x in lo], "max": [round(x, 5) for x in hi]}


def _name_of(a):
    return a.varName or a.semanticIdxName or ("o%d" % a.regIndex)


def _kind_of(a):
    # 1.44: SigParameter.varType (VarType); older: compType (CompType)
    return getattr(a, "varType", None) or getattr(a, "compType", None)


def _col_headers(cols):
    heads = []
    for name, _off, n, _f in cols:
        if n == 1:
            heads.append(name)
        else:
            heads.extend("%s.%s" % (name, "xyzw"[k] if k < 4 else str(k)) for k in range(n))
    return heads


def _flat(groups):
    out = []
    for g in groups:
        out.extend(g)
    return out


def _write_csv(path, header, rows):
    path = os.path.abspath(path)
    folder = os.path.dirname(path)
    if folder and not os.path.isdir(folder):
        os.makedirs(folder)
    with open(path, "w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(header)
        for r in rows:
            w.writerow(r)
    return path


def _half(h):
    s = (h >> 15) & 1
    e = (h >> 10) & 0x1F
    m = h & 0x3FF
    if e == 0:
        v = (m / 1024.0) * 2 ** -14
    elif e == 31:
        v = float("inf") if m == 0 else float("nan")
    else:
        v = (1 + m / 1024.0) * 2 ** (e - 15)
    return -v if s else v


def _decoder(fmt):
    """Reader for a plain vertex format: (buf, pos) -> [values]; None if unsupported."""
    try:
        if str(fmt.type).split(".")[-1] != "Regular":
            return None
    except Exception:
        pass
    n, width = fmt.compCount, fmt.compByteWidth
    kind = str(fmt.compType).split(".")[-1]
    if kind == "Float" and width == 4:
        return lambda b, p: list(struct.unpack_from("<%df" % n, b, p))
    if kind == "Float" and width == 2:
        return lambda b, p: [_half(h) for h in struct.unpack_from("<%dH" % n, b, p)]
    code = {1: "b", 2: "h", 4: "i"}.get(width)
    if code is None:
        return None
    signed = kind in ("SInt", "SNorm", "SScaled")
    code = code if signed else code.upper()
    scale = None
    if kind == "UNorm":
        scale = float((1 << (8 * width)) - 1)
    elif kind == "SNorm":
        scale = float((1 << (8 * width - 1)) - 1)
    if scale:
        return lambda b, p: [max(-1.0, v / scale)
                             for v in struct.unpack_from("<%d%s" % (n, code), b, p)]
    return lambda b, p: list(struct.unpack_from("<%d%s" % (n, code), b, p))


class AnalysisService:
    """Post-VS data and pixel history"""

    def __init__(self, ctx, invoke_fn):
        self.ctx = ctx
        self._invoke = invoke_fn

    def _require_capture(self):
        if not self.ctx.IsCaptureLoaded():
            raise ValueError("No capture loaded")

    # ------------------------------------------------------------------ post VS
    @staticmethod
    def _output_layout(reflection, stride):
        """Byte offsets of each VS output inside one post-VS vertex.

        RenderDoc stores position first. Packing differs per API, so try packed,
        then 16-byte slots, and pick the one whose total matches the stride.
        """
        attrs = list(reflection.outputSignature)
        pos = [a for a in attrs if str(a.systemValue).endswith("Position")]
        rest = [a for a in attrs if a not in pos]
        ordered = pos + rest

        def build(mode):
            layout, acc = [], 0
            for a in ordered:
                size = 4 * a.compCount
                if mode == "slot16":
                    acc = (acc + 15) // 16 * 16
                elif mode == "std" and (acc % 16) + size > 16:
                    acc = (acc + 15) // 16 * 16
                layout.append((a, acc))
                acc += size
            if mode == "slot16":
                acc = (acc + 15) // 16 * 16
            return layout, acc

        for mode in ("packed", "slot16", "std"):
            layout, total = build(mode)
            if total == stride:
                return layout, mode
        layout, total = build("packed")
        return layout, "packed(unverified, stride=%d sum=%d)" % (stride, total)

    def get_post_vs_data(self, event_id, first=0, count=8, attributes=None,
                         summary=True, max_vertices=200000, out_path=None):
        """VS outputs per vertex at a draw, plus min/max per attribute over all vertices.

        out_path: also write every vertex (selected outputs) to this CSV file; the
        response still lists only the first `count` rows.
        """
        self._require_capture()
        out = {}
        wanted = [a.lower() for a in attributes] if attributes else None

        def callback(controller):
            controller.SetFrameEvent(int(event_id), True)
            pipe = controller.GetPipelineState()
            refl = pipe.GetShaderReflection(rd.ShaderStage.Vertex)
            if refl is None:
                out["error"] = "No vertex shader at event %s" % event_id
                return
            mesh = controller.GetPostVSData(0, 0, rd.MeshDataStage.VSOut)
            stride = mesh.vertexByteStride
            if mesh.vertexResourceId == rd.ResourceId.Null() or stride == 0:
                out["error"] = "No post-VS data for event %s (not a draw, or the replay can't fetch it)" % event_id
                return
            layout, mode = self._output_layout(refl, stride)
            raw = controller.GetBufferData(mesh.vertexResourceId, mesh.vertexByteOffset, 0)
            total = min(len(raw) // stride, int(max_vertices))

            cols = [(_name_of(a), off, a.compCount, _comp_fmt(_kind_of(a)))
                    for a, off in layout]
            if wanted:
                cols = [c for c in cols if any(w in c[0].lower() for w in wanted)]

            def read(v, off, n, f):
                base = v * stride + off
                return list(struct.unpack_from("<%d%s" % (n, f), raw, base))

            verts = []
            for v in range(int(first), min(int(first) + int(count), total)):
                row = {"vertex": v}
                for name, off, n, f in cols:
                    vals = read(v, off, n, f)
                    row[name] = [round(x, 5) if isinstance(x, float) else x for x in vals]
                verts.append(row)

            info = {
                "event_id": int(event_id),
                "vertex_stride": stride,
                "layout_mode": mode,
                "num_vertices_in_buffer": total,
                "num_indices": mesh.numIndices,
                "attributes": [{"name": c[0], "offset": c[1], "components": c[2]} for c in cols],
                "vertices": verts,
            }
            if summary and total:
                from ..utils import Progress, Cancelled
                stats = {}
                try:
                    with Progress("get_post_vs_data", len(cols)) as prog:
                        for ci, (name, off, n, f) in enumerate(cols):
                            prog.step(ci, name)
                            stats[name] = _minmax(read, total, off, n, f)
                except Cancelled:
                    info["summary_cancelled"] = True
                info["summary"] = stats
            if out_path:
                info["csv"] = _write_csv(
                    out_path,
                    ["vertex"] + _col_headers(cols),
                    ([v] + _flat(read(v, off, n, f) for _, off, n, f in cols)
                     for v in range(total)),
                )
                info["csv_rows"] = total
            out["result"] = info

        self._invoke(callback)
        if out.get("error"):
            raise ValueError(out["error"])
        return out["result"]

    # ------------------------------------------------------------- mesh export
    def _post_vs(self, controller, refl):
        """Post-VS buffer, its layout and its own index list (RenderDoc remaps)."""
        mesh = controller.GetPostVSData(0, 0, rd.MeshDataStage.VSOut)
        stride = mesh.vertexByteStride
        if mesh.vertexResourceId == rd.ResourceId.Null() or stride == 0:
            return None
        layout, mode = self._output_layout(refl, stride)
        raw = controller.GetBufferData(mesh.vertexResourceId, mesh.vertexByteOffset, 0)
        total = len(raw) // stride
        if mesh.indexResourceId != rd.ResourceId.Null() and mesh.indexByteStride:
            ib = controller.GetBufferData(mesh.indexResourceId, mesh.indexByteOffset,
                                          mesh.numIndices * mesh.indexByteStride)
            fmt = {1: "B", 2: "H", 4: "I"}[mesh.indexByteStride]
            n = min(mesh.numIndices, len(ib) // mesh.indexByteStride)
            indices = list(struct.unpack_from("<%d%s" % (n, fmt), ib, 0))
            base = getattr(mesh, "baseVertex", 0) or 0
            if base:
                indices = [i + base for i in indices]
        else:
            indices = list(range(min(mesh.numIndices, total)))
        return {"mesh": mesh, "stride": stride, "layout": layout, "mode": mode,
                "raw": raw, "total": total, "indices": indices,
                "topology": str(getattr(mesh, "topology", ""))}

    def export_mesh(self, event_id, out_dir, include_inputs=True):
        """Write a draw's geometry to files: post-VS outputs with their index list,
        and the decoded vertex inputs with the draw's own indices."""
        self._require_capture()
        out = {}
        out_dir = os.path.abspath(out_dir)
        if not os.path.isdir(out_dir):
            os.makedirs(out_dir)

        def callback(controller):
            controller.SetFrameEvent(int(event_id), True)
            pipe = controller.GetPipelineState()
            refl = pipe.GetShaderReflection(rd.ShaderStage.Vertex)
            files = {}
            meta = {"event_id": int(event_id)}
            pv = self._post_vs(controller, refl) if refl is not None else None
            if pv is not None:
                cols = [(_name_of(a), off, a.compCount, _comp_fmt(_kind_of(a)))
                        for a, off in pv["layout"]]
                raw, stride = pv["raw"], pv["stride"]

                def read(v, off, n, f):
                    return list(struct.unpack_from("<%d%s" % (n, f), raw, v * stride + off))

                files["vs_out"] = _write_csv(
                    os.path.join(out_dir, "vs_out.csv"),
                    ["vertex"] + _col_headers(cols),
                    ([v] + _flat(read(v, off, n, f) for _, off, n, f in cols)
                     for v in range(pv["total"])))
                files["vs_out_indices"] = _write_csv(
                    os.path.join(out_dir, "vs_out_indices.csv"), ["index"],
                    ([i] for i in pv["indices"]))
                meta["vs_out"] = {"vertices": pv["total"], "indices": len(pv["indices"]),
                                  "stride": stride, "layout_mode": pv["mode"],
                                  "topology": pv["topology"],
                                  "columns": [c[0] for c in cols]}
            else:
                meta["vs_out"] = "unavailable (no VS, or the replay can't fetch post-VS data)"

            if include_inputs:
                try:
                    meta["vs_in"] = self._export_inputs(controller, pipe, event_id,
                                                        out_dir, files)
                except Exception as e:
                    meta["vs_in"] = "failed: %s" % e

            meta_path = os.path.join(out_dir, "meta.json")
            files["meta"] = meta_path
            meta["files"] = files
            with open(meta_path, "w", encoding="utf-8") as fh:
                json.dump(meta, fh, indent=1)
            out["result"] = meta

        self._invoke(callback)
        return out["result"]

    def _draw_indices(self, controller, pipe, event_id):
        """The draw's own vertex indices (as the app submitted them, base vertex added)."""
        action = self.ctx.GetAction(int(event_id))
        if action is None:
            return None
        count = int(action.numIndices)
        if action.flags & rd.ActionFlags.Indexed:
            ib = pipe.GetIBuffer()
            width = ib.byteStride or 2
            data = controller.GetBufferData(ib.resourceId,
                                            ib.byteOffset + action.indexOffset * width,
                                            count * width)
            fmt = {1: "B", 2: "H", 4: "I"}[width]
            n = min(count, len(data) // width)
            return [i + action.baseVertex
                    for i in struct.unpack_from("<%d%s" % (n, fmt), data, 0)]
        return list(range(action.vertexOffset, action.vertexOffset + count))

    def _export_inputs(self, controller, pipe, event_id, out_dir, files):
        idx = self._draw_indices(controller, pipe, event_id)
        if idx is None:
            return "no action at this event"
        vbs = list(pipe.GetVBuffers())
        attrs = [a for a in pipe.GetVertexInputs() if getattr(a, "used", True)]
        files["vs_in_indices"] = _write_csv(os.path.join(out_dir, "vs_in_indices.csv"),
                                            ["index"], ([i] for i in idx))
        if not idx:
            return {"indices": 0}
        lo, hi = min(idx), max(idx)
        cache = {}
        cols, skipped = [], []
        for a in attrs:
            if getattr(a, "perInstance", False) or getattr(a, "genericEnabled", False):
                skipped.append(a.name)
                continue
            dec = _decoder(a.format)
            if dec is None:
                skipped.append("%s (%s)" % (a.name, a.format.Name()))
                continue
            slot = a.vertexBuffer
            if slot >= len(vbs) or vbs[slot].resourceId == rd.ResourceId.Null():
                skipped.append(a.name)
                continue
            vb = vbs[slot]
            if slot not in cache:
                cache[slot] = controller.GetBufferData(
                    vb.resourceId, vb.byteOffset + lo * vb.byteStride,
                    (hi - lo + 1) * vb.byteStride)
            cols.append((a.name, slot, vb.byteStride, a.byteOffset,
                         a.format.compCount, dec))

        def row(v):
            vals = [v]
            for _name, slot, st, off, n, dec in cols:
                buf = cache[slot]
                pos = (v - lo) * st + off
                if 0 <= pos and pos + 1 <= len(buf):
                    try:
                        vals.extend(dec(buf, pos))
                        continue
                    except struct.error:
                        pass
                vals.extend([""] * n)
            return vals

        headers = ["vertex"] + _col_headers([(c[0], 0, c[4], "f") for c in cols])
        files["vs_in"] = _write_csv(os.path.join(out_dir, "vs_in.csv"), headers,
                                    (row(v) for v in range(lo, hi + 1)))
        return {"vertices": hi - lo + 1, "first_vertex": lo, "indices": len(idx),
                "columns": [c[0] for c in cols], "skipped": skipped}

    def pick_triangle(self, event_id, x, y, attributes=None, limit=8):
        """Triangles of a draw that cover a pixel, computed from post-VS positions."""
        self._require_capture()
        out = {}

        def callback(controller):
            controller.SetFrameEvent(int(event_id), True)
            pipe = controller.GetPipelineState()
            refl = pipe.GetShaderReflection(rd.ShaderStage.Vertex)
            pv = self._post_vs(controller, refl) if refl is not None else None
            if pv is None:
                out["error"] = "No post-VS data at event %s" % event_id
                return
            vp = pipe.GetViewport(0)
            api = str(controller.GetAPIProperties().pipelineType)
            gl = "OpenGL" in api or "GLES" in api
            tex_h = None
            if gl:
                try:
                    rt = pipe.GetOutputTargets()[0].resource
                    if rt == rd.ResourceId.Null():
                        rt = pipe.GetDepthTarget().resource
                    t = next((t for t in controller.GetTextures() if t.resourceId == rt), None)
                    tex_h = t.height if t else None
                except Exception:
                    tex_h = None
                if tex_h is None:
                    tex_h = vp.y + vp.height
            raw, stride = pv["raw"], pv["stride"]
            pos_off = pv["layout"][0][1]
            cols = [(_name_of(a), off, a.compCount, _comp_fmt(_kind_of(a)))
                    for a, off in pv["layout"]]
            if attributes:
                want = [w.lower() for w in attributes]
                cols = [c for c in cols if any(w in c[0].lower() for w in want)]
            else:
                cols = []

            def screen(v):
                cx, cy, cz, cw = struct.unpack_from("<4f", raw, v * stride + pos_off)
                if cw == 0:
                    return None
                nx, ny, nz = cx / cw, cy / cw, cz / cw
                sx = vp.x + (nx * 0.5 + 0.5) * vp.width
                if gl:
                    sy = tex_h - (vp.y + (ny * 0.5 + 0.5) * vp.height)
                elif "Vulkan" in api:
                    sy = vp.y + (ny * 0.5 + 0.5) * vp.height
                else:
                    sy = vp.y + (0.5 - ny * 0.5) * vp.height
                return (sx, sy, nz, cw)

            idx = pv["indices"]
            try:
                app_idx = self._draw_indices(controller, pipe, event_id)
            except Exception:
                app_idx = None
            if app_idx is not None and len(app_idx) != len(idx):
                app_idx = None
            px, py = float(x) + 0.5, float(y) + 0.5
            hits, cache = [], {}
            for t in range(len(idx) // 3):
                tri = idx[3 * t: 3 * t + 3]
                pts = []
                for v in tri:
                    if v not in cache:
                        cache[v] = screen(v) if v < pv["total"] else None
                    pts.append(cache[v])
                if any(p is None or p[3] <= 0 for p in pts):
                    continue
                (x0, y0, z0, w0), (x1, y1, z1, w1), (x2, y2, z2, w2) = pts
                area = (x1 - x0) * (y2 - y0) - (x2 - x0) * (y1 - y0)
                if area == 0:
                    continue
                l0 = ((x1 - px) * (y2 - py) - (x2 - px) * (y1 - py)) / area
                l1 = ((x2 - px) * (y0 - py) - (x0 - px) * (y2 - py)) / area
                l2 = 1.0 - l0 - l1
                if min(l0, l1, l2) < 0:
                    continue
                inv = l0 / w0 + l1 / w1 + l2 / w2
                p0, p1, p2 = (l0 / w0) / inv, (l1 / w1) / inv, (l2 / w2) / inv
                hit = {
                    "triangle": t,
                    "vertices": app_idx[3 * t: 3 * t + 3] if app_idx else tri,
                    "post_vs_vertices": tri,
                    "screen_area": round(abs(area) / 2.0, 3),
                    "winding_on_screen": "clockwise" if area > 0 else "counter_clockwise",
                    "barycentric": [round(p0, 5), round(p1, 5), round(p2, 5)],
                    "depth_ndc": round(l0 * z0 + l1 * z1 + l2 * z2, 6),
                    "w": round(1.0 / inv, 5),
                }
                if cols:
                    vals = {}
                    for name, off, n, f in cols:
                        rows = [struct.unpack_from("<%d%s" % (n, f), raw, v * stride + off)
                                for v in tri]
                        vals[name] = [round(p0 * rows[0][k] + p1 * rows[1][k] +
                                            p2 * rows[2][k], 5) for k in range(n)]
                    hit["interpolated"] = vals
                hits.append(hit)
            hits.sort(key=lambda h: h["w"])
            out["result"] = {
                "event_id": int(event_id), "x": int(x), "y": int(y), "api": api,
                "viewport": [vp.x, vp.y, vp.width, vp.height],
                "count": len(hits), "triangles": hits[: int(limit)],
                "note": ("Nearest first (smallest w). Screen y is top-down, as in "
                         "pick_pixel. vertices are the app's vertex indices (vertex "
                         "buffer rows); post_vs_vertices are RenderDoc's post-VS rows. "
                         "Compare winding_on_screen with the front-face setting from "
                         "get_render_state to tell front from back."),
            }

        self._invoke(callback)
        if out.get("error"):
            raise ValueError(out["error"])
        return out["result"]

    # ------------------------------------------------------------- pixel history
    def pixel_history(self, event_id, x, y, resource_id=None, render_target=0,
                      mip=0, slice=0, sample=0, event_id_min=None, event_id_max=None,
                      limit=64, include_culled=False):
        """Draws that touched a texel up to `event_id`, with test results and values."""
        self._require_capture()
        out = {}

        def callback(controller):
            controller.SetFrameEvent(int(event_id), True)
            pipe = controller.GetPipelineState()
            if resource_id:
                tex = Parsers.parse_resource_id(resource_id)
            else:
                targets = pipe.GetOutputTargets()
                tex = rd.ResourceId.Null()
                if int(render_target) < len(targets):
                    t = targets[int(render_target)]
                    tex = getattr(t, "resource", None) or getattr(t, "resourceId", rd.ResourceId.Null())
                if tex == rd.ResourceId.Null():
                    out["error"] = "No render target %s at event %s" % (render_target, event_id)
                    return
            sub = rd.Subresource(int(mip), int(slice), int(sample))
            history = controller.PixelHistory(tex, int(x), int(y), sub, rd.CompType.Typeless)

            def col(mv):
                try:
                    return [round(c, 5) for c in mv.col.floatValue]
                except Exception:
                    return None

            flags = ("backfaceCulled", "depthClipped", "viewClipped", "scissorClipped",
                     "shaderDiscarded", "depthTestFailed", "stencilTestFailed",
                     "predicationSkipped", "sampleMasked", "unboundPS", "directShaderWrite")
            mods = []
            dropped = [0]
            for m in history:
                if event_id_min is not None and m.eventId < int(event_id_min):
                    continue
                if event_id_max is not None and m.eventId > int(event_id_max):
                    continue
                entry = {
                    "event_id": m.eventId,
                    "primitive": getattr(m, "primitiveID", None),
                    "passed": bool(m.Passed()) if hasattr(m, "Passed") else None,
                    "pre": col(m.preMod),
                    "shader_out": col(m.shaderOut),
                    "post": col(m.postMod),
                    "post_depth": round(m.postMod.depth, 6) if hasattr(m.postMod, "depth") else None,
                }
                failed = [f for f in flags if getattr(m, f, False)]
                if failed:
                    entry["flags"] = failed
                    culled = set(failed) & {"backfaceCulled", "viewClipped", "scissorClipped"}
                    if culled and not include_culled:
                        dropped[0] += 1
                        continue
                mods.append(entry)
            out["result"] = {
                "texture": str(tex), "x": int(x), "y": int(y),
                "count": len(mods), "truncated": len(mods) > int(limit),
                "culled_dropped": dropped[0],
                "modifications": mods[: int(limit)],
            }

        self._invoke(callback)
        if out.get("error"):
            raise ValueError(out["error"])
        return out["result"]
