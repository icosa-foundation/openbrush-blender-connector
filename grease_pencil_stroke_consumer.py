import math

import bpy
from .stroke_consumer import BaseStrokeConsumer
from .brush_sizes import point_radii, to_blender_position
from .brush_mappings import assign_render_engine_brush, get_brush_mapping, get_render_engine_brush_name

# Marks the object that receives streamed strokes, so it can be renamed
STREAM_TARGET_KEY = "openbrush_stream_target"

# Per-point attributes read by the Open Brush Render Engine add-on
NORMAL_ATTR = "stroke_normal"
UP_ATTR = "stroke_up"


def euler_to_forward_up(rx: float, ry: float, rz: float):
    """Convert Unity Euler angles (degrees, applied Z, X, Y) to Blender-space
    forward and up vectors, using the same axis swap as stroke positions."""
    sx, cx = math.sin(math.radians(rx)), math.cos(math.radians(rx))
    sy, cy = math.sin(math.radians(ry)), math.cos(math.radians(ry))
    sz, cz = math.sin(math.radians(rz)), math.cos(math.radians(rz))
    forward = (cx * sy, -sx, cx * cy)
    up = (-sz * cy + cz * sx * sy, cz * cx, sz * sy + cz * sx * cy)
    return (forward[0], forward[2], forward[1]), (up[0], up[2], up[1])


def store_orientations(drawing, path) -> None:
    """Record the pointer orientation of the most recently added stroke's points."""
    if any(len(pt) < 6 for pt in path):
        return
    for name in (NORMAL_ATTR, UP_ATTR):
        if name not in drawing.attributes:
            drawing.attributes.new(name, 'FLOAT_VECTOR', 'POINT')
    # Look both up after creation: adding an attribute can invalidate earlier references
    forward_data = drawing.attributes[NORMAL_ATTR].data
    up_data = drawing.attributes[UP_ATTR].data
    start = len(forward_data) - len(path)
    for i, pt in enumerate(path):
        forward, up = euler_to_forward_up(*pt[3:6])
        forward_data[start + i].vector = forward
        up_data[start + i].vector = up


class GreasePencilStrokeConsumer(BaseStrokeConsumer):
    """Consumes stroke commands and creates Grease Pencil strokes in Blender.
    Compatible with Blender 5.0+ Grease Pencil v3."""
    
    def process_current_path(self) -> None:
        if not self.current_path or len(self.current_path) < 2:
            print(f"Skipping path: too few points ({len(self.current_path) if self.current_path else 0})")
            return
        
        # Get brush mapping for current brush
        brush_mapping = get_brush_mapping(self.current_brush)
        
        print(f"Processing stroke with {len(self.current_path)} points")
        print(f"Brush: {brush_mapping.name} ({self.current_brush}), Size: {self.current_brush_size}, Color: {self.current_color}")
        
        # Find our own object in this scene, or create one. Never draw into other Grease Pencil objects.
        # Blender 5.0 uses 'GREASEPENCIL' instead of 'GPENCIL'
        gp_obj = None
        for obj in bpy.context.scene.objects:
            if obj.type == 'GREASEPENCIL' and obj.get(STREAM_TARGET_KEY):
                gp_obj = obj
                break
        
        if gp_obj is None:
            print("Creating new Grease Pencil object")
            # Blender 5.0 uses grease_pencils
            gp_data = bpy.data.grease_pencils.new('OpenBrushGP')
            gp_obj = bpy.data.objects.new('OpenBrushGP', gp_data)
            gp_obj[STREAM_TARGET_KEY] = True
            bpy.context.collection.objects.link(gp_obj)
        
        gp = gp_obj.data
        
        # Get or create a layer
        if not gp.layers:
            layer = gp.layers.new('OpenBrushLayer')
        else:
            layer = gp.layers[0]
        
        # Get or create frame
        current_frame = bpy.context.scene.frame_current
        frame = None
        for f in layer.frames:
            if f.frame_number == current_frame:
                frame = f
                break
        if frame is None:
            frame = layer.frames.new(current_frame)
        
        # In Blender 5.0, frame has a 'drawing' attribute
        drawing = frame.drawing
        
        # Create or get material
        brush_name = brush_mapping.name
        if brush_name == "Default":
            # Unmapped brushes still need a material each, to hold their own render brush
            brush_name = get_render_engine_brush_name(self.current_brush) or brush_name
        mat_name = f"OpenBrushGP_{brush_name}"
        mat = bpy.data.materials.get(mat_name)
        
        if mat is None:
            print(f"Creating new material: {mat_name}")
            mat = bpy.data.materials.new(mat_name)
            mat.use_nodes = True
            mat.diffuse_color = (*self.current_color, 1.0)
            
            if mat.node_tree and mat.node_tree.nodes:
                bsdf = mat.node_tree.nodes.get('Principled BSDF')
                if bsdf:
                    bsdf.inputs['Base Color'].default_value = (*self.current_color, 1.0)
                    
                    # Apply emission if brush mapping specifies it
                    if brush_mapping.use_emission:
                        bsdf.inputs['Emission Color'].default_value = (*self.current_color, 1.0)
                        bsdf.inputs['Emission Strength'].default_value = brush_mapping.emission_strength
        
        assign_render_engine_brush(mat, self.current_brush)

        # Assign material to object if not already assigned
        if mat.name not in gp_obj.data.materials:
            gp_obj.data.materials.append(mat)
        
        mat_index = gp_obj.data.materials.find(mat.name)
        
        # Create stroke in the drawing
        # In Blender 5.0, use add_strokes() method on the drawing object
        drawing.add_strokes(sizes=(len(self.current_path),))
        
        # Get the newly created stroke (it's the last one)
        stroke = drawing.strokes[-1]
        
        # Set point positions and attributes
        radii = point_radii(
            self.current_brush, self.current_brush_size, self.current_path, self.current_brush_width
        )
        for i, pt in enumerate(self.current_path):
            stroke.points[i].position = to_blender_position(pt)
            
            stroke.points[i].radius = radii[i]
            
            # Apply vertex color with opacity scale
            opacity = brush_mapping.opacity_scale
            stroke.points[i].vertex_color = (*self.current_color, opacity)
            
            # Set opacity/strength
            if hasattr(stroke.points[i], 'opacity'):
                stroke.points[i].opacity = opacity
            if hasattr(stroke.points[i], 'strength'):
                stroke.points[i].strength = brush_mapping.strength_scale
        
        # Set stroke material
        stroke.material_index = mat_index

        store_orientations(drawing, self.current_path)
        
        # TODO: Apply corner_type and cap_mode when API is available
        # These properties may need to be set via operators or attributes
        # For now, they use default values
        
        print(f"Created Grease Pencil stroke with {len(stroke.points)} points using {brush_mapping.name} brush")
        
        # Force viewport update
        for area in bpy.context.screen.areas:
            if area.type == 'VIEW_3D':
                area.tag_redraw()
