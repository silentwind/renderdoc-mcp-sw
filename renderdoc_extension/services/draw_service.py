"""
Draw-level base queries.

Each public method answers one question about one event:
  get_vertex_inputs   - vertex layout, vertex/index buffers, topology
  get_bound_resources - what each shader stage reads/writes, and the output targets
  describe_draw       - a compact summary built from the same helpers in one replay
  label_draws         - a readable label per draw from the textures it samples
                        (uses the usage table, not per-draw replay)

The _collect_* helpers take a controller already set to the event, so
describe_draw composes them without replaying again and without duplicating
logic.
"""

import os

import renderdoc as rd

from ..utils import Helpers, Progress, Cancelled
from .state_service import collect_render_state


def _enum(v):
    return str(v).split(".")[-1]


def _fmt(fmt):
    try:
        return {
            "format": fmt.Name(),
            "components": fmt.compCount,
            "component_bytes": fmt.compByteWidth,
            "component_type": _enum(fmt.compType),
        }
    except Exception as e:
        return {"error": str(e)}


class DrawService:
    """Base per-draw queries"""

    def __init__(self, ctx, invoke_fn):
        self.ctx = ctx
        self._invoke = invoke_fn
        self._label_cache = {}

    def _require_capture(self):
        if not self.ctx.IsCaptureLoaded():
            raise ValueError("No capture loaded")

    def _check_event(self, controller, event_id):
        """Validate event_id against the capture; return its action (None if the
        event is an API call that isn't an action)."""
        eid = int(event_id)
        roots = controller.GetRootActions()
        if not roots:
            raise ValueError("The capture has no actions")
        last, top = roots[-1], 0
        while True:
            top = max(top, last.eventId)
            if not last.children:
                break
            last = last.children[-1]
        if eid < 0 or eid > top:
            raise ValueError("event_id %d is outside this capture (events 0..%d)" % (eid, top))
        return self.ctx.GetAction(eid)

    @staticmethod
    def _kind(action):
        if action is None:
            return "api_call"
        if action.flags & rd.ActionFlags.Dispatch:
            return "dispatch"
        if action.flags & rd.ActionFlags.Drawcall:
            return "draw"
        return "other"

    def _run(self, event_id, collect):
        """Replay to event_id and return collect(controller, pipe, action)."""
        self._require_capture()
        out = {}

        def callback(controller):
            action = self._check_event(controller, event_id)
            controller.SetFrameEvent(int(event_id), True)
            res = collect(controller, controller.GetPipelineState(), action)
            kind = self._kind(action)
            res["event_kind"] = kind
            if kind not in ("draw", "dispatch"):
                res["note"] = ("Event %s is not a draw or dispatch; this is the pipeline state "
                               "bound at that point." % event_id)
            out["result"] = res

        self._invoke(callback)
        return out["result"]

    # ------------------------------------------------------------ resources map
    def _resource_describer(self, controller):
        textures = {str(t.resourceId): t for t in controller.GetTextures()}
        buffers = {str(b.resourceId): b for b in controller.GetBuffers()}

        def describe(rid):
            key = str(rid)
            info = {"resource_id": key}
            try:
                info["name"] = self.ctx.GetResourceName(rid)
            except Exception:
                pass
            t = textures.get(key)
            if t is not None:
                info.update({"kind": "texture", "format": t.format.Name(),
                             "size": [t.width, t.height, t.depth],
                             "mips": t.mips, "array": t.arraysize,
                             "msaa": t.msSamp, "type": _enum(t.type)})
                return info
            b = buffers.get(key)
            if b is not None:
                info.update({"kind": "buffer", "bytes": b.length})
            return info

        return describe

    # ------------------------------------------------------------ vertex inputs
    def _collect_vertex_inputs(self, controller, pipe):
        describe = self._resource_describer(controller)
        result = {}
        try:
            result["topology"] = _enum(pipe.GetPrimitiveTopology())
        except Exception as e:
            result["topology_error"] = str(e)
        try:
            attrs = []
            for a in pipe.GetVertexInputs():
                if hasattr(a, "used") and not a.used:
                    continue
                item = {"name": a.name, "buffer": a.vertexBuffer,
                        "byte_offset": a.byteOffset, "per_instance": bool(a.perInstance)}
                item.update(_fmt(a.format))
                if getattr(a, "genericEnabled", False):
                    item["generic_value"] = True
                attrs.append(item)
            result["attributes"] = attrs
        except Exception as e:
            result["attributes_error"] = str(e)
        try:
            vbs = []
            for i, vb in enumerate(pipe.GetVBuffers()):
                if vb.resourceId == rd.ResourceId.Null():
                    continue
                item = {"slot": i, "stride": vb.byteStride, "byte_offset": vb.byteOffset}
                item.update(describe(vb.resourceId))
                vbs.append(item)
            result["vertex_buffers"] = vbs
        except Exception as e:
            result["vertex_buffers_error"] = str(e)
        try:
            ib = pipe.GetIBuffer()
            if ib.resourceId != rd.ResourceId.Null():
                result["index_buffer"] = {
                    "index_bytes": ib.byteStride,
                    "index_format": {1: "uint8", 2: "uint16", 4: "uint32"}.get(ib.byteStride, "?"),
                    "byte_offset": ib.byteOffset,
                    "resource_id": str(ib.resourceId),
                }
            else:
                result["index_buffer"] = None
        except Exception as e:
            result["index_buffer_error"] = str(e)
        return result

    def get_vertex_inputs(self, event_id):
        res = self._run(event_id, lambda c, p, a: self._collect_vertex_inputs(c, p))
        res["event_id"] = int(event_id)
        return res

    # ---------------------------------------------------------- bound resources
    def _collect_bindings(self, controller, pipe, stages=None, action=None):
        describe = self._resource_describer(controller)
        out = {"stages": {}}
        kind = self._kind(action)
        for stage in Helpers.get_all_shader_stages():
            sname = _enum(stage).lower()
            if stages and sname not in stages:
                continue
            # Vulkan/D3D12 keep the compute and graphics pipelines bound side by
            # side; only report the one this action uses.
            if kind == "draw" and sname == "compute":
                continue
            if kind == "dispatch" and sname != "compute":
                continue
            try:
                shader = pipe.GetShader(stage)
                if shader == rd.ResourceId.Null():
                    continue
                refl = pipe.GetShaderReflection(stage)
                entry = {"shader": str(shader), "entry_point": pipe.GetShaderEntryPoint(stage)}
                ro_names = {r.fixedBindNumber: r.name for r in refl.readOnlyResources} if refl else {}
                rw_names = {r.fixedBindNumber: r.name for r in refl.readWriteResources} if refl else {}

                reads = []
                for d in pipe.GetReadOnlyResources(stage, False):
                    if d.descriptor.resource == rd.ResourceId.Null():
                        continue
                    item = {"slot": d.access.index, "var": ro_names.get(d.access.index, "")}
                    item.update(describe(d.descriptor.resource))
                    reads.append(item)
                entry["reads"] = reads

                writes = []
                for d in pipe.GetReadWriteResources(stage, False):
                    if d.descriptor.resource == rd.ResourceId.Null():
                        continue
                    item = {"slot": d.access.index, "var": rw_names.get(d.access.index, "")}
                    item.update(describe(d.descriptor.resource))
                    writes.append(item)
                if writes:
                    entry["writes"] = writes

                if refl:
                    entry["constant_blocks"] = [
                        {"slot": i, "name": cb.name, "bytes": cb.byteSize}
                        for i, cb in enumerate(refl.constantBlocks)
                    ]
                out["stages"][sname] = entry
            except Exception as e:
                out["stages"][sname] = {"error": str(e)}

        try:
            targets = []
            for i, t in enumerate(pipe.GetOutputTargets()):
                rid = t.resource
                if rid == rd.ResourceId.Null():
                    continue
                item = {"index": i}
                item.update(describe(rid))
                targets.append(item)
            out["color_targets"] = targets
        except Exception as e:
            out["color_targets_error"] = str(e)
        try:
            depth = pipe.GetDepthTarget()
            rid = depth.resource
            out["depth_target"] = describe(rid) if rid != rd.ResourceId.Null() else None
        except Exception as e:
            out["depth_target_error"] = str(e)
        return out

    def get_bound_resources(self, event_id, stages=None):
        wanted = [s.lower() for s in stages] if stages else None
        res = self._run(event_id, lambda c, p, a: self._collect_bindings(c, p, wanted, a))
        res["event_id"] = int(event_id)
        return res

    # ------------------------------------------------------------ describe_draw
    def _action_info(self, controller, event_id, action):
        if action is None:
            return {"event_id": int(event_id), "kind": "api_call",
                    "note": "Not an action (draw/dispatch/clear/...): an API call event."}
        sf = controller.GetStructuredFile()
        path = []
        parent = action.parent
        while parent is not None:
            path.append(parent.GetName(sf))
            parent = parent.parent
        info = {
            "event_id": action.eventId,
            "name": action.GetName(sf),
            "flags": [f for f in ("Drawcall", "Dispatch", "Indexed", "Instanced", "Clear",
                                  "Copy", "Resolve", "PassBoundary")
                      if action.flags & getattr(rd.ActionFlags, f, 0)],
            "marker_path": list(reversed(path)),
            "num_indices": action.numIndices,
            "num_instances": action.numInstances,
        }
        if action.flags & rd.ActionFlags.Dispatch:
            info["dispatch"] = list(action.dispatchDimension)
        return info

    @staticmethod
    def _compact_state(state):
        """One line per state block, from collect_render_state()."""
        lines = {}
        ds = state.get("depth_stencil") or {}
        depth = state.get("depth") or ds
        try:
            on = depth.get("depthEnable", depth.get("depthTestEnable"))
            func = depth.get("depthFunction")
            write = depth.get("depthWrites", depth.get("depthWriteEnable"))
            lines["depth"] = "test %s (%s), write %s" % ("on" if on else "off", func,
                                                         "on" if write else "off")
        except Exception:
            pass
        st = state.get("stencil") or ds
        try:
            if st.get("stencilEnable", st.get("stencilTestEnable")):
                f = st.get("frontFace", {})
                lines["stencil"] = "on: func %s ref %s mask %s/%s pass %s fail %s zfail %s" % (
                    f.get("function"), f.get("reference"), f.get("compareMask"),
                    f.get("writeMask"), f.get("passOperation"), f.get("failOperation"),
                    f.get("depthFailOperation"))
            else:
                lines["stencil"] = "off"
        except Exception:
            pass
        r = state.get("rasterizer") or {}
        if r:
            lines["raster"] = "cull %s, front %s, fill %s%s" % (
                r.get("cullMode"), "CCW" if r.get("frontCCW") else "CW", r.get("fillMode"),
                ", depth bias %s/%s" % (r.get("depthBias"), r.get("slopeScaledDepthBias"))
                if r.get("depthBias") or r.get("slopeScaledDepthBias") else "")
        blends = []
        for b in (state.get("blend") or {}).get("targets", []):
            if not b.get("enabled"):
                blends.append("RT%s off, mask %s" % (b.get("index"), b.get("writeMask")))
                continue
            c, a = b.get("colorBlend", {}), b.get("alphaBlend", {})
            blends.append("RT%s %s*src %s %s*dst | a: %s*src %s %s*dst, mask %s" % (
                b.get("index"), c.get("source"), c.get("operation"), c.get("destination"),
                a.get("source"), a.get("operation"), a.get("destination"), b.get("writeMask")))
        if blends:
            lines["blend"] = blends
        return lines

    def describe_draw(self, event_id):
        """Compact summary of one draw (one replay)."""
        self._require_capture()
        out = {"errors": {}}

        def callback(controller):
            action = self._check_event(controller, event_id)
            controller.SetFrameEvent(int(event_id), True)
            pipe = controller.GetPipelineState()
            kind = self._kind(action)
            out["event_kind"] = kind
            parts = [("action", lambda: self._action_info(controller, event_id, action))]
            if kind != "dispatch":
                parts.append(("vertex_inputs", lambda: self._collect_vertex_inputs(controller, pipe)))
            parts.append(("bindings", lambda: self._collect_bindings(controller, pipe, None, action)))
            if kind != "dispatch":
                parts.append(("state", lambda: self._compact_state(collect_render_state(controller))))
            if kind not in ("draw", "dispatch"):
                out["note"] = ("Event %s is not a draw or dispatch; state is what is bound at "
                               "that point." % event_id)
            for key, fn in parts:
                try:
                    out[key] = fn()
                except Exception as e:
                    out["errors"][key] = "%s: %s" % (type(e).__name__, e)

        self._invoke(callback)
        if not out["errors"]:
            del out["errors"]
        else:
            out["partial"] = True
        return out

    # -------------------------------------------------------------- label draws
    @staticmethod
    def _is_asset_name(name):
        low = name.lower()
        return ("\\" in name or "/" in name) and any(
            ext in low for ext in (".tga", ".png", ".dds", ".jpg", ".ktx", ".astc", ".bc7", ".tif"))

    def _usage_labels(self, controller):
        """event -> [asset texture basenames sampled there], cached per capture."""
        key = self.ctx.GetCaptureFilename()
        if key in self._label_cache:
            return self._label_cache[key], True
        textures = []
        for t in controller.GetTextures():
            try:
                nm = self.ctx.GetResourceName(t.resourceId)
            except Exception:
                continue
            if nm and self._is_asset_name(nm):
                textures.append((t.resourceId, nm))
        labels = {}
        with Progress("label_draws", len(textures)) as p:
            for i, (rid, nm) in enumerate(textures):
                p.step(i, nm)
                base = os.path.basename(nm.replace("\\", "/")).split("(")[0].strip()
                for u in controller.GetUsage(rid):
                    if "Resource" in _enum(u.usage):
                        lst = labels.setdefault(u.eventId, [])
                        if base not in lst:
                            lst.append(base)
        self._label_cache[key] = labels
        return labels, False

    def label_draws(self, event_id_min=None, event_id_max=None, limit=500):
        """Draws in a range with the asset textures they sample."""
        self._require_capture()
        out = {}

        def callback(controller):
            try:
                labels, cached = self._usage_labels(controller)
            except Cancelled as c:
                out["result"] = {"cancelled": True, "scanned_textures": c.done,
                                 "total_textures": c.total,
                                 "note": "Cancelled while building the label table; nothing cached."}
                return
            sf = controller.GetStructuredFile()
            rows = []

            def walk(actions):
                for a in actions:
                    if a.children:
                        walk(a.children)
                    if not (a.flags & (rd.ActionFlags.Drawcall | rd.ActionFlags.Dispatch)):
                        continue
                    if event_id_min is not None and a.eventId < int(event_id_min):
                        continue
                    if event_id_max is not None and a.eventId > int(event_id_max):
                        continue
                    tex = labels.get(a.eventId, [])
                    row = {"event_id": a.eventId, "name": a.GetName(sf),
                           "label": tex[0] if tex else None, "textures": tex[:4]}
                    if a.parent is not None:
                        row["marker"] = a.parent.GetName(sf)
                    rows.append(row)

            walk(controller.GetRootActions())
            rows.sort(key=lambda r: r["event_id"])
            out["result"] = {"draws": rows[: int(limit)], "count": len(rows),
                             "truncated": len(rows) > int(limit),
                             "label_table_cached": cached}

        self._invoke(callback)
        return out["result"]
