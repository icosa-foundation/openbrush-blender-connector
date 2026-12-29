"""
Turns Open Brush strokes into Grease Pencil strokes.

Shared with the .tilt importer (blender-open-brush), which includes a copy of this
file, brush_sizes.py and brush_mappings.py. Keep these three free of streaming code.
"""

from dataclasses import dataclass
from typing import Optional

import bpy
import numpy as np

from .brush_mappings import assign_render_engine_brush, get_brush_mapping, get_render_engine_brush_name

# Per-point attributes read by the Open Brush Render Engine add-on
NORMAL_ATTR = "stroke_normal"
UP_ATTR = "stroke_up"


@dataclass
class StrokeData:
    """A stroke in Blender's space and units, with one row or value per point."""
    brush_guid: Optional[str]
    positions: np.ndarray                 # (n, 3), meters
    radii: np.ndarray                     # (n,), meters
    colors: np.ndarray                    # (n, 3), scene-linear
    forwards: Optional[np.ndarray] = None  # (n, 3), the way the pointer faced
    ups: Optional[np.ndarray] = None       # (n, 3)


def srgb_to_linear(c: float) -> float:
    """Open Brush uses sRGB colors; Blender stores scene-linear ones."""
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def new_grease_pencil(name: str):
    """New Grease Pencil data for Open Brush strokes, which are ordered by depth, not by when they were drawn."""
    # Blender 4.x keeps the older kind of Grease Pencil in bpy.data.grease_pencils
    v3 = hasattr(bpy.data, 'grease_pencils_v3')
    gp_data = (bpy.data.grease_pencils_v3 if v3 else bpy.data.grease_pencils).new(name)
    gp_data.stroke_depth_order = '3D'
    return gp_data


def new_grease_pencil_object(name: str, gp_data):
    """New object for Open Brush strokes, which Blender's lights and World would otherwise tint or darken."""
    ob = bpy.data.objects.new(name, gp_data)
    ob.use_grease_pencil_lights = False
    return ob


def get_or_create_material(brush_guid: Optional[str], color):
    """The material shared by all strokes made with a brush. ``color`` is only used if it's new."""
    mapping = get_brush_mapping(brush_guid)
    brush_name = mapping.name
    if brush_name == "Default":
        # Unmapped brushes still need a material each, to hold their own render brush
        brush_name = get_render_engine_brush_name(brush_guid) or brush_name
    mat_name = f"OpenBrushGP_{brush_name}"
    mat = bpy.data.materials.get(mat_name)

    if mat is None:
        rgba = (*(float(c) for c in color), 1.0)
        mat = bpy.data.materials.new(mat_name)
        mat.use_nodes = True
        mat.diffuse_color = rgba
        bsdf = mat.node_tree.nodes.get('Principled BSDF') if mat.node_tree else None
        if bsdf:
            bsdf.inputs['Base Color'].default_value = rgba
            if mapping.use_emission:
                bsdf.inputs['Emission Color'].default_value = rgba
                bsdf.inputs['Emission Strength'].default_value = mapping.emission_strength

    assign_render_engine_brush(mat, brush_guid)
    return mat


def _material_slot(gp_data, mat) -> int:
    index = gp_data.materials.find(mat.name)
    if index < 0:
        gp_data.materials.append(mat)
        index = len(gp_data.materials) - 1
    return index


def _write_tail(drawing, name, data_type, domain, field, values, default) -> None:
    """Set an attribute on the most recently added points or strokes, keeping the rest."""
    existed = name in drawing.attributes
    if not existed:
        drawing.attributes.new(name, data_type, domain)
    data = drawing.attributes[name].data
    values = np.asarray(values)
    flat = np.empty(len(data) * (values.size // len(values)), dtype=values.dtype)
    if existed:
        data.foreach_get(field, flat)
    else:
        flat[:] = default
    flat[len(flat) - values.size:] = values.ravel()
    data.foreach_set(field, flat)


def add_strokes(gp_data, drawing, strokes) -> None:
    """Append StrokeData strokes to a Grease Pencil drawing.

    Much faster with many strokes at once than with one call for each.
    """
    if not strokes:
        return

    slots = {}
    for stroke in strokes:
        if stroke.brush_guid not in slots:
            slots[stroke.brush_guid] = _material_slot(
                gp_data, get_or_create_material(stroke.brush_guid, stroke.colors[0]))

    sizes = [len(stroke.positions) for stroke in strokes]
    opacities = np.repeat(
        np.array([get_brush_mapping(stroke.brush_guid).opacity_scale for stroke in strokes], dtype=np.float32), sizes)
    colors = np.concatenate([stroke.colors for stroke in strokes])

    drawing.add_strokes(sizes=sizes)

    def write(name, data_type, field, values, default):
        _write_tail(drawing, name, data_type, 'POINT', field, np.asarray(values, dtype=np.float32), default)

    write("position", 'FLOAT_VECTOR', "vector", np.concatenate([s.positions for s in strokes]), 0.0)
    write("radius", 'FLOAT', "value", np.concatenate([s.radii for s in strokes]), 0.01)
    write("opacity", 'FLOAT', "value", opacities, 1.0)
    # Alpha is how much of this color replaces the material's, not the stroke's opacity
    write("vertex_color", 'FLOAT_COLOR', "color", np.column_stack([colors, np.ones(len(colors))]), 0.0)
    _write_tail(drawing, "material_index", 'INT', 'CURVE', "value",
                np.array([slots[s.brush_guid] for s in strokes], dtype=np.int32), 0)

    for name, field in ((NORMAL_ATTR, "forwards"), (UP_ATTR, "ups")):
        vectors = [getattr(s, field) for s in strokes]
        if any(v is not None for v in vectors) or name in drawing.attributes:
            # Zero means no recorded orientation
            write(name, 'FLOAT_VECTOR', "vector", np.concatenate(
                [np.zeros((n, 3)) if v is None else v for n, v in zip(sizes, vectors)]), 0.0)

    drawing.tag_positions_changed()
