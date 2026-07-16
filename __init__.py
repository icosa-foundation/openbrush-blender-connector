bl_info = {
    "name": "HTTP Listener",
    "blender": (3, 4, 0),
    "category": "System",
}
import bpy
import threading
import json
import http.server
import socketserver
import queue
import importlib
from urllib.parse import unquote_plus
from bpy.props import EnumProperty, StringProperty, IntProperty
from bpy.types import AddonPreferences, PropertyGroup

# Import the module with a distinct name to avoid conflict
from . import stroke_consumer as stroke_consumer_module
from . import grease_pencil_stroke_consumer as gp_consumer_module
from . import curve_stroke_consumer as curve_consumer_module
from . import brush_mappings as brush_mappings_module

if "bpy" in locals():
    importlib.reload(stroke_consumer_module)
    importlib.reload(brush_mappings_module)
    importlib.reload(gp_consumer_module)
    importlib.reload(curve_consumer_module)

from .grease_pencil_stroke_consumer import GreasePencilStrokeConsumer
from .curve_stroke_consumer import CurveStrokeConsumer

DEFAULT_LISTENER_PORT = 8080
DEFAULT_OB_HOST = "localhost"
DEFAULT_OB_PORT = 40074

httpd = None
server_thread = None
active_listener_port = DEFAULT_LISTENER_PORT
log_incoming = False
polling_active = False
poll_in_flight = threading.Event()
stroke_queue = queue.Queue()
STROKE_CONSUMER_INSTANCE = None  # Will be set based on preference

def get_stroke_consumer():
    """Get the appropriate stroke consumer based on user preference."""
    global STROKE_CONSUMER_INSTANCE
    
    if STROKE_CONSUMER_INSTANCE is None or \
       (bpy.context.scene.openbrush_settings.stroke_type == 'GREASE_PENCIL' and not isinstance(STROKE_CONSUMER_INSTANCE, GreasePencilStrokeConsumer)) or \
       (bpy.context.scene.openbrush_settings.stroke_type == 'CURVE' and not isinstance(STROKE_CONSUMER_INSTANCE, CurveStrokeConsumer)):
        
        if bpy.context.scene.openbrush_settings.stroke_type == 'CURVE':
            STROKE_CONSUMER_INSTANCE = CurveStrokeConsumer(stroke_queue)
        else:
            STROKE_CONSUMER_INSTANCE = GreasePencilStrokeConsumer(stroke_queue)
    
    return STROKE_CONSUMER_INSTANCE

def _update_log_incoming(self, context):
    global log_incoming
    log_incoming = self.log_incoming

def _generate_client_id():
    import random, string
    return ''.join(random.choices(string.ascii_lowercase + string.digits, k=8))


class OpenBrushAddonPreferences(AddonPreferences):
    bl_idname = __name__

    openbrush_host: StringProperty(
        name="Open Brush Host",
        description="Hostname or IP where Open Brush is running",
        default=DEFAULT_OB_HOST,
    )
    openbrush_port: IntProperty(
        name="Open Brush Port",
        description="Port that Open Brush listens on",
        default=DEFAULT_OB_PORT,
        min=1,
        max=65535,
    )
    listener_port: IntProperty(
        name="Listener Port",
        description="Local port this Blender plugin listens on for incoming strokes",
        default=DEFAULT_LISTENER_PORT,
        min=1,
        max=65535,
    )
    callback_host: StringProperty(
        name="Callback Host",
        description="IP or hostname Open Brush should call back on (use LAN IP if Open Brush runs on a different machine)",
        default="localhost",
    )
    connection_mode: EnumProperty(
        name="Connection Mode",
        description="How this plugin receives strokes from Open Brush",
        items=[
            ('HTTP_LISTENER', "HTTP Listener", "Open Brush pushes strokes to a local HTTP server"),
            ('POLL', "Poll", "Blender periodically polls Open Brush for new strokes"),
        ],
        default='HTTP_LISTENER',
    )
    client_id: StringProperty(
        name="Client ID",
        description="Unique identifier sent to Open Brush when registering in Poll mode",
        default="",
    )
    poll_interval: bpy.props.FloatProperty(
        name="Poll Interval",
        description="How often (in seconds) to poll Open Brush for new strokes",
        default=0.5,
        min=0.05,
        max=30.0,
        soft_max=5.0,
    )
    log_incoming: bpy.props.BoolProperty(
        name="Log Incoming Messages",
        description="Print incoming HTTP request data to the Blender console",
        default=False,
        update=_update_log_incoming,
    )

    def draw(self, context):
        global httpd, polling_active
        layout = self.layout

        layout.prop(self, "connection_mode")

        layout.separator()

        col = layout.column(align=True)
        col.label(text="Open Brush:")
        col.prop(self, "openbrush_host", text="Host")
        col.prop(self, "openbrush_port", text="Port")

        layout.separator()

        if self.connection_mode == 'HTTP_LISTENER':
            col = layout.column(align=True)
            col.label(text="Blender Listener:")
            row = col.row(align=True)
            row.prop(self, "listener_port", text="Port")
            row.enabled = httpd is None

            layout.separator()

            col = layout.column(align=True)
            col.label(text="Callback Host (reported to Open Brush):")
            row = col.row(align=True)
            row.prop(self, "callback_host", text="")
            row.operator("http_listener.detect_lan_ip", text="Detect LAN IP")

        else:  # POLL
            col = layout.column(align=True)
            col.label(text="Poll:")
            row = col.row(align=True)
            row.prop(self, "client_id", text="Client ID")
            row.operator("http_listener.generate_client_id", text="Generate")
            col.prop(self, "poll_interval", text="Interval (s)")

        layout.separator()

        layout.prop(self, "log_incoming")


class OpenBrushSettings(PropertyGroup):
    stroke_type: EnumProperty(
        name="Stroke Type",
        description="Choose how strokes are created in Blender",
        items=[
            ('GREASE_PENCIL', "Grease Pencil", "Create strokes as Grease Pencil objects"),
            ('CURVE', "Bezier Curves", "Create strokes as 3D Bezier curve objects"),
        ],
        default='GREASE_PENCIL',
    )

class RequestHandler(http.server.SimpleHTTPRequestHandler):
    """HTTP request handler for Blender OpenBrush connector."""

    def log_message(self, format, *args):
        """Override to gate default per-request stderr output behind the flag."""
        if log_incoming:
            print(f"[OpenBrush] {format % args}")

    def _log_raw(self, method, raw_body=None):
        if not log_incoming:
            return
        print(f"[OpenBrush] {method} {self.path}")
        print(f"[OpenBrush] Headers: {dict(self.headers)}")
        if raw_body is not None:
            print(f"[OpenBrush] Raw body ({len(raw_body)} bytes): {raw_body}")

    def do_POST(self):
        """Handles POST requests with URL-encoded stroke data."""
        try:
            content_length = int(self.headers.get('Content-Length', 0))
            raw_body = self.rfile.read(content_length)
            self._log_raw('POST', raw_body)
            decoded_data = unquote_plus(raw_body.decode('utf-8'))
            stroke_queue.put(decoded_data)
            result = {'status': 'queued'}
        except Exception as e:
            print(f"[OpenBrush] POST error: {e}")
            import traceback
            traceback.print_exc()
            result = {'status': 'error', 'message': str(e)}

        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(json.dumps(result).encode('utf-8'))

    def do_GET(self):
        """Handles GET requests with URL parameters."""
        from urllib.parse import urlparse
        try:
            self._log_raw('GET')
            query_string = urlparse(self.path).query
            if query_string:
                stroke_queue.put(query_string)
            result = {'status': 'success'}
        except Exception as e:
            print(f"[OpenBrush] GET error: {e}")
            result = {'status': 'error', 'message': str(e)}

        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(json.dumps(result).encode('utf-8'))


def start_http_server(port=DEFAULT_LISTENER_PORT):
    global httpd, server_thread, active_listener_port

    if httpd is None:
        handler = RequestHandler
        httpd = socketserver.TCPServer(("", port), handler)
        active_listener_port = port
        server_thread = threading.Thread(target=httpd.serve_forever)
        server_thread.start()

def stop_http_server():
    global httpd, server_thread

    if httpd is not None:
        httpd.shutdown()
        httpd.server_close()
        server_thread.join()
        httpd = None
        server_thread = None

def _do_poll(ob_host, ob_port, client_id):
    """Runs in a background thread — fetches one poll batch from Open Brush."""
    import urllib.request, urllib.error
    try:
        url = f"http://{ob_host}:{ob_port}/api/v1?query.outgoing.poll={client_id}"
        if log_incoming:
            print(f"[OpenBrush] POLL request: {url}")
        response = urllib.request.urlopen(url, timeout=2)
        data = response.read().decode('utf-8')
        if log_incoming:
            print(f"[OpenBrush] POLL response: {data}")
        for line in data.splitlines():
            line = line.strip()
            if line:
                stroke_queue.put(line)
    except urllib.error.URLError:
        pass  # Open Brush not reachable; stay silent
    except Exception as e:
        print(f"[OpenBrush] Poll error: {e}")
    finally:
        poll_in_flight.clear()

def poll_open_brush():
    """Blender timer — spawns a thread to fetch strokes, returns next interval."""
    if not polling_active:
        return None  # returning None unregisters the timer
    addon = bpy.context.preferences.addons.get(__name__)
    if not addon:
        return None
    prefs = addon.preferences
    # Commands are stateful (brush/color set before draw.stroke), so overlapping
    # polls must not interleave batches — skip this tick if one is still running.
    if not poll_in_flight.is_set():
        poll_in_flight.set()
        threading.Thread(
            target=_do_poll,
            args=(prefs.openbrush_host, prefs.openbrush_port, prefs.client_id),
            daemon=True,
        ).start()
    return prefs.poll_interval

def stop_polling():
    global polling_active
    polling_active = False
    if bpy.app.timers.is_registered(poll_open_brush):
        bpy.app.timers.unregister(poll_open_brush)

def process_stroke_queue():
    consumer = get_stroke_consumer()
    consumer.process_queue()
    return 0.1  # seconds until next call

class HTTP_LISTENER_OT_toggle(bpy.types.Operator):
    bl_idname = "http_listener.toggle"
    bl_label = "Start"

    def execute(self, context):
        global httpd, polling_active
        prefs = context.preferences.addons[__name__].preferences

        if prefs.connection_mode == 'HTTP_LISTENER':
            if httpd is None:
                start_http_server(prefs.listener_port)
                self.report({'INFO'}, f"HTTP Listener started on port {prefs.listener_port}")
            else:
                stop_http_server()
                self.report({'INFO'}, "HTTP Listener stopped")
        else:  # POLL
            if not polling_active:
                if not prefs.client_id:
                    prefs.client_id = _generate_client_id()
                polling_active = True
                if not bpy.app.timers.is_registered(poll_open_brush):
                    bpy.app.timers.register(poll_open_brush, first_interval=prefs.poll_interval)
                self.report({'INFO'}, f"Polling started (client ID: {prefs.client_id})")
            else:
                stop_polling()
                self.report({'INFO'}, "Polling stopped")

        return {'FINISHED'}

class HTTP_LISTENER_OT_register(bpy.types.Operator):
    bl_idname = "http_listener.register"
    bl_label = "Register with Open Brush"

    def execute(self, context):
        import urllib.request
        import urllib.error
        try:
            prefs = context.preferences.addons[__name__].preferences
            ob_host = prefs.openbrush_host
            ob_port = prefs.openbrush_port

            if prefs.connection_mode == 'HTTP_LISTENER':
                # active_listener_port is only meaningful while the server is
                # running; otherwise report the port the server will use.
                port = active_listener_port if httpd is not None else prefs.listener_port
                param = f"http://{prefs.callback_host}:{port}/"
            else:
                if not prefs.client_id:
                    prefs.client_id = _generate_client_id()
                param = f"{prefs.client_id},true"

            url = f"http://{ob_host}:{ob_port}/api/v1?listenfor.strokes={param}"
            response = urllib.request.urlopen(url, timeout=5)
            
            if response.status == 200:
                self.report({'INFO'}, "Successfully registered with Open Brush")
            else:
                self.report({'WARNING'}, f"Open Brush responded with status {response.status}")
            
        except urllib.error.URLError as e:
            if hasattr(e, 'reason'):
                self.report({'ERROR'}, f"Failed to connect to Open Brush: {e.reason}")
            elif hasattr(e, 'code'):
                self.report({'ERROR'}, f"Open Brush returned error code: {e.code}")
            else:
                self.report({'ERROR'}, f"Failed to register: {str(e)}")
        except Exception as e:
            self.report({'ERROR'}, f"Unexpected error: {str(e)}")
        
        return {'FINISHED'}

class HTTP_LISTENER_OT_generate_client_id(bpy.types.Operator):
    bl_idname = "http_listener.generate_client_id"
    bl_label = "Generate Client ID"
    bl_description = "Generate a random short client ID for Poll mode"

    def execute(self, context):
        prefs = context.preferences.addons[__name__].preferences
        prefs.client_id = _generate_client_id()
        self.report({'INFO'}, f"Client ID set to {prefs.client_id}")
        return {'FINISHED'}


class HTTP_LISTENER_OT_detect_lan_ip(bpy.types.Operator):
    bl_idname = "http_listener.detect_lan_ip"
    bl_label = "Detect LAN IP"
    bl_description = "Auto-detect this machine's LAN IP address and use it as the callback host"

    def execute(self, context):
        import socket
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            s.close()
            prefs = context.preferences.addons[__name__].preferences
            prefs.callback_host = ip
            self.report({'INFO'}, f"Callback host set to {ip}")
        except Exception as e:
            self.report({'ERROR'}, f"Could not detect LAN IP: {e}")
        return {'FINISHED'}


class HTTP_LISTENER_PT_panel(bpy.types.Panel):
    bl_label = "HTTP Listener"
    bl_idname = "HTTP_LISTENER_PT_panel"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'Open Brush'

    def draw(self, context):
        global httpd, polling_active
        layout = self.layout
        settings = context.scene.openbrush_settings
        prefs = context.preferences.addons[__name__].preferences

        layout.prop(settings, "stroke_type", text="Stroke Type")

        layout.separator()

        is_poll = prefs.connection_mode == 'POLL'
        is_active = polling_active if is_poll else httpd is not None

        if is_poll and prefs.client_id:
            layout.label(text=f"Client ID: {prefs.client_id}", icon='LINKED')

        row = layout.row()
        if is_active:
            label = "Stop Polling" if is_poll else "Stop Listener"
            row.operator("http_listener.toggle", text=label, depress=True)
        else:
            label = "Start Polling" if is_poll else "Start Listener"
            row.operator("http_listener.toggle", text=label)

        row = layout.row()
        row.operator("http_listener.register")


def register():
    global log_incoming
    bpy.utils.register_class(OpenBrushAddonPreferences)
    prefs = bpy.context.preferences.addons.get(__name__)
    if prefs:
        log_incoming = prefs.preferences.log_incoming
    bpy.utils.register_class(OpenBrushSettings)
    bpy.types.Scene.openbrush_settings = bpy.props.PointerProperty(type=OpenBrushSettings)

    bpy.utils.register_class(HTTP_LISTENER_OT_toggle)
    bpy.utils.register_class(HTTP_LISTENER_OT_register)
    bpy.utils.register_class(HTTP_LISTENER_OT_generate_client_id)
    bpy.utils.register_class(HTTP_LISTENER_OT_detect_lan_ip)
    bpy.utils.register_class(HTTP_LISTENER_PT_panel)
    bpy.app.timers.register(process_stroke_queue)

def unregister():
    bpy.utils.unregister_class(HTTP_LISTENER_OT_toggle)
    bpy.utils.unregister_class(HTTP_LISTENER_OT_register)
    bpy.utils.unregister_class(HTTP_LISTENER_OT_generate_client_id)
    bpy.utils.unregister_class(HTTP_LISTENER_OT_detect_lan_ip)
    bpy.utils.unregister_class(HTTP_LISTENER_PT_panel)

    del bpy.types.Scene.openbrush_settings
    bpy.utils.unregister_class(OpenBrushSettings)
    bpy.utils.unregister_class(OpenBrushAddonPreferences)

    stop_polling()
    stop_http_server()
    try:
        bpy.app.timers.unregister(process_stroke_queue)
    except Exception:
        pass

if __name__ == "__main__":
    register()