"""
RenderDoc API Facade
Provides thread-safe access to RenderDoc's ReplayController and CaptureContext.
Uses BlockInvoke to marshal calls to the replay thread.
"""

from .services import (
    CaptureManager,
    DeviceManager,
    EditService,
    ActionService,
    SearchService,
    ResourceService,
    PipelineService,
    AnalysisService,
    StateService,
    DrawService,
    TextureService,
)


class ReplayNotLive(ValueError):
    """The replay controller is a dead proxy (device replay server gone)."""


class RenderDocFacade:
    """
    Facade for RenderDoc API access.

    This class delegates all operations to specialized service classes:
    - CaptureManager: Capture management (status, list, open)
    - ActionService: Draw call / action operations
    - SearchService: Reverse lookup searches
    - ResourceService: Texture and buffer data
    - PipelineService: Pipeline state and shader info
    """

    def __init__(self, ctx):
        """
        Initialize facade with CaptureContext.

        Args:
            ctx: The pyrenderdoc CaptureContext from register()
        """
        self.ctx = ctx
        from .utils import Parsers
        Parsers.set_context(ctx)

        # Initialize service classes
        self._device = DeviceManager(ctx, self._invoke, self._pump_events)
        self._capture = CaptureManager(ctx, self._invoke, device=self._device)
        self._action = ActionService(ctx, self._invoke)
        self._search = SearchService(ctx, self._invoke)
        self._resource = ResourceService(ctx, self._invoke)
        self._pipeline = PipelineService(ctx, self._invoke)
        self._analysis = AnalysisService(ctx, self._invoke)
        self._state = StateService(ctx, self._invoke)
        self._draw = DrawService(ctx, self._invoke)
        self._texture = TextureService(ctx, self._invoke)
        self._edit = EditService(ctx, self._invoke)

    def _invoke(self, callback):
        """Invoke callback on replay thread via BlockInvoke.

        An exception escaping the callback makes BlockInvoke fail with an opaque
        "returned NULL without setting an error"; catch it on the replay thread
        and re-raise it here. Expected errors (ValueError) keep just their
        message; unexpected ones carry a short traceback.

        Before running, check the replay is live: when a device replay server
        dies, RenderDoc keeps answering with default values (API reported as
        D3D11, empty state), which looks like real data.
        """
        import traceback
        failure = {}
        check_live = False
        try:
            check_live = bool(self.ctx.IsCaptureLoaded())
        except Exception:
            pass
        expected_api = None
        if check_live:
            try:
                expected_api = self.ctx.APIProps().pipelineType
            except Exception:
                expected_api = None

        def guarded(controller):
            try:
                if expected_api is not None:
                    live_api = controller.GetAPIProperties().pipelineType
                    if live_api != expected_api:
                        raise ReplayNotLive(
                            "The replay is not live: the capture is %s but the replay answers "
                            "as %s. The device replay connection is gone (server stopped, phone "
                            "locked or unplugged). Check get_device_status(), then "
                            "connect_device(url, start_server=True) and reopen the capture."
                            % (expected_api, live_api))
                callback(controller)
            except ValueError as e:
                failure["expected"] = str(e)
            except Exception as e:
                failure["error"] = "%s: %s" % (type(e).__name__, e)
                failure["trace"] = traceback.format_exc()

        self.ctx.Replay().BlockInvoke(guarded)
        if "expected" in failure:
            raise ValueError(failure["expected"])
        if failure:
            raise RuntimeError("%s\n%s" % (failure["error"], failure["trace"][-1500:]))

    def _pump_events(self):
        """Let the UI thread breathe while waiting on the device."""
        try:
            from PySide2.QtWidgets import QApplication

            app = QApplication.instance()
            if app is not None:
                app.processEvents()
        except Exception:
            pass

    def tick(self):
        """Reconnect RenderDoc's replay context to the kept device if it dropped."""
        self._device.tick()

    # ==================== Device (RenderDoc replay context) ====================

    def list_devices(self):
        """List RenderDoc's remote hosts with status and running targets"""
        return self._device.list_devices()

    def connect_device(self, url=None, start_server=False, timeout_seconds=60.0):
        """Switch RenderDoc's replay context to a device and keep it there"""
        return self._device.connect(url, start_server, timeout_seconds)

    def disconnect_device(self):
        """Stop keeping the replay context on the device"""
        return self._device.disconnect()

    def use_local_context(self, timeout_seconds=30.0):
        """Switch RenderDoc's replay context to Local (via its Replay Context menu)"""
        return self._device.use_local(timeout_seconds)

    def get_device_status(self):
        """Report the device / replay context state"""
        return self._device.status()

    # ==================== Capture Management ====================

    def get_capture_status(self):
        """Check if a capture is loaded and get API info"""
        return self._capture.get_capture_status()

    def list_captures(self, directory):
        """List all .rdc files in the specified directory"""
        return self._capture.list_captures(directory)

    def open_capture(self, capture_path, keep_previous=True, timeout_seconds=600.0,
                     replay_on_device=False):
        """Open a capture file from this PC in RenderDoc (locally, or on the device)"""
        return self._capture.open_capture(capture_path, keep_previous, timeout_seconds,
                                          replay_on_device)

    def launch(self, executable, working_directory=None, command_line=None):
        """Launch a desktop program through RenderDoc's Launch dialog"""
        return self._capture.launch(executable, working_directory, command_line)

    def android_launch(self, package, activity=None, intent_args=None, host=None):
        """Launch an Android package through RenderDoc's Launch dialog"""
        return self._capture.android_launch(package, activity, intent_args, host)

    def attach_via_ui(self, host, target, timeout_seconds=90.0):
        """Attach to a running program through RenderDoc's UI"""
        return self._capture.attach_via_ui(host, target, timeout_seconds)

    def capture(self, num_frames=1, frame_number=None, delay_seconds=None,
                timeout_seconds=60.0):
        """Press the Live Capture window's capture button and wait for the snapshot"""
        return self._capture.capture(num_frames, frame_number, delay_seconds, timeout_seconds)

    def list_live_captures(self):
        """Snapshots in the Live Capture windows"""
        return self._capture.list_live_captures()

    def open_live_capture(self, snapshot_id=None, index=None, keep_previous=True,
                          save_capture_path=None, timeout_seconds=300.0):
        """Open a snapshot as clicking it does (device snapshots replay on the device)"""
        return self._capture.open_live_capture(
            snapshot_id, index, keep_previous, save_capture_path, timeout_seconds
        )

    def get_launch_status(self):
        """Current target and its Live Capture window"""
        return self._capture.get_launch_status()

    # ==================== Draw Call / Action Operations ====================

    def get_draw_calls(
        self,
        include_children=True,
        marker_filter=None,
        exclude_markers=None,
        event_id_min=None,
        event_id_max=None,
        only_actions=False,
        flags_filter=None,
    ):
        """Get all draw calls/actions in the capture with optional filtering"""
        return self._action.get_draw_calls(
            include_children=include_children,
            marker_filter=marker_filter,
            exclude_markers=exclude_markers,
            event_id_min=event_id_min,
            event_id_max=event_id_max,
            only_actions=only_actions,
            flags_filter=flags_filter,
        )

    def get_frame_summary(self):
        """Get a summary of the current capture frame"""
        return self._action.get_frame_summary()

    def get_draw_call_details(self, event_id):
        """Get detailed information about a specific draw call"""
        return self._action.get_draw_call_details(event_id)

    def get_action_timings(self, event_ids=None, marker_filter=None, exclude_markers=None):
        """Get GPU timing information for actions"""
        return self._action.get_action_timings(
            event_ids=event_ids,
            marker_filter=marker_filter,
            exclude_markers=exclude_markers,
        )

    # ==================== Search Operations ====================

    def find_draws_by_shader(self, shader_name, stage=None, **filters):
        """Find draw calls using a shader with the given name (partial match)"""
        return self._search.find_draws_by_shader(shader_name, stage, **filters)

    def find_draws_by_texture(self, texture_name, **filters):
        """Find draw calls using a texture with the given name (partial match)"""
        return self._search.find_draws_by_texture(texture_name, **filters)

    def find_draws_by_resource(self, resource_id, **filters):
        """Find draw calls using a specific resource ID (exact match)"""
        return self._search.find_draws_by_resource(resource_id, **filters)

    # ==================== Shader edits / readbacks ====================

    def get_shader_source(self, event_id, stage, out_path=None):
        return self._edit.get_shader_source(event_id, stage, out_path)

    def replace_shader(self, event_id, stage, source=None, source_path=None, patch=None):
        return self._edit.replace_shader(event_id, stage, source, source_path, patch)

    def revert_shader(self, event_id=None, stage=None, shader_id=None, revert_all=False):
        return self._edit.revert_shader(event_id, stage, shader_id, revert_all)

    def list_shader_edits(self):
        return self._edit.list_shader_edits()

    def pick_pixel(self, event_id, x, y, resource_id=None, render_target=0, mip=0, slice=0):
        return self._edit.pick_pixel(event_id, x, y, resource_id, render_target, mip, slice)

    def save_texture(self, event_id, path, resource_id=None, render_target=0, mip=0, slice=0,
                     **options):
        return self._edit.save_texture(event_id, path, resource_id, render_target, mip, slice,
                                       **options)

    def get_vertex_inputs(self, event_id):
        return self._draw.get_vertex_inputs(event_id)

    def get_bound_resources(self, event_id, stages=None):
        return self._draw.get_bound_resources(event_id, stages)

    def describe_draw(self, event_id):
        return self._draw.describe_draw(event_id)

    def label_draws(self, **options):
        return self._draw.label_draws(**options)

    def get_texture_stats(self, event_id, **options):
        return self._texture.get_texture_stats(event_id, **options)

    # ==================== Resource Operations ====================

    def get_buffer_contents(self, resource_id, offset=0, length=0, out_path=None):
        """Get buffer data"""
        return self._resource.get_buffer_contents(resource_id, offset, length, out_path)

    def get_texture_info(self, resource_id=None, event_id=None, render_target=0, depth=False):
        """Get texture metadata"""
        return self._resource.get_texture_info(resource_id, event_id, render_target, depth)

    def get_texture_data(self, resource_id, mip=0, slice=0, sample=0, depth_slice=None):
        """Get texture pixel data"""
        return self._resource.get_texture_data(resource_id, mip, slice, sample, depth_slice)

    # ==================== Pipeline Operations ====================

    def get_shader_info(self, event_id, stage, **options):
        """Get shader information for a specific stage"""
        return self._pipeline.get_shader_info(event_id, stage, **options)

    def get_pipeline_state(self, event_id, **options):
        """Get pipeline state at an event"""
        return self._pipeline.get_pipeline_state(event_id, **options)

    def get_sampling_state(self, event_id, stages=None):
        return self._pipeline.get_sampling_state(event_id, stages)

    def get_device_info(self):
        return self._pipeline.get_device_info()

    def get_cbuffer_values(self, event_id, stage, block=None, variables=None):
        """Constant block values at an event, filtered"""
        return self._pipeline.get_cbuffer_values(event_id, stage, block, variables)

    # ==================== Analysis ====================

    def get_post_vs_data(self, event_id, **options):
        return self._analysis.get_post_vs_data(event_id, **options)

    def pixel_history(self, event_id, x, y, **options):
        return self._analysis.pixel_history(event_id, x, y, **options)

    def export_mesh(self, event_id, out_dir, include_inputs=True):
        return self._analysis.export_mesh(event_id, out_dir, include_inputs)

    def pick_triangle(self, event_id, x, y, **options):
        return self._analysis.pick_triangle(event_id, x, y, **options)

    def get_render_state(self, event_id):
        return self._state.get_render_state(event_id)

    def get_resource_usage(self, **options):
        return self._state.get_resource_usage(**options)

    def debug_pixel(self, event_id, x, y, **options):
        return self._state.debug_pixel(event_id, x, y, **options)

    def debug_vertex(self, event_id, vertex, **options):
        return self._state.debug_vertex(event_id, vertex, **options)
