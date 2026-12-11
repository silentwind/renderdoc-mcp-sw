"""
Request Handler for RenderDoc MCP Bridge
Routes incoming requests to appropriate facade methods.
"""

import traceback

from .utils.mcp_log import log, log_exception


def _brief(params):
    """Params for the log: long strings (e.g. shader source) shown by length only."""
    out = {}
    for key, value in (params or {}).items():
        if isinstance(value, str) and len(value) > 200:
            value = "<%d chars>" % len(value)
        out[key] = value
    return out


class RequestHandler:
    """Handles incoming MCP bridge requests"""

    def __init__(self, facade):
        self.facade = facade
        self._methods = {
            "ping": self._handle_ping,
            "get_capture_status": self._handle_get_capture_status,
            "get_draw_calls": self._handle_get_draw_calls,
            "get_frame_summary": self._handle_get_frame_summary,
            "find_draws_by_shader": self._handle_find_draws_by_shader,
            "find_draws_by_texture": self._handle_find_draws_by_texture,
            "find_draws_by_resource": self._handle_find_draws_by_resource,
            "get_draw_call_details": self._handle_get_draw_call_details,
            "get_action_timings": self._handle_get_action_timings,
            "get_shader_info": self._handle_get_shader_info,
            "get_buffer_contents": self._handle_get_buffer_contents,
            "get_texture_info": self._handle_get_texture_info,
            "get_texture_data": self._handle_get_texture_data,
            "get_pipeline_state": self._handle_get_pipeline_state,
            "get_cbuffer_values": self._handle_get_cbuffer_values,
            "get_sampling_state": self._handle_get_sampling_state,
            "get_device_info": self._handle_get_device_info,
            "get_post_vs_data": self._handle_get_post_vs_data,
            "pixel_history": self._handle_pixel_history,
            "export_mesh": self._handle_export_mesh,
            "pick_triangle": self._handle_pick_triangle,
            "get_render_state": self._handle_get_render_state,
            "get_vertex_inputs": self._handle_get_vertex_inputs,
            "get_bound_resources": self._handle_get_bound_resources,
            "describe_draw": self._handle_describe_draw,
            "label_draws": self._handle_label_draws,
            "get_texture_stats": self._handle_get_texture_stats,
            "get_resource_usage": self._handle_get_resource_usage,
            "debug_pixel": self._handle_debug_pixel,
            "debug_vertex": self._handle_debug_vertex,
            "list_captures": self._handle_list_captures,
            "open_capture": self._handle_open_capture,
            "launch": self._handle_launch,
            "android_launch": self._handle_android_launch,
            "attach": self._handle_attach,
            "capture": self._handle_capture,
            "list_live_captures": self._handle_list_live_captures,
            "open_live_capture": self._handle_open_live_capture,
            "get_launch_status": self._handle_get_launch_status,
            "get_shader_source": self._handle_get_shader_source,
            "replace_shader": self._handle_replace_shader,
            "revert_shader": self._handle_revert_shader,
            "list_shader_edits": self._handle_list_shader_edits,
            "pick_pixel": self._handle_pick_pixel,
            "save_texture": self._handle_save_texture,
            "list_devices": self._handle_list_devices,
            "connect_device": self._handle_connect_device,
            "disconnect_device": self._handle_disconnect_device,
            "use_local_context": self._handle_use_local_context,
            "get_device_status": self._handle_get_device_status,
        }

    def tick(self):
        """Periodic work driven by the bridge's polling timer."""
        try:
            self.facade.tick()
        except Exception:
            traceback.print_exc()

    def handle(self, request):
        """Handle a request and return response"""
        request_id = request.get("id")
        method = request.get("method")
        params = request.get("params", {})

        try:
            if method not in self._methods:
                return self._error_response(
                    request_id, -32601, "Method not found: %s" % method
                )

            log("request: %s %s" % (method, _brief(params)))
            result = self._methods[method](params)
            log("request: %s OK" % method)
            return {"id": request_id, "result": result}

        except ValueError as e:
            log("request: %s FAILED: %s" % (method, e))
            return self._error_response(request_id, -32602, str(e))
        except Exception as e:
            log_exception("request: %s CRASHED" % method, e)
            return self._error_response(request_id, -32000, str(e))

    def _error_response(self, request_id, code, message):
        """Create an error response"""
        return {"id": request_id, "error": {"code": code, "message": message}}

    def _handle_ping(self, params):
        """Handle ping request"""
        return {"status": "ok", "message": "pong"}

    def _handle_get_capture_status(self, params):
        """Handle get_capture_status request"""
        return self.facade.get_capture_status()

    def _handle_get_draw_calls(self, params):
        """Handle get_draw_calls request"""
        include_children = params.get("include_children", True)
        marker_filter = params.get("marker_filter")
        exclude_markers = params.get("exclude_markers")
        event_id_min = params.get("event_id_min")
        event_id_max = params.get("event_id_max")
        only_actions = params.get("only_actions", False)
        flags_filter = params.get("flags_filter")
        return self.facade.get_draw_calls(
            include_children=include_children,
            marker_filter=marker_filter,
            exclude_markers=exclude_markers,
            event_id_min=event_id_min,
            event_id_max=event_id_max,
            only_actions=only_actions,
            flags_filter=flags_filter,
        )

    def _handle_get_frame_summary(self, params):
        """Handle get_frame_summary request"""
        return self.facade.get_frame_summary()

    def _search_filters(self, params):
        return {
            "marker_filter": params.get("marker_filter"),
            "event_id_min": params.get("event_id_min"),
            "event_id_max": params.get("event_id_max"),
            "max_events": params.get("max_events"),
        }

    def _handle_find_draws_by_shader(self, params):
        """Handle find_draws_by_shader request"""
        shader_name = params.get("shader_name")
        if shader_name is None:
            raise ValueError("shader_name is required")
        stage = params.get("stage")
        return self.facade.find_draws_by_shader(
            shader_name, stage, **self._search_filters(params)
        )

    def _handle_find_draws_by_texture(self, params):
        """Handle find_draws_by_texture request"""
        texture_name = params.get("texture_name")
        if texture_name is None:
            raise ValueError("texture_name is required")
        return self.facade.find_draws_by_texture(texture_name, **self._search_filters(params))

    def _handle_find_draws_by_resource(self, params):
        """Handle find_draws_by_resource request"""
        resource_id = params.get("resource_id")
        if resource_id is None:
            raise ValueError("resource_id is required")
        return self.facade.find_draws_by_resource(resource_id, **self._search_filters(params))

    def _require(self, params, *names):
        for name in names:
            if params.get(name) is None:
                raise ValueError("%s is required" % name)

    def _handle_get_shader_source(self, params):
        self._require(params, "event_id", "stage")
        return self.facade.get_shader_source(params["event_id"], params["stage"],
                                             params.get("out_path"))

    def _handle_replace_shader(self, params):
        self._require(params, "event_id", "stage")
        return self.facade.replace_shader(params["event_id"], params["stage"],
                                          params.get("source"), params.get("source_path"),
                                          params.get("patch"))

    def _handle_revert_shader(self, params):
        return self.facade.revert_shader(
            params.get("event_id"), params.get("stage"),
            params.get("shader_id"), params.get("revert_all", False),
        )

    def _handle_list_shader_edits(self, params):
        return self.facade.list_shader_edits()

    def _handle_pick_pixel(self, params):
        self._require(params, "event_id", "x", "y")
        return self.facade.pick_pixel(
            params["event_id"], params["x"], params["y"], params.get("resource_id"),
            params.get("render_target", 0), params.get("mip", 0), params.get("slice", 0),
        )

    def _handle_save_texture(self, params):
        self._require(params, "event_id", "path")
        options = {k: params[k] for k in ("depth", "channel", "black_point", "white_point",
                   "keep_alpha") if k in params}
        return self.facade.save_texture(
            params["event_id"], params["path"], params.get("resource_id"),
            params.get("render_target", 0), params.get("mip", 0), params.get("slice", 0),
            **options
        )

    def _handle_get_draw_call_details(self, params):
        """Handle get_draw_call_details request"""
        event_id = params.get("event_id")
        if event_id is None:
            raise ValueError("event_id is required")
        return self.facade.get_draw_call_details(int(event_id))

    def _handle_get_action_timings(self, params):
        """Handle get_action_timings request"""
        event_ids = params.get("event_ids")
        marker_filter = params.get("marker_filter")
        exclude_markers = params.get("exclude_markers")
        return self.facade.get_action_timings(
            event_ids=event_ids,
            marker_filter=marker_filter,
            exclude_markers=exclude_markers,
        )

    def _handle_get_shader_info(self, params):
        """Handle get_shader_info request"""
        event_id = params.get("event_id")
        stage = params.get("stage")
        if event_id is None:
            raise ValueError("event_id is required")
        if stage is None:
            raise ValueError("stage is required")
        options = {k: params[k] for k in ("include_disassembly", "disasm_grep",
                   "disasm_max_chars", "include_cbuffer_values") if k in params}
        return self.facade.get_shader_info(int(event_id), stage, **options)

    def _handle_get_buffer_contents(self, params):
        """Handle get_buffer_contents request"""
        resource_id = params.get("resource_id")
        if resource_id is None:
            raise ValueError("resource_id is required")
        offset = params.get("offset", 0)
        length = params.get("length", 0)
        return self.facade.get_buffer_contents(resource_id, offset, length,
                                               params.get("out_path"))

    def _handle_get_texture_info(self, params):
        """Handle get_texture_info request"""
        return self.facade.get_texture_info(
            params.get("resource_id"), params.get("event_id"),
            params.get("render_target", 0), params.get("depth", False))

    def _handle_get_texture_data(self, params):
        """Handle get_texture_data request"""
        resource_id = params.get("resource_id")
        if resource_id is None:
            raise ValueError("resource_id is required")
        mip = params.get("mip", 0)
        slice_idx = params.get("slice", 0)
        sample = params.get("sample", 0)
        depth_slice = params.get("depth_slice")  # None = full volume
        return self.facade.get_texture_data(resource_id, mip, slice_idx, sample, depth_slice)

    def _handle_get_pipeline_state(self, params):
        """Handle get_pipeline_state request"""
        event_id = params.get("event_id")
        if event_id is None:
            raise ValueError("event_id is required")
        options = {k: params[k] for k in ("stages", "include_cbuffer_layout") if k in params}
        return self.facade.get_pipeline_state(int(event_id), **options)

    def _handle_get_cbuffer_values(self, params):
        self._require(params, "event_id", "stage")
        return self.facade.get_cbuffer_values(
            int(params["event_id"]), params["stage"],
            params.get("block"), params.get("variables"),
        )

    def _handle_get_sampling_state(self, params):
        self._require(params, "event_id")
        return self.facade.get_sampling_state(int(params["event_id"]), params.get("stages"))

    def _handle_get_device_info(self, params):
        return self.facade.get_device_info()

    def _handle_get_post_vs_data(self, params):
        self._require(params, "event_id")
        options = {k: params[k] for k in ("first", "count", "attributes", "summary",
                   "max_vertices", "out_path") if k in params}
        return self.facade.get_post_vs_data(int(params["event_id"]), **options)

    def _handle_export_mesh(self, params):
        self._require(params, "event_id", "out_dir")
        return self.facade.export_mesh(int(params["event_id"]), params["out_dir"],
                                       params.get("include_inputs", True))

    def _handle_pick_triangle(self, params):
        self._require(params, "event_id", "x", "y")
        options = {k: params[k] for k in ("attributes", "limit") if k in params}
        return self.facade.pick_triangle(int(params["event_id"]), int(params["x"]),
                                         int(params["y"]), **options)

    def _handle_get_vertex_inputs(self, params):
        self._require(params, "event_id")
        return self.facade.get_vertex_inputs(int(params["event_id"]))

    def _handle_get_bound_resources(self, params):
        self._require(params, "event_id")
        return self.facade.get_bound_resources(int(params["event_id"]), params.get("stages"))

    def _handle_describe_draw(self, params):
        self._require(params, "event_id")
        return self.facade.describe_draw(int(params["event_id"]))

    def _handle_label_draws(self, params):
        options = {k: params[k] for k in ("event_id_min", "event_id_max", "limit") if k in params}
        return self.facade.label_draws(**options)

    def _handle_get_texture_stats(self, params):
        self._require(params, "event_id")
        options = {k: params[k] for k in ("resource_id", "render_target", "depth", "mip",
                   "slice", "sample", "region", "bins", "max_samples") if k in params}
        return self.facade.get_texture_stats(int(params["event_id"]), **options)

    def _handle_get_render_state(self, params):
        self._require(params, "event_id")
        return self.facade.get_render_state(int(params["event_id"]))

    def _handle_get_resource_usage(self, params):
        if not params.get("resource_id") and not params.get("name"):
            raise ValueError("resource_id or name is required")
        options = {k: params[k] for k in ("resource_id", "name", "event_id_min",
                   "event_id_max", "limit") if k in params}
        return self.facade.get_resource_usage(**options)

    def _handle_debug_pixel(self, params):
        self._require(params, "event_id", "x", "y")
        options = {k: params[k] for k in ("variables", "max_steps", "track",
                   "stop_at_instruction", "stop_at_line") if k in params}
        return self.facade.debug_pixel(int(params["event_id"]), params["x"], params["y"], **options)

    def _handle_debug_vertex(self, params):
        self._require(params, "event_id", "vertex")
        options = {k: params[k] for k in ("instance", "index", "variables", "max_steps",
                   "track", "stop_at_instruction", "stop_at_line") if k in params}
        return self.facade.debug_vertex(int(params["event_id"]), params["vertex"], **options)

    def _handle_pixel_history(self, params):
        self._require(params, "event_id", "x", "y")
        options = {k: params[k] for k in ("resource_id", "render_target", "mip", "slice",
                   "sample", "event_id_min", "event_id_max", "limit", "include_culled") if k in params}
        return self.facade.pixel_history(int(params["event_id"]), params["x"], params["y"], **options)

    def _handle_list_captures(self, params):
        """Handle list_captures request"""
        directory = params.get("directory")
        if directory is None:
            raise ValueError("directory is required")
        return self.facade.list_captures(directory)

    def _handle_open_capture(self, params):
        """Handle open_capture request"""
        capture_path = params.get("capture_path")
        if capture_path is None:
            raise ValueError("capture_path is required")
        return self.facade.open_capture(
            capture_path,
            params.get("keep_previous", True),
            params.get("timeout_seconds", 600.0),
            bool(params.get("replay_on_device", False)),
        )

    def _handle_use_local_context(self, params):
        return self.facade.use_local_context(params.get("timeout_seconds", 30.0))

    def _handle_launch(self, params):
        """Handle launch request"""
        executable = params.get("executable")
        if executable is None:
            raise ValueError("executable is required")
        return self.facade.launch(
            executable,
            params.get("working_directory"),
            params.get("command_line"),
        )

    def _handle_android_launch(self, params):
        """Handle android_launch request"""
        package = params.get("package")
        if package is None:
            raise ValueError("package is required")
        return self.facade.android_launch(
            package,
            params.get("activity"),
            params.get("intent_args"),
            params.get("host"),
        )

    def _handle_attach(self, params):
        """Handle attach request"""
        target = params.get("target")
        if target is None:
            raise ValueError("target is required")
        return self.facade.attach_via_ui(
            params.get("host"),
            target,
            params.get("timeout_seconds", 90.0),
        )

    def _handle_capture(self, params):
        """Handle capture request"""
        return self.facade.capture(
            params.get("num_frames", 1),
            params.get("frame_number"),
            params.get("delay_seconds"),
            params.get("timeout_seconds", 60.0),
        )

    def _handle_list_live_captures(self, params):
        """Handle list_live_captures request"""
        return self.facade.list_live_captures()

    def _handle_open_live_capture(self, params):
        """Handle open_live_capture request"""
        return self.facade.open_live_capture(
            params.get("snapshot_id"),
            params.get("index"),
            params.get("keep_previous", True),
            params.get("save_capture_path"),
            params.get("timeout_seconds", 300.0),
        )

    def _handle_get_launch_status(self, params):
        """Handle get_launch_status request"""
        return self.facade.get_launch_status()

    def _handle_list_devices(self, params):
        """Handle list_devices request"""
        return self.facade.list_devices()

    def _handle_connect_device(self, params):
        """Handle connect_device request"""
        return self.facade.connect_device(
            params.get("url"),
            params.get("start_server", False),
            params.get("timeout_seconds", 60.0),
        )

    def _handle_disconnect_device(self, params):
        """Handle disconnect_device request"""
        return self.facade.disconnect_device()

    def _handle_get_device_status(self, params):
        """Handle get_device_status request"""
        return self.facade.get_device_status()
