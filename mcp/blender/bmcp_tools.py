"""The tools themselves. Runs inside Blender; every function returns {"text": ..., "images": [paths]}."""

import ctypes
import difflib
import io
import json
import math
import os
import re
import sys
import tempfile
import threading
import time
import traceback
from contextlib import contextmanager, redirect_stdout

import bmesh
import bpy
import numpy as np
from mathutils import Matrix, Vector
from mathutils.bvhtree import BVHTree

import bl

HERE = os.path.dirname(os.path.abspath(__file__))
TMP = tempfile.mkdtemp(prefix="blender_mcp_")
KEEP_CHECKPOINTS = 12
VIEWS = {
    "front": (0, -1, 0), "back": (0, 1, 0), "left": (-1, 0, 0), "right": (1, 0, 0), "top": (0, -0.001, 1), "bottom": (0, -0.001, -1),
    "three_quarter": (0.75, -1, 0.6), "three_quarter_back": (-0.75, 1, 0.6), "low": (0.6, -1, 0.1),
}


class Fail(Exception):
    """A mistake in the call: shown to the agent without a traceback."""


class State:
    path = ""           # the user's file; bpy.data.filepath points at a checkpoint after an undo
    saved = None        # version_of that file when it was last opened or saved here
    checkpoints = []    # (label, file)
    count = 0
    save_seconds = 0.0
    dirty = False
    live = False        # running in the window the user has open
    why = ""
    back = False        # whether the last failed step there was taken back
    steps = []          # in that window: (label, step number before it, what the scene looked like after it)
    script = None       # the Watchdog of the script that is running, so it can be cancelled


def fmt(v):
    return "(" + ", ".join(f"{(0.0 if abs(x) < 1e-6 else x):.3g}" for x in v) + ")"


# ---------------------------------------------------------------- files and checkpoints

def checkpoint(label):
    State.count += 1
    # -- Same file name as the user's, so anything that shows the name (Studio's picker) stays right after an undo
    folder = os.path.join(TMP, f"cp{State.count}")
    os.makedirs(folder)
    file = os.path.join(folder, os.path.basename(State.path) or "untitled.blend")
    t = time.perf_counter()
    save_copy(file)
    State.save_seconds = time.perf_counter() - t
    State.checkpoints.append((label, file))
    while len(State.checkpoints) > KEEP_CHECKPOINTS:
        old = State.checkpoints.pop(0)[1]
        os.remove(old)
        os.rmdir(os.path.dirname(old))
    return file


def save_copy(file):
    if bpy.context.mode != "OBJECT":
        bpy.ops.object.mode_set(mode="OBJECT")
    bpy.ops.wm.save_as_mainfile(filepath=file, copy=True, compress=False)


def load(file):
    bpy.ops.wm.open_mainfile(filepath=file, load_ui=False)


def undo(steps=1, overwrite=False):
    if steps < 1:
        raise Fail("number is how many steps to undo, 1 or more")
    if State.live:
        return window_undo(steps, overwrite)
    if len(State.checkpoints) < steps:
        raise Fail(f"Only {len(State.checkpoints)} checkpoints left")
    for _ in range(steps):
        label, file = State.checkpoints.pop()
    load(file)
    return {"text": f"Back to before: {label}\n" + scene_line()}


# ---------------------------------------------------------------- the window the user has open

def window_call(tool, args):
    """Runs a tool in the user's window: with a 3D view as context, and leaving them in the mode they were in."""
    State.path = bpy.data.filepath
    if tool == "open_file":
        return open_file(**args)
    windows = bpy.context.window_manager.windows
    views = [(w, a) for w in windows for a in w.screen.areas if a.type == "VIEW_3D"]
    where = {}
    if views:
        w, a = max(views, key=lambda v: v[1].width * v[1].height)
        where = {"window": w, "area": a, "region": next(r for r in a.regions if r.type == "WINDOW")}
    elif len(windows):
        where = {"window": windows[0]}
    with bpy.context.temp_override(**where):
        ob = bpy.context.view_layer.objects.active
        mode = ob.mode if ob else "OBJECT"
        if mode != "OBJECT" and tool in ("look", "check", "compare", "inspect", "api", "textures"):
            for o in bpy.context.objects_in_mode:
                o.update_from_editmode()
            return TOOLS[tool](**args)
        name, count = ob.name if ob else "", len(State.steps)
        if mode != "OBJECT":
            bpy.ops.object.mode_set(mode="OBJECT")
        try:
            return TOOLS[tool](**args)
        finally:
            ob = bpy.context.view_layer.objects.get(name)
            if mode != "OBJECT" and ob and ob.visible_get():
                bpy.context.view_layer.objects.active = ob
                bpy.ops.object.mode_set(mode=mode)
                if len(State.steps) != count:
                    # -- Undo in Edit Mode needs a step that starts there
                    bpy.ops.ed.undo_push(message="Back to editing")
            for w, a in views:
                a.tag_redraw()


def bridge():
    return bpy.context.scene.blender_bridge


def undo_on():
    return bpy.context.preferences.edit.use_global_undo


def window_back(number):
    """Blender's own undo, until the scene is as it was before that step"""
    while bridge().agent_step > number:
        try:
            if bpy.ops.ed.undo() != {"FINISHED"}:
                return False
        except RuntimeError:
            return False
    return True


@contextmanager
def window_step(label, keep=False):
    """One step that undo, or the user's Ctrl+Z, takes back. An error takes it back at once."""
    if not State.live:
        yield
        return
    bpy.ops.ed.undo_push(message="Before agent")
    number = bridge().agent_step
    bridge().agent_step = number + 1
    try:
        yield
    except BaseException:
        bpy.ops.ed.undo_push(message=f"Agent: {label}")
        State.back = not keep and window_back(number)
        raise
    if bpy.context.mode != "OBJECT":
        bpy.ops.object.mode_set(mode="OBJECT")
    bridge().agent_step = number + 1  # a script may have switched to another scene
    bpy.ops.ed.undo_push(message=f"Agent: {label}")
    State.steps.append((label, number, looks()))


def looks():
    """Enough about every object and material to notice that the user changed it"""
    out = {n: (v, tuple(round(x, 4) for r in bpy.context.scene.objects[n].matrix_world for x in r)) for n, v in facts().items()}
    for o in bpy.context.scene.objects:
        if o.type == "MESH":
            co = np.empty(len(o.data.vertices) * 3, dtype=np.float32)
            o.data.vertices.foreach_get("co", co)
            out[o.name] += (hash(co.tobytes()),)
    for m in bpy.data.materials:
        if m.node_tree:
            out["material " + m.name] = tuple(repr(v[:] if hasattr(v, "__getitem__") and not isinstance(v, str) else v)
                                              for n in m.node_tree.nodes for v in (getattr(i, "default_value", None) for i in n.inputs))
    return out


def window_undo(steps, overwrite):
    # -- Steps the user already took back with Ctrl+Z
    while State.steps and bridge().agent_step <= State.steps[-1][1]:
        State.steps.pop()
    if len(State.steps) < steps:
        raise Fail(f"Only {len(State.steps)} of your steps can be undone here. Earlier changes are the user's")
    now, then = looks(), State.steps[-1][2]
    changed = sorted(n for n in now.keys() | then.keys() if now.get(n) != then.get(n))
    if changed and not overwrite:
        raise Fail(f"The user has changed this since: {', '.join(changed[:10])}. Undo would take that back too: ask them first, then pass overwrite=true")
    label, number, _ = State.steps[-steps]
    del State.steps[-steps:]
    if not window_back(number):
        raise Fail("Blender has no undo step that far back any more. " + scene_line())
    return {"text": f"Back to before: {label}\n" + scene_line()}


def user_view():
    """The 3D view the user looks at"""
    space = bpy.context.space_data if State.live else None
    if not space or space.type != "VIEW_3D":
        raise Fail("View 'user' needs session user, with a 3D view open")
    return space


# ---------------------------------------------------------------- files

def version_of(path):
    """Changes when anyone saves the file; None if there is none"""
    try:
        s = os.stat(path)
        return s.st_mtime_ns, s.st_size
    except OSError:
        return None


def open_file(path, overwrite=False):
    if State.live and bpy.data.is_dirty and not overwrite:
        raise Fail("The user's open file has unsaved changes. Save it first (session save), or pass overwrite=true if they agreed to lose them")
    path = os.path.abspath(os.path.expanduser(path))
    if not os.path.isfile(path):
        raise Fail(f"No such file: {path}")
    State.saved = version_of(path)
    load(path)
    State.path = path
    State.checkpoints.clear()
    State.steps.clear()
    return {"text": f"Opened {path}\n" + scene_line()}


def save(path=None, overwrite=False):
    path = os.path.abspath(os.path.expanduser(path)) if path else State.path
    if not path:
        raise Fail("This scene has no file yet: pass path")
    if not path.endswith(".blend"):
        path += ".blend"
    if path != State.path and os.path.exists(path) and not overwrite:
        raise Fail(f"{path} already exists. Pick another name, or pass overwrite=true if the user agreed")
    if path == State.path and not State.live and not overwrite and State.saved and version_of(path) not in (None, State.saved):
        raise Fail(f"{path} was saved by someone else (the user, or another chat) after it was opened here. Save under another path, or pass overwrite=true if the user agreed to lose that version")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if bpy.context.mode != "OBJECT":
        bpy.ops.object.mode_set(mode="OBJECT")
    bpy.ops.wm.save_as_mainfile(filepath=path)
    State.path, State.saved = path, version_of(path)
    return {"text": f"Saved {path}"}


def merge(file, prefix=""):
    with bpy.data.libraries.load(file) as (src, dst):
        dst.objects = src.objects
    names = []
    for o in dst.objects:
        if o is None:
            continue
        if o.type in ("CAMERA", "LIGHT"):
            bpy.data.objects.remove(o)
            continue
        bpy.context.scene.collection.objects.link(o)
        if prefix:
            o.name = prefix + o.name
        names.append(o.name)
    bpy.context.view_layer.update()
    return {"text": f"Added {len(names)} objects: {', '.join(names[:30])}"}


# ---------------------------------------------------------------- run

def addon_version():
    """Of BlenderBridge, if it's on in this Blender"""
    # -- Blender takes bl_info out of extensions, so from the manifest
    file = next((m.__file__ for n, m in list(sys.modules.items()) if n.split(".")[-1] == "blender_bridge" and getattr(m, "__file__", None)), None)
    try:
        with open(os.path.join(os.path.dirname(file), "blender_manifest.toml"), encoding="utf-8") as f:
            return re.search(r'^version = "(.+?)"', f.read(), re.M)[1]
    except (OSError, TypeError):
        return None


def facts():
    dg = bpy.context.evaluated_depsgraph_get()
    out = {}
    for o in bpy.context.scene.objects:
        tris = 0
        if o.type == "MESH":
            me = o.evaluated_get(dg).data
            me.calc_loop_triangles()
            tris = len(me.loop_triangles)
        out[o.name] = (o.type, tuple(round(x, 3) for x in o.matrix_world.translation), tuple(round(x, 3) for x in o.evaluated_get(dg).dimensions),
                       tris, tuple(s.material.name if s.material else None for s in o.material_slots), tuple(m.type for m in o.modifiers))
    return out


def scene_line():
    f = facts()
    kinds = {}
    for v in f.values():
        kinds[v[0].lower()] = kinds.get(v[0].lower(), 0) + 1
    return f"Scene: {', '.join(f'{n} {k}' for k, n in kinds.items()) or 'empty'}, {sum(v[3] for v in f.values())} triangles"


def diff(a, b):
    lines = []
    for n in b:
        if n not in a:
            t, loc, dim, tris, mats, _ = b[n]
            lines.append(f"+ {n}: size {fmt(dim)} at {fmt(loc)}" + (f", {tris} tris" if t == "MESH" else f", {t.lower()}")
                         + ("" if mats or t != "MESH" else ", no material"))
        elif a[n] != b[n]:
            what = [f"{label} {fmt(x) if isinstance(x, tuple) and x and isinstance(x[0], float) else x} -> {fmt(y) if isinstance(y, tuple) and y and isinstance(y[0], float) else y}"
                    for label, x, y in zip(("type", "at", "size", "tris", "materials", "modifiers"), a[n], b[n]) if x != y]
            lines.append(f"~ {n}: " + "; ".join(what))
    lines += [f"- {n}" for n in a if n not in b]
    if len(lines) > 25:
        lines = lines[:25] + [f"... and {len(lines) - 25} more"]
    return lines


class Watchdog:
    """Stops a script that runs too long by raising TimeoutError in it (works between Python steps)."""

    def __init__(self, seconds):
        self.timer = threading.Timer(seconds, self.fire)
        self.thread = threading.get_ident()
        self.why = "time"
        self.lock = threading.Lock()
        self.over = False

    def cancel(self):
        self.why = "cancelled"
        self.fire()

    def fire(self):
        # -- Never after the script has ended: the exception would hit something else
        with self.lock:
            if not self.over:
                self.over = True
                State.why = self.why
                self.throw()

    def throw(self):
        ctypes.pythonapi.PyThreadState_SetAsyncExc(ctypes.c_ulong(self.thread), ctypes.py_object(TimeoutError))

    def __enter__(self):
        self.timer.daemon = True
        self.timer.start()
        State.script = self
        return self

    def __exit__(self, *_):
        with self.lock:
            self.over = True
        State.script = None
        self.timer.cancel()


def script_names():
    return {"__name__": "__main__", "bpy": bpy, "json": json, "bl": bl, "bmesh": bmesh, "math": math, "np": np, "Vector": Vector, "Matrix": Matrix}


def run(code, timeout=60, check=True, keep_on_error=False, look=None, params=None, label=None):
    label = label or next((x.strip() for x in code.splitlines() if x.strip() and not x.strip().startswith(("import", "from"))), "script")[:70]
    guarded = undo_on() if State.live else State.save_seconds < 2
    file = checkpoint(label) if guarded and not State.live else None
    before = facts()
    out = io.StringIO()
    env = script_names()
    if params is not None:
        env["P"] = dict(params)
    error = None
    try:
        source = compile(code, "<script>", "exec")
        with window_step(label, keep_on_error), Watchdog(timeout), redirect_stdout(out):
            exec(source, env)
    except BaseException as e:
        error = explain(e, code, timeout)
    printed = "\n".join(x for x in out.getvalue().splitlines() if not x.startswith("Info: ")).strip()
    if len(printed) > 6000:
        printed = printed[:4000] + f"\n... ({len(printed) - 5500} characters cut) ...\n" + printed[-1500:]
    parts = [printed] if printed else []
    if error:
        if keep_on_error or not guarded or State.live and not State.back:
            state = "Changes made before the error were kept."
        else:
            if not State.live:
                State.checkpoints.pop()
                load(file)
            state = "The scene was rolled back to before this script, so fix it and run all of it again."
        raise Fail("\n".join(parts + [error, state]))
    if bpy.context.mode != "OBJECT":
        bpy.ops.object.mode_set(mode="OBJECT")
    bpy.context.view_layer.update()
    after = facts()
    lines = diff(before, after)
    parts += lines or ([] if printed else ["No objects changed"])
    touched = [n for n in after if before.get(n) != after[n]]
    if check and touched:
        found = problems(sorted(touched), brief=True)
        if found:
            parts += ["Check:"] + found
    if not guarded:
        parts.append("(No undo: it's off in the user's Blender preferences)" if State.live else f"(No undo point: saving this scene takes {State.save_seconds:.1f} s)")
    result = {"text": "\n".join(parts)}
    if look:
        seen = globals()["look"](**(look if isinstance(look, dict) else {}))
        result = {"text": result["text"] + "\n" + seen["text"], "images": seen["images"]}
    return result


def explain(e, code, timeout):
    if isinstance(e, SyntaxError):
        return f"SyntaxError line {e.lineno}: {e.msg}\n    {(e.text or '').strip()}"
    if isinstance(e, TimeoutError) and not str(e):
        if State.why == "cancelled":
            return "Cancelled."
        return f"Stopped after {timeout} s. Make it do less, or pass a larger timeout."
    tb = [f for f in traceback.extract_tb(e.__traceback__) if f.filename == "<script>" or f.filename.endswith("bl.py")]
    lines = code.splitlines()
    text = f"{type(e).__name__}: {str(e).strip()}"
    for f in tb[:3] + tb[3:][-2:]:
        if f.filename == "<script>" and f.lineno <= len(lines):
            text += f"\n  line {f.lineno}: {lines[f.lineno - 1].strip()}"
        else:
            text += f"\n  in bl.{f.name}: {f.line}"
    tip = hint(e)
    return text + (f"\nHint: {tip}" if tip else "")


# -- Names that changed between Blender versions and that models still write from memory
RENAMED = {
    "use_auto_smooth": "removed in 4.1: use bl.smooth(ob, angle=40)", "auto_smooth_angle": "removed in 4.1: use bl.smooth(ob, angle=40)",
    "calc_normals": "not needed any more: normals update by themselves", "calc_normals_split": "removed in 4.1: normals are always available",
    "Specular": "'Specular IOR Level' since 4.0", "Emission": "'Emission Color' since 4.0", "Transmission": "'Transmission Weight' since 4.0",
    "Subsurface": "'Subsurface Weight' since 4.0", "Clearcoat": "'Coat Weight' since 4.0", "Sheen": "'Sheen Weight' since 4.0",
    "Clearcoat Roughness": "'Coat Roughness' since 4.0", "BLENDER_EEVEE_NEXT": "'BLENDER_EEVEE' since 5.0", "blend_method": "replaced by surface_render_method in 4.2",
    "shadow_method": "removed in 4.2", "fcurves": "since 4.4 curves live in action.layers[0].strips[0].channelbag(slot).fcurves",
}


def hint(e):
    msg = str(e)
    for old, new in RENAMED.items():
        if re.search(rf"\b{re.escape(old)}\b(?! [A-Z])", msg):
            return f"{old}: {new}"
    frame = None
    tb = e.__traceback__
    while tb:
        if tb.tb_frame.f_code.co_filename == "<script>":
            frame = tb.tb_frame
        tb = tb.tb_next
    if isinstance(e, NameError) and "'P'" in msg:
        return "P holds the numbers passed as params (or tried by tune)"
    m = re.search(r"'(\w+)' object has no attribute '(\w+)'", msg)
    if m:
        cls = getattr(bpy.types, m[1], None)
        names = [p.identifier for p in cls.bl_rna.properties] + [f.identifier for f in cls.bl_rna.functions] if hasattr(cls, "bl_rna") else []
        close = difflib.get_close_matches(m[2], names, 5, 0.5) or [n for n in names if m[2].split("_")[-1] in n][:5]
        return f"{m[1]} has {', '.join(close)}" if close else (f"look up {m[1]} with the api tool" if names else "")
    m = re.search(r"module 'bl' has no attribute '(\w+)'", msg)
    if m:
        return "bl has " + ", ".join(helpers())
    m = re.search(r'key "(.+?)" not found', msg)
    if m and frame:
        pools = {}
        for name, v in list(frame.f_locals.items()):
            if isinstance(v, bpy.types.Node):
                pools[f"{name} inputs"], pools[f"{name} outputs"] = v.inputs.keys(), v.outputs.keys()
            elif isinstance(v, bpy.types.Material) and v.node_tree:
                pools[f"nodes of {v.name}"] = v.node_tree.nodes.keys()
                for n in v.node_tree.nodes:
                    pools[f"{n.name} inputs"] = n.inputs.keys()
        for name in ("objects", "materials", "collections", "images", "meshes"):
            pools[f"bpy.data.{name}"] = getattr(bpy.data, name).keys()
        for label, keys in pools.items():
            close = difflib.get_close_matches(m[1], keys, 3, 0.6)
            if close:
                return f"{label}: {', '.join(repr(k) for k in close)}"
    m = re.search(r'Calling operator "bpy\.ops\.([\w.]+)" error', msg) or re.search(r"keyword \"\w+\" unrecognized", msg)
    if m:
        return "check its arguments with the api tool" + (f": {m[1]}" if m.lastindex else "")
    if "poll() failed" in msg:
        return "the operator needs a selection, mode or window that isn't there. Prefer a bl helper, bmesh, or data access"
    if "has been removed" in msg:
        return "that object was deleted or joined into another: use what the bl call returned"
    return ""


def helpers():
    return sorted(k for k, v in vars(bl).items() if callable(v) and getattr(v, "__module__", "") == "bl" and not k.startswith("_"))


# ---------------------------------------------------------------- seeing

def targets(names, visible=True):
    vl = bpy.context.view_layer
    vl.update()
    if not names:
        obs = [o for o in vl.objects if o.visible_get() or not visible]
    else:
        obs = []
        for n in [names] if isinstance(names, str) else names:
            o = bpy.context.scene.objects.get(n)
            if o:
                obs += [o, *o.children_recursive]
            elif n in bpy.data.collections:
                obs += list(bpy.data.collections[n].all_objects)
            else:
                close = difflib.get_close_matches(n, bpy.context.scene.objects.keys(), 3, 0.4)
                raise Fail(f"No object or collection named {n!r}" + (f". Close: {', '.join(close)}" if close else ""))
    return list(dict.fromkeys(obs))


SHAPES = {"MESH", "CURVE", "SURFACE", "FONT", "META", "CURVES", "POINTCLOUD", "VOLUME", "GREASEPENCIL"}


class Stage:
    """A temporary scene holding only what should be drawn, so nothing in the user's scene is touched."""

    flat = False    # no perspective

    def __init__(self, obs, shading, width, height, samples=24):
        src = bpy.context.scene
        self.sc = sc = bpy.data.scenes.new("_mcp_look")
        self.temp = []
        for o in obs:
            if o.type in SHAPES or o.type == "ARMATURE" or (o.type == "EMPTY" and o.instance_type == "COLLECTION") or (shading == "render" and o.type == "LIGHT"):
                sc.collection.objects.link(o)
        r = sc.render
        r.resolution_x, r.resolution_y, r.resolution_percentage = width, height, 100
        r.image_settings.file_format = "PNG"
        r.image_settings.color_mode = "RGBA"
        for k in dir(r):
            if k.startswith("use_stamp"):
                setattr(r, k, False)  # or the picture holds the path of the .blend, with the user's name in it
        sc.frame_set(src.frame_current)
        sc.view_settings.view_transform = "Standard"
        cam = bpy.data.cameras.new("_mcp_look")
        self.cam = bpy.data.objects.new("_mcp_look", cam)
        self.temp += [(bpy.data.objects, self.cam), (bpy.data.cameras, cam)]
        sc.collection.objects.link(self.cam)
        sc.camera = self.cam
        if shading in ("clay", "parts", "mask"):
            r.engine = "BLENDER_WORKBENCH"
            sh = sc.display.shading
            sh.light, sh.color_type = ("FLAT", "SINGLE") if shading == "mask" else ("STUDIO", "RANDOM" if shading == "parts" else "MATERIAL")
            sh.show_cavity, sh.show_object_outline = shading != "mask", shading != "mask"
            sh.show_specular_highlight = False
            r.film_transparent = shading == "mask"
            sc.display.render_aa = "OFF" if shading == "mask" else "8"
        else:
            r.engine = "BLENDER_EEVEE" if bpy.app.version >= (5, 0) else "BLENDER_EEVEE_NEXT"
            sc.eevee.taa_render_samples = samples
        world = bpy.data.worlds.new("_mcp_look")
        self.temp.append((bpy.data.worlds, world))
        world.color = (0.22, 0.23, 0.25)
        sc.world = world
        if shading == "render":
            sc.world = src.world
            for k in ("view_transform", "look", "exposure", "gamma"):
                try:
                    setattr(sc.view_settings, k, getattr(src.view_settings, k))
                except TypeError:
                    pass
            if src.render.engine == "CYCLES":
                r.engine = "CYCLES"
                sc.cycles.samples, sc.cycles.use_denoising = samples, True
        elif shading in ("material", "wire", "normals"):
            world.use_nodes = True
            bg = next((n for n in world.node_tree.nodes if n.type == "BACKGROUND"), None)
            if bg:
                bg.inputs[0].default_value = (0.35, 0.37, 0.4, 1)
                bg.inputs[1].default_value = 1.0
            for d, e in (((0.5, -0.8, 1), 2.6), ((-1, -0.3, 0.4), 0.9)):
                li = bpy.data.lights.new("_mcp_look", "SUN")
                li.energy = e
                lo = bpy.data.objects.new("_mcp_look", li)
                lo.rotation_euler = Vector(d).to_track_quat("Z", "Y").to_euler()
                sc.collection.objects.link(lo)
                self.temp += [(bpy.data.objects, lo), (bpy.data.lights, li)]
            if shading != "material":
                sc.view_layers[0].material_override = self.override(shading)

    def override(self, kind):
        m = bpy.data.materials.new("_mcp_look")
        self.temp.append((bpy.data.materials, m))
        if not m.node_tree:
            m.use_nodes = True
        nt = m.node_tree
        nt.nodes.clear()
        out, mix = nt.nodes.new("ShaderNodeOutputMaterial"), nt.nodes.new("ShaderNodeMixShader")
        a, b = nt.nodes.new("ShaderNodeBsdfDiffuse"), nt.nodes.new("ShaderNodeEmission")
        a.inputs[0].default_value = (0.6, 0.6, 0.6, 1)
        if kind == "wire":
            f = nt.nodes.new("ShaderNodeWireframe")
            f.use_pixel_size = True
            f.inputs[0].default_value = 1.2
            b.inputs[0].default_value = (0.01, 0.02, 0.05, 1)
            nt.links.new(f.outputs[0], mix.inputs[0])
        else:
            f = nt.nodes.new("ShaderNodeNewGeometry")
            b.inputs[0].default_value = (1, 0.02, 0.02, 1)
            nt.links.new(f.outputs["Backfacing"], mix.inputs[0])
        nt.links.new(a.outputs[0], mix.inputs[1])
        nt.links.new(b.outputs[0], mix.inputs[2])
        nt.links.new(mix.outputs[0], out.inputs[0])
        return m

    def aim(self, direction, center, radius, distance=None, box=None):
        d = Vector(direction).normalized()
        c = self.cam.data
        c.lens = 60
        r = self.sc.render
        c.sensor_fit = "VERTICAL" if r.resolution_x >= r.resolution_y else "HORIZONTAL"
        half = math.atan(c.sensor_height / 2 / c.lens) if c.sensor_fit == "VERTICAL" else math.atan(c.sensor_width / 2 / c.lens)
        turn = d.to_track_quat("Z", "Y").to_matrix()
        dist = distance or radius / math.sin(half) * 1.02
        if box and not distance:
            # -- Close enough that the box just fits (square picture), instead of the sphere around it
            pts = [turn.transposed() @ (Vector((x, y, z)) - Vector(center)) for x in (box.min.x, box.max.x) for y in (box.min.y, box.max.y) for z in (box.min.z, box.max.z)]
            dist = max(max(abs(q.x), abs(q.y)) / math.tan(half) + q.z for q in pts) * 1.06
        if self.flat:
            half_width = max(max(abs(q.x), abs(q.y)) for q in pts) if box and not distance else radius
            c.type, c.ortho_scale, dist = "ORTHO", half_width * 2.12, radius * 4
        c.clip_start, c.clip_end = max(0.001, dist / 1000), dist * 20 + radius * 4
        self.cam.matrix_world = Matrix.Translation(Vector(center) + d * dist) @ turn.to_4x4()

    def use_camera(self, ob):
        for k in ("type", "lens", "ortho_scale", "sensor_width", "sensor_height", "sensor_fit", "shift_x", "shift_y", "clip_start", "clip_end"):
            setattr(self.cam.data, k, getattr(ob.data, k))
        self.cam.matrix_world = ob.matrix_world

    def use_window(self, space):
        r3, c = space.region_3d, self.cam.data
        if r3.view_perspective == "CAMERA" and bpy.context.scene.camera:
            return self.use_camera(bpy.context.scene.camera)
        # -- A 3D view is a camera with a 72 mm sensor
        c.lens, c.sensor_width, c.sensor_fit, c.clip_start, c.clip_end = space.lens, 72, "HORIZONTAL", space.clip_start, space.clip_end
        self.cam.matrix_world = r3.view_matrix.inverted()
        if r3.view_perspective == "ORTHO":
            c.type, c.ortho_scale = "ORTHO", r3.view_distance * 72 / space.lens
            self.cam.matrix_world = self.cam.matrix_world @ Matrix.Translation((0, 0, space.clip_end / 2))

    def shoot(self):
        path = os.path.join(TMP, "tile.png")
        self.sc.render.filepath = path
        bpy.ops.render.render(write_still=True, scene=self.sc.name)
        return read_image(path)

    def close(self):
        bpy.data.scenes.remove(self.sc)
        for pool, item in self.temp:
            pool.remove(item)


def read_image(path):
    """Float RGBA array, top row first, exactly as stored in the file."""
    if not os.path.isfile(path):
        raise Fail(f"No such picture: {path}")
    img = bpy.data.images.load(path, check_existing=False)
    try:
        img.colorspace_settings.name = "Non-Color"
        w, h = img.size
        if not w:
            raise Fail(f"Can't read the image {path}")
        a = np.empty(w * h * 4, dtype=np.float32)
        img.pixels.foreach_get(a)
        return a.reshape(h, w, 4)[::-1].copy()
    finally:
        bpy.data.images.remove(img)


def write_image(a, name="look"):
    State.count += 1
    path = os.path.join(TMP, f"{name}{State.count}.png")
    h, w = a.shape[:2]
    img = bpy.data.images.new("_mcp_out", w, h, alpha=False)
    try:
        img.colorspace_settings.name = "Non-Color"
        a = a.copy()
        a[..., 3] = 1
        img.pixels.foreach_set(a[::-1].astype(np.float32).ravel())
        img.filepath_raw, img.file_format = path, "PNG"
        img.save()
    finally:
        bpy.data.images.remove(img)
    return path


GLYPH = {"0": "111101101101111", "1": "010110010010111", "2": "111001111100111", "3": "111001111001111", "4": "101101111001001",
         "5": "111100111001111", "6": "111100111101111", "7": "111001001001001", "8": "111101111101111", "9": "111101111001111"}


def stamp(a, number):
    s = max(3, a.shape[0] // 90)
    text = str(number)
    a[:s * 7, :s * (4 * len(text) + 1), :3] = 0.05
    for i, ch in enumerate(text):
        for k, bit in enumerate(GLYPH[ch]):
            if bit == "1":
                y, x = s * (1 + k // 3), s * (1 + 4 * i + k % 3)
                a[y:y + s, x:x + s, :3] = 1


def sheet(tiles, columns=None):
    n = len(tiles)
    if n == 1:
        return tiles[0]
    cols = columns or math.ceil(math.sqrt(n))
    h, w = max(t.shape[0] for t in tiles), max(t.shape[1] for t in tiles)
    rows = math.ceil(n / cols)
    out = np.full((rows * h + (rows - 1) * 4, cols * w + (cols - 1) * 4, 4), 0.05, dtype=np.float32)
    for i, t in enumerate(tiles):
        y, x = (i // cols) * (h + 4), (i % cols) * (w + 4)
        out[y:y + t.shape[0], x:x + t.shape[1]] = t
    return out


def frame(obs):
    solid = [o for o in obs if o.type in SHAPES or o.type == "EMPTY" and o.instance_type == "COLLECTION"]
    if not solid:
        raise Fail("Nothing visible to look at")
    b = bl.bounds(*solid)
    return b, max(b.size.length / 2, 0.01)


def look(target=None, views=None, shading="material", size=768, distance=None, focus=None, radius=None, number=None, frames=None):
    obs = targets(target)
    if shading not in ("material", "render", "clay", "parts", "wire", "normals"):
        raise Fail("shading is one of material, render, clay, parts, wire, normals")
    b, r = frame(obs)
    center = b.center if focus is None else Vector(focus)
    r = radius or r
    if isinstance(views, str):
        views = [views]
    if frames:
        views = [(views or ["three_quarter"])[0]] * len(frames)
    views = views or ["three_quarter", "front", "right", "back"]
    if len(views) == 3 and not isinstance(views[0], (str, list, tuple)):
        views = [views]
    cols = math.ceil(math.sqrt(len(views)))
    side = max(96, min(2048, size) // cols)
    keep = bpy.context.scene.frame_current
    if shading == "render" and not any(o.type == "LIGHT" for o in bpy.context.scene.objects) and not bpy.context.scene.world:
        raise Fail("The scene has no light, so render would be black: use shading material, or add lights")
    if shading == "render":
        obs = obs + [o for o in bpy.context.view_layer.objects if o.type == "LIGHT" and o not in obs]
    tiles = []
    st = Stage(obs, shading, side, side)
    try:
        for i, v in enumerate(views):
            if frames:
                bpy.context.scene.frame_set(frames[i])
                st.sc.frame_set(frames[i])
            if v == "camera":
                cam = bpy.context.scene.camera
                if not cam:
                    raise Fail("The scene has no camera")
                st.use_camera(cam)
            elif v == "user":
                st.use_window(user_view())
            else:
                if isinstance(v, str) and v not in VIEWS:
                    raise Fail(f"Unknown view {v!r}: use {', '.join(VIEWS)}, camera, user, or [x, y, z]")
                st.aim(VIEWS[v] if isinstance(v, str) else v, center, r, distance, b if focus is None and radius is None else None)
            tiles.append(st.shoot())
    finally:
        st.close()
        if frames:
            bpy.context.scene.frame_set(keep)
    out = sheet(tiles)
    if number is not None:
        stamp(out, number)
    names = [str(f) for f in frames] if frames else [v if isinstance(v, str) else fmt(v) for v in views]
    order = f"Tiles, left to right then down: {', '.join(names)}. " if len(names) > 1 else f"View: {names[0]}. "
    return {"text": order + f"Shown: size {fmt(b.size)}, center {fmt(b.center)}", "images": [write_image(out)]}


# ---------------------------------------------------------------- checking

def islands(ob, dg):
    """Connected pieces of the evaluated mesh, in world space: (verts, tris)"""
    ev = ob.evaluated_get(dg)
    me = ev.to_mesh()
    try:
        n = len(me.vertices)
        if not n or not len(me.polygons):
            return []
        co = np.empty(n * 3)
        me.vertices.foreach_get("co", co)
        m = np.array(ev.matrix_world)
        co = co.reshape(-1, 3) @ m[:3, :3].T + m[:3, 3]
        me.calc_loop_triangles()
        tri = np.empty(len(me.loop_triangles) * 3, dtype=np.int64)
        me.loop_triangles.foreach_get("vertices", tri)
        tri = tri.reshape(-1, 3)
        # -- Vertices in the same place count as joined: hard edges are often split
        _, same = np.unique(np.round(co, 5), axis=0, return_inverse=True)
        same = same.ravel()
        label = np.arange(same.max() + 1)
        a = np.concatenate([same[tri[:, 0]], same[tri[:, 1]]])
        b = np.concatenate([same[tri[:, 1]], same[tri[:, 2]]])
        while True:
            low = np.minimum(label[a], label[b])
            new = label.copy()
            np.minimum.at(new, a, low)
            np.minimum.at(new, b, low)
            new = new[new]
            if (new == label).all():
                break
            label = new
        part = label[same][tri[:, 0]]
        order = np.argsort(part, kind="stable")
        out = []
        for t in np.split(tri[order], np.nonzero(np.diff(part[order]))[0] + 1):
            used, idx = np.unique(t, return_inverse=True)
            out.append((co[used], idx.reshape(-1, 3)))
        return out
    finally:
        ev.to_mesh_clear()


class Piece:
    def __init__(self, name, co, tri, ob):
        self.name, self.co, self.tri = name, co, tri
        # -- Plain color, or None when textured: two plain faces of one color can't visibly flicker
        mats = {s.material for s in ob.material_slots}
        m = mats.pop() if len(mats) == 1 else None
        self.plain = m.name if m and not (m.node_tree and any(n.type.startswith("TEX_") for n in m.node_tree.nodes)) else None
        self.lo, self.hi = co.min(0), co.max(0)
        self.bvh = BVHTree.FromPolygons(co.tolist(), tri.tolist(), all_triangles=True)

    def gap(self, other):
        """Smallest distance between the surfaces (sampled), and where on self and on other; 0 if they cross or one holds the other"""
        if self.bvh.overlap(other.bvh):
            return 0.0, None, None
        best = (math.inf, None, None)
        for a, b in ((self, other), (other, self)):
            step = max(1, len(a.co) // 400)
            for p in a.co[::step]:
                hit = b.bvh.find_nearest(Vector(p), best[0])
                if hit[0] is not None and hit[3] < best[0]:
                    best = (hit[3], Vector(p), hit[0]) if a is self else (hit[3], hit[0], Vector(p))
        for a, b in ((self, other), (other, self)):
            if (a.lo >= b.lo).all() and (a.hi <= b.hi).all() and b.holds(a.co[0]):
                return 0.0, None, None
        return best

    def holds(self, p):
        n, o, d = 0, Vector(p), Vector((0.577, 0.211, 0.789)).normalized()
        while n < 64:
            hit = self.bvh.ray_cast(o, d)
            if hit[0] is None:
                break
            n += 1
            o = hit[0] + d * 1e-5
        return n % 2 == 1


MOST_PIECES = 5000        # a few seconds
MOST_AROUND = 200_000     # faces around what a script changed, as this runs after every script


def problems(names=None, brief=False):
    obs = [o for o in targets(names) if o.type == "MESH"]
    dg = bpy.context.evaluated_depsgraph_get()
    found, pieces = [], []
    for o in obs:
        isl = islands(o, dg)
        if not isl:
            found.append(f"{o.name}: has no faces")
            continue
        tris = sum(len(t) for _, t in isl)
        if tris > 20000:
            found.append(f"{o.name}: {tris} triangles, over Roblox's 20,000 per mesh. bl.decimate(ob, 15000), or lower detail")
        for i, (co, tri) in enumerate(isl):
            pieces.append(Piece(o.name if len(isl) == 1 else f"{o.name} piece {i + 1}", co, tri, o))
        found += surface(o, dg)
    # -- After a script only what changed is reported, but judged against everything visible
    rest = [o for o in targets(None) if o.type == "MESH" and o not in obs] if brief and pieces else []
    extra = [Piece(o.name, *x, o) for o in rest for x in islands(o, dg)] if sum(len(o.data.polygons) for o in rest) <= MOST_AROUND else None
    if extra is None or len(pieces) + len(extra) > MOST_PIECES:
        why = f"{len(pieces)} separate pieces" if len(pieces) > MOST_PIECES else f"all that is around it, {len(rest)} objects"
        # -- First, so it's never among what is cut off
        found.insert(0, f"NOT CHECKED: floating parts and flicker, because of {why}. Use check with a smaller target (up to {MOST_PIECES} pieces)")
    elif len(pieces) + len(extra) > 1:
        found += contact(pieces, extra)
        found += fighting(pieces + extra, len(pieces))
    limit = 8 if brief else 40
    return found[:limit] + ([f"... and {len(found) - limit} more (use check)"] if len(found) > limit else [])


def surface(o, dg):
    out = []
    ev = o.evaluated_get(dg)
    bm = bmesh.new()
    try:
        bm.from_mesh(ev.data)
        bmesh.ops.remove_doubles(bm, verts=bm.verts, dist=1e-5)
        holes = sum(1 for e in bm.edges if len(e.link_faces) == 1)
        bad = sum(1 for e in bm.edges if len(e.link_faces) > 2)
        if holes > o.get(bl.OPEN, 0):  # more than bl.trim opened on purpose
            out.append(f"{o.name}: {holes} open edges (holes). Fine if hidden, otherwise close them: Roblox doesn't draw back faces")
        elif not holes and not bad and bm.calc_volume(signed=True) * o.matrix_world.determinant() < 0:
            out.append(f"{o.name}: inside out. Use bl.clean(ob)")
        if bad:
            out.append(f"{o.name}: {bad} edges shared by 3+ faces. bl.fuse overlapping parts, or bl.clean")
    finally:
        bm.free()
    mats = {s.material for s in o.material_slots if s.material}
    used = {p.material_index for p in ev.data.polygons}
    if len(used) > 1:
        out.append(f"{o.name}: {len(used)} materials, so Roblox makes {len(used)} MeshParts. bl.bake combines them")
    if not ev.data.uv_layers and any(n.type == "TEX_IMAGE" for m in mats if m.node_tree for n in m.node_tree.nodes):
        out.append(f"{o.name}: image texture but no UVs. bl.unwrap(ob)")
    made = {n.bl_idname[13:] if n.bl_idname.startswith("ShaderNodeTex") else n.bl_label for m in mats if m.node_tree for n in m.node_tree.nodes
            if n.type.startswith("TEX_") and n.type not in ("TEX_IMAGE", "TEX_COORD") or n.type == "BUMP"}
    if made:
        out.append(f"{o.name}: procedural {', '.join(sorted(made))} doesn't reach Roblox. bl.bake(ob) turns it into images")
    return out


def contact(pieces, extra=()):
    everything = list(pieces) + list(extra)
    size = float(np.linalg.norm(np.max([p.hi for p in pieces], 0) - np.min([p.lo for p in pieces], 0)))
    touch = max(0.001, size * 0.001)
    n = len(everything)
    parent = list(range(n))

    def root(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    lo, hi = np.array([p.lo for p in everything]), np.array([p.hi for p in everything])
    for i in range(1, n):
        for j in np.nonzero(((lo[i] - touch <= hi[:i]) & (lo[:i] - touch <= hi[i])).all(1))[0]:
            if root(i) != root(j) and everything[i].gap(everything[j])[0] <= touch:
                parent[root(i)] = root(j)
    group = np.array([root(i) for i in range(n)])
    groups = {}
    for i, p in zip(group, everything):
        groups.setdefault(i, []).append(p)
    if len(groups) < 2:
        return []
    floor = min(p.lo[2] for p in everything)
    stands = touch * 2
    main = max(groups.values(), key=lambda g: float(np.prod(np.max([p.hi for p in g], 0) - np.min([p.lo for p in g], 0) + 1e-6)))
    out, mine = [], {id(p) for p in pieces}
    for k, g in groups.items():
        low = min(p.lo[2] for p in g)
        if g is main or low - floor <= stands or abs(low) <= stands or not any(id(p) in mine for p in g):
            continue
        best = (math.inf, None, None, None)
        for a in g[:20]:
            # -- Their boxes are never further apart than they are, so the rest can be left out once those are
            apart = np.linalg.norm(np.maximum(0, np.maximum(lo - a.hi, a.lo - hi)), axis=1)
            for j in np.argsort(apart, kind="stable"):
                if apart[j] >= best[0]:
                    break
                if group[j] != k:
                    d = a.gap(everything[j])
                    if d[0] < best[0]:
                        best = (*d, everything[j])
        dist, p, q, b = best
        names = ", ".join(dict.fromkeys(x.name for x in g[:4])) + (f" and {len(g) - 4} more" if len(g) > 4 else "")
        move = f" To touch, move it {fmt(q - p)}" if p is not None else ""
        out.append(f"Floating: {names} touches nothing. Nearest is {b.name}, {dist:.3g} away.{move}")
    return out


def fighting(pieces, mine):
    """Faces of different pieces lying in the same plane and facing the same way: they flicker"""
    planes = {}
    floor = min(p.lo[2] for p in pieces)
    for i, p in enumerate(pieces):
        v = p.co[p.tri]
        nrm = np.cross(v[:, 1] - v[:, 0], v[:, 2] - v[:, 0])
        ln = np.linalg.norm(nrm, axis=1)
        ok = ln > 1e-9
        nrm, v = nrm[ok] / ln[ok, None], v[ok]
        dist = (nrm * v[:, 0]).sum(1)
        for k, (a, d) in enumerate(zip(np.round(nrm, 2) + 0.0, np.round(dist, 3) + 0.0)):
            if a[2] < -0.99 and abs(d + floor) < 0.002:
                continue  # the underside: nobody sees it
            planes.setdefault((*a, d), {}).setdefault(i, []).append(v[k])
    pairs = {}
    for key, users in planes.items():
        if len(users) < 2:
            continue
        axis = int(np.argmax(np.abs(key[:3])))
        flat = [i for i in range(3) if i != axis]
        ids = list(users)
        lo, hi = (np.array([f([t.reshape(-1, 3) for t in users[i]], (0, 1))[flat] for i in ids]) for f in (np.min, np.max))
        for x in range(1, len(ids)):
            for y in np.nonzero(((lo[x] < hi[:x] - 1e-5) & (lo[:x] < hi[x] - 1e-5)).all(1))[0]:
                one, two = pieces[ids[x]], pieces[ids[y]]
                if ids[x] >= mine and ids[y] >= mine or one.plain and one.plain == two.plain:
                    continue
                a = np.array(users[ids[x]])[:, :, flat][:200]
                b = np.array(users[ids[y]])[:, :, flat][:200]
                area = overlap_area(a, b)
                if area > 1e-4:
                    k = (pieces[ids[y]].name, pieces[ids[x]].name)
                    pairs[k] = pairs.get(k, 0) + area
    return [f"Flicker: {a} and {b} have faces in the same plane (about {area:.3g} square studs). Move one by 0.02 or more"
            for (a, b), area in sorted(pairs.items(), key=lambda x: -x[1])[:6]]


def overlap_area(a, b):
    """Shared area of two sets of 2D triangles"""
    total = 0.0
    alo, ahi, blo, bhi = a.min(1), a.max(1), b.min(1), b.max(1)
    for i in range(len(a)):
        for j in np.nonzero(((alo[i] < bhi - 1e-5) & (blo < ahi[i] - 1e-5)).all(1))[0]:
            poly, clip = [tuple(p) for p in a[i]], b[j]
            s = np.sign((clip[1][0] - clip[0][0]) * (clip[2][1] - clip[0][1]) - (clip[1][1] - clip[0][1]) * (clip[2][0] - clip[0][0]))
            for k in range(3):
                p, q, new = clip[k], clip[(k + 1) % 3], []
                side = [s * ((q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])) for r in poly]
                for m in range(len(poly)):
                    c, d = poly[m], poly[(m + 1) % len(poly)]
                    sc, sd = side[m], side[(m + 1) % len(poly)]
                    if sc >= 0:
                        new.append(c)
                    if (sc > 0 > sd) or (sc < 0 < sd):
                        t = sc / (sc - sd)
                        new.append((c[0] + (d[0] - c[0]) * t, c[1] + (d[1] - c[1]) * t))
                poly = new
                if not poly:
                    break
            if len(poly) > 2:
                total += abs(sum(poly[m][0] * poly[(m + 1) % len(poly)][1] - poly[(m + 1) % len(poly)][0] * poly[m][1] for m in range(len(poly)))) / 2
    return total


def spare(target):
    """Objects that would look the same with far fewer triangles, measured on a copy"""
    out, done, end = [], set(), time.monotonic() + 20
    for o in targets(target):
        if o.type != "MESH" or o.data in done or o.vertex_groups or o.data.shape_keys or time.monotonic() > end:
            continue
        done.add(o.data)
        o.data.calc_loop_triangles()
        copy = o.copy()
        copy.data = o.data.copy()
        bpy.context.scene.collection.objects.link(copy)
        try:
            bl.apply(copy, modifiers=True)
            copy.data.calc_loop_triangles()
            now = len(copy.data.loop_triangles)
            if not 60 <= now <= 20000:
                continue
            bl.trim(copy)
            copy.data.calc_loop_triangles()
            less = len(copy.data.loop_triangles)
        finally:
            me = copy.data
            bpy.data.objects.remove(copy)
            bpy.data.meshes.remove(me)
        if now - less >= max(30, now * 0.2):
            out.append(f"Too many triangles: {o.name} has {now} and would look much the same with {less}. bl.trim(ob) before smooth and bake")
    return out


def check(target=None):
    found = problems(target) + spare(target)
    f = facts()
    names = [o.name for o in targets(target) if o.type == "MESH"]
    head = f"{len(names)} mesh objects, {sum(f[n][3] for n in names if n in f)} triangles"
    return {"text": head + (": no problems found" if not found else "\n" + "\n".join(found))}


# ---------------------------------------------------------------- comparing with a reference picture

def mask_of(a):
    if (a[..., 3] < 0.5).mean() > 0.02:
        return a[..., 3] >= 0.5
    edge = np.concatenate([a[0], a[-1], a[:, 0], a[:, -1]])[:, :3]
    back = np.median(edge, axis=0)
    if np.abs(edge - back).max(1).mean() > 0.12:
        raise Fail("The reference needs a plain or transparent background to compare outlines. Crop it, remove its background, or judge by eye with look")
    m = np.abs(a[..., :3] - back).max(-1) > 0.09
    # -- Drops specks: a pixel stays if most of its neighborhood is set
    s = sum(np.roll(np.roll(m, i, 0), j, 1).astype(np.int8) for i in (-1, 0, 1) for j in (-1, 0, 1))
    return s >= 5


def fit(mask, n=256):
    """Crops to the outline and scales its height to n rows; the width keeps its proportion, centered"""
    ys, xs = np.nonzero(mask)
    if not len(ys):
        raise Fail("Found no shape in the picture")
    m = mask[ys.min():ys.max() + 1, xs.min():xs.max() + 1]
    h, w = m.shape
    nw = max(1, round(w * n / h))
    m = m[(np.arange(n) * h // n)][:, (np.arange(nw) * w // nw)]
    return m, w / h


def pad(m, w):
    out = np.zeros((m.shape[0], w), bool)
    x = (w - m.shape[1]) // 2
    out[:, x:x + m.shape[1]] = m
    return out


def references(reference, view="front"):
    """[(view, picture, outline, width by height)] from a path, or from {view: path, ...}"""
    out = []
    for v, path in (reference.items() if isinstance(reference, dict) else [(view, reference)]):
        if isinstance(v, str) and v not in VIEWS:
            raise Fail(f"Unknown view {v!r}: use {', '.join(VIEWS)}")
        ref = read_image(os.path.abspath(os.path.expanduser(path)))
        if max(ref.shape[:2]) > 1024:
            k = math.ceil(max(ref.shape[:2]) / 1024)
            ref = ref[::k, ::k]
        out.append((v, ref, *fit(mask_of(ref))))
    if not out:
        raise Fail("Pass at least one reference picture")
    return out


def overlap(mask, rm):
    mm, aspect = fit(mask)
    w = max(mm.shape[1], rm.shape[1])
    x, y = pad(mm, w), pad(rm, w)
    return (x & y).sum() / max(1, (x | y).sum()), x, y, aspect


def compare(reference, target=None, view="front", search=False, flat=False, number=None):
    refs = references(reference, view)
    obs = targets(target)
    b, r = frame(obs)
    notes, rows, scores = [], [], []
    for view, ref, rm, raspect in refs:
        st = Stage(obs, "mask", 256, 256)
        st.flat = flat
        try:
            def shot(d):
                st.aim(d, b.center, r, box=b)
                return overlap(st.shoot()[..., 3] >= 0.5, rm)
            if search and len(refs) == 1:
                tried = [(math.sin(a) * math.cos(e), -math.cos(a) * math.cos(e), math.sin(e))
                         for a in (i * math.pi / 8 for i in range(16)) for e in (0, 0.35)]
                view = max(tried, key=lambda d: shot(d)[0])
            direction = VIEWS[view] if isinstance(view, str) else view
            iou, x, y, aspect = shot(direction)
        finally:
            st.close()
        scores.append(float(iou))
        lines = [f"Outline match {iou * 100:.0f}% from {view if isinstance(view, str) else fmt(view)}"]
        if abs(aspect / raspect - 1) > 0.04:
            lines.append(f"Overall: {abs(aspect / raspect - 1) * 100:.0f}% too {'wide' if aspect > raspect else 'narrow'} for its height")
        # -- Width by height, in ten bands, says where to change what
        mw, yw = x.sum(1).reshape(-1), y.sum(1).reshape(-1)
        bands = []
        for i in range(10):
            s = slice(i * 256 // 10, (i + 1) * 256 // 10)
            a, c = mw[s].mean(), yw[s].mean()
            if abs(a - c) > 0.05 * max(yw.max(), 1):
                bands.append(f"{95 - i * 10}% up: {'wider' if a > c else 'narrower'} by {abs(a - c) / max(c, 1) * 100:.0f}%")
        if bands:
            lines.append("Model vs reference width at height: " + "; ".join(bands))
        notes.append("\n  ".join(lines))
        over = np.ones((*x.shape, 4), np.float32)
        over[x & y] = (0.6, 0.6, 0.6, 1)
        over[x & ~y] = (0.15, 0.35, 1, 1)
        over[~x & y] = (1, 0.25, 0.15, 1)
        h = 512 if len(refs) == 1 else 384
        rows.append([scaled(ref, h, True), None, scaled(over, h)])
        st = Stage(obs, "clay", h, h)
        st.flat = flat
        try:
            st.aim(direction, b.center, r, box=b)
            rows[-1][1] = st.shoot()
        finally:
            st.close()
    if len(refs) > 1:
        notes.insert(0, f"Outline match {np.mean(scores) * 100:.0f}% on average")
    widths = [max(row[i].shape[1] for row in rows) for i in range(3)]
    full = []
    for row in rows:
        cells = []
        for tile, w in zip(row, widths):
            c = np.full((tile.shape[0], w + 6, 4), 0.05, np.float32)
            c[:, :tile.shape[1]] = tile
            cells.append(c)
        full += [np.concatenate(cells, 1), np.full((6, sum(widths) + 18, 4), 0.05, np.float32)]
    out = np.concatenate(full[:-1])
    if number is not None:
        stamp(out, number)
    notes.append("Sizes are evened out first; 90%+ is close. Picture: reference, model, overlay (red = missing from the model, blue = extra)")
    return {"text": "\n".join(notes), "images": [write_image(out, "compare")], "score": float(np.mean(scores))}


def scaled(a, h, blend=False):
    w = max(1, a.shape[1] * h // a.shape[0])
    a = a[(np.arange(h) * a.shape[0] // h)][:, (np.arange(w) * a.shape[1] // w)].copy()
    if blend:
        a[..., :3] = a[..., :3] * a[..., 3:] + (1 - a[..., 3:]) * 0.9
    return a


# ---------------------------------------------------------------- finding the best numbers

class Tuning:
    base = code = refs = target = None
    flat = False


def tune_setup(base, script, reference=None, target=None, flat=None):
    try:
        Tuning.code = compile(script, "<script>", "exec")
    except SyntaxError as e:
        raise Fail(explain(e, script, 0))
    Tuning.base, Tuning.source, Tuning.target, Tuning.flat = base, script, target, bool(flat)
    Tuning.refs = references(reference) if reference else None


def tune_try(values):
    load(Tuning.base)
    env = {**script_names(), "P": dict(values)}
    try:
        with Watchdog(20), redirect_stdout(io.StringIO()):
            exec(Tuning.code, env)
    except BaseException as e:
        raise Fail(explain(e, Tuning.source, 20))
    if bpy.context.mode != "OBJECT":
        bpy.ops.object.mode_set(mode="OBJECT")
    extra = env.get("score")
    if not Tuning.refs:
        if not isinstance(extra, (int, float, np.number)) or not math.isfinite(extra):
            raise Fail("Without a reference, the script must set score to a number (higher is better)")
        return {"score": float(extra)}
    obs = targets(Tuning.target)
    b, r = frame(obs)
    st = Stage(obs, "mask", 256, 256)
    st.flat = Tuning.flat
    try:
        total = 0
        for view, _, rm, _ in Tuning.refs:
            st.aim(VIEWS[view], b.center, r, box=b)
            total += overlap(st.shoot()[..., 3] >= 0.5, rm)[0]
    finally:
        st.close()
    return {"score": float(total / len(Tuning.refs))}


# ---------------------------------------------------------------- free textures

def textures(query):
    words = [w for w in re.split(r"\W+", query.lower()) if w]
    every = bl._polyhaven("https://api.polyhaven.com/assets?t=textures", keep=True)
    found = []
    for k, v in every.items():
        name, tags = (k + " " + v["name"]).lower(), " ".join(v.get("tags", []) + v.get("categories", [])).lower()
        # -- "planks" also finds plank
        s = sum(3 if w.rstrip("s") in name else 1 if w.rstrip("s") in tags else 0 for w in words)
        if s:
            found.append((s, v.get("download_count", 0), k, v))
    found = sorted(found, key=lambda f: (-f[0], -f[1]))[:9]
    if not found:
        raise Fail(f"Nothing matches {query!r}. Try one plain word, such as wood, brick, metal, fabric or grass")
    tiles, lines = [], []
    for i, (_, _, k, v) in enumerate(found):
        path = os.path.join(TMP, "thumb.png")
        with open(path, "wb") as f:
            f.write(bl._polyhaven(f"https://cdn.polyhaven.com/asset_img/thumbs/{k}.png?width=200&height=200", raw=True))
        t = np.full((200, 200, 4), 0.3, np.float32)
        a = read_image(path)[:200, :200]
        t[:a.shape[0], :a.shape[1], :3] = a[..., :3] * a[..., 3:] + 0.3 * (1 - a[..., 3:])
        stamp(t, i + 1)
        tiles.append(t)
        d = v.get("dimensions") or [0, 0]
        lines.append(f"[{i + 1}] {k}: {d[0] / 1000:.1f} m wide; {', '.join(v.get('tags', [])[:6])}")
    return {"text": "\n".join(lines) + "\nUse one with bl.texture(id, tile=studs per repeat), then bl.bake", "images": [write_image(sheet(tiles))]}


# ---------------------------------------------------------------- other file formats

def import_file(path):
    if not os.path.isfile(path):
        raise Fail(f"No such file: {path}")
    ext = os.path.splitext(path)[1].lower()
    label = f"import {os.path.basename(path)}"
    if not State.live:
        checkpoint(label)
    before = facts()
    with window_step(label):
        read_file(path, ext)
    bpy.context.view_layer.update()
    return {"text": "\n".join(diff(before, facts()) or ["The file had nothing in it"])}


def read_file(path, ext):
    if ext == ".blend":
        merge(path)
    else:
        ops = {".glb": lambda: bpy.ops.import_scene.gltf, ".gltf": lambda: bpy.ops.import_scene.gltf, ".obj": lambda: bpy.ops.wm.obj_import, ".stl": lambda: bpy.ops.wm.stl_import,
               ".fbx": lambda: bpy.ops.wm.fbx_import if "fbx_import" in dir(bpy.ops.wm) else bpy.ops.import_scene.fbx}
        if ext not in ops:
            raise Fail(f"Can't import {ext or 'that'}: use .glb, .gltf, .fbx, .obj, .stl or .blend")
        try:
            ops[ext]()(filepath=path)
        except (RuntimeError, AttributeError) as e:
            raise Fail(f"Import failed: {e}")


def export(path, target=None, overwrite=False):
    ext = os.path.splitext(path)[1].lower()
    if ext not in (".glb", ".fbx", ".obj", ".stl"):
        raise Fail("Export to a path ending in .glb, .fbx, .obj or .stl")
    if os.path.exists(path) and not overwrite:
        raise Fail(f"{path} already exists. Pick another name, or pass overwrite=true if the user agreed")
    obs = [o for o in targets(target) if o.type in SHAPES or o.type in ("ARMATURE", "EMPTY")]
    if not any(o.type in SHAPES for o in obs):
        raise Fail("Nothing to export")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if bpy.context.mode != "OBJECT":
        bpy.ops.object.mode_set(mode="OBJECT")
    vl = bpy.context.view_layer
    chosen, active = [o for o in vl.objects if o.select_get()], vl.objects.active
    try:
        for o in vl.objects:
            o.select_set(o in obs)
        vl.objects.active = next(o for o in obs if o.type in SHAPES)
        if ext == ".glb":
            # -- Applying modifiers would drop shape keys
            bpy.ops.export_scene.gltf(filepath=path, export_format="GLB", use_selection=True, export_apply=not any(getattr(o.data, "shape_keys", None) for o in obs))
        elif ext == ".fbx":
            bpy.ops.export_scene.fbx(filepath=path, use_selection=True, path_mode="COPY", embed_textures=True, add_leaf_bones=False)
        elif ext == ".obj":
            bpy.ops.wm.obj_export(filepath=path, export_selected_objects=True)
        else:
            bpy.ops.wm.stl_export(filepath=path, export_selected_objects=True)
    except RuntimeError as e:
        raise Fail(f"Export failed: {e}")
    finally:
        for o in vl.objects:
            o.select_set(o in chosen)
        vl.objects.active = active
    f = facts()
    if not os.path.isfile(path):
        raise Fail("Blender reported no error but wrote no file")
    return {"text": f"Exported {len(obs)} objects, {sum(f[o.name][3] for o in obs if o.name in f)} triangles to {path} ({os.path.getsize(path) / 1024:.0f} KB)"}


# ---------------------------------------------------------------- reading the scene and the API

def inspect(target=None, details=False):
    f = facts()
    if not target:
        sc = bpy.context.scene
        lines = [scene_line(), f"File: {State.path or 'not saved'}; frame {sc.frame_current} of {sc.frame_start}-{sc.frame_end}; engine {sc.render.engine}"]
        if State.live:
            active, chosen = bpy.context.view_layer.objects.active, [o.name for o in bpy.context.view_layer.objects if o.select_get()]
            lines.append(f"The user is in {bpy.context.mode.replace('_', ' ').lower()} mode, active: {active.name if active else 'nothing'}, selected: {', '.join(chosen[:20]) or 'nothing'}")
        users = {}
        for o in sc.objects:
            if o.type == "MESH":
                users.setdefault(o.data.name, []).append(o.name)
        shown = 0
        for n, (t, loc, dim, tris, mats, mods) in f.items():
            o = sc.objects[n]
            if t == "MESH" and users[o.data.name][0] != n:
                continue
            shown += 1
            if shown > 60:
                lines.append(f"... {len(f) - 60} more: pass target")
                break
            same = len(users.get(o.data.name, ())) - 1 if t == "MESH" else 0
            lines.append(f"{n}: {t.lower()} size {fmt(dim)} at {fmt(loc)}" + (f", {tris} tris" if tris else "") + (f", {'/'.join(map(str, mats))}" if mats else "")
                         + (f", {'+'.join(mods)}" if mods else "") + (f", in {o.parent.name}" if o.parent else "") + (f", +{same} linked copies" if same else "")
                         + ("" if o.visible_get() else ", hidden"))
        return {"text": "\n".join(lines)}
    lines = []
    for o in targets(target, visible=False)[:12]:
        t, loc, dim, tris, mats, mods = f.get(o.name) or (o.type, o.location, o.dimensions, 0, (), ())
        b = bl.bounds(o) if o.type in SHAPES else None
        lines.append(f"{o.name}: {t.lower()} at {fmt(loc)}, rotation {fmt(math.degrees(a) for a in o.matrix_world.to_euler())}, scale {fmt(o.scale)}")
        if b:
            lines.append(f"  world box {fmt(b.min)} to {fmt(b.max)}, size {fmt(b.size)}")
        if t == "MESH":
            me = o.data
            lines.append(f"  {len(me.vertices)} vertices, {len(me.polygons)} faces, {tris} tris with modifiers; UVs {me.uv_layers.keys()}; used by {me.users} objects")
        for m in o.modifiers:
            props = {p.identifier: getattr(m, p.identifier) for p in m.bl_rna.properties if not p.is_readonly and not p.identifier.startswith(("show_", "use_pin", "is_", "name"))}
            lines.append(f"  modifier {m.name}: " + ", ".join(f"{k}={v if not isinstance(v, float) else round(v, 4)}" for k, v in list(props.items())[:14]))
        for s in o.material_slots:
            if s.material:
                lines += material_lines(s.material)
        if o.type == "ARMATURE":
            lines += [f"  bone {x.name} in {x.parent.name if x.parent else None}: {fmt(x.head_local)} to {fmt(x.tail_local)}" for x in o.data.bones][:60]
        if o.animation_data and o.animation_data.action:
            a = o.animation_data.action
            lines.append(f"  action {a.name}, frames {fmt(a.frame_range)}")
        ids = {k: v for k, v in o.items() if isinstance(v, (str, int, float)) and not k.startswith("_")}
        if ids:
            lines.append(f"  custom properties {ids}")
    return {"text": "\n".join(lines)}


def material_lines(m):
    out = [f"  material {m.name}:"]
    for n in m.node_tree.nodes if m.node_tree else ():
        if n.type == "OUTPUT_MATERIAL":
            continue
        ins = []
        for i in n.inputs:
            if i.links:
                ins.append(f"{i.name} <- {i.links[0].from_node.name}.{i.links[0].from_socket.name}")
            elif n.type == "BSDF_PRINCIPLED" and i.name in ("Base Color", "Metallic", "Roughness", "Alpha", "Emission Strength"):
                v = i.default_value
                ins.append(f"{i.name} {fmt(v) if hasattr(v, '__len__') else round(v, 3)}")
        out.append(f"    {n.name}" + (f" [{n.image.name} {n.image.size[0]}x{n.image.size[1]}]" if n.type == "TEX_IMAGE" and n.image else "") + (": " + ", ".join(ins) if ins else ""))
    return out[:25]


def describe(p):
    t = p.type.lower()
    if p.type == "ENUM":
        items = [i.identifier for i in p.enum_items]
        t = " | ".join(items[:30]) + (" ..." if len(items) > 30 else "") if items else "enum (depends on context)"
    elif p.type == "POINTER" or p.type == "COLLECTION":
        t = f"{t} of {p.fixed_type.identifier}"
    elif getattr(p, "is_array", False) and p.array_length:
        t += f"[{p.array_length}]"
    d = ""
    if p.type in ("INT", "FLOAT", "BOOLEAN", "STRING", "ENUM"):
        v = list(p.default_array) if getattr(p, "is_array", False) and p.array_length else p.default
        d = f" = {[round(x, 4) for x in v] if isinstance(v, list) and p.type == 'FLOAT' else (round(v, 4) if p.type == 'FLOAT' else repr(v))}"
    return f"  {p.identifier}: {t}{d}" + ("  (read only)" if p.is_readonly else "") + (f"  # {p.description}" if p.description and len(p.description) < 110 else "")


def api(query):
    q = re.sub(r"^bpy\.(ops|types)\.", "", query.strip()).rstrip("()")
    if q == "bl" or q.startswith("bl."):
        import inspect as ins
        names = [q[3:]] if q != "bl" else helpers()
        if names[0] not in helpers():
            raise Fail("bl has " + ", ".join(helpers()))
        return {"text": "\n".join(f"bl.{n}{ins.signature(getattr(bl, n))}\n    {' '.join((getattr(bl, n).__doc__ or '').split())}" for n in names)}
    m = re.fullmatch(r"(\w+)\.(\w+)", q)
    if m and hasattr(bpy.ops, m[1]) and m[2] in dir(getattr(bpy.ops, m[1])):
        rna = getattr(getattr(bpy.ops, m[1]), m[2]).get_rna_type()
        return {"text": "\n".join([f"bpy.ops.{q}: {rna.description}"] + [describe(p) for p in rna.properties if p.identifier != "rna_type"])}
    cls = getattr(bpy.types, q, None)
    if hasattr(cls, "bl_rna"):
        base = {p.identifier for p in bpy.types.Node.bl_rna.properties} if issubclass(cls, bpy.types.Node) and cls is not bpy.types.Node else {"rna_type"}
        lines = [f"bpy.types.{q}: {cls.bl_rna.description}"]
        if q.startswith("ShaderNode") and q != "ShaderNode":
            # -- Sockets only exist on a real node
            mat = bpy.data.materials.new("_mcp_api")
            try:
                if not mat.node_tree:
                    mat.use_nodes = True
                n = mat.node_tree.nodes.new(q)
                for kind, socks in (("inputs", n.inputs), ("outputs", n.outputs)):
                    lines.append(f"  {kind}: " + ", ".join(f"{s.name!r}" + (f" = {fmt(s.default_value) if hasattr(s.default_value, '__len__') and not isinstance(s.default_value, str) else s.default_value if not isinstance(s.default_value, float) else round(s.default_value, 3)}" if kind == "inputs" and hasattr(s, "default_value") else "")
                                                           for s in socks if getattr(s, "enabled", True)))
            except RuntimeError:
                pass
            finally:
                bpy.data.materials.remove(mat)
        lines += [describe(p) for p in cls.bl_rna.properties if p.identifier not in base]
        lines += [f"  {f.identifier}({', '.join(p.identifier for p in f.parameters if not p.is_output)})" for f in cls.bl_rna.functions if cls.bl_rna.base is None or f.identifier not in cls.bl_rna.base.functions]
        text = "\n".join(lines)
        return {"text": text if len(text) < 9000 else text[:9000] + "\n... cut"}
    words = [w for w in re.split(r"[\s._]+", q.lower()) if w]
    hits = []
    for mod in dir(bpy.ops):
        for op in dir(getattr(bpy.ops, mod)):
            name = f"{mod}.{op}".lower()
            if all(w in name for w in words):
                hits.append(f"bpy.ops.{mod}.{op}")
    for t in dir(bpy.types):
        flat = t.lower()
        if all(w in flat for w in words) and hasattr(getattr(bpy.types, t), "bl_rna") and "_MT_" not in t and "_PT_" not in t and "_OT_" not in t:
            hits.append(f"bpy.types.{t}")
    for t in ("Object", "Mesh", "Material", "Scene", "Modifier", "Image", "Armature", "PoseBone", "Action"):
        for p in getattr(bpy.types, t).bl_rna.properties:
            if all(w in p.identifier.lower() for w in words):
                hits.append(f"{t}.{p.identifier}")
    hits = [f"bl.{n}" for n in helpers() if any(w in n for w in words)] + hits
    if not hits:
        raise Fail(f"Nothing in this Blender ({bpy.app.version_string}) matches {query!r}. Try one word, such as bevel")
    return {"text": f"Blender {bpy.app.version_string}:\n" + "\n".join(hits[:40]) + (f"\n... {len(hits) - 40} more" if len(hits) > 40 else "")}


TOOLS = {f.__name__: f for f in (run, look, check, compare, inspect, api, textures, undo, open_file, save, merge, import_file, export, tune_setup, tune_try)}
TOOLS["contact_sheet"] = lambda files, columns=None: {"images": [write_image(sheet([read_image(f) for f in files], columns))]}


def merge_step(file):
    """merge as a step that undo takes back"""
    if not State.live:
        checkpoint("merge")
    with window_step("merge"):
        return merge(file)


TOOLS["merge"] = merge_step
TOOLS["save_copy"] = lambda file: save_copy(file) or {"text": file}


def save_shown(folder, name):
    os.makedirs(folder, exist_ok=True)
    file = os.path.join(folder, f"{re.sub(r'[^A-Za-z0-9-]', '_', name)}-{time.strftime('%Y%m%d-%H%M%S')}.blend")
    save_copy(file)
    return {"text": file}


TOOLS["save_shown"] = save_shown


def load_state(file, label, path=None):
    checkpoint(label)
    load(file)
    State.path = path or State.path
    return {"text": f"Done: {label}. " + scene_line()}


def restore(file, path=None):
    """After a restart: the loaded scene becomes the first undo point, so another crash can't lose it"""
    load(file)
    State.path = path or ""
    checkpoint("restart")
    return {"text": scene_line()}


TOOLS["load_state"], TOOLS["restore"] = load_state, restore
