import bpy
import queue
import json
from typing import Optional

def srgb_to_linear(c: float) -> float:
    """Open Brush sends sRGB colors; Blender stores scene-linear ones."""
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


class BaseStrokeConsumer:

    """Base class for consuming stroke commands from a queue."""
    def __init__(self, stroke_queue: queue.Queue):
        self.stroke_queue = stroke_queue
        self.current_color: tuple = (1.0, 1.0, 1.0)
        self.current_brush: Optional[str] = None
        self.current_brush_size: float = 1.0
        # Real stroke width in Open Brush units. None if Open Brush is too old to send it.
        self.current_brush_width: Optional[float] = None
        self.current_path: Optional[list] = None
        self.path_ready: bool = False

    def process_queue(self) -> None:
        """Process all commands in the queue."""
        try:
            while True:
                command = self.stroke_queue.get_nowait()
                self.decode_command(command)
                if self.path_ready:
                    self.process_current_path()
                    self.path_ready = False
        except queue.Empty:
            pass

    def decode_command(self, command: str) -> None:
        """Decode a single command string and update state."""
        parts = command.split('=', 1)
        if len(parts) != 2:
            return
        key, value = parts
        if key == 'brush.type':
            self.current_brush = value
        elif key in ('brush.size', 'brush.size.set'):
            try:
                self.current_brush_size = float(value)
                # Sent before brush.size.absolute, so a stale width never outlives its stroke
                self.current_brush_width = None
            except ValueError:
                pass
        elif key == 'brush.size.absolute':
            try:
                self.current_brush_width = float(value)
            except ValueError:
                pass
        elif key == 'color.set.rgb':
            try:
                rgb = [srgb_to_linear(float(x)) for x in value.split(',')]
                self.current_color = tuple(rgb)
            except Exception:
                pass
        elif key == 'draw.stroke':
            try:
                stroke_data = json.loads(f'[{value}]')
                self.current_path = [list(map(float, pt)) for pt in stroke_data]
                self.path_ready = True
            except Exception:
                pass

    def process_current_path(self) -> None:
        """Override in subclasses to process the current path."""
        print(f"Processing path: {self.current_path}")
        print(f"Brush: {self.current_brush}, Size: {self.current_brush_size}, Color: {self.current_color}")
        pass
