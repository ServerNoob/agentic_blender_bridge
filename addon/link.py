# Lets BlenderBridge's MCP server work in this window, without another add-on.
#
# The server finds the window through a small file in ~/.blender_bridge/windows that only this user can read. It holds the port
# and a new random key; nothing without the key gets in, and the port can't be reached from other computers.
# After the key it's one JSON message per line both ways. The tools themselves come from the server, so they always match it.

import atexit
import hmac
import importlib
import json
import os
import queue
import secrets
import socket
import sys
import threading
import time
import traceback

import bpy

from . import prefs, runtime

FOLDER = os.path.join(os.path.expanduser("~"), ".blender_bridge", "windows")
MARK = b"\x1eBMCP "
WAIT_FOR_USER = 20.0
# -- Changing the scene while the user drags or paints something can crash Blender
HANDS_ON = ("TRANSFORM_OT_", "MESH_OT_", "SCULPT_OT_", "PAINT_OT_", "CURVE_OT_", "CURVES_OT_", "SCULPT_CURVES_OT_", "GREASE_PENCIL_OT_", "GPENCIL_OT_",
            "OBJECT_OT_", "UV_OT_", "NODE_OT_", "ARMATURE_OT_", "POSE_OT_", "BRUSH_OT_", "VIEW3D_OT_")

door = None


class Door:
    """The port, and the file that says where it is."""

    def __init__(self):
        self.key = secrets.token_urlsafe(32)
        self.links = []
        self.events = queue.Queue()
        self.shown = None
        self.file = os.path.join(FOLDER, f"{os.getpid()}.json")
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        self.tell()
        threading.Thread(target=self.accept, name="BlenderBridgeDoor", daemon=True).start()

    def tell(self):
        path = bpy.data.filepath
        if path == self.shown and os.path.exists(self.file):
            return
        os.makedirs(FOLDER, mode=0o700, exist_ok=True)
        temp = self.file + ".new"
        if os.path.exists(temp):
            os.remove(temp)
        with open(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
            json.dump({"v": 1, "pid": os.getpid(), "port": self.port, "key": self.key, "file": path}, f)
        os.replace(temp, self.file)
        self.shown = path

    def accept(self):
        while True:
            try:
                sock, _ = self.sock.accept()
            except OSError:
                return
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            threading.Thread(target=Link(self, sock).read, name="BlenderBridgeAgent", daemon=True).start()

    def close(self):
        for s in [self.sock] + [x.sock for x in self.links]:
            # -- shutdown wakes a thread that waits on it; close alone doesn't everywhere
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            s.close()
        try:
            os.remove(self.file)
        except OSError:
            pass


class Link:
    """One connected MCP server."""

    def __init__(self, owner, sock):
        self.door, self.sock = owner, sock
        self.tools = None
        self.current = None
        self.dropped = set()
        self.name = self.project = ""

    def read(self):
        known = False
        try:
            self.sock.settimeout(10)
            with self.sock.makefile("rb") as f:
                hello = json.loads(f.readline(65536))
                if not hmac.compare_digest(str(hello.get("key", "")).encode(), self.door.key.encode()):
                    return
                known = True
                self.sock.settimeout(None)
                self.door.events.put((self, "open", hello))
                for line in f:
                    m = json.loads(line)
                    if "cancel" in m:
                        self.cancel(m["cancel"])
                    else:
                        self.door.events.put((self, "ask", m))
        except (OSError, ValueError, AttributeError):
            pass
        finally:
            if known:
                self.door.events.put((self, "close", None))
            else:
                self.sock.close()

    def cancel(self, number):
        # -- On this thread, because the main one is busy with the script itself
        self.dropped.add(number)
        script = self.tools and self.tools.State.script
        if script and self.current == number:
            script.cancel()

    def send(self, data):
        try:
            self.sock.sendall(MARK + json.dumps(data).encode() + b"\n")
        except OSError:
            pass

    def open(self, hello):
        folder, self.name = hello["python"], str(hello.get("name", "user"))
        sys.path.insert(0, folder)
        try:
            # -- Every server brings its own copy
            self.forget()
            importlib.invalidate_caches()
            self.tools = importlib.import_module("bmcp_tools")
        finally:
            sys.path.remove(folder)
            self.forget()
        self.tools.State.live = True
        others = [x.project or x.name for x in self.door.links]
        self.project = runtime.project = str(hello.get("project", ""))
        runtime.identify(self.name)
        self.door.links.append(self)
        server = runtime.server
        self.send({"ready": True, "version": bpy.app.version_string, "studioPort": server.port if server else None, "instance": runtime.INSTANCE_ID,
                   "others": others, "tmp": self.tools.TMP})

    @staticmethod
    def forget():
        for n in ("bmcp_tools", "bl"):
            sys.modules.pop(n, None)

    def ask(self, m):
        n = m["id"]
        if n in self.dropped:
            return self.send({"id": n, "error": "Cancelled."})
        self.current = n
        sys.modules["bl"] = self.tools.bl  # so scripts may import it
        try:
            out = {"path": bpy.data.filepath, **(self.tools.window_call(m["tool"], m["args"]) or {})}
            out["path"] = bpy.data.filepath
        except self.tools.Fail as e:
            out = {"error": str(e)}
        except BaseException as e:
            traceback.print_exc()
            out = {"error": f"{type(e).__name__}: {e}"}
        finally:
            self.current = None
            self.dropped.discard(n)
        self.send({"id": n, **out})

    def close(self):
        if self in self.door.links:
            self.door.links.remove(self)
        self.sock.close()
        if self.tools:
            import shutil
            shutil.rmtree(self.tools.TMP, ignore_errors=True)
        # -- The window goes by the name of an agent that's still here
        last = self.door.links[-1] if self.door.links else None
        runtime.project = last.project if last else ""
        runtime.identify(last.name if last else "")


def user_is_busy():
    """What the user is in the middle of, or None."""
    if bpy.app.is_job_running("RENDER"):
        return "rendering"
    for w in bpy.context.window_manager.windows:
        for op in getattr(w, "modal_operators", ()):
            if op.bl_idname.startswith(HANDS_ON):
                return op.bl_label or op.bl_idname
    return None


_waiting = None     # (event, since when) that the user's work holds up
_told = 0.0
_last = 0.0


def _timer():
    global _waiting, _told, _last
    if door is None:
        return None
    try:
        if time.monotonic() - _told > 1:
            _told = time.monotonic()
            door.tell()
        # -- One at a time, so the window can redraw between them
        event, since = _waiting or (door.events.get_nowait(), time.monotonic())
        _waiting = None
        link, kind, data = event
        if kind == "ask":
            doing = user_is_busy()
            if doing and time.monotonic() - since < WAIT_FOR_USER and data["id"] not in link.dropped:
                _waiting = (event, since)
                return 0.05
            if doing:
                link.send({"id": data["id"], "error": f"The user is busy in Blender ({doing}), so nothing was done. Ask them to finish, then try again"})
            else:
                link.ask(data)
        elif kind == "open":
            link.open(data)
        else:
            link.close()
        _last = time.monotonic()
        return 0.001
    except queue.Empty:
        pass
    except Exception:
        traceback.print_exc()
    if time.monotonic() - _last < 2:
        return 0.003  # an agent at work often sends the next request at once
    return 0.03 if door and door.links else 0.1


def connected():
    return [x.name for x in door.links] if door else []


def start():
    """Opens or closes the door, as the add-on's preference says."""
    global door
    ap = prefs.addon_prefs()
    # -- Windowless Blenders belong to a program that already controls them
    if bpy.app.background or (ap and not ap.agents):
        stop()
    elif door is None:
        try:
            door = Door()
        except OSError:
            traceback.print_exc()
            return None
        if not bpy.app.timers.is_registered(_timer):
            bpy.app.timers.register(_timer, persistent=True)
    return None


def stop():
    global door, _waiting
    old, door, _waiting = door, None, None
    if old:
        old.close()


def register():
    bpy.app.timers.register(start, first_interval=0.2, persistent=True)
    atexit.register(stop)


def unregister():
    atexit.unregister(stop)
    stop()
    for f in (start, _timer):
        if bpy.app.timers.is_registered(f):
            bpy.app.timers.unregister(f)
