"""
Pipeline state service for RenderDoc.
"""

import enum

import renderdoc as rd

from ..utils import Parsers, Serializers, Helpers


def _plain(value, depth=2):
    """RenderDoc struct -> JSON-friendly value (public non-callable attributes)."""
    if value is None or isinstance(value, (bool, int, float, str)):
        if isinstance(value, enum.Enum):
            return str(value)
        return value
    if isinstance(value, enum.Enum) or type(value).__name__ == "ResourceId":
        return str(value)
    if isinstance(value, (list, tuple)):
        return [_plain(v, depth) for v in list(value)[:64]]
    if depth <= 0:
        return str(value)
    out = {}
    for attr in dir(value):
        if attr.startswith("_") or attr in ("this", "thisown"):
            continue
        try:
            v = getattr(value, attr)
        except Exception:
            continue
        if callable(v):
            continue
        if not isinstance(v, (str, bytes)) and hasattr(v, "__len__") and hasattr(v, "__getitem__"):
            try:
                v = [_plain(x, depth - 1) for x in list(v)[:64]]
            except Exception:
                v = str(v)
        else:
            v = _plain(v, depth - 1)
        out[attr] = v
    return out or str(value)


def _sampler_summary(samp):
    """The fields of a SamplerDescriptor that change what a fetch returns."""
    out = {}
    try:
        f = samp.filter
        out["minify"] = str(f.minify).split(".")[-1]
        out["magnify"] = str(f.magnify).split(".")[-1]
        out["mip"] = str(f.mip).split(".")[-1]
        out["function"] = str(f.filter).split(".")[-1]
    except Exception:
        pass
    for attr, key in (("addressU", "address_u"), ("addressV", "address_v"),
                      ("addressW", "address_w"), ("minLOD", "min_lod"),
                      ("maxLOD", "max_lod"), ("mipBias", "mip_bias"),
                      ("maxAnisotropy", "max_anisotropy"),
                      ("compareFunction", "compare_function")):
        if hasattr(samp, attr):
            v = getattr(samp, attr)
            if isinstance(v, enum.Enum) or not isinstance(v, (int, float)):
                v = str(v).split(".")[-1]
            out[key] = v
    return out


def _fetch_risks(tex, samp, gl):
    """State combinations that strict GLES drivers treat as an incomplete texture."""
    if tex is None or not gl:
        return []
    risks = []
    fmt = tex.format
    linear = bool(samp) and "Linear" in (samp.get("minify", "") + samp.get("magnify", ""))
    mipmapped = bool(samp) and samp.get("mip") not in (None, "NoFilter", "None")
    try:
        float32 = (str(fmt.compType).endswith("Float") and fmt.compByteWidth == 4)
    except Exception:
        float32 = False
    if float32 and linear:
        risks.append(
            "32-bit float texture with linear filtering: GLES needs "
            "OES_texture_float_linear for that; without it (Mali-G71 and others) the "
            "texture is incomplete and every fetch, texelFetch included, returns "
            "(0,0,0,1). Use NEAREST or a 16-bit float format.")
    if tex.mips > 1 and mipmapped:
        risks.append(
            "%d mip levels declared with a mipmapping min filter: if any level below "
            "the max level was never uploaded the texture is incomplete on strict "
            "drivers. For data textures use 1 level (or GL_TEXTURE_MAX_LEVEL 0)."
            % tex.mips)
    return risks


class PipelineService:
    """Pipeline state service"""

    def __init__(self, ctx, invoke_fn):
        self.ctx = ctx
        self._invoke = invoke_fn

    def get_shader_info(self, event_id, stage, include_disassembly=True,
                        disasm_grep=None, disasm_max_chars=20000,
                        include_cbuffer_values=False):
        """Get shader information for a specific stage.

        Disassembly can be large; disasm_grep keeps only matching lines (regex),
        disasm_max_chars truncates. Constant block values are left out unless
        include_cbuffer_values is set (use get_cbuffer_values for a filtered read).
        """
        if not self.ctx.IsCaptureLoaded():
            raise ValueError("No capture loaded")

        result = {"shader": None, "error": None}

        def callback(controller):
            controller.SetFrameEvent(event_id, True)

            pipe = controller.GetPipelineState()
            stage_enum = Parsers.parse_stage(stage)

            shader = pipe.GetShader(stage_enum)
            if shader == rd.ResourceId.Null():
                result["error"] = "No %s shader bound" % stage
                return

            entry = pipe.GetShaderEntryPoint(stage_enum)
            reflection = pipe.GetShaderReflection(stage_enum)

            shader_info = {
                "resource_id": str(shader),
                "entry_point": entry,
                "stage": stage,
            }

            # Get disassembly
            if include_disassembly:
                try:
                    targets = controller.GetDisassemblyTargets(True)
                    if targets:
                        disasm = controller.DisassembleShader(
                            pipe.GetGraphicsPipelineObject(), reflection, targets[0]
                        )
                        shader_info.update(_trim_text(disasm, disasm_grep, disasm_max_chars))
                except Exception as e:
                    shader_info["disassembly_error"] = str(e)

            # Constant blocks: layout by default, values on request
            if reflection:
                if include_cbuffer_values:
                    shader_info["constant_buffers"] = self._get_cbuffer_info(
                        controller, pipe, reflection, stage_enum
                    )
                else:
                    shader_info["constant_buffers"] = [
                        {"slot": i, "name": cb.name, "size": cb.byteSize,
                         "variables": [v.name for v in cb.variables]}
                        for i, cb in enumerate(reflection.constantBlocks)
                    ]
                shader_info["resources"] = self._get_resource_bindings(reflection)

            result["shader"] = shader_info

        self._invoke(callback)

        if result["error"]:
            raise ValueError(result["error"])
        return result["shader"]

    def get_pipeline_state(self, event_id, stages=None, include_cbuffer_layout=False):
        """Get pipeline state at an event.

        stages: optional list of stage names ("vertex", "pixel", ...) to report.
        include_cbuffer_layout: also list every variable of every constant block
        (large); otherwise only block name/slot/size.
        """
        wanted = None
        if stages:
            wanted = set(Parsers.parse_stage(st) for st in stages)
        if not self.ctx.IsCaptureLoaded():
            raise ValueError("No capture loaded")

        result = {"pipeline": None, "error": None}

        def callback(controller):
            controller.SetFrameEvent(event_id, True)

            pipe = controller.GetPipelineState()
            api = controller.GetAPIProperties().pipelineType

            pipeline_info = {
                "event_id": event_id,
                "api": str(api),
            }

            # Shader stages with detailed bindings
            stages = {}
            stage_list = Helpers.get_all_shader_stages()
            for stage in stage_list:
                if wanted is not None and stage not in wanted:
                    continue
                shader = pipe.GetShader(stage)
                if shader != rd.ResourceId.Null():
                    stage_info = {
                        "resource_id": str(shader),
                        "entry_point": pipe.GetShaderEntryPoint(stage),
                    }

                    reflection = pipe.GetShaderReflection(stage)

                    stage_info["resources"] = self._get_stage_resources(
                        controller, pipe, stage, reflection
                    )
                    stage_info["uavs"] = self._get_stage_uavs(
                        controller, pipe, stage, reflection
                    )
                    stage_info["samplers"] = self._get_stage_samplers(
                        pipe, stage, reflection
                    )
                    stage_info["constant_buffers"] = self._get_stage_cbuffers(
                        controller, pipe, stage, reflection
                    )
                    if not include_cbuffer_layout:
                        for cb in stage_info["constant_buffers"]:
                            cb.pop("variables", None)

                    stages[str(stage)] = stage_info

            pipeline_info["shaders"] = stages

            # Viewport and scissor
            try:
                vp_scissor = pipe.GetViewportScissor()
                if vp_scissor:
                    viewports = []
                    for v in vp_scissor.viewports:
                        viewports.append(
                            {
                                "x": v.x,
                                "y": v.y,
                                "width": v.width,
                                "height": v.height,
                                "min_depth": v.minDepth,
                                "max_depth": v.maxDepth,
                            }
                        )
                    pipeline_info["viewports"] = viewports
            except Exception:
                pass

            # Render targets
            try:
                om = pipe.GetOutputMerger()
                if om:
                    rts = []
                    for i, rt in enumerate(om.renderTargets):
                        if rt.resourceId != rd.ResourceId.Null():
                            rts.append({"index": i, "resource_id": str(rt.resourceId)})
                    pipeline_info["render_targets"] = rts

                    if om.depthTarget.resourceId != rd.ResourceId.Null():
                        pipeline_info["depth_target"] = str(om.depthTarget.resourceId)
            except Exception:
                pass

            # Input assembly
            try:
                ia = pipe.GetIAState()
                if ia:
                    pipeline_info["input_assembly"] = {"topology": str(ia.topology)}
            except Exception:
                pass

            result["pipeline"] = pipeline_info

        self._invoke(callback)

        if result["error"]:
            raise ValueError(result["error"])
        return result["pipeline"]

    def get_sampling_state(self, event_id, stages=None):
        """Textures each shader stage reads at an event, with the state that decides
        what a fetch returns: the texture's format and mip count, the sampler's
        filters and LOD range, and on OpenGL RenderDoc's texture-completeness
        report. `risks` flags combinations that read as (0,0,0,1) on strict GLES
        drivers (Mali, PowerVR) but work on lenient ones (Adreno, desktop)."""
        if not self.ctx.IsCaptureLoaded():
            raise ValueError("No capture loaded")
        wanted = set(Parsers.parse_stage(s) for s in stages) if stages else None
        out = {}

        def callback(controller):
            controller.SetFrameEvent(int(event_id), True)
            pipe = controller.GetPipelineState()
            api = str(controller.GetAPIProperties().pipelineType)
            gl = "OpenGL" in api
            textures = {str(t.resourceId): t for t in controller.GetTextures()}
            names = {}
            try:
                for r in controller.GetResources():
                    names[str(r.resourceId)] = r.name
            except Exception:
                pass
            result = {"event_id": int(event_id), "api": api, "stages": {}}

            for stage in Helpers.get_all_shader_stages():
                if wanted is not None and stage not in wanted:
                    continue
                if pipe.GetShader(stage) == rd.ResourceId.Null():
                    continue
                refl = pipe.GetShaderReflection(stage)
                ro = list(refl.readOnlyResources) if refl else []
                entries = []
                for d in pipe.GetReadOnlyResources(stage, False):
                    desc = d.descriptor
                    rid = desc.resource
                    if rid == rd.ResourceId.Null():
                        continue
                    index = d.access.index
                    item = {
                        "index": index,
                        "var": ro[index].name if 0 <= index < len(ro) else "",
                        "resource_id": str(rid),
                        "name": names.get(str(rid), ""),
                    }
                    tex = textures.get(str(rid))
                    if tex is not None:
                        item["texture"] = {
                            "size": [tex.width, tex.height, tex.depth],
                            "mips": tex.mips,
                            "array": tex.arraysize,
                            "format": tex.format.Name(),
                            "type": str(tex.type).split(".")[-1],
                        }
                    item["view"] = {"first_mip": getattr(desc, "firstMip", None),
                                    "first_slice": getattr(desc, "firstSlice", None)}
                    samp = None
                    try:
                        found = controller.GetSamplerDescriptors(
                            d.access.descriptorStore, [rd.DescriptorRange(d.access)])
                        samp = found[0] if found else None
                    except Exception as e:
                        item["sampler_error"] = str(e)
                    if samp is not None:
                        item["sampler"] = _sampler_summary(samp)
                    risks = _fetch_risks(tex, item.get("sampler"), gl)
                    if risks:
                        item["risks"] = risks
                    entries.append(item)
                result["stages"][str(stage).split(".")[-1].lower()] = entries

            if gl:
                try:
                    comp = controller.GetGLPipelineState().textureCompleteness
                    result["gl_texture_completeness"] = [_plain(c, 2) for c in comp]
                    result["gl_texture_completeness_note"] = (
                        "RenderDoc's own completeness list. It does not reflect the "
                        "driver's verdict: it stayed empty for an RGBA32F+LINEAR texture "
                        "even when replaying on a Mali-G71 that renders it as (0,0,0,1). "
                        "An empty list proves nothing; go by `risks` and by comparing "
                        "the replay on the affected device.")
                except Exception as e:
                    result.setdefault("errors", []).append("gl state: %s" % e)
            out["result"] = result

        self._invoke(callback)
        return out["result"]

    def get_device_info(self):
        """API properties and driver information of the current replay."""
        if not self.ctx.IsCaptureLoaded():
            raise ValueError("No capture loaded")
        out = {}

        def callback(controller):
            info = {"api_properties": _plain(controller.GetAPIProperties(), 1)}
            for getter in ("GetDriverInformation",):
                fn = getattr(controller, getter, None)
                if fn is not None:
                    try:
                        info["driver"] = _plain(fn(), 1)
                    except Exception as e:
                        info["driver_error"] = str(e)
            try:
                info["replay_context"] = str(self.ctx.Replay().CurrentRemote().Hostname()) \
                    if self.ctx.Replay().CurrentRemote() else "local"
            except Exception:
                pass
            out["result"] = info

        self._invoke(callback)
        return out["result"]

    def _get_stage_resources(self, controller, pipe, stage, reflection):
        """Get shader resource views (SRVs) for a stage"""
        resources = []
        try:
            srvs = pipe.GetReadOnlyResources(stage, False)

            name_map = {}
            if reflection:
                for res in reflection.readOnlyResources:
                    name_map[res.fixedBindNumber] = res.name

            for srv in srvs:
                if srv.descriptor.resource == rd.ResourceId.Null():
                    continue

                slot = srv.access.index
                res_info = {
                    "slot": slot,
                    "name": name_map.get(slot, ""),
                    "resource_id": str(srv.descriptor.resource),
                }

                res_info.update(
                    self._get_resource_details(controller, srv.descriptor.resource)
                )

                res_info["first_mip"] = srv.descriptor.firstMip
                res_info["num_mips"] = srv.descriptor.numMips
                res_info["first_slice"] = srv.descriptor.firstSlice
                res_info["num_slices"] = srv.descriptor.numSlices

                resources.append(res_info)
        except Exception as e:
            resources.append({"error": str(e)})

        return resources

    def _get_stage_uavs(self, controller, pipe, stage, reflection):
        """Get unordered access views (UAVs) for a stage"""
        uavs = []
        try:
            uav_list = pipe.GetReadWriteResources(stage, False)

            name_map = {}
            if reflection:
                for res in reflection.readWriteResources:
                    name_map[res.fixedBindNumber] = res.name

            for uav in uav_list:
                if uav.descriptor.resource == rd.ResourceId.Null():
                    continue

                slot = uav.access.index
                uav_info = {
                    "slot": slot,
                    "name": name_map.get(slot, ""),
                    "resource_id": str(uav.descriptor.resource),
                }

                uav_info.update(
                    self._get_resource_details(controller, uav.descriptor.resource)
                )

                uav_info["first_element"] = uav.descriptor.firstMip
                uav_info["num_elements"] = uav.descriptor.numMips

                uavs.append(uav_info)
        except Exception as e:
            uavs.append({"error": str(e)})

        return uavs

    def _get_stage_samplers(self, pipe, stage, reflection):
        """Get samplers for a stage"""
        samplers = []
        try:
            sampler_list = pipe.GetSamplers(stage, False)

            name_map = {}
            if reflection:
                for samp in reflection.samplers:
                    name_map[samp.fixedBindNumber] = samp.name

            for samp in sampler_list:
                slot = samp.access.index
                samp_info = {
                    "slot": slot,
                    "name": name_map.get(slot, ""),
                }

                desc = samp.descriptor
                try:
                    samp_info["address_u"] = str(desc.addressU)
                    samp_info["address_v"] = str(desc.addressV)
                    samp_info["address_w"] = str(desc.addressW)
                except AttributeError:
                    pass

                try:
                    samp_info["filter"] = str(desc.filter)
                except AttributeError:
                    pass

                try:
                    samp_info["max_anisotropy"] = desc.maxAnisotropy
                except AttributeError:
                    pass

                try:
                    samp_info["min_lod"] = desc.minLOD
                    samp_info["max_lod"] = desc.maxLOD
                    samp_info["mip_lod_bias"] = desc.mipLODBias
                except AttributeError:
                    pass

                try:
                    samp_info["border_color"] = [
                        desc.borderColor[0],
                        desc.borderColor[1],
                        desc.borderColor[2],
                        desc.borderColor[3],
                    ]
                except (AttributeError, TypeError):
                    pass

                try:
                    samp_info["compare_function"] = str(desc.compareFunction)
                except AttributeError:
                    pass

                samplers.append(samp_info)
        except Exception as e:
            samplers.append({"error": str(e)})

        return samplers

    def _get_stage_cbuffers(self, controller, pipe, stage, reflection):
        """Get constant buffers for a stage from shader reflection"""
        cbuffers = []
        try:
            if not reflection:
                return cbuffers

            for cb in reflection.constantBlocks:
                slot = cb.bindPoint if hasattr(cb, 'bindPoint') else cb.fixedBindNumber
                cb_info = {
                    "slot": slot,
                    "name": cb.name,
                    "byte_size": cb.byteSize,
                    "variable_count": len(cb.variables) if cb.variables else 0,
                    "variables": [],
                }
                if cb.variables:
                    for var in cb.variables:
                        cb_info["variables"].append({
                            "name": var.name,
                            "byte_offset": var.byteOffset,
                            "type": str(var.type.name) if var.type else "",
                        })
                cbuffers.append(cb_info)

        except Exception as e:
            cbuffers.append({"error": str(e)})

        return cbuffers

    def _get_resource_details(self, controller, resource_id):
        """Get details about a resource (texture or buffer)"""
        details = {}

        try:
            resource_name = self.ctx.GetResourceName(resource_id)
            if resource_name:
                details["resource_name"] = resource_name
        except Exception:
            pass

        for tex in controller.GetTextures():
            if tex.resourceId == resource_id:
                details["type"] = "texture"
                details["width"] = tex.width
                details["height"] = tex.height
                details["depth"] = tex.depth
                details["array_size"] = tex.arraysize
                details["mip_levels"] = tex.mips
                details["format"] = str(tex.format.Name())
                details["dimension"] = str(tex.type)
                details["msaa_samples"] = tex.msSamp
                return details

        for buf in controller.GetBuffers():
            if buf.resourceId == resource_id:
                details["type"] = "buffer"
                details["length"] = buf.length
                return details

        return details

    @staticmethod
    def _cbuffer_binding(pipe, stage, index):
        """(resource, byte_offset, byte_size) bound to constant block `index`.

        RenderDoc >= 1.3x exposes GetConstantBlock -> UsedDescriptor; older
        builds had GetConstantBuffer -> BoundCBuffer.
        """
        if hasattr(pipe, "GetConstantBlock"):
            desc = pipe.GetConstantBlock(stage, index, 0).descriptor
            return desc.resource, desc.byteOffset, desc.byteSize
        bind = pipe.GetConstantBuffer(stage, index, 0)
        return bind.resourceId, bind.byteOffset, bind.byteSize

    def _get_cbuffer_info(self, controller, pipe, reflection, stage,
                          block_filter=None, var_filter=None):
        """Constant block values, optionally filtered by block name and variable names."""
        cbuffers = []
        block_filter = block_filter.lower() if block_filter else None

        for i, cb in enumerate(reflection.constantBlocks):
            if block_filter and block_filter not in cb.name.lower():
                continue
            cb_info = {"name": cb.name, "slot": i, "size": cb.byteSize}
            try:
                resource, offset, size = self._cbuffer_binding(pipe, stage, i)
                cb_info["resource_id"] = str(resource)
                cb_info["bound_offset"] = offset
                variables = controller.GetCBufferVariableContents(
                    pipe.GetGraphicsPipelineObject(),
                    reflection.resourceId,
                    stage,
                    pipe.GetShaderEntryPoint(stage),
                    i,
                    resource,
                    offset,
                    size,
                )
                serialized = Serializers.serialize_variables(variables)
                if var_filter:
                    serialized = _filter_vars(serialized, var_filter)
                    if not serialized:
                        continue
                cb_info["variables"] = serialized
            except Exception as e:
                cb_info["error"] = str(e)
            cbuffers.append(cb_info)

        return cbuffers

    def get_cbuffer_values(self, event_id, stage, block=None, variables=None):
        """Values of constant block variables bound at an event."""
        if not self.ctx.IsCaptureLoaded():
            raise ValueError("No capture loaded")
        out = {}

        def callback(controller):
            controller.SetFrameEvent(int(event_id), True)
            pipe = controller.GetPipelineState()
            stage_enum = Parsers.parse_stage(stage)
            if pipe.GetShader(stage_enum) == rd.ResourceId.Null():
                out["error"] = "No %s shader bound at event %s" % (stage, event_id)
                return
            reflection = pipe.GetShaderReflection(stage_enum)
            out["result"] = {
                "event_id": int(event_id),
                "stage": stage,
                "constant_buffers": self._get_cbuffer_info(
                    controller, pipe, reflection, stage_enum, block, variables
                ),
            }

        self._invoke(callback)
        if out.get("error"):
            raise ValueError(out["error"])
        return out["result"]

    def _get_resource_bindings(self, reflection):
        """Get shader resource bindings"""
        resources = []

        try:
            for res in reflection.readOnlyResources:
                resources.append(
                    {
                        "name": res.name,
                        "type": str(res.resType),
                        "binding": res.fixedBindNumber,
                        "access": "ReadOnly",
                    }
                )
        except Exception:
            pass

        try:
            for res in reflection.readWriteResources:
                resources.append(
                    {
                        "name": res.name,
                        "type": str(res.resType),
                        "binding": res.fixedBindNumber,
                        "access": "ReadWrite",
                    }
                )
        except Exception:
            pass

        return resources


def _trim_text(text, grep=None, max_chars=20000):
    """Disassembly trimmed by a regex line filter and a length cap."""
    import re
    info = {"disassembly_total_chars": len(text)}
    if grep:
        rx = re.compile(grep)
        lines = ["%d: %s" % (n + 1, line) for n, line in enumerate(text.splitlines())
                 if rx.search(line)]
        text = "\n".join(lines)
        info["disassembly_grep"] = grep
        info["disassembly_matches"] = len(lines)
    if max_chars and len(text) > max_chars:
        text = text[:max_chars]
        info["disassembly_truncated"] = True
    info["disassembly"] = text
    return info


def _filter_vars(serialized, names):
    """Keep variables named in `names` (exact, or array/struct children); arrays kept whole."""
    wanted = [n.lower() for n in names]
    kept = []
    for v in serialized:
        nm = str(v.get("name", "")).lower()
        base = nm.split("[")[0].split(".")[0]
        if nm in wanted or base in wanted:
            kept.append(v)
        elif v.get("members"):
            sub = _filter_vars(v["members"], names)
            if sub:
                kept.append(dict(v, members=sub))
    return kept
