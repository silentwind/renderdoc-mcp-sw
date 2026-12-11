"""
RenderDoc MCP Server
FastMCP server providing access to RenderDoc capture data.
"""

from typing import Literal

from fastmcp import FastMCP
from mcp.types import ToolAnnotations

from .bridge.client import RenderDocBridge, RenderDocBridgeError
from .config import settings

INSTRUCTIONS = """\
This server drives the RenderDoc UI it runs in (the "RenderDoc MCP Bridge" extension
must be enabled) and reads the capture currently open there.

Device workflow. Each step is its own tool; nothing calls the next step for you, so
you can run adb or other client commands between them:
1. list_devices - RenderDoc's hosts, whether its server runs on each, attachable apps.
2. connect_device(url) - switch RenderDoc's replay context to the device and keep it
   there (auto-reconnects if it drops). Does not start renderdoccmd unless
   start_server=True.
3. android_launch(package, intent_args=...) to start the app through RenderDoc, or
   attach(target, host) if it is already running under RenderDoc. Either opens the
   Live Capture window. If attach says the app isn't listed, launch it instead.
4. (your own adb / client commands to reach the state you want)
5. capture() - press capture in the Live Capture window; returns the new snapshot and
   its id ("mcp-N").
6. open_live_capture(snapshot_id) - open that snapshot as clicking it does; it replays
   on the device and is debuggable in RenderDoc. list_live_captures() shows every
   snapshot, which ones this server took, and which one is open; get_capture_status()
   says which snapshot the loaded capture is.
7. Analyse with the tools below.
If a step fails, its error carries the UI state; get_extension_log shows every step.

PC workflow (program on this machine). Same idea, Local replay context:
1. use_local_context() if RenderDoc is on a device context (it also stops the device
   keep-alive). Local replay is fast; the device speed limits below don't apply.
2. Optional: launch(executable, command_line=...) to start it under RenderDoc, or
   attach(target, host="localhost") if it already runs under RenderDoc
   (list_devices().local_running_target_idents shows whether anything is attachable).
   Then capture() / open_live_capture() as above.
3. Many programs capture themselves (a console command or a UI button that calls the
   RenderDoc in-app API). Trigger that with the program's own commands, then
   list_captures(directory) to find the new .rdc (newest first) and
   open_capture(path). If RenderDoc is attached, such a capture also shows up as a
   snapshot in the Live Capture window (id None; open it by index).
4. Analyse with the tools below; everything after opening is the same as on a device.

Speed: an OpenGL ES capture replaying on a device is slow to open (minutes) and every
query round-trips to the device. Make one call at a time and keep them narrow: filter
get_draw_calls by marker / event range, and fetch texture data only for the mips you need.

Analysis order:
1. get_frame_summary - API, draw/dispatch counts, top-level markers with event IDs.
2. get_draw_calls with marker_filter / exclude_markers / event_id ranges to narrow down.
3. find_draws_by_shader, find_draws_by_texture, find_draws_by_resource to go from a
   resource backwards to the draw calls that use it.
4. get_pipeline_state, get_shader_info, get_texture_info/get_texture_data,
   get_buffer_contents for details at a specific event_id.

Resource IDs are strings such as "ResourceId::12345"; event IDs are integers. Large
unfiltered responses (especially get_draw_calls without filters) can be very big, so
filter first. Binary payloads (texture/buffer contents) are base64-encoded.

Large data goes to files: get_shader_source / get_post_vs_data / get_buffer_contents
take out_path and return the path instead of the data; export_mesh writes a draw's
VS inputs and outputs as CSV. Read those files with your own tools.

Typical questions:
- "Which triangle / vertices cover this pixel?" -> pick_triangle(event_id, x, y).
- "Why does a texture fetch return (0,0,0,1) / black on one GPU only?" ->
  get_sampling_state(event_id): format, mips, sampler filters and `risks`; to see
  the GPU's real result, open_capture(path, replay_on_device=True) on that phone
  and save_texture / pick_pixel there.
- "Try a shader change in the replay" -> replace_shader(patch=[{find, replace}])
  edits the original source in place; revert_shader() undoes it.
"""

# Initialize FastMCP server
mcp = FastMCP(
    name="RenderDoc MCP Server",
    version="1.1.0",
    instructions=INSTRUCTIONS,
)

# FastMCP 2.x runs sync tools on the event loop, so one slow bridge call would
# block every other tool (including cancel_request / get_request_progress).
# Run sync tool functions in worker threads; the bridge client serializes the
# actual RenderDoc requests itself.
import functools as _functools
import inspect as _inspect

import anyio as _anyio

_original_tool = mcp.tool


def _in_thread(fn):
    if _inspect.iscoroutinefunction(fn):
        return fn

    @_functools.wraps(fn)
    async def runner(*a, **k):
        return await _anyio.to_thread.run_sync(_functools.partial(fn, *a, **k))

    return runner


def _threaded_tool(name_or_fn=None, **kwargs):
    # FastMCP's tool(**kw) returns a partial that calls self.tool(fn) again, so
    # always hand the original method the function itself.
    if callable(name_or_fn):
        return _original_tool(_in_thread(name_or_fn), **kwargs)
    if name_or_fn is not None:
        kwargs["name"] = name_or_fn

    def apply(fn):
        return _original_tool(_in_thread(fn), **kwargs)

    return apply


mcp.tool = _threaded_tool

# RenderDoc bridge client
bridge = RenderDocBridge(
    host=settings.renderdoc_host,
    port=settings.renderdoc_port,
    timeout=settings.timeout,
)


@mcp.tool(
    title="Get capture status",
    annotations=ToolAnnotations(
        readOnlyHint=True, idempotentHint=True, openWorldHint=False
    ),
)
def get_capture_status() -> dict:
    """
    Check if a capture is currently loaded in RenderDoc.
    Returns the capture status and API type if loaded.
    """
    return bridge.call("get_capture_status")


@mcp.tool(
    title="Get draw calls",
    annotations=ToolAnnotations(
        readOnlyHint=True, idempotentHint=True, openWorldHint=False
    ),
)
def get_draw_calls(
    include_children: bool = True,
    marker_filter: str | None = None,
    exclude_markers: list[str] | None = None,
    event_id_min: int | None = None,
    event_id_max: int | None = None,
    only_actions: bool = False,
    flags_filter: list[str] | None = None,
) -> dict:
    """
    Get the list of all draw calls and actions in the current capture.

    Args:
        include_children: Include child actions in the hierarchy (default: True)
        marker_filter: Only include actions under markers containing this string (partial match)
        exclude_markers: Exclude actions under markers containing these strings (list of partial matches)
        event_id_min: Only include actions with event_id >= this value
        event_id_max: Only include actions with event_id <= this value
        only_actions: If True, exclude marker actions (PushMarker/PopMarker/SetMarker)
        flags_filter: Only include actions with these flags (list of flag names, e.g. ["Drawcall", "Dispatch"])

    Returns a hierarchical tree of actions including markers, draw calls,
    dispatches, and other GPU events.
    """
    params: dict[str, object] = {"include_children": include_children}
    if marker_filter is not None:
        params["marker_filter"] = marker_filter
    if exclude_markers is not None:
        params["exclude_markers"] = exclude_markers
    if event_id_min is not None:
        params["event_id_min"] = event_id_min
    if event_id_max is not None:
        params["event_id_max"] = event_id_max
    if only_actions:
        params["only_actions"] = only_actions
    if flags_filter is not None:
        params["flags_filter"] = flags_filter
    return bridge.call("get_draw_calls", params)


@mcp.tool(
    title="Get frame summary",
    annotations=ToolAnnotations(
        readOnlyHint=True, idempotentHint=True, openWorldHint=False
    ),
)
def get_frame_summary() -> dict:
    """
    Get a summary of the current capture frame.

    Returns statistics about the frame including:
    - API type (D3D11, D3D12, Vulkan, etc.)
    - Total action count
    - Statistics: draw calls, dispatches, clears, copies, presents, markers
    - Top-level markers with event IDs and child counts
    - Resource counts: textures, buffers
    """
    return bridge.call("get_frame_summary")


def _search_params(base: dict, marker_filter, event_id_min, event_id_max, max_events) -> dict:
    if marker_filter is not None:
        base["marker_filter"] = marker_filter
    if event_id_min is not None:
        base["event_id_min"] = event_id_min
    if event_id_max is not None:
        base["event_id_max"] = event_id_max
    if max_events is not None:
        base["max_events"] = max_events
    return base


@mcp.tool(
    title="Find draws by shader",
    annotations=ToolAnnotations(
        readOnlyHint=True, idempotentHint=True, openWorldHint=False
    ),
)
def find_draws_by_shader(
    shader_name: str,
    stage: Literal["vertex", "hull", "domain", "geometry", "pixel", "compute"] | None = None,
    marker_filter: str | None = None,
    event_id_min: int | None = None,
    event_id_max: int | None = None,
    max_events: int | None = None,
) -> dict:
    """
    Find draw calls using a shader whose name or entry point contains shader_name.

    On OpenGL shaders are usually unnamed ("Shader N"); pass names are on markers,
    so navigating markers with get_draw_calls is often the better first step.

    Args:
        shader_name: Partial shader name or entry point
        stage: Only this stage (default: all stages)
        marker_filter: Only draws under markers containing this text
        event_id_min / event_id_max: Only draws in this event range
        max_events: Refuse if more draws than this would be visited

    Each candidate draw is replayed to read its state. On a device replay that is
    ~1-2s per draw and blocks RenderDoc's UI, so there a marker_filter or event
    range is required and at most max_events draws (default 60) are visited; a
    larger match is refused with its count. Find the range first with
    get_frame_summary / get_draw_calls, which use cached data.
    """
    params = _search_params({"shader_name": shader_name}, marker_filter,
                            event_id_min, event_id_max, max_events)
    if stage is not None:
        params["stage"] = stage
    return bridge.call("find_draws_by_shader", params)



@mcp.tool(
    title="Find draws by texture",
    annotations=ToolAnnotations(
        readOnlyHint=True, idempotentHint=True, openWorldHint=False
    ),
)
def find_draws_by_texture(
    texture_name: str,
    marker_filter: str | None = None,
    event_id_min: int | None = None,
    event_id_max: int | None = None,
    max_events: int | None = None,
) -> dict:
    """
    Find draw calls that read, write or render to a texture whose name contains
    texture_name (SRVs, UAVs and render targets).

    Args:
        texture_name: Partial texture resource name
        marker_filter: Only draws under markers containing this text
        event_id_min / event_id_max: Only draws in this event range
        max_events: Refuse if more draws than this would be visited

    Each candidate draw is replayed to read its state. On a device replay that is
    ~1-2s per draw and blocks RenderDoc's UI, so there a marker_filter or event
    range is required and at most max_events draws (default 60) are visited; a
    larger match is refused with its count. Find the range first with
    get_frame_summary / get_draw_calls, which use cached data.
    """
    return bridge.call("find_draws_by_texture", _search_params(
        {"texture_name": texture_name}, marker_filter, event_id_min, event_id_max, max_events))



@mcp.tool(
    title="Find draws by resource",
    annotations=ToolAnnotations(
        readOnlyHint=True, idempotentHint=True, openWorldHint=False
    ),
)
def find_draws_by_resource(
    resource_id: str,
    marker_filter: str | None = None,
    event_id_min: int | None = None,
    event_id_max: int | None = None,
    max_events: int | None = None,
) -> dict:
    """
    Find draw calls using a specific resource id (shader, SRV, UAV, render or
    depth target).

    Args:
        resource_id: e.g. "ResourceId::12345" or "12345"
        marker_filter: Only draws under markers containing this text
        event_id_min / event_id_max: Only draws in this event range
        max_events: Refuse if more draws than this would be visited

    Each candidate draw is replayed to read its state. On a device replay that is
    ~1-2s per draw and blocks RenderDoc's UI, so there a marker_filter or event
    range is required and at most max_events draws (default 60) are visited; a
    larger match is refused with its count. Find the range first with
    get_frame_summary / get_draw_calls, which use cached data.
    """
    return bridge.call("find_draws_by_resource", _search_params(
        {"resource_id": resource_id}, marker_filter, event_id_min, event_id_max, max_events))



@mcp.tool(
    title="Get draw call details",
    annotations=ToolAnnotations(
        readOnlyHint=True, idempotentHint=True, openWorldHint=False
    ),
)
def get_draw_call_details(event_id: int) -> dict:
    """
    Get detailed information about a specific draw call.

    Args:
        event_id: The event ID of the draw call to inspect

    Includes vertex/index counts, resource outputs, and other metadata.
    """
    return bridge.call("get_draw_call_details", {"event_id": event_id})


@mcp.tool(
    title="Get action timings",
    annotations=ToolAnnotations(
        readOnlyHint=True, idempotentHint=True, openWorldHint=False
    ),
)
def get_action_timings(
    event_ids: list[int] | None = None,
    marker_filter: str | None = None,
    exclude_markers: list[str] | None = None,
) -> dict:
    """
    Get GPU timing information for actions (draw calls, dispatches, etc.).

    Args:
        event_ids: Optional list of specific event IDs to get timings for.
                   If not specified, returns timings for all actions.
        marker_filter: Only include actions under markers containing this string (partial match).
        exclude_markers: Exclude actions under markers containing these strings.

    Returns timing data including:
    - available: Whether GPU timing counters are supported
    - unit: Time unit (typically "seconds")
    - timings: List of {event_id, name, duration_seconds, duration_ms}
    - total_duration_ms: Sum of all durations
    - count: Number of timing entries

    Note: GPU timing counters may not be available on all hardware/drivers.
    """
    params: dict[str, object] = {}
    if event_ids is not None:
        params["event_ids"] = event_ids
    if marker_filter is not None:
        params["marker_filter"] = marker_filter
    if exclude_markers is not None:
        params["exclude_markers"] = exclude_markers
    return bridge.call("get_action_timings", params)


@mcp.tool(
    title="Get shader info",
    annotations=ToolAnnotations(
        readOnlyHint=True, idempotentHint=True, openWorldHint=False
    ),
)
def get_shader_info(
    event_id: int,
    stage: Literal["vertex", "hull", "domain", "geometry", "pixel", "compute"],
    include_disassembly: bool = True,
    disasm_grep: str | None = None,
    disasm_max_chars: int = 20000,
    include_cbuffer_values: bool = False,
) -> dict:
    """
    Get shader information for a specific stage at a given event.

    Args:
        event_id: The event ID to inspect the shader at
        stage: The shader stage (vertex, hull, domain, geometry, pixel, compute)
        include_disassembly: Return the disassembly (can be tens of KB)
        disasm_grep: Regex; keep only matching disassembly lines (with line numbers),
                     e.g. "u_point_attr|v2f_point_light"
        disasm_max_chars: Truncate the (filtered) disassembly to this many chars
        include_cbuffer_values: Also read every constant block's values. Prefer
                     get_cbuffer_values(), which filters by block/variable.

    Returns disassembly, constant block layout (names), and resource bindings.
    """
    return bridge.call("get_shader_info", {
        "event_id": event_id, "stage": stage,
        "include_disassembly": include_disassembly, "disasm_grep": disasm_grep,
        "disasm_max_chars": disasm_max_chars,
        "include_cbuffer_values": include_cbuffer_values,
    })


@mcp.tool(
    title="Get constant buffer values",
    annotations=ToolAnnotations(
        readOnlyHint=True, idempotentHint=True, openWorldHint=False
    ),
)
def get_cbuffer_values(
    event_id: int,
    stage: Literal["vertex", "hull", "domain", "geometry", "pixel", "compute"],
    block: str | None = None,
    variables: list[str] | None = None,
) -> dict:
    """
    Values of the uniforms / constant buffer variables a shader sees at an event.

    Args:
        event_id: Draw/dispatch event
        stage: Shader stage
        block: Only blocks whose name contains this (case-insensitive),
               e.g. "GlobalParamsBlock1"
        variables: Only these variables (exact names; arrays/structs come whole),
                   e.g. ["u_point_attr", "u_char_dir_color"]

    Works on GL/GLES UBOs and Vulkan/D3D constant buffers. Replays one event.
    """
    params: dict[str, object] = {"event_id": event_id, "stage": stage}
    if block is not None:
        params["block"] = block
    if variables is not None:
        params["variables"] = variables
    return bridge.call("get_cbuffer_values", params)


@mcp.tool(
    title="Get post-VS vertex data",
    annotations=ToolAnnotations(
        readOnlyHint=True, idempotentHint=True, openWorldHint=False
    ),
)
def get_post_vs_data(
    event_id: int,
    first: int = 0,
    count: int = 8,
    attributes: list[str] | None = None,
    summary: bool = True,
    out_path: str | None = None,
) -> dict:
    """
    Vertex shader outputs of a draw, per vertex.

    Args:
        event_id: Draw event
        first / count: Vertex range to list (vertex numbers in the post-VS buffer)
        attributes: Only outputs whose name contains one of these, e.g.
                    ["point_light", "world_position"]
        summary: Also return min/max of each output over all vertices
                 (quick check whether e.g. a lighting term is ever non-zero)
        out_path: Write ALL vertices as CSV to this file (first/count ignored)
                  and return its path

    Use it to check what the VS really computed (positions, interpolants) without
    shader debugging. Replays one event.
    """
    params: dict[str, object] = {"event_id": event_id, "first": first, "count": count,
                                 "summary": summary}
    if attributes is not None:
        params["attributes"] = attributes
    if out_path is not None:
        params["out_path"] = out_path
    return bridge.call("get_post_vs_data", params)


@mcp.tool(
    title="Export mesh",
    annotations=ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False
    ),
)
def export_mesh(event_id: int, out_dir: str, include_inputs: bool = True) -> dict:
    """
    Write a draw's geometry to CSV files in out_dir, as RenderDoc's Mesh Viewer
    shows it: vs_out.csv (post-VS outputs, one row per post-VS vertex),
    vs_out_indices.csv, and with include_inputs vs_in.csv (vertex attributes such
    as position, normal, uv, bone indices/weights) and vs_in_indices.csv (the
    app's own indices, base vertex added), plus meta.json (formats, counts,
    topology).

    Use it for bind pose vs deformed comparisons, skin weight checks, or loading
    the mesh into another tool. Returns the file list and counts, no data.
    """
    return bridge.call("export_mesh", {"event_id": event_id, "out_dir": out_dir,
                                       "include_inputs": include_inputs})


@mcp.tool(
    title="Pick triangle",
    annotations=ToolAnnotations(
        readOnlyHint=True, idempotentHint=True, openWorldHint=False
    ),
)
def pick_triangle(
    event_id: int,
    x: int,
    y: int,
    attributes: list[str] | None = None,
    limit: int = 8,
) -> dict:
    """
    Triangles of a draw that cover a pixel, nearest first.

    Rasterises the post-VS positions in software (viewport transform per API,
    top-left origin as in pick_pixel). For each hit: triangle number, the app's
    vertex indices (`vertices`, i.e. vertex buffer rows) and the post-VS rows,
    barycentrics, w, NDC depth, on-screen winding, and the perspective-correct
    interpolated value of each VS output at the pixel.

    Args:
        attributes: Only interpolate outputs whose name contains one of these
        limit: Max triangles returned

    Answers "which vertices / which part of the mesh is at this pixel" and, with
    get_vertex_inputs / export_mesh, which bones and weights move them.
    """
    params: dict[str, object] = {"event_id": event_id, "x": x, "y": y, "limit": limit}
    if attributes is not None:
        params["attributes"] = attributes
    return bridge.call("pick_triangle", params)


@mcp.tool(
    title="Get sampling state",
    annotations=ToolAnnotations(
        readOnlyHint=True, idempotentHint=True, openWorldHint=False
    ),
)
def get_sampling_state(event_id: int, stages: list[str] | None = None) -> dict:
    """
    Textures each shader stage reads at a draw, with what decides a fetch result:
    shader variable, texture format / size / mips, view mip range, the sampler's
    filters, address modes and LOD range, and on OpenGL RenderDoc's
    texture-completeness list.

    `risks` flags combinations that strict GLES drivers (Mali, PowerVR) treat as
    an incomplete texture (every fetch, texelFetch too, returns (0,0,0,1)) while
    Adreno and desktop drivers accept them, e.g. RGBA32F with LINEAR filtering
    without OES_texture_float_linear, or a mipmapping filter with missing levels.
    RenderDoc's completeness list is NOT the driver's verdict (it stays empty for
    RGBA32F+LINEAR even replaying on a Mali-G71), so an empty list proves nothing.
    To see the affected GPU's real output, replay there
    (open_capture(..., replay_on_device=True)) and compare pixels.

    Args:
        stages: Only these, e.g. ["vertex"]
    """
    params: dict[str, object] = {"event_id": event_id}
    if stages is not None:
        params["stages"] = stages
    return bridge.call("get_sampling_state", params)


@mcp.tool(
    title="Get replay device info",
    annotations=ToolAnnotations(
        readOnlyHint=True, idempotentHint=True, openWorldHint=False
    ),
)
def get_device_info() -> dict:
    """
    API properties of the current replay (API, local vs remote, vendor, driver
    when RenderDoc exposes it). Use it to confirm which driver produced a result.
    """
    return bridge.call("get_device_info")


@mcp.tool(
    title="Pixel history",
    annotations=ToolAnnotations(
        readOnlyHint=True, idempotentHint=True, openWorldHint=False
    ),
)
def pixel_history(
    event_id: int,
    x: int,
    y: int,
    resource_id: str | None = None,
    render_target: int = 0,
    event_id_min: int | None = None,
    event_id_max: int | None = None,
    limit: int = 64,
    include_culled: bool = False,
) -> dict:
    """
    Which events wrote (or tried to write) one texel, and what happened.

    Args:
        event_id: Event whose bound color target is examined (and the history
                  end point); pass resource_id to examine another texture
        x, y: Texel, top-left origin on every API
        render_target: Color target index at event_id when resource_id is not given
        event_id_min / event_id_max: Keep only modifications in this range
        limit: Max modifications returned
        include_culled: Keep draws that didn't cover the texel (backface/view/
                        scissor culled); dropped by default, count reported

    Each entry: event_id, primitive, passed, pre/shader_out/post colors, post depth,
    and failure flags (depthTestFailed, stencilTestFailed, shaderDiscarded, ...).
    Answers "which draw made this pixel" and "why didn't my draw show up here".
    Support depends on the replay API (may be limited on GLES device replay).
    """
    params: dict[str, object] = {"event_id": event_id, "x": x, "y": y,
                                 "render_target": render_target, "limit": limit,
                                 "include_culled": include_culled}
    for k, v in (("resource_id", resource_id), ("event_id_min", event_id_min),
                 ("event_id_max", event_id_max)):
        if v is not None:
            params[k] = v
    return bridge.call("pixel_history", params)


@mcp.tool(
    title="Get render state",
    annotations=ToolAnnotations(
        readOnlyHint=True, idempotentHint=True, openWorldHint=False
    ),
)
def get_render_state(event_id: int) -> dict:
    """
    Fixed-function state at a draw: depth (test/write/func), stencil (ops, ref,
    masks per face), rasterizer (cull, front face, fill, depth bias/clamp) and
    blend per bound color target (enable, src/dst factors, op, write mask),
    read from the API-specific pipeline (GL/GLES, Vulkan, D3D11, D3D12).

    Alpha testing is a shader discard on modern APIs: check the pixel shader
    with get_shader_info(disasm_grep="discard|Kill") for that.
    """
    return bridge.call("get_render_state", {"event_id": event_id})


@mcp.tool(
    title="Get resource usage",
    annotations=ToolAnnotations(
        readOnlyHint=True, idempotentHint=True, openWorldHint=False
    ),
)
def get_resource_usage(
    resource_id: str | None = None,
    name: str | None = None,
    event_id_min: int | None = None,
    event_id_max: int | None = None,
    limit: int = 200,
) -> dict:
    """
    Every event that uses a resource and how (VS/PS resource, color target,
    depth target, copy src/dst, clear, ...), from the capture's usage table.

    No per-draw replay, so it is fast even on a device replay; prefer it over
    find_draws_by_texture / find_draws_by_resource.

    Args:
        resource_id: e.g. "ResourceId::821002"
        name: Or match resources whose name contains this (max 20 resources),
              e.g. "car_1005006_2001a"
        event_id_min / event_id_max: Restrict to an event range
        limit: Max usage rows per resource
    """
    params: dict[str, object] = {"limit": limit}
    for k, v in (("resource_id", resource_id), ("name", name),
                 ("event_id_min", event_id_min), ("event_id_max", event_id_max)):
        if v is not None:
            params[k] = v
    return bridge.call("get_resource_usage", params)


@mcp.tool(
    title="Debug pixel shader",
    annotations=ToolAnnotations(
        readOnlyHint=True, idempotentHint=True, openWorldHint=False
    ),
)
def debug_pixel(
    event_id: int,
    x: int,
    y: int,
    variables: list[str] | None = None,
    track: bool = False,
    max_steps: int = 100000,
    stop_at_instruction: int | None = None,
    stop_at_line: int | None = None,
) -> dict:
    """
    Run RenderDoc's shader debugger on the pixel shader of a draw at one pixel
    and return the last value of each shader variable.

    Args:
        variables: Only variables whose name contains one of these
                   (recommended; a full trace can be huge)
        track: Also return the last 20 changes of each requested variable
        max_steps: Stop after this many debugger steps
        stop_at_instruction: Stop the first time execution reaches this
                    disassembly instruction index; values are as of that point
        stop_at_line: Same, for a source line (needs a capture with shader source)

    Returns source_values (source variable names, when the shader has debug
    info) and debug_values (raw names such as _75, matching the disassembly).
    Without `variables` only the available names are listed. Cancel a long run
    with cancel_request(); partial values come back with cancelled=true.

    Needs an API/replay with shader debugging (D3D11/D3D12/Vulkan local replay).
    OpenGL/GLES and device replays usually report it as unsupported.
    """
    params: dict[str, object] = {"event_id": event_id, "x": x, "y": y,
                                 "track": track, "max_steps": max_steps}
    if variables is not None:
        params["variables"] = variables
    for k, v in (("stop_at_instruction", stop_at_instruction), ("stop_at_line", stop_at_line)):
        if v is not None:
            params[k] = v
    return bridge.call("debug_pixel", params)


@mcp.tool(
    title="Debug vertex shader",
    annotations=ToolAnnotations(
        readOnlyHint=True, idempotentHint=True, openWorldHint=False
    ),
)
def debug_vertex(
    event_id: int,
    vertex: int,
    instance: int = 0,
    index: int | None = None,
    variables: list[str] | None = None,
    track: bool = False,
    max_steps: int = 100000,
    stop_at_instruction: int | None = None,
    stop_at_line: int | None = None,
) -> dict:
    """
    Run the shader debugger on the vertex shader for one vertex.

    Args:
        vertex: Vertex number (as in get_post_vs_data)
        index: Index-buffer value for that vertex, if different from vertex
        variables / track / max_steps / stop_at_*: as in debug_pixel

    Same API limits as debug_pixel.
    """
    params: dict[str, object] = {"event_id": event_id, "vertex": vertex,
                                 "instance": instance, "track": track,
                                 "max_steps": max_steps}
    if index is not None:
        params["index"] = index
    if variables is not None:
        params["variables"] = variables
    for k, v in (("stop_at_instruction", stop_at_instruction), ("stop_at_line", stop_at_line)):
        if v is not None:
            params[k] = v
    return bridge.call("debug_vertex", params)


@mcp.tool(
    title="Compare textures between events",
    annotations=ToolAnnotations(
        readOnlyHint=False, idempotentHint=True, openWorldHint=False
    ),
)
def compare_textures(
    event_a: int,
    event_b: int,
    out_dir: str,
    resource_id: str | None = None,
    render_target: int = 0,
    region: list[int] | None = None,
    scale: int = 1,
    threshold: int = 4,
) -> dict:
    """
    Save the same texture after two events and diff them: which pixels a range
    of draws changed (e.g. what an outline pass actually drew).

    Args:
        event_a / event_b: The two events (e.g. just before and after a pass)
        out_dir: Folder for a.png, b.png, diff.png (amplified |b-a|) and
                 side_by_side.png (a | b | diff)
        resource_id: Texture to compare; default the color target of event_b
        render_target: Color target index when resource_id is not given
        region: [x, y, w, h] crop (texels) before diffing
        scale: Integer upscale of the written crops (nearest), for small regions
        threshold: Per-channel difference (0-255) counted as a change

    Returns changed pixel count, bounding box of the change and max difference.
    """
    import os
    from PIL import Image, ImageChops

    os.makedirs(out_dir, exist_ok=True)
    pa = os.path.join(out_dir, "a_%d.png" % event_a)
    pb = os.path.join(out_dir, "b_%d.png" % event_b)
    rid = resource_id
    if rid is None:
        info = bridge.call("save_texture", {"event_id": event_b, "path": pb,
                                            "render_target": render_target})
        rid = info.get("texture") if isinstance(info, dict) else None
    else:
        bridge.call("save_texture", {"event_id": event_b, "path": pb, "resource_id": rid})
    params_a: dict[str, object] = {"event_id": event_a, "path": pa}
    if rid:
        params_a["resource_id"] = rid
    else:
        params_a["render_target"] = render_target
    bridge.call("save_texture", params_a)

    a = Image.open(pa).convert("RGB")
    b = Image.open(pb).convert("RGB")
    if a.size != b.size:
        raise ValueError("Sizes differ: %s vs %s" % (a.size, b.size))
    if region:
        x, y, w, h = region
        a = a.crop((x, y, x + w, y + h))
        b = b.crop((x, y, x + w, y + h))
    diff = ImageChops.difference(a, b)
    mask = diff.convert("L").point(lambda v: 255 if v >= threshold else 0)
    changed = mask.histogram()[255]
    bbox = mask.getbbox()
    max_delta = max(hi for _, hi in diff.getextrema())
    amplified = diff.point(lambda v: min(255, v * 8))
    if scale and scale > 1:
        size = (a.width * scale, a.height * scale)
        a, b, amplified = (im.resize(size, Image.NEAREST) for im in (a, b, amplified))
    sbs = Image.new("RGB", (a.width * 3, a.height))
    for i, im in enumerate((a, b, amplified)):
        sbs.paste(im, (i * a.width, 0))
    paths = {
        "a": pa, "b": pb,
        "diff": os.path.join(out_dir, "diff_%d_%d.png" % (event_a, event_b)),
        "side_by_side": os.path.join(out_dir, "sbs_%d_%d.png" % (event_a, event_b)),
    }
    amplified.save(paths["diff"])
    sbs.save(paths["side_by_side"])
    offset = (region[0], region[1]) if region else (0, 0)
    return {
        "resource_id": rid, "size": [a.width // max(scale, 1), a.height // max(scale, 1)],
        "changed_pixels": changed,
        "changed_bbox": ([bbox[0] + offset[0], bbox[1] + offset[1],
                          bbox[2] + offset[0], bbox[3] + offset[1]] if bbox else None),
        "max_channel_delta": max_delta,
        "files": paths,
    }


@mcp.tool(
    title="Get vertex inputs",
    annotations=ToolAnnotations(readOnlyHint=True, idempotentHint=True, openWorldHint=False),
)
def get_vertex_inputs(event_id: int) -> dict:
    """
    Vertex input layout of a draw: each attribute's name, channel count,
    per-channel byte width and type, format name, byte offset, source buffer and
    per-instance flag; vertex buffer strides; index format (uint16/uint32);
    primitive topology.
    """
    return bridge.call("get_vertex_inputs", {"event_id": event_id})


@mcp.tool(
    title="Get bound resources",
    annotations=ToolAnnotations(readOnlyHint=True, idempotentHint=True, openWorldHint=False),
)
def get_bound_resources(event_id: int, stages: list[str] | None = None) -> dict:
    """
    What each shader stage reads and writes at a draw (slot, shader variable
    name, resource name, format, size, mips), its constant block names, and the
    color/depth targets (name, format, size).

    Args:
        stages: Only these, e.g. ["pixel"]
    """
    params: dict[str, object] = {"event_id": event_id}
    if stages is not None:
        params["stages"] = stages
    return bridge.call("get_bound_resources", params)


@mcp.tool(
    title="Describe draw",
    annotations=ToolAnnotations(readOnlyHint=True, idempotentHint=True, openWorldHint=False),
)
def describe_draw(event_id: int) -> dict:
    """
    Compact summary of one draw in a single replay: action (name, marker path,
    counts), vertex inputs, bound resources and targets, and one line per
    fixed-function state (depth, stencil, raster, blend per target).

    Built from the same code as get_vertex_inputs / get_bound_resources /
    get_render_state; use those for the full detail of one part. A part that
    fails is reported under "errors" and the rest is still returned.
    """
    return bridge.call("describe_draw", {"event_id": event_id})


@mcp.tool(
    title="Label draws",
    annotations=ToolAnnotations(readOnlyHint=True, idempotentHint=True, openWorldHint=False),
)
def label_draws(
    event_id_min: int | None = None,
    event_id_max: int | None = None,
    limit: int = 500,
) -> dict:
    """
    Draws/dispatches in an event range with a readable label: the asset
    textures (file names) each one samples. Meant for captures without debug
    markers (typical on GLES), to find "the car draw" without replaying draws.

    Uses the capture's usage table, built once per capture and cached; the
    first call on a device replay can take a while (see get_request_progress,
    cancel with cancel_request).
    """
    params: dict[str, object] = {"limit": limit}
    if event_id_min is not None:
        params["event_id_min"] = event_id_min
    if event_id_max is not None:
        params["event_id_max"] = event_id_max
    return bridge.call("label_draws", params)


@mcp.tool(
    title="Get texture stats",
    annotations=ToolAnnotations(readOnlyHint=True, idempotentHint=True, openWorldHint=False),
)
def get_texture_stats(
    event_id: int,
    resource_id: str | None = None,
    render_target: int = 0,
    depth: bool = False,
    mip: int = 0,
    slice: int = 0,
    region: list[int] | None = None,
    bins: int = 16,
) -> dict:
    """
    Value statistics of a texture right after an event, without pixel data:
    per-channel min/max and histogram (GPU, whole subresource), and mean plus
    NaN/Inf counts over `region` (CPU, sampled; supported for 8/16/32-bit
    regular formats and R11G11B10).

    Args:
        resource_id / render_target / depth: Which texture (default color target 0)
        region: [x, y, w, h] for mean and NaN/Inf
        bins: Histogram buckets per channel

    Use the min/max as black_point/white_point in save_texture to view depth or
    HDR data.
    """
    params: dict[str, object] = {"event_id": event_id, "render_target": render_target,
                                 "depth": depth, "mip": mip, "slice": slice, "bins": bins}
    if resource_id is not None:
        params["resource_id"] = resource_id
    if region is not None:
        params["region"] = region
    return bridge.call("get_texture_stats", params)


@mcp.tool(
    title="Get request progress",
    annotations=ToolAnnotations(readOnlyHint=True, idempotentHint=False, openWorldHint=False),
)
def get_request_progress() -> dict:
    """
    Progress of the RenderDoc request currently running (or the last one):
    method, done/total, elapsed seconds, state (running/done/cancelled/failed).
    Answers immediately even while a long request is running.
    """
    from .bridge.client import read_progress
    return read_progress()


@mcp.tool(
    title="Cancel request",
    annotations=ToolAnnotations(readOnlyHint=False, idempotentHint=True, openWorldHint=False),
)
def cancel_request() -> dict:
    """
    Ask the running long request (draw search, label_draws, texture stats,
    shader debugging, post-VS summary) to stop at its next step. It returns
    what it has so far with cancelled=true. Requests that are a single RenderDoc
    call (opening a capture, one replay) can't be interrupted.
    """
    from .bridge.client import request_cancel
    return request_cancel()


@mcp.tool(
    title="Get buffer contents",
    annotations=ToolAnnotations(
        readOnlyHint=True, idempotentHint=True, openWorldHint=False
    ),
)
def get_buffer_contents(
    resource_id: str,
    offset: int = 0,
    length: int = 0,
    out_path: str | None = None,
) -> dict:
    """
    Read the contents of a buffer resource.

    Args:
        resource_id: The resource ID of the buffer to read
        offset: Byte offset to start reading from (default: 0)
        length: Number of bytes to read, 0 for entire buffer (default: 0)
        out_path: Write the raw bytes to this file and return its path instead
                  of base64 (use it for anything bigger than a few KB)

    Returns buffer data as base64-encoded bytes along with metadata.
    """
    params: dict[str, object] = {"resource_id": resource_id, "offset": offset,
                                 "length": length}
    if out_path is not None:
        params["out_path"] = out_path
    return bridge.call("get_buffer_contents", params)


@mcp.tool(
    title="Get texture info",
    annotations=ToolAnnotations(
        readOnlyHint=True, idempotentHint=True, openWorldHint=False
    ),
)
def get_texture_info(
    resource_id: str | None = None,
    event_id: int | None = None,
    render_target: int = 0,
    depth: bool = False,
) -> dict:
    """
    Texture metadata (no pixel data).

    Pick the texture by resource_id, or by event_id plus render_target / depth
    for a target bound at that event.

    Returns name, size, array/mips (with per-mip sizes), dimension, cubemap, MSAA,
    byte size, usage_flags (ShaderRead / ColorTarget / DepthTarget /
    ShaderReadWrite / SwapBuffer) and format_info: compressed, family (BC / ETC2 /
    EAC / ASTC / regular / packed / depth_stencil), block size, srgb, bgra_order,
    channels, channel_bytes, channel_type.

    For value statistics use get_texture_stats.
    """
    params: dict[str, object] = {"render_target": render_target, "depth": depth}
    if resource_id is not None:
        params["resource_id"] = resource_id
    if event_id is not None:
        params["event_id"] = event_id
    return bridge.call("get_texture_info", params)


@mcp.tool(
    title="Get texture data",
    annotations=ToolAnnotations(
        readOnlyHint=True, idempotentHint=True, openWorldHint=False
    ),
)
def get_texture_data(
    resource_id: str,
    mip: int = 0,
    slice: int = 0,
    sample: int = 0,
    depth_slice: int | None = None,
) -> dict:
    """
    Read the pixel data of a texture resource.

    Args:
        resource_id: The resource ID of the texture to read
        mip: Mip level to retrieve (default: 0)
        slice: Array slice or cube face index (default: 0)
               For cube maps: 0=X+, 1=X-, 2=Y+, 3=Y-, 4=Z+, 5=Z-
        sample: MSAA sample index (default: 0)
        depth_slice: For 3D textures only, extract a specific depth slice (default: None = full volume)
                     When specified, returns only the 2D slice at that depth index

    Returns texture pixel data as base64-encoded bytes along with metadata
    including dimensions at the requested mip level and format information.
    """
    params = {"resource_id": resource_id, "mip": mip, "slice": slice, "sample": sample}
    if depth_slice is not None:
        params["depth_slice"] = depth_slice
    return bridge.call("get_texture_data", params)


@mcp.tool(
    title="Get pipeline state",
    annotations=ToolAnnotations(
        readOnlyHint=True, idempotentHint=True, openWorldHint=False
    ),
)
def get_pipeline_state(
    event_id: int,
    stages: list[str] | None = None,
    include_cbuffer_layout: bool = False,
) -> dict:
    """
    Get the graphics pipeline state at a specific event.

    Args:
        event_id: The event ID to get pipeline state at
        stages: Only these stages, e.g. ["vertex", "pixel"]
        include_cbuffer_layout: List every variable of every constant block (large);
                                values come from get_cbuffer_values()

    Returns detailed pipeline state including:
    - Bound shaders with entry points for each stage
    - Shader resources (SRVs): textures and buffers with dimensions, format, slot, name
    - UAVs (RWTextures/RWBuffers): resource details with dimensions and format
    - Samplers: addressing modes, filter settings, LOD parameters
    - Constant buffers: slot, size, variable count
    - Render targets and depth target
    - Viewports and input assembly state
    """
    params: dict[str, object] = {"event_id": event_id,
                                 "include_cbuffer_layout": include_cbuffer_layout}
    if stages is not None:
        params["stages"] = stages
    return bridge.call("get_pipeline_state", params)


@mcp.tool(
    title="List captures",
    annotations=ToolAnnotations(
        readOnlyHint=True, idempotentHint=True, openWorldHint=True
    ),
)
def list_captures(directory: str) -> dict:
    """
    List the .rdc files in a directory, newest first.

    Use it to find a capture a program on this PC just wrote with its own capture
    command or button (compare modified_time with when you triggered it).

    Args:
        directory: The directory path to search for capture files

    Returns a list of capture files with their metadata including:
    - filename: The capture file name
    - path: Full path to the file
    - size_bytes: File size in bytes
    - modified_time: Last modified timestamp (ISO format)
    """
    return bridge.call("list_captures", {"directory": directory})


@mcp.tool(
    title="Open capture",
    annotations=ToolAnnotations(
        readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=True
    ),
)
def open_capture(
    capture_path: str,
    keep_previous: bool = True,
    timeout_seconds: float = 600.0,
    replay_on_device: bool = False,
) -> dict:
    """
    Open a capture file on this PC in RenderDoc for replay and analysis.

    By default needs RenderDoc's Local replay context (use_local_context()).
    replay_on_device=True with a device context (connect_device()) copies the
    file to that device and replays it there - for GLES captures saved from a
    phone, which usually can't replay on a PC, or to replay another phone's
    capture on a different GPU.
    Replaces the open capture; keep_previous first saves an unsaved temporary
    one to %TEMP%\\renderdoc_mcp\\captures. Prompts RenderDoc raises are closed
    and reported in steps.dialogs_closed.

    Args:
        capture_path: Full path to the .rdc file
        keep_previous: Save the currently open temporary capture before replacing it
        timeout_seconds: How long to wait for loading (device replays take minutes)
        replay_on_device: Replay on the current device context instead of locally
    """
    return bridge.call(
        "open_capture",
        {"capture_path": capture_path, "keep_previous": keep_previous,
         "timeout_seconds": timeout_seconds, "replay_on_device": replay_on_device},
        timeout=float(timeout_seconds) + 60.0,
    )


@mcp.tool(
    title="Use local replay context",
    annotations=ToolAnnotations(
        readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False
    ),
)
def use_local_context(timeout_seconds: float = 30.0) -> dict:
    """
    Switch RenderDoc's replay context to Local and stop keeping a device.

    Same as choosing "Local" in RenderDoc's Replay Context menu. Needed before
    launching, attaching to or opening captures of programs on this PC. RenderDoc
    closes the open capture and the Live Capture windows of other hosts while
    switching; if an unsaved capture's prompt blocks it, the prompt is closed and
    the switch is reported as failed (save it, e.g. open_live_capture's
    save_capture_path, or close it first). connect_device() goes back to a device.
    """
    return bridge.call("use_local_context", {"timeout_seconds": timeout_seconds},
                       timeout=float(timeout_seconds) + 60.0)


@mcp.tool(
    title="List devices",
    annotations=ToolAnnotations(
        readOnlyHint=True, idempotentHint=True, openWorldHint=True
    ),
)
def list_devices() -> dict:
    """
    List the devices RenderDoc knows (its Remote Host list) and their status.

    Each entry has the `url` to pass to other tools (e.g. "adb://338c3cfb"),
    `server_running` (RenderDoc's server is up on the device), `connected`
    (RenderDoc's replay context is on it) and `running_target_idents` (programs
    on the device that can be attached to). `replay_context` is RenderDoc's
    current context (None = local). `local_running_target_idents` lists
    programs on this PC that can be attached to with attach(host="localhost").

    Read-only: status checks ping without taking any connection.
    """
    return bridge.call("list_devices", timeout=120.0)


@mcp.tool(
    title="Connect device",
    annotations=ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True
    ),
)
def connect_device(
    url: str | None = None,
    start_server: bool = False,
    timeout_seconds: float = 60.0,
) -> dict:
    """
    Switch RenderDoc's replay context to a device and keep it there.

    This is what picking the device in RenderDoc's "Replay Context" chooser does.
    Afterwards the extension watches the context and, if it drops, asks RenderDoc
    to reconnect (with backoff). It never opens a connection of its own.

    Args:
        url: Device url from list_devices(). Omit to keep RenderDoc's current
             device, or to pick the only device whose server is running.
        start_server: If RenderDoc's server is not running on the device, let
                      RenderDoc start it. Off by default because it brings
                      renderdoccmd to the foreground on the device.
        timeout_seconds: How long to wait for RenderDoc to switch

    Switching the context closes the capture that is open in RenderDoc.
    """
    params: dict[str, object] = {
        "start_server": start_server,
        "timeout_seconds": timeout_seconds,
    }
    if url is not None:
        params["url"] = url
    return bridge.call("connect_device", params, timeout=float(timeout_seconds) + 60.0)


@mcp.tool(
    title="Stop keeping device",
    annotations=ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False
    ),
)
def disconnect_device(stop_server: bool = False, url: str | None = None) -> dict:
    """
    Stop keeping RenderDoc's replay context on the device.

    Only stops the auto-reconnect; RenderDoc's current context is left as is.

    Args:
        stop_server: Also force-stop renderdoccmd on the device (adb), which
                     otherwise keeps running in the foreground there
        url: Device for stop_server ("adb://<serial>"); default the device that
             was kept or RenderDoc's current context
    """
    before = None
    if stop_server and url is None:
        try:
            before = bridge.call("get_device_status")
        except Exception:
            before = None
    result = bridge.call("disconnect_device")
    if stop_server:
        target = url
        if target is None and isinstance(before, dict):
            target = before.get("url") or before.get("kept_connected") or before.get("replay_context")
        result["stop_server"] = _stop_renderdoccmd(target)
    return result


def _adb_path() -> str:
    import os
    import shutil

    for env in ("ADB", "RENDERDOC_MCP_ADB"):
        if os.environ.get(env):
            return os.environ[env]
    for root in (os.environ.get("ANDROID_SDK_ROOT"), os.environ.get("ANDROID_HOME")):
        if root:
            cand = os.path.join(root, "platform-tools", "adb.exe" if os.name == "nt" else "adb")
            if os.path.exists(cand):
                return cand
    return shutil.which("adb") or "adb"


def _stop_renderdoccmd(target: object) -> dict:
    import subprocess

    serial = None
    if isinstance(target, str) and target.startswith("adb://"):
        serial = target[len("adb://"):].strip("/")
    if not serial:
        return {"ok": False, "error": "no adb device url to stop (pass url='adb://<serial>')"}
    adb = _adb_path()
    out = {"serial": serial, "adb": adb, "stopped": []}
    for pkg in ("org.renderdoc.renderdoccmd.arm64", "org.renderdoc.renderdoccmd.arm32"):
        try:
            r = subprocess.run([adb, "-s", serial, "shell", "am", "force-stop", pkg],
                               capture_output=True, text=True, timeout=20)
            if r.returncode == 0:
                out["stopped"].append(pkg)
            elif r.stderr.strip():
                out.setdefault("errors", []).append("%s: %s" % (pkg, r.stderr.strip()))
        except Exception as e:  # adb missing, device gone
            out.setdefault("errors", []).append("%s: %s" % (pkg, e))
    out["ok"] = bool(out["stopped"])
    return out


@mcp.tool(
    title="Get device status",
    annotations=ToolAnnotations(
        readOnlyHint=True, idempotentHint=True, openWorldHint=False
    ),
)
def get_device_status() -> dict:
    """
    Report the device / replay-context state.

    `status` is "connected", "reconnecting" (context dropped, RenderDoc is being
    asked to reconnect) or "disconnected" (not keeping any device).
    `replay_context` is RenderDoc's actual current context.
    """
    return bridge.call("get_device_status")


@mcp.tool(
    title="Android launch",
    annotations=ToolAnnotations(
        readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=True
    ),
)
def android_launch(
    package: str,
    activity: str | None = None,
    intent_args: str | None = None,
    host: str | None = None,
) -> dict:
    """
    Launch an Android app through RenderDoc's Launch Application dialog.

    RenderDoc launches on its current replay context, so call connect_device()
    first. The app is (re)started by RenderDoc and a Live Capture window opens
    for it. Nothing is captured; call capture() when ready.

    Args:
        package: Package name, e.g. "com.example.game"
        activity: Optional activity; RenderDoc resolves the launcher activity
        intent_args: Intent arguments appended to `am start`, e.g.
                     '--es level 3 --ez benchmark true' (Android apps take no
                     process command line)
        host: Device url; defaults to RenderDoc's current replay context

    Use attach() instead when the app is already running under RenderDoc.
    """
    params: dict[str, object] = {"package": package}
    if activity is not None:
        params["activity"] = activity
    if intent_args is not None:
        params["intent_args"] = intent_args
    if host is not None:
        params["host"] = host
    return bridge.call("android_launch", params, timeout=150.0)


@mcp.tool(
    title="Launch desktop program",
    annotations=ToolAnnotations(
        readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=True
    ),
)
def launch(
    executable: str,
    working_directory: str | None = None,
    command_line: str | None = None,
) -> dict:
    """
    Launch a desktop program through RenderDoc's Launch Application dialog.

    Requires RenderDoc's local replay context (use android_launch for a device).
    A Live Capture window opens for it; nothing is captured until capture().

    Args:
        executable: Path to the program
        working_directory: Defaults to the executable's folder
        command_line: Program arguments
    """
    params: dict[str, object] = {"executable": executable}
    if working_directory is not None:
        params["working_directory"] = working_directory
    if command_line is not None:
        params["command_line"] = command_line
    return bridge.call("launch", params, timeout=150.0)


@mcp.tool(
    title="Attach to running app",
    annotations=ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True
    ),
)
def attach(
    target: str,
    host: str | None = None,
    timeout_seconds: float = 90.0,
) -> dict:
    """
    Attach RenderDoc to an app that is already running under RenderDoc.

    Drives Tools > Attach to Running Instance: selects the app under the device
    and presses "Connect to App", which opens the Live Capture window. If a
    connected Live Capture window for the app already exists it is reused.

    Args:
        target: Package / process name as listed, e.g. "com.example.game" or "Game.exe"
        host: Device url, or "localhost" for a program on this PC; defaults to the
              kept device / current replay context
        timeout_seconds: Upper bound for the whole dialog interaction

    Fails (and says why, with the dialog's contents) when the app is not listed
    under the host, e.g. it isn't running under RenderDoc; android_launch() /
    launch() start it. Call this again to recover after the window disconnects.
    """
    params: dict[str, object] = {
        "target": target,
        "timeout_seconds": timeout_seconds,
    }
    if host is not None:
        params["host"] = host
    return bridge.call("attach", params, timeout=float(timeout_seconds) + 60.0)


@mcp.tool(
    title="Capture frame",
    annotations=ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True
    ),
)
def capture(
    num_frames: int = 1,
    frame_number: int | None = None,
    delay_seconds: float | None = None,
    timeout_seconds: float = 60.0,
) -> dict:
    """
    Capture in RenderDoc's Live Capture window and wait for the snapshot.

    Presses the window's capture button (as clicking it does). The snapshot
    (thumbnail) appears in that window. This does not open it; use
    open_live_capture() for that.

    Args:
        num_frames: Frames to capture (default 1)
        frame_number: Use "Capture Specific Frame(s)" at this frame instead
        delay_seconds: Use "Capture After Delay" instead
        timeout_seconds: How long to wait for the snapshot

    Fails with the window's status when it is not connected (e.g. the app
    exited); attach() again or relaunch.
    """
    params: dict[str, object] = {
        "num_frames": num_frames,
        "timeout_seconds": timeout_seconds,
    }
    if frame_number is not None:
        params["frame_number"] = frame_number
    if delay_seconds is not None:
        params["delay_seconds"] = delay_seconds
    wait = float(timeout_seconds) + float(delay_seconds or 0) + 30.0
    return bridge.call("capture", params, timeout=wait)


@mcp.tool(
    title="List snapshots",
    annotations=ToolAnnotations(
        readOnlyHint=True, idempotentHint=True, openWorldHint=False
    ),
)
def list_live_captures() -> dict:
    """
    List the snapshots in RenderDoc's Live Capture windows.

    Each snapshot has `id` ("mcp-N" if this server captured it, None if taken by
    hand), `frame`, `label` and `is_open` (it is the capture currently loaded for
    analysis). Pass id or index to open_live_capture().
    """
    return bridge.call("list_live_captures")


@mcp.tool(
    title="Open snapshot",
    annotations=ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True
    ),
)
def open_live_capture(
    snapshot_id: str | None = None,
    index: int | None = None,
    keep_previous: bool = True,
    save_capture_path: str | None = None,
    timeout_seconds: float = 600.0,
) -> dict:
    """
    Open a snapshot from the Live Capture window, as clicking it does.

    Device snapshots replay on the device, shown and debuggable in RenderDoc;
    RenderDoc's replay context must be that device (connect_device). After this
    the analysis tools read the opened capture.

    Choosing the snapshot: pass snapshot_id (the "mcp-N" id capture() returned),
    or index for one taken by hand. With neither, the newest snapshot captured
    by this server is opened. list_live_captures() shows ids and which snapshot
    is currently open; reopening the open one is a no-op.

    OpenGL ES captures replaying on a device are slow to open (minutes for a
    ~90 MB frame), hence the long default timeout.

    Args:
        snapshot_id: Snapshot id from capture() / list_live_captures()
        index: Snapshot row in the window (negative counts from the end)
        keep_previous: If the capture currently open is an unsaved snapshot,
                       save it locally first (to %TEMP%\\renderdoc_mcp\\captures)
                       so RenderDoc doesn't stop to ask "Save this capture?".
                       False answers that question with Cancel, so the open
                       fails if RenderDoc asks.
        save_capture_path: Also save the opened snapshot to this local .rdc
        timeout_seconds: How long to wait for the capture to load
    """
    params: dict[str, object] = {
        "keep_previous": keep_previous,
        "timeout_seconds": timeout_seconds,
    }
    if snapshot_id is not None:
        params["snapshot_id"] = snapshot_id
    if index is not None:
        params["index"] = index
    if save_capture_path is not None:
        params["save_capture_path"] = save_capture_path
    return bridge.call("open_live_capture", params, timeout=float(timeout_seconds) + 120.0)


@mcp.tool(
    title="Get launch status",
    annotations=ToolAnnotations(
        readOnlyHint=True, idempotentHint=True, openWorldHint=False
    ),
)
def get_launch_status() -> dict:
    """
    The app this server is driving and the state of its Live Capture window
    (connection status, whether capture is possible, snapshots).
    """
    return bridge.call("get_launch_status")


@mcp.tool(
    title="Get shader source",
    annotations=ToolAnnotations(
        readOnlyHint=True, idempotentHint=True, openWorldHint=False
    ),
)
def get_shader_source(
    event_id: int,
    stage: Literal["vertex", "hull", "domain", "geometry", "pixel", "compute"],
    out_path: str | None = None,
) -> dict:
    """
    The editable source RenderDoc has for the shader bound at an event.

    Returns the source files embedded in the capture (e.g. the app's GLSL), their
    encoding, the shader id, and whether this replay can compile that encoding
    (`editable`). This is what RenderDoc's "Edit" opens. Replays one event.

    Args:
        out_path: Write the source to this file (several files: this folder) and
                  return its path instead of the text. Use it for big shaders.
    """
    params: dict[str, object] = {"event_id": event_id, "stage": stage}
    if out_path is not None:
        params["out_path"] = out_path
    return bridge.call("get_shader_source", params)


@mcp.tool(
    title="Replace shader",
    annotations=ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False
    ),
)
def replace_shader(
    event_id: int,
    stage: Literal["vertex", "hull", "domain", "geometry", "pixel", "compute"],
    source: str | None = None,
    source_path: str | None = None,
    patch: list[dict] | None = None,
) -> dict:
    """
    Compile edited source and use it instead of the shader bound at an event.

    Same as editing the shader in RenderDoc and pressing Apply: BuildTargetShader,
    ReplaceResource, and RegisterReplacement so RenderDoc's UI shows and renders
    the edit. Affects every draw using that shader, in the replay only (never the
    app). Compile errors are returned and nothing is replaced. Undo with
    revert_shader(). Verify with pick_pixel() / save_texture().

    Give exactly one of:
        source: Full edited source, in the encoding get_shader_source() reported
        source_path: A file holding the full edited source
        patch: In-place edits of the ORIGINAL source, applied in order:
               [{"find": "texture(s, uv)", "replace": "textureLod(s, uv, 0.0)",
                 "count": 1}]   # count: exact matches expected, or "all"
               A find that matches a different number of times fails and nothing
               is compiled. Line endings are normalised. Patches always start
               from the original, so re-patching does not stack edits.

    Args:
        event_id: An event where the shader is bound
        stage: Shader stage
    """
    params: dict[str, object] = {"event_id": event_id, "stage": stage}
    if source is not None:
        params["source"] = source
    if source_path is not None:
        params["source_path"] = source_path
    if patch is not None:
        params["patch"] = patch
    return bridge.call("replace_shader", params)


@mcp.tool(
    title="Revert shader",
    annotations=ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False
    ),
)
def revert_shader(
    event_id: int | None = None,
    stage: Literal["vertex", "hull", "domain", "geometry", "pixel", "compute"] | None = None,
    shader_id: str | None = None,
    revert_all: bool = False,
) -> dict:
    """
    Undo replace_shader(): pass event_id + stage, the original shader_id, or
    revert_all=True.
    """
    params: dict[str, object] = {"revert_all": revert_all}
    if event_id is not None:
        params["event_id"] = event_id
    if stage is not None:
        params["stage"] = stage
    if shader_id is not None:
        params["shader_id"] = shader_id
    return bridge.call("revert_shader", params)


@mcp.tool(
    title="List shader edits",
    annotations=ToolAnnotations(
        readOnlyHint=True, idempotentHint=True, openWorldHint=False
    ),
)
def list_shader_edits() -> dict:
    """Shader replacements currently made by this server."""
    return bridge.call("list_shader_edits")


@mcp.tool(
    title="Pick pixel",
    annotations=ToolAnnotations(
        readOnlyHint=True, idempotentHint=True, openWorldHint=False
    ),
)
def pick_pixel(
    event_id: int,
    x: int,
    y: int,
    resource_id: str | None = None,
    render_target: int = 0,
    mip: int = 0,
    slice: int = 0,
) -> dict:
    """
    Value of one texel as it is right after an event.

    Defaults to color target `render_target` bound at that event; pass
    resource_id for any other texture. Replays one event, so it is cheap on a
    device. Coordinates are in texels of the chosen mip.
    """
    params: dict[str, object] = {
        "event_id": event_id, "x": x, "y": y,
        "render_target": render_target, "mip": mip, "slice": slice,
    }
    if resource_id is not None:
        params["resource_id"] = resource_id
    return bridge.call("pick_pixel", params)


@mcp.tool(
    title="Save texture",
    annotations=ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True
    ),
)
def save_texture(
    event_id: int,
    path: str,
    resource_id: str | None = None,
    render_target: int = 0,
    depth: bool = False,
    mip: int = 0,
    slice: int = 0,
    channel: Literal["r", "g", "b", "a"] | None = None,
    black_point: float | None = None,
    white_point: float | None = None,
    keep_alpha: bool = False,
    region: list[int] | None = None,
    scale: int = 1,
) -> dict:
    """
    Save a texture as it is right after an event to a local image file.

    Args:
        event_id: Event after which the texture is read
        path: Output file; type from the extension (.png .jpg .bmp .tga .dds .hdr .exr)
        resource_id: Any texture; default the color target `render_target` at the event
        depth: Save the depth target bound at the event instead
        channel: Save one channel as grayscale ("a" for alpha masks)
        black_point / white_point: Value range mapped to black..white (e.g. depth
                     0.95..1.0, HDR 0..8); see get_texture_stats for the range
        keep_alpha: Keep alpha (default: discarded)
        region: [x, y, w, h] crop of the saved image (PNG/JPG/BMP/TGA only)
        scale: Integer nearest-neighbour upscale of the crop, for small regions
    """
    params: dict[str, object] = {
        "event_id": event_id, "path": path, "render_target": render_target,
        "mip": mip, "slice": slice, "depth": depth, "keep_alpha": keep_alpha,
    }
    for k, v in (("resource_id", resource_id), ("channel", channel),
                 ("black_point", black_point), ("white_point", white_point)):
        if v is not None:
            params[k] = v
    result = bridge.call("save_texture", params)
    if region or (scale and scale > 1):
        import os
        if os.path.splitext(path)[1].lower() not in (".png", ".jpg", ".jpeg", ".bmp", ".tga"):
            result["crop_skipped"] = "region/scale only apply to PNG/JPG/BMP/TGA output"
            return result
        from PIL import Image
        img = Image.open(path)
        if region:
            x, y, w, h = [int(v) for v in region]
            if x < 0 or y < 0 or w <= 0 or h <= 0 or x + w > img.width or y + h > img.height:
                raise ValueError("region %s is outside the %dx%d image" % (region, img.width, img.height))
            img = img.crop((x, y, x + w, y + h))
        if scale and scale > 1:
            img = img.resize((img.width * scale, img.height * scale), Image.NEAREST)
        img.save(path)
        result.update({"region": region, "scale": scale, "image_size": [img.width, img.height],
                       "size_bytes": os.path.getsize(path)})
    return result


@mcp.tool(
    title="Reload extension",
    annotations=ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False
    ),
)
def reload_extension() -> dict:
    """
    Reload the RenderDoc extension's code from disk without restarting RenderDoc.

    Run scripts/install_extension.py first. RenderDoc's own state (replay
    context, Live Capture windows, open capture) is untouched; the server picks
    its target and snapshot ids back up from the UI.
    """
    return bridge.call("reload_extension", timeout=60.0)


@mcp.tool(
    title="Get extension log",
    annotations=ToolAnnotations(
        readOnlyHint=True, idempotentHint=True, openWorldHint=False
    ),
)
def get_extension_log(lines: int = 200) -> dict:
    """
    Read the tail of the RenderDoc extension's log file.

    Every operation (device connect, attach steps, capture, replay) is logged to
    %TEMP%\\renderdoc_mcp\\extension.log. Use this when a tool fails or behaves
    unexpectedly; the log shows exactly which step failed.

    Args:
        lines: How many trailing lines to return (default: 200)
    """
    import os
    import tempfile

    path = os.path.join(tempfile.gettempdir(), "renderdoc_mcp", "extension.log")

    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            content = f.read().splitlines()
    except Exception as e:
        raise RuntimeError("Could not read %s: %s" % (path, e))

    count = max(1, int(lines))
    return {
        "path": path,
        "total_lines": len(content),
        "lines": content[-count:],
    }


def main():
    """Run the MCP server"""
    mcp.run(transport="stdio", show_banner=False, log_level="WARNING")


if __name__ == "__main__":
    main()
