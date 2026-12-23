import math

import bpy
import numpy as np
from .stroke_consumer import BaseStrokeConsumer
from .brush_sizes import point_radii, to_blender_position
from .brush_mappings import get_brush_mapping
from .grease_pencil_strokes import StrokeData, add_strokes

# Marks the object that receives streamed strokes, so it can be renamed
STREAM_TARGET_KEY = "openbrush_stream_target"


def euler_to_forward_up(rx: float, ry: float, rz: float):
    """Convert Unity Euler angles (degrees, applied Z, X, Y) to Blender-space
    forward and up vectors, using the same axis swap as stroke positions."""
    sx, cx = math.sin(math.radians(rx)), math.cos(math.radians(rx))
    sy, cy = math.sin(math.radians(ry)), math.cos(math.radians(ry))
    sz, cz = math.sin(math.radians(rz)), math.cos(math.radians(rz))
    forward = (cx * sy, -sx, cx * cy)
    up = (-sz * cy + cz * sx * sy, cz * cx, sz * sy + cz * sx * cy)
    return (forward[0], forward[2], forward[1]), (up[0], up[2], up[1])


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
        
        path = self.current_path
        forwards = ups = None
        if all(len(pt) >= 6 for pt in path):
            forwards, ups = (np.array(v) for v in zip(*(euler_to_forward_up(*pt[3:6]) for pt in path)))
        add_strokes(gp, drawing, [StrokeData(
            brush_guid=self.current_brush,
            positions=np.array([to_blender_position(pt) for pt in path]),
            radii=np.array(point_radii(self.current_brush, self.current_brush_size, path, self.current_brush_width)),
            colors=np.tile(self.current_color, (len(path), 1)),
            forwards=forwards,
            ups=ups,
        )])

        # TODO: Apply corner_type and cap_mode when API is available
        # These properties may need to be set via operators or attributes
        # For now, they use default values
        
        print(f"Created Grease Pencil stroke with {len(path)} points using {brush_mapping.name} brush")
        
        # Force viewport update
        for area in bpy.context.screen.areas:
            if area.type == 'VIEW_3D':
                area.tag_redraw()
