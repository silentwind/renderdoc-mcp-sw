"""
Render state, resource usage and shader debugging.
"""

import enum

import renderdoc as rd

from ..utils import Parsers, Serializers, Progress, Cancelled


def _plain(value, depth=0, max_depth=4):
    """Generic serializer for RenderDoc state structs (public, non-callable fields)."""
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, enum.Enum):
        return str(value).split(".")[-1]
    if isinstance(value, (int, float)):
        return round(value, 6) if isinstance(value, float) else value
    if depth >= max_depth:
        return str(value)
    if isinstance(value, rd.ResourceId):
        return str(value)
    if isinstance(value, (list, tuple)):
        return [_plain(v, depth + 1, max_depth) for v in value]
    out = {}
    for name in dir(value):
        if name.startswith("_") or name in ("this", "thisown"):
            continue
        try:
            attr = getattr(value, name)
        except Exception:
            continue
        if callable(attr):
            continue
        out[name] = _plain(attr, depth + 1, max_depth)
    return out if out else str(value)


def _blends(blend_list, only_bound):
    result = []
    for i, b in enumerate(blend_list):
        item = {"index": i}
        item.update(_plain(b))
        result.append(item)
    if only_bound is not None:
        result = [b for b in result if b["index"] in only_bound]
    return result


def collect_render_state(controller):
    """Fixed-function state of the event the controller is set to, per API."""
    api = controller.GetAPIProperties().pipelineType
    pipe = controller.GetPipelineState()
    bound = []
    try:
        for i, t in enumerate(pipe.GetOutputTargets()):
            rid = getattr(t, "resource", None) or getattr(t, "resourceId", None)
            if rid is not None and rid != rd.ResourceId.Null():
                bound.append(i)
    except Exception:
        pass

    state = {"api": str(api), "bound_color_targets": bound}
    # Ask each API for its state; only the capture's API returns one.
    name = None
    for api_name, getter in (("OpenGL", "GetGLPipelineState"),
                             ("Vulkan", "GetVulkanPipelineState"),
                             ("D3D11", "GetD3D11PipelineState"),
                             ("D3D12", "GetD3D12PipelineState")):
        try:
            if getattr(controller, getter)() is not None:
                name = api_name
                break
        except Exception:
            continue
    state["api_name"] = name

    if name == "OpenGL":
        gl = controller.GetGLPipelineState()
        state["depth"] = _plain(gl.depthState)
        state["stencil"] = _plain(gl.stencilState)
        state["rasterizer"] = _plain(gl.rasterizer.state)
        fb = gl.framebuffer
        state["blend"] = {
            "blend_factor": _plain(fb.blendState.blendFactor),
            "targets": _blends(fb.blendState.blends, set(bound) if bound else None),
        }
    elif name == "Vulkan":
        vk = controller.GetVulkanPipelineState()
        state["depth_stencil"] = _plain(vk.depthStencil)
        state["rasterizer"] = _plain(vk.rasterizer)
        state["multisample"] = _plain(vk.multisample)
        state["blend"] = {
            "blend_factor": _plain(vk.colorBlend.blendFactor),
            "targets": _blends(vk.colorBlend.blends, set(bound) if bound else None),
        }
    elif name == "D3D11":
        d = controller.GetD3D11PipelineState()
        om = d.outputMerger
        state["depth_stencil"] = _plain(om.depthStencilState)
        state["rasterizer"] = _plain(d.rasterizer.state)
        state["blend"] = {
            "alpha_to_coverage": om.blendState.alphaToCoverage,
            "blend_factor": _plain(om.blendState.blendFactor),
            "targets": _blends(om.blendState.blends, set(bound) if bound else None),
        }
    elif name == "D3D12":
        d = controller.GetD3D12PipelineState()
        om = d.outputMerger
        state["depth_stencil"] = _plain(om.depthStencilState)
        state["rasterizer"] = _plain(d.rasterizer.state)
        state["blend"] = {
            "alpha_to_coverage": om.blendState.alphaToCoverage,
            "blend_factor": _plain(om.blendState.blendFactor),
            "targets": _blends(om.blendState.blends, set(bound) if bound else None),
        }
    else:
        state["blend"] = {"targets": _blends(pipe.GetColorBlends(), None)}
        state["stencil_faces"] = _plain(pipe.GetStencilFaces())
    return state


class StateService:
    """Fixed-function state, resource usage, shader debugging"""

    def __init__(self, ctx, invoke_fn):
        self.ctx = ctx
        self._invoke = invoke_fn

    def _require_capture(self):
        if not self.ctx.IsCaptureLoaded():
            raise ValueError("No capture loaded")

    # ------------------------------------------------------------ render state
    def get_render_state(self, event_id):
        """Depth / stencil / rasterizer / blend state at an event, per API."""
        self._require_capture()
        out = {}

        def callback(controller):
            controller.SetFrameEvent(int(event_id), True)
            state = collect_render_state(controller)
            state["event_id"] = int(event_id)
            out["result"] = state

        self._invoke(callback)
        return out["result"]

    # ----------------------------------------------------------- resource usage
    def get_resource_usage(self, resource_id=None, name=None, event_id_min=None,
                           event_id_max=None, limit=200):
        """Events that use a resource (GetUsage: from capture metadata, no replay)."""
        self._require_capture()
        out = {}

        def callback(controller):
            ids = []
            if resource_id:
                ids.append(Parsers.parse_resource_id(resource_id))
            if name:
                needle = name.lower()
                for res in controller.GetResources():
                    rname = res.name or ""
                    if needle in rname.lower():
                        ids.append(res.resourceId)
            results = []
            for rid in ids[:20]:
                rows = []
                for u in controller.GetUsage(rid):
                    if event_id_min is not None and u.eventId < int(event_id_min):
                        continue
                    if event_id_max is not None and u.eventId > int(event_id_max):
                        continue
                    rows.append({"event_id": u.eventId,
                                 "usage": str(u.usage).split(".")[-1]})
                try:
                    rname = self.ctx.GetResourceName(rid)
                except Exception:
                    rname = ""
                results.append({
                    "resource_id": str(rid), "name": rname,
                    "count": len(rows), "truncated": len(rows) > int(limit),
                    "usage": rows[: int(limit)],
                })
            out["result"] = {"matched_resources": len(ids), "resources": results}

        self._invoke(callback)
        return out["result"]

    # ---------------------------------------------------------- shader debugging
    @staticmethod
    def _flat(var):
        """All scalar components of a debug variable, in order."""
        val = Serializers.variable_value(var)
        if val is not None:
            return val
        out = []
        for m in var.members or []:
            out.extend(StateService._flat(m))
        return out

    @staticmethod
    def _line_of(trace, instruction):
        try:
            info = trace.instInfo[instruction] if instruction < len(trace.instInfo) else None
            if info is None or info.instruction != instruction:
                info = next((i for i in trace.instInfo if i.instruction == instruction), None)
            if info is None:
                return None, None
            li = info.lineInfo
            return li.lineStart, li.fileIndex
        except Exception:
            return None, None

    @staticmethod
    def _source_mappings(trace, instruction=None):
        """Source variable mappings, scoped to an instruction when available."""
        maps = []
        if instruction is not None:
            try:
                info = next((i for i in trace.instInfo if i.instruction == instruction), None)
                if info is not None and len(info.sourceVars):
                    maps = list(info.sourceVars)
            except Exception:
                pass
        if not maps:
            try:
                maps = list(trace.sourceVars)
            except Exception:
                maps = []
        return maps

    def _run_trace(self, controller, trace, variables, max_steps, track,
                   stop_at_instruction=None, stop_at_line=None, method="debug"):
        """Step a debug trace; return values of debug and source variables.

        Stops at the end, at max_steps, at the first time execution reaches
        stop_at_instruction / stop_at_line, or when cancel_request() is called.
        """
        if trace is None or trace.debugger is None:
            raise ValueError("The replay could not start a debug trace here: no fragment of "
                             "this draw covers that pixel, the vertex index is out of range, or "
                             "the driver can't debug this shader.")
        wanted = [v.lower() for v in variables] if variables else None
        current = {}           # raw debug variable name -> flat components
        history = {}
        steps = 0
        stopped = None
        cancelled = False
        visited = set()
        lines_seen = set()

        def match(name):
            return wanted is None or any(w in name.lower() for w in wanted)

        try:
            with Progress(method, int(max_steps)) as prog:
                while steps < int(max_steps) and stopped is None:
                    states = controller.ContinueDebug(trace.debugger)
                    if not states:
                        break
                    for st in states:
                        steps += 1
                        for ch in st.changes:
                            var = ch.after
                            current[var.name] = self._flat(var)
                            if track and wanted and match(var.name):
                                history.setdefault(var.name, []).append(
                                    {"step": st.stepIndex, "instruction": st.nextInstruction,
                                     "value": current[var.name]})
                        nxt = st.nextInstruction
                        visited.add(nxt)
                        if stop_at_instruction is not None and nxt == int(stop_at_instruction):
                            stopped = {"instruction": nxt}
                            break
                        if stop_at_line is not None:
                            line, _ = self._line_of(trace, nxt)
                            if line is not None:
                                lines_seen.add(line)
                            if line == int(stop_at_line):
                                stopped = {"instruction": nxt, "line": line}
                                break
                    prog.step(steps)
        except Cancelled:
            cancelled = True
        finally:
            if hasattr(controller, "FreeTrace"):
                controller.FreeTrace(trace)
            else:
                controller.FreeDebugger(trace.debugger)

        # Source-level values through the trace's variable mappings
        mappings = self._source_mappings(trace, stopped["instruction"] if stopped else None)
        source_values = {}
        source_names = []
        for m in mappings:
            source_names.append(m.name)
            if not match(m.name):
                continue
            comps = []
            for ref in m.variables:
                vals = current.get(ref.name)
                comps.append(vals[ref.component] if vals and ref.component < len(vals) else None)
            source_values[m.name] = comps

        raw = {k: v for k, v in current.items() if match(k)} if wanted else {}
        result = {
            "steps": steps,
            "finished": not cancelled and stopped is None and steps < int(max_steps),
            "has_source_mapping": bool(mappings),
            "source_values": source_values,
            "debug_values": raw,
        }
        if stopped:
            result["stopped_at"] = stopped
        elif not cancelled and (stop_at_instruction is not None or stop_at_line is not None):
            if stop_at_instruction is not None:
                result["stop_not_reached"] = (
                    "Instruction %s was not executed for this pixel/vertex. Executed %d "
                    "distinct instructions in %s..%s; values are as of the end."
                    % (stop_at_instruction, len(visited), min(visited) if visited else None,
                       max(visited) if visited else None))
            else:
                result["stop_not_reached"] = (
                    "Line %s was not executed%s; values are as of the end." % (
                        stop_at_line,
                        " (executed lines %s..%s)" % (min(lines_seen), max(lines_seen))
                        if lines_seen else " (this shader has no line information)"))
        if cancelled:
            result["cancelled"] = True
        if steps >= int(max_steps):
            result["note"] = "Stopped at max_steps; values are as of that step."
        if wanted and not raw and not source_values:
            if stopped:
                result["note"] = ("None of %s has been assigned before the stop point; the "
                                  "variables assigned so far are listed." % variables)
            else:
                result["note"] = ("No variable matched %s. Source variable names and raw debug "
                                  "variable names are listed; pick from those." % variables)
            result["source_variables"] = sorted(set(source_names))[:200]
            result["debug_variables"] = sorted(k for k in current if k)[:200]
        if not wanted:
            result["note"] = ("Pass variables=[...] to get values; listing names only "
                              "(a full dump can be very large).")
            result["source_variables"] = sorted(set(source_names))[:200]
            result["debug_variables"] = sorted(k for k in current if k)[:200]
            result["debug_values"] = {}
        if track and wanted:
            result["history"] = {k: v[-20:] for k, v in history.items()}
        if not mappings:
            result["mapping_hint"] = ("No source mapping in this capture (shader built without "
                                      "debug info). Raw names like _75 refer to the "
                                      "disassembly; capture with the debug-layer / source build "
                                      "to get source names.")
        return result

    def _require_debugging(self, controller):
        props = controller.GetAPIProperties()
        if not props.shaderDebugging:
            raise ValueError("Shader debugging is not supported for this capture (%s, %s replay). "
                             "Use a local Vulkan/D3D11/D3D12 replay; OpenGL/GLES and device "
                             "replays can't debug shaders."
                             % (props.pipelineType, "remote" if props.remoteReplay else "local"))

    def debug_pixel(self, event_id, x, y, variables=None, max_steps=100000, track=False,
                    stop_at_instruction=None, stop_at_line=None):
        self._require_capture()
        out = {}

        def callback(controller):
            controller.SetFrameEvent(int(event_id), True)
            self._require_debugging(controller)
            trace = controller.DebugPixel(int(x), int(y), rd.DebugPixelInputs())
            res = self._run_trace(controller, trace, variables, max_steps, track,
                                  stop_at_instruction, stop_at_line, "debug_pixel")
            res.update({"event_id": int(event_id), "x": int(x), "y": int(y)})
            out["result"] = res

        self._invoke(callback)
        return out["result"]

    def debug_vertex(self, event_id, vertex, instance=0, index=None, variables=None,
                     max_steps=100000, track=False, stop_at_instruction=None, stop_at_line=None):
        self._require_capture()
        out = {}

        def callback(controller):
            controller.SetFrameEvent(int(event_id), True)
            self._require_debugging(controller)
            idx = int(vertex) if index is None else int(index)
            trace = controller.DebugVertex(int(vertex), int(instance), idx, 0)
            res = self._run_trace(controller, trace, variables, max_steps, track,
                                  stop_at_instruction, stop_at_line, "debug_vertex")
            res.update({"event_id": int(event_id), "vertex": int(vertex)})
            out["result"] = res

        self._invoke(callback)
        return out["result"]
