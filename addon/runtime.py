# Owns the server, the engine and all Blender handlers/timers

import os
import time
import traceback
import uuid

import bpy
from bpy.app.handlers import persistent

from . import prefs, ws
from .engine import Engine

# -- Each Blender takes the first free port: 8 from the preference, then 8 from each of these. Studio's plugin looks at the
# -- same ones. They're far apart because Windows reserves blocks of hundreds of ports for WSL and Hyper-V, other ones after
# -- each restart, and nothing can listen on those
PORT_RANGE = 8
OTHER_PORTS = (28580, 38580)
INSTANCE_ID = uuid.uuid4().hex[:12]

engine = Engine()
server = None
last_error = ""
_last_watch = 0.0
_last_paint = 0.0
_mtimes = {}
# -- Set when the user presses Stop, so auto-start doesn't bring the server back on the next file load
user_stopped = False
# -- Name an agent's MCP server gave this Blender, so Studio can tell several apart
session = ""
# -- The folder that agent works in, to tell apart agents that use the same name
project = ""


def identify(name="", instance=None, path=None):
    """For programs that run Blender themselves. name: shown in Studio. instance: an id that stays the same when they restart
    this Blender, so Studio reconnects to it. path: function returning the user's file, when the open one is a temporary copy."""
    global session, INSTANCE_ID
    session = str(name or "")
    INSTANCE_ID = str(instance or INSTANCE_ID)
    if path is not None:
        engine.file_path = path
    if server is not None:
        engine.identity = {"instance": INSTANCE_ID, "port": server.port, "session": session, "project": project}
        update_info()


def ports(base):
    return [p for first in (base, *OTHER_PORTS) for p in range(first, first + PORT_RANGE)]


def start_server():
    global server, last_error
    stop_server()
    ap = prefs.addon_prefs()
    base = ap.port if ap else 51580
    host = ap.host if ap else "127.0.0.1"
    token = ap.token if ap else ""
    if host != "127.0.0.1" and not token:
        last_error = "Local network needs an access token: re-select 'Listen On' in the add-on preferences"
        host = "127.0.0.1"
    else:
        last_error = ""
    for port in ports(base):
        candidate = ws.Server(host, port, token)
        try:
            candidate.start()
        except OSError:
            continue
        server = candidate
        break
    if server is None:
        last_error = f"No free port from {', '.join(map(str, (base, *OTHER_PORTS)))} (8 each): close a Blender window or change First Port"
    else:
        engine.identity = {"instance": INSTANCE_ID, "port": server.port, "session": session, "project": project}
        update_info()
    _redraw()


def update_info():
    # -- What Studio's window picker shows for this Blender (read by the server thread)
    if server is None:
        return
    scene = getattr(bpy.context, "scene", None)
    path = engine.file_path()
    server.info = {
        "app": "blender",
        "bridge": 1,
        "instance": INSTANCE_ID,
        "session": session,
        "project": project,
        "version": bpy.app.version_string,
        "file": bpy.path.basename(path) or "untitled.blend",
        "path": path,
        "scene": scene.name if scene else "",
        "objects": len(scene.objects) if scene else 0,
        "pid": os.getpid(),
        # -- Extra state for agents polling /info
        "live": bool(scene.blender_bridge.live) if scene else None,
        "scope": scene.blender_bridge.scope if scene else None,
        "studioSessions": sum(1 for s in engine.sessions.values() if s.ready),
        "dirty": bool(engine.need_full or engine.dirty_geo or engine.dirty_xf),
        "stats": dict(engine.stats),
        "agentApi": 1,
    }


def stop_server():
    global server
    if server is not None:
        server.stop()
        server = None
    engine.sessions.clear()
    _redraw()


def running():
    return server is not None and server.running


def _redraw():
    wm = getattr(bpy.context, "window_manager", None)
    if wm is None:
        return
    for win in wm.windows:
        for area in win.screen.areas:
            if area.type == "VIEW_3D":
                area.tag_redraw()


_last_info = 0.0


def _timer():
    global last_error, _last_info
    if server is None:
        return 0.25
    if time.monotonic() - _last_info > 1.0:
        _last_info = time.monotonic()
        update_info()
    busy = False
    try:
        changed = False
        for cid, kind, data in server.poll():
            busy = True
            if kind == "open":
                engine.on_open(data)
                changed = True
            elif kind == "close":
                engine.on_close(cid)
                changed = True
            elif kind == "message":
                engine.on_message(cid, data)
        if changed:
            _redraw()
        scene = getattr(bpy.context, "scene", None)
        if scene is None:
            return 0.1
        settings = scene.blender_bridge
        _watch_images(settings)
        if settings.live:
            before = engine.stats
            engine.tick()
            if engine.stats is not before:
                _redraw()
        else:
            engine.answer_flush(False)
    except Exception:
        last_error = traceback.format_exc(limit=3).strip().splitlines()[-1]
        traceback.print_exc()
    if busy:
        return 0.01
    # -- Faster while the timeline plays or Studio follows the viewport, so motion stays smooth
    return 1.0 / 60.0 if _playing() or engine.wants_viewport() else 1.0 / 30.0


def _watch_images(settings):
    global _last_watch, _last_paint
    now = time.monotonic()
    paint_every = max(0.75, engine.last_pass_ms / 1000.0 * 4.0)
    if settings.live_paint and now - _last_paint > paint_every and bpy.context.mode == "PAINT_TEXTURE":
        _last_paint = now
        for img in bpy.data.images:
            if img.is_dirty:
                engine.bump_image(img.name)
    if settings.watch_files and now - _last_watch > 1.5:
        _last_watch = now
        for img in bpy.data.images:
            if img.source != "FILE" or img.packed_file is not None or img.is_dirty or not img.filepath_raw:
                continue
            try:
                path = bpy.path.abspath(img.filepath_raw, library=img.library)
                mt = os.path.getmtime(path)
            except (OSError, ValueError):
                continue
            old = _mtimes.get(img.name)
            _mtimes[img.name] = mt
            if old is not None and mt != old:
                img.reload()
                engine.bump_image(img.name)


@persistent
def _on_depsgraph(scene, depsgraph):
    engine.on_depsgraph(depsgraph)


@persistent
def _on_load(*_):
    # -- Blender clears one-shot timers when it loads the startup file, so auto-start is retried here too
    _autostart()
    update_info()
    from . import agent
    agent.register()
    engine.invalidate_all()
    _mtimes.clear()
    for s in engine.sessions.values():
        s.sent = {}
        s.initial = True


@persistent
def _on_undo(*_):
    engine.need_full = True


@persistent
def _on_frame(scene, depsgraph=None):
    # -- Frames stepped while sampling an action are internal and must not trigger a resync
    if engine.suspended:
        return
    # -- Only what actually moved on this frame is resent, so playback stays smooth
    if depsgraph is not None:
        engine.on_depsgraph(depsgraph, frame=True)
    else:
        engine.invalidate_geometry()


def _playing():
    wm = getattr(bpy.context, "window_manager", None)
    return wm is not None and any(w.screen is not None and w.screen.is_animation_playing for w in wm.windows)


def _autostart():
    ap = prefs.addon_prefs()
    if (ap is None or ap.auto_start) and not user_stopped and not running():
        start_server()
    return None


HANDLERS = (
    (bpy.app.handlers.depsgraph_update_post, _on_depsgraph),
    (bpy.app.handlers.load_post, _on_load),
    (bpy.app.handlers.undo_post, _on_undo),
    (bpy.app.handlers.redo_post, _on_undo),
    (bpy.app.handlers.frame_change_post, _on_frame),
)


def register():
    for lst, fn in HANDLERS:
        if fn not in lst:
            lst.append(fn)
    bpy.app.timers.register(_timer, first_interval=0.5, persistent=True)
    bpy.app.timers.register(_autostart, first_interval=0.2, persistent=True)


def unregister():
    stop_server()
    for lst, fn in HANDLERS:
        if fn in lst:
            lst.remove(fn)
    for fn in (_timer, _autostart):
        if bpy.app.timers.is_registered(fn):
            bpy.app.timers.unregister(fn)
