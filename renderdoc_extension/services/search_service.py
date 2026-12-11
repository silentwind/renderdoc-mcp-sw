"""
Reverse lookup search service for RenderDoc.
"""

import renderdoc as rd

from ..utils import Parsers, Helpers


class SearchService:
    """Reverse lookup search service"""

    # Device replay moves the device to every visited event (~1-2s each on GL),
    # and runs on RenderDoc's UI thread. Cap how many events one search visits.
    REMOTE_MAX_EVENTS = 60

    def __init__(self, ctx, invoke_fn):
        self.ctx = ctx
        self._invoke = invoke_fn

    def _is_remote_replay(self):
        try:
            return bool(self.ctx.Replay().CurrentRemote().IsValid())
        except Exception:
            return False

    def _candidate_draws(self, controller, marker_filter, event_id_min, event_id_max):
        """Draws/dispatches in the event range and under a matching marker (cached data)."""
        structured_file = controller.GetStructuredFile()
        needle = marker_filter.lower() if marker_filter else None
        found = []

        def walk(actions, inside):
            for action in actions:
                name = action.GetName(structured_file)
                now_inside = inside or (needle is not None and needle in name.lower())
                if action.flags & (rd.ActionFlags.Drawcall | rd.ActionFlags.Dispatch):
                    if (needle is None or now_inside) \
                            and (event_id_min is None or action.eventId >= event_id_min) \
                            and (event_id_max is None or action.eventId <= event_id_max):
                        found.append(action)
                if len(action.children) > 0:
                    walk(action.children, now_inside)

        walk(controller.GetRootActions(), False)
        return found

    def _search_draws(self, matcher_fn, marker_filter=None, event_id_min=None,
                      event_id_max=None, max_events=None):
        """
        Common template for searching draw calls.

        Visiting a draw replays to it, which is slow on a device. On a remote
        replay a marker or event range is required, and a search that would
        visit more than max_events draws is refused (with the count) instead of
        freezing RenderDoc.
        """
        if not self.ctx.IsCaptureLoaded():
            raise ValueError("No capture loaded")

        remote = self._is_remote_replay()
        filtered = bool(marker_filter) or event_id_min is not None or event_id_max is not None
        if remote and not filtered:
            raise ValueError(
                "The capture replays on a device, where every visited event costs a "
                "device round-trip and blocks RenderDoc's UI. Pass marker_filter or "
                "event_id_min/event_id_max to narrow the search (use get_draw_calls / "
                "get_frame_summary to find the range; those use cached data)."
            )
        if max_events is None and remote:
            max_events = self.REMOTE_MAX_EVENTS

        result = {"matches": [], "scanned_draws": 0, "remote_replay": remote}

        def callback(controller):
            structured_file = controller.GetStructuredFile()
            draws = self._candidate_draws(controller, marker_filter, event_id_min, event_id_max)
            result["candidate_draws"] = len(draws)

            if max_events is not None and len(draws) > max_events:
                result["refused"] = True
                return

            from ..utils import Progress, Cancelled
            try:
                with Progress("find_draws", len(draws)) as prog:
                    for action in draws:
                        prog.step(result["scanned_draws"], "event %d" % action.eventId)
                        controller.SetFrameEvent(action.eventId, False)
                        pipe = controller.GetPipelineState()
                        result["scanned_draws"] += 1

                        match_reason = matcher_fn(pipe, controller, action, self.ctx)
                        if match_reason:
                            result["matches"].append({
                                "event_id": action.eventId,
                                "name": action.GetName(structured_file),
                                "match_reason": match_reason,
                            })
            except Cancelled:
                result["cancelled"] = True
                result["note"] = ("Cancelled after %d of %d draws; matches so far are listed."
                                  % (result["scanned_draws"], len(draws)))

        self._invoke(callback)

        if result.get("refused"):
            raise ValueError(
                "%d draws match the filter, more than max_events=%d. Narrow the marker "
                "or event range, or raise max_events if you accept ~1-2s per draw on "
                "device replay." % (result["candidate_draws"], max_events)
            )

        result["total_matches"] = len(result["matches"])
        return result

    def find_draws_by_shader(self, shader_name, stage=None, marker_filter=None,
                             event_id_min=None, event_id_max=None, max_events=None):
        """Find draw calls using a shader with the given name (partial match)."""
        # Determine which stages to check
        if stage:
            stages_to_check = [Parsers.parse_stage(stage)]
        else:
            stages_to_check = Helpers.get_all_shader_stages()

        def matcher(pipe, controller, action, ctx):
            for s in stages_to_check:
                shader = pipe.GetShader(s)
                if shader == rd.ResourceId.Null():
                    continue

                reflection = pipe.GetShaderReflection(s)
                if reflection:
                    entry_point = pipe.GetShaderEntryPoint(s)
                    shader_debug_name = ""
                    try:
                        shader_debug_name = ctx.GetResourceName(shader)
                    except Exception:
                        pass

                    if shader_name.lower() in entry_point.lower():
                        return "%s entry_point: '%s'" % (str(s), entry_point)
                    elif shader_debug_name and shader_name.lower() in shader_debug_name.lower():
                        return "%s name: '%s'" % (str(s), shader_debug_name)
            return None

        return self._search_draws(matcher, marker_filter, event_id_min, event_id_max, max_events)

    def find_draws_by_texture(self, texture_name, marker_filter=None,
                              event_id_min=None, event_id_max=None, max_events=None):
        """Find all draw calls using a texture with the given name (partial match)."""
        stages_to_check = Helpers.get_all_shader_stages()

        def matcher(pipe, controller, action, ctx):
            # Check SRVs (read-only resources)
            for stage in stages_to_check:
                try:
                    srvs = pipe.GetReadOnlyResources(stage, False)
                    for srv in srvs:
                        if srv.descriptor.resource == rd.ResourceId.Null():
                            continue
                        res_name = ""
                        try:
                            res_name = ctx.GetResourceName(srv.descriptor.resource)
                        except Exception:
                            pass
                        if res_name and texture_name.lower() in res_name.lower():
                            return "%s SRV: '%s'" % (str(stage), res_name)
                except Exception:
                    pass

                # Check UAVs (read-write resources)
                try:
                    uavs = pipe.GetReadWriteResources(stage, False)
                    for uav in uavs:
                        if uav.descriptor.resource == rd.ResourceId.Null():
                            continue
                        res_name = ""
                        try:
                            res_name = ctx.GetResourceName(uav.descriptor.resource)
                        except Exception:
                            pass
                        if res_name and texture_name.lower() in res_name.lower():
                            return "%s UAV: '%s'" % (str(stage), res_name)
                except Exception:
                    pass

            # Check render targets
            try:
                om = pipe.GetOutputMerger()
                if om:
                    for i, rt in enumerate(om.renderTargets):
                        if rt.resourceId != rd.ResourceId.Null():
                            res_name = ""
                            try:
                                res_name = ctx.GetResourceName(rt.resourceId)
                            except Exception:
                                pass
                            if res_name and texture_name.lower() in res_name.lower():
                                return "RenderTarget[%d]: '%s'" % (i, res_name)
            except Exception:
                pass

            return None

        return self._search_draws(matcher, marker_filter, event_id_min, event_id_max, max_events)

    def find_draws_by_resource(self, resource_id, marker_filter=None,
                               event_id_min=None, event_id_max=None, max_events=None):
        """Find all draw calls using a specific resource ID (exact match)."""
        target_rid = Parsers.parse_resource_id(resource_id)
        stages_to_check = Helpers.get_all_shader_stages()

        def matcher(pipe, controller, action, ctx):
            # Check shaders
            for stage in stages_to_check:
                shader = pipe.GetShader(stage)
                if shader == target_rid:
                    return "%s shader" % str(stage)

            # Check SRVs and UAVs
            for stage in stages_to_check:
                try:
                    srvs = pipe.GetReadOnlyResources(stage, False)
                    for srv in srvs:
                        if srv.descriptor.resource == target_rid:
                            return "%s SRV slot %d" % (str(stage), srv.access.index)
                except Exception:
                    pass

                try:
                    uavs = pipe.GetReadWriteResources(stage, False)
                    for uav in uavs:
                        if uav.descriptor.resource == target_rid:
                            return "%s UAV slot %d" % (str(stage), uav.access.index)
                except Exception:
                    pass

            # Check render targets
            try:
                om = pipe.GetOutputMerger()
                if om:
                    for i, rt in enumerate(om.renderTargets):
                        if rt.resourceId == target_rid:
                            return "RenderTarget[%d]" % i
                    if om.depthTarget.resourceId == target_rid:
                        return "DepthTarget"
            except Exception:
                pass

            return None

        return self._search_draws(matcher, marker_filter, event_id_min, event_id_max, max_events)
