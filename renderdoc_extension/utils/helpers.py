"""
Common helper functions for RenderDoc operations.
"""

import renderdoc as rd


class Helpers:
    """Common helper functions (static methods)"""

    @staticmethod
    def resolve_target(controller, event_id, resource_id=None, render_target=0, depth=False):
        """Texture to read at an event: explicit id, the depth target, or color target N.

        The controller must already be set to event_id. Raises ValueError with
        what is bound when the requested target doesn't exist.
        """
        from .parsers import Parsers
        if resource_id:
            return Parsers.parse_resource_id(resource_id)
        pipe = controller.GetPipelineState()
        if depth:
            rid = pipe.GetDepthTarget().resource
            if rid == rd.ResourceId.Null():
                raise ValueError("No depth target bound at event %s" % event_id)
            return rid
        targets = pipe.GetOutputTargets()
        bound = [i for i, t in enumerate(targets) if t.resource != rd.ResourceId.Null()]
        index = int(render_target)
        if index >= len(targets) or targets[index].resource == rd.ResourceId.Null():
            raise ValueError("No color target %d at event %s (bound: %s). Pass resource_id or "
                             "depth=True." % (index, event_id, bound or "none"))
        return targets[index].resource

    @staticmethod
    def flatten_actions(actions):
        """Flatten hierarchical actions to a list"""
        flat = []
        for action in actions:
            flat.append(action)
            if action.children:
                flat.extend(Helpers.flatten_actions(action.children))
        return flat

    @staticmethod
    def count_children(action):
        """Count total number of children recursively"""
        count = 0
        if action.children:
            for child in action.children:
                count += 1
                count += Helpers.count_children(child)
        return count

    @staticmethod
    def get_all_shader_stages():
        """Get list of all shader stages"""
        return [
            rd.ShaderStage.Vertex,
            rd.ShaderStage.Hull,
            rd.ShaderStage.Domain,
            rd.ShaderStage.Geometry,
            rd.ShaderStage.Pixel,
            rd.ShaderStage.Compute,
        ]
