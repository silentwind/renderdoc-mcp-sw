"""
Shader edit and readback service.

Shader edits follow RenderDoc's own "Edit shader" flow (CaptureContext::
ApplyShaderEdit / RevertShaderEdit):

  apply:  BuildTargetShader -> ReplaceResource -> ctx.RegisterReplacement
  revert: RemoveReplacement -> FreeTargetResource -> ctx.UnregisterReplacement

Registering the replacement with the capture context is what makes RenderDoc's
UI show the shader as edited and render with it, so the edit is visible and
debuggable there too. Edits only affect the replay, never the app.

Readbacks (pick_pixel, save_texture) touch a single event, which keeps them
affordable on a device replay.
"""

import os

import renderdoc as rd

from ..utils import Parsers
from ..utils.mcp_log import log, log_exception


def _write_source_files(out_path, files):
    """Write shader source files; one file -> out_path, several -> a folder."""
    out_path = os.path.abspath(out_path)
    if len(files) == 1 and os.path.splitext(out_path)[1]:
        targets = [out_path]
    else:
        if not os.path.isdir(out_path):
            os.makedirs(out_path)
        targets = []
        for i, f in enumerate(files):
            name = os.path.basename(f["filename"].replace("\\", "/")) or ("file%d.txt" % i)
            targets.append(os.path.join(out_path, "%02d_%s" % (i, name)))
    folder = os.path.dirname(targets[0])
    if folder and not os.path.isdir(folder):
        os.makedirs(folder)
    for f, path in zip(files, targets):
        with open(path, "w", encoding="utf-8", newline="") as fh:
            fh.write(f["contents"])
    return targets


def _base_source(debug):
    """The source an edit starts from: the edit base file, as RenderDoc's editor does."""
    files = list(debug.files)
    if not files:
        raise ValueError(
            "The capture has no source for this shader, so it can't be patched; "
            "pass the full source instead."
        )
    index = int(debug.editBaseFile)
    if index < 0 or index >= len(files):
        index = 0
    if len(files) > 1 and int(debug.editBaseFile) < 0:
        raise ValueError(
            "This shader has %d source files and no edit base file; patch needs a "
            "single source. Pass the full source instead." % len(files)
        )
    return str(files[index].contents)


def _apply_patch(text, patch):
    """Apply [{"find", "replace", "count"}] edits in order; strict match counts."""
    if not isinstance(patch, list) or not patch:
        raise ValueError("patch must be a non-empty list of {find, replace} edits")
    text = text.replace("\r\n", "\n")
    report = []
    for i, edit in enumerate(patch):
        if not isinstance(edit, dict) or "find" not in edit or "replace" not in edit:
            raise ValueError("patch[%d] needs 'find' and 'replace'" % i)
        find = str(edit["find"]).replace("\r\n", "\n")
        repl = str(edit["replace"]).replace("\r\n", "\n")
        if not find:
            raise ValueError("patch[%d].find is empty" % i)
        want = edit.get("count", 1)
        found = text.count(find)
        if want == "all":
            if found == 0:
                raise ValueError("patch[%d].find not found: %r" % (i, find[:120]))
        elif found != int(want):
            raise ValueError(
                "patch[%d].find matched %d times, expected %s: %r"
                % (i, found, want, find[:120])
            )
        text = text.replace(find, repl)
        line = text[: text.find(repl)].count("\n") + 1 if repl and repl in text else None
        report.append({"index": i, "matches": found, "first_line": line})
    return text, report


class EditService:
    """Shader replacement and single-event readbacks."""

    def __init__(self, ctx, invoke_fn):
        self.ctx = ctx
        self._invoke = invoke_fn
        # original shader id (str) -> {"original", "replacement", "event_id", "stage"}
        self._edits = {}

    # ==================== Helpers ====================

    def _require_capture(self):
        if not self.ctx.IsCaptureLoaded():
            raise ValueError("No capture loaded")

    def _shader_at(self, event_id, stage):
        """Shader id, entry point, debug info and target encodings at an event."""
        self._require_capture()
        shader_stage = Parsers.parse_stage(stage)
        info = {}

        def callback(controller):
            controller.SetFrameEvent(int(event_id), True)
            pipe = controller.GetPipelineState()
            info["id"] = pipe.GetShader(shader_stage)
            info["entry"] = pipe.GetShaderEntryPoint(shader_stage)
            info["reflection"] = pipe.GetShaderReflection(shader_stage)
            info["encodings"] = list(controller.GetTargetShaderEncodings())

        self._invoke(callback)

        if info.get("id") is None or info["id"] == rd.ResourceId.Null():
            raise ValueError("No %s shader is bound at event %s" % (stage, event_id))
        if info.get("reflection") is None:
            raise ValueError(
                "RenderDoc has no reflection for the %s shader at event %s" % (stage, event_id)
            )

        info["stage"] = shader_stage
        return info

    def _encoding_name(self, encoding):
        try:
            return str(encoding).split(".")[-1]
        except Exception:
            return str(encoding)

    def _is_replaced(self, shader_id):
        try:
            return bool(self.ctx.IsResourceReplaced(shader_id))
        except Exception:
            return False

    def _refresh_ui(self):
        try:
            self.ctx.RefreshStatus()
        except Exception as e:
            log_exception("edit: RefreshStatus failed", e)

    # ==================== Shader source ====================

    def get_shader_source(self, event_id, stage, out_path=None):
        """
        The editable source RenderDoc has for the shader bound at an event.

        This is the source embedded in the capture (e.g. the GLSL the app
        compiled), which is what RenderDoc's "Edit" opens.

        out_path: write the source to this local file instead of returning it
        (one file: that path; several: a folder with one file each). Shaders of
        hundreds of KB don't fit in a tool response.
        """
        info = self._shader_at(event_id, stage)
        debug = info["reflection"].debugInfo

        files = []
        for f in debug.files:
            files.append({
                "filename": str(f.filename),
                "length": len(f.contents),
                "contents": str(f.contents),
            })

        if out_path and files:
            written = _write_source_files(out_path, files)
            for f, path in zip(files, written):
                f.pop("contents", None)
                f["path"] = path

        encoding = debug.encoding
        targets = [self._encoding_name(e) for e in info["encodings"]]
        editable = len(files) > 0 and encoding in info["encodings"]

        result = {
            "event_id": int(event_id),
            "stage": str(stage),
            "shader_id": str(info["id"]),
            "entry_point": str(info["entry"]),
            "entry_source_name": str(debug.entrySourceName),
            "encoding": self._encoding_name(encoding),
            "edit_base_file": int(debug.editBaseFile),
            "target_encodings": targets,
            "editable": editable,
            "replaced": self._is_replaced(info["id"]),
            "files": files,
        }

        if not files:
            result["note"] = (
                "The capture has no source for this shader; RenderDoc would edit a "
                "decompilation instead. replace_shader() needs source in one of "
                "target_encodings."
            )
        elif not editable:
            result["note"] = (
                "Source is %s, which this replay can't compile (targets: %s)."
                % (result["encoding"], targets)
            )
        return result

    # ==================== Replace / revert ====================

    def replace_shader(self, event_id, stage, source=None, source_path=None, patch=None):
        """
        Compile edited source and use it in place of the shader bound at an event.

        Same calls RenderDoc's shader editor makes when you press Apply. The
        replacement applies to every draw that uses the original shader.

        Give exactly one of:
          source:      the full edited source
          source_path: a local file holding the full edited source
          patch:       [{"find": str, "replace": str, "count": 1 | n | "all"}, ...]
                       applied in order to the shader's ORIGINAL source from the
                       capture (each call starts from the original, so pass every
                       edit you want each time). Line endings are normalized to
                       "\\n" before matching. A find that matches a different
                       number of times than `count` (default 1) is an error and
                       nothing is replaced.
        """
        given = [x is not None for x in (source, source_path, patch)]
        if sum(given) != 1:
            raise ValueError("Pass exactly one of source, source_path or patch")

        info = self._shader_at(event_id, stage)
        debug = info["reflection"].debugInfo
        encoding = debug.encoding

        if encoding not in info["encodings"]:
            raise ValueError(
                "This replay can't compile %s (targets: %s)"
                % (self._encoding_name(encoding),
                   [self._encoding_name(e) for e in info["encodings"]])
            )

        patch_report = None
        if source_path is not None:
            with open(source_path, "r", encoding="utf-8") as f:
                source = f.read()
        elif patch is not None:
            original_text = _base_source(debug)
            source, patch_report = _apply_patch(original_text, patch)

        entry = str(debug.entrySourceName) or str(info["entry"]) or "main"
        original = info["id"]
        key = str(original)
        previous = self._edits.get(key)
        outcome = {}

        log("edit: building %s shader for %s (event %s, entry %r, %d chars)"
            % (stage, key, event_id, entry, len(source)))

        def callback(controller):
            built, errors = controller.BuildTargetShader(
                entry, encoding, source.encode("utf-8"), debug.compileFlags, info["stage"]
            )
            outcome["errors"] = str(errors)
            if built == rd.ResourceId.Null():
                outcome["built"] = None
                return

            outcome["built"] = built
            controller.ReplaceResource(original, built)
            if previous is not None:
                controller.FreeTargetResource(previous["replacement"])

        self._invoke(callback)

        if outcome.get("built") is None:
            log("edit: compile FAILED for %s: %s" % (key, outcome.get("errors")))
            raise ValueError(
                "The edited shader did not compile, nothing was replaced. Errors:\n%s"
                % outcome.get("errors")
            )

        replacement = outcome["built"]
        self.ctx.RegisterReplacement(original, replacement)
        self._edits[key] = {
            "original": original,
            "replacement": replacement,
            "event_id": int(event_id),
            "stage": str(stage),
        }
        self._refresh_ui()

        log("edit: %s replaced by %s" % (key, replacement))
        result = {
            "success": True,
            "event_id": int(event_id),
            "stage": str(stage),
            "original_shader": key,
            "replacement_shader": str(replacement),
            "compile_messages": outcome.get("errors") or "",
            "note": (
                "Applies to every draw using the original shader, in the replay only. "
                "revert_shader() restores it."
            ),
        }
        if patch_report is not None:
            result["patch"] = patch_report
        return result

    def revert_shader(self, event_id=None, stage=None, shader_id=None, revert_all=False):
        """Undo replacements made by replace_shader()."""
        self._require_capture()

        if revert_all:
            keys = list(self._edits.keys())
        elif shader_id is not None:
            keys = [str(Parsers.parse_resource_id(shader_id))]
        elif event_id is not None and stage is not None:
            keys = [str(self._shader_at(event_id, stage)["id"])]
        else:
            raise ValueError("Pass event_id+stage, shader_id, or revert_all=True")

        reverted = []
        for key in keys:
            edit = self._edits.get(key)
            if edit is None:
                continue

            def callback(controller, edit=edit):
                controller.RemoveReplacement(edit["original"])
                controller.FreeTargetResource(edit["replacement"])

            self._invoke(callback)
            self.ctx.UnregisterReplacement(edit["original"])
            del self._edits[key]
            reverted.append(key)
            log("edit: reverted %s" % key)

        if reverted:
            self._refresh_ui()

        return {
            "reverted": reverted,
            "still_replaced": list(self._edits.keys()),
            "note": None if reverted else "No replacement made by this server matched.",
        }

    def list_shader_edits(self):
        return {
            "edits": [
                {
                    "original_shader": key,
                    "replacement_shader": str(edit["replacement"]),
                    "event_id": edit["event_id"],
                    "stage": edit["stage"],
                }
                for key, edit in self._edits.items()
            ]
        }

    # ==================== Single-event readbacks ====================

    def _texture_at(self, event_id, resource_id, render_target):
        """Resolve the texture to read: explicit id, or a bound render target."""
        if resource_id is not None:
            return Parsers.parse_resource_id(resource_id)

        found = {}

        def callback(controller):
            controller.SetFrameEvent(int(event_id), True)
            pipe = controller.GetPipelineState()
            targets = pipe.GetOutputTargets()
            index = int(render_target)
            if index < len(targets):
                found["id"] = targets[index].resource

        self._invoke(callback)
        rid = found.get("id")
        if rid is None or rid == rd.ResourceId.Null():
            raise ValueError(
                "No render target %s bound at event %s" % (render_target, event_id)
            )
        return rid

    def pick_pixel(self, event_id, x, y, resource_id=None, render_target=0, mip=0, slice=0):
        """
        Value of one texel after an event (default: color target 0 of that event).

        One replay to the event plus one texel read, so it's cheap on a device.
        """
        self._require_capture()
        texture = self._texture_at(event_id, resource_id, render_target)
        value = {}

        def callback(controller):
            controller.SetFrameEvent(int(event_id), True)
            sub = rd.Subresource(int(mip), int(slice), 0)
            pixel = controller.PickPixel(texture, int(x), int(y), sub, rd.CompType.Typeless)
            value["float"] = [float(v) for v in pixel.floatValue]
            value["uint"] = [int(v) for v in pixel.uintValue]

        self._invoke(callback)
        return {
            "event_id": int(event_id),
            "texture": str(texture),
            "x": int(x),
            "y": int(y),
            "value": value,
        }

    def save_texture(self, event_id, path, resource_id=None, render_target=0, mip=0, slice=0,
                     depth=False, channel=None, black_point=None, white_point=None,
                     keep_alpha=False):
        """
        Save a texture as it is after an event to a local image file.

        File type follows the extension (.png, .jpg, .dds, .hdr, .exr, .bmp, .tga).
        depth: save the depth target instead of a color target.
        channel: "r"/"g"/"b"/"a" to save one channel as grayscale.
        black_point / white_point: value range mapped to 0..1 (e.g. depth 0.9..1.0,
        HDR 0..8). keep_alpha: keep alpha instead of discarding it.
        """
        self._require_capture()

        ext = os.path.splitext(path)[1].lower()
        types = {
            ".png": rd.FileType.PNG, ".jpg": rd.FileType.JPG, ".jpeg": rd.FileType.JPG,
            ".dds": rd.FileType.DDS, ".hdr": rd.FileType.HDR, ".exr": rd.FileType.EXR,
            ".bmp": rd.FileType.BMP, ".tga": rd.FileType.TGA,
        }
        if ext not in types:
            raise ValueError("Unsupported image type %r (use %s)" % (ext, sorted(types)))
        channels = {"r": 0, "g": 1, "b": 2, "a": 3}
        if channel is not None and str(channel).lower() not in channels:
            raise ValueError("channel must be one of r, g, b, a (got %r)" % channel)

        folder = os.path.dirname(os.path.abspath(path))
        if not os.path.isdir(folder):
            os.makedirs(folder)

        outcome = {"ignored_options": []}

        def callback(controller):
            from ..utils import Helpers
            controller.SetFrameEvent(int(event_id), True)
            texture = Helpers.resolve_target(controller, event_id, resource_id,
                                             render_target, depth)
            outcome["texture"] = texture
            save = rd.TextureSave()
            save.resourceId = texture
            save.destType = types[ext]
            save.mip = int(mip)
            save.slice.sliceIndex = int(slice)
            save.alpha = rd.AlphaMapping.Preserve if keep_alpha else rd.AlphaMapping.Discard
            if channel is not None:
                try:
                    save.channelExtract = channels[str(channel).lower()]
                except Exception:
                    outcome["ignored_options"].append("channel")
            if black_point is not None or white_point is not None:
                try:
                    if black_point is not None:
                        save.comp.blackPoint = float(black_point)
                    if white_point is not None:
                        save.comp.whitePoint = float(white_point)
                except Exception:
                    outcome["ignored_options"].append("black_point/white_point")
            outcome["result"] = controller.SaveTexture(save, path)

        self._invoke(callback)
        texture = outcome.get("texture")

        result = outcome.get("result")
        ok = False
        try:
            ok = bool(result.OK())
        except Exception:
            ok = os.path.isfile(path)

        if not ok or not os.path.isfile(path):
            message = ""
            try:
                message = str(result.Message())
            except Exception:
                pass
            raise ValueError("Saving %s failed: %s" % (texture, message or "no file written"))

        info = {
            "event_id": int(event_id),
            "texture": str(texture),
            "path": path,
            "size_bytes": os.path.getsize(path),
        }
        if outcome["ignored_options"]:
            info["ignored_options"] = outcome["ignored_options"]
        return info
