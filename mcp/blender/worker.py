"""Runs inside a windowless Blender started by the Rust server: one JSON request per line on stdin, one reply per line on stdout.
When stdin closes (the server or the chat ended) it saves unsaved work and quits, so no Blender is ever left behind."""

import json
import os
import queue
import shutil
import sys
import threading
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

# -- Replies get their own channel; everything Blender prints goes to stderr, which is the log file
REPLY = os.dup(1)
os.dup2(2, 1)
if os.name == "nt":
    import msvcrt
    # -- Windows may treat pipes as text and change line ends
    msvcrt.setmode(REPLY, os.O_BINARY)
    msvcrt.setmode(0, os.O_BINARY)
for stream in (sys.stdout, sys.stderr):
    # -- A Windows log can't hold every character; printing one must not stop anything
    if hasattr(stream, "reconfigure"):
        stream.reconfigure(errors="backslashreplace")
MARK = b"\x1eBMCP "


def reply(data):
    line = MARK + json.dumps(data).encode() + b"\n"
    while line:
        line = line[os.write(REPLY, line):]


import bpy  # noqa: E402

import bmcp_tools as tools  # noqa: E402
from bmcp_timers import Timers  # noqa: E402


def start_bridge(timers, options):
    """BlenderBridge's live link to Roblox Studio, when the add-on is installed. Returns its runtime module."""
    runtime = next((m for n, m in list(sys.modules.items()) if n.endswith("blender_bridge.runtime")), None)
    if runtime is None:
        return None
    runtime.project = options.get("project", "")
    if hasattr(runtime, "identify"):  # add-on 1.4 and newer
        runtime.identify(options["name"], options["instance"], lambda: tools.State.path)
    if not runtime.running():
        runtime.start_server()
    if not runtime.running():
        return None
    timers.register(runtime._timer, persistent=True)
    return runtime


def main():
    options = json.loads(sys.argv[sys.argv.index("--") + 1])
    timers = Timers()
    timers.install()
    try:
        import gpu
        gpu.init()
    except Exception:
        pass  # older Blender: renders still work
    if not bpy.data.filepath:
        for o in list(bpy.data.objects):
            bpy.data.objects.remove(o)
        bpy.ops.outliner.orphans_purge(do_recursive=True)
    tools.State.path = bpy.data.filepath
    tools.State.saved = tools.version_of(bpy.data.filepath)
    bridge = start_bridge(timers, options) if options.get("bridge") else None

    requests = queue.Queue()
    current = [None]
    recover = None
    if options.get("recover"):
        safe = "".join(c if c.isalnum() or c == "-" else "_" for c in options["name"])
        recover = os.path.join(options["recover"], f"{safe}-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}.blend")

    def read():
        with open(0, "rb", closefd=False) as f:
            for line in f:
                req = json.loads(line)
                if "cancel" in req:
                    # -- Handled here because the main thread is busy with the script itself
                    script = tools.State.script
                    if script and current[0] == req["cancel"]:
                        script.cancel()
                    continue
                requests.put(req)
        requests.put(None)

    threading.Thread(target=read, daemon=True).start()
    reply({"ready": True, "version": bpy.app.version_string, "addon": tools.addon_version(), "studioPort": bridge.server.port if bridge else None, "instance": options["instance"], "tmp": tools.TMP, "recover": recover})

    last = 0.0
    while True:
        # -- Slower while no Studio is connected: each open chat has a Blender that waits here
        previewed = bridge and bridge.engine.sessions
        try:
            req = requests.get(timeout=0.02 if previewed else 0.2 if bridge else 0.5)
        except queue.Empty:
            req = {}
        if req is None:
            break
        if req:
            current[0] = req["id"]
            try:
                out = tools.TOOLS[req["tool"]](**req["args"])
                if req["tool"] in ("run", "merge", "undo", "load_state", "restore", "import_file"):
                    tools.State.dirty = True
                elif req["tool"] in ("save", "open_file"):
                    tools.State.dirty = False
                reply({"id": req["id"], "path": tools.State.path, **(out or {})})
            except tools.Fail as e:
                reply({"id": req["id"], "error": str(e)})
            except BaseException as e:
                traceback.print_exc()
                reply({"id": req["id"], "error": f"{type(e).__name__}: {e}"})
            sys.stdout.flush()
        timers.run()
        if previewed and time.monotonic() - last > 0.1:
            last = time.monotonic()
            # -- A window would do this between events; it's what tells the bridge about edits
            bpy.context.view_layer.update()

    if recover and getattr(tools.State, "dirty", False) and len(bpy.data.objects):
        try:
            os.makedirs(os.path.dirname(recover), exist_ok=True)
            tools.save_copy(recover)
        except RuntimeError:
            traceback.print_exc()
            os._exit(1)  # the checkpoints stay on disk
    shutil.rmtree(tools.TMP, ignore_errors=True)


main()
