# Helpers for AI agents driving BlenderBridge from Blender's Python (e.g. the run tool of BlenderBridge's MCP server).
#
#   import bpy
#   bb = bpy.app.driver_namespace["blender_bridge"]   # stable handle, whatever the extension's module path is
#   result = bb.status()
#
# Every function returns plain JSON-safe dicts/lists.

import bpy

from . import engine as _engine_mod
from . import geometry, prefs, runtime

API_VERSION = 1
NAMESPACE_KEY = "blender_bridge"

_SCOPES = ("VISIBLE", "SELECTED", "COLLECTION")
_SIZES = ("256", "512", "1024", "2048")
_ENCODINGS = ("RAW", "PNG", "ORIGINAL")


def _eng():
    return runtime.engine


def _settings():
    return prefs.get()


def help():
    """Names and one-line docs of every helper."""
    out = {}
    for name in __all__:
        fn = globals()[name]
        out[name] = (fn.__doc__ or "").strip().splitlines()[0] if fn.__doc__ else ""
    return {"apiVersion": API_VERSION, "functions": out}


def status():
    """Server, connected Studio sessions, sync settings, scene stats, material warnings and per-object errors."""
    eng = _eng()
    st = _settings()
    srv = runtime.server
    sessions = []
    for s in eng.sessions.values():
        sessions.append({"label": s.label, "ready": bool(s.ready), "backlog": int(getattr(s, "backlog", 0) or 0),
                         "initial": bool(s.initial)})
    return {
        "apiVersion": API_VERSION,
        "running": runtime.running(),
        "port": srv.port if srv is not None else None,
        "instance": runtime.INSTANCE_ID,
        "lastError": runtime.last_error,
        "session": runtime.session,
        "file": runtime.engine.file_path(),
        "sessions": sessions,
        "studioConnected": any(s["ready"] for s in sessions),
        "settings": {
            "live": bool(st.live),
            "scope": st.scope,
            "collection": st.collection.name if st.collection else None,
            "textures": bool(st.textures),
            "maxTextureSize": int(st.max_texture_size),
            "encoding": st.texture_encoding,
            "rigs": bool(st.rigs),
        },
        "dirty": bool(eng.need_full or eng.dirty_geo or eng.dirty_xf),
        "lastPassMs": round(eng.last_pass_ms, 1),
        "stats": dict(eng.stats),
        "materialWarnings": {k: list(v) for k, v in eng.warnings.items()},
        "objectErrors": dict(eng.errors),
    }


def start():
    """Start the WebSocket server (clears a manual Stop)."""
    runtime.user_stopped = False
    runtime.start_server()
    return status()


def stop():
    """Stop the server; Studio's preview clears."""
    runtime.user_stopped = True
    runtime.stop_server()
    return status()


def configure(live=None, scope=None, collection=None, textures=None, max_texture_size=None, encoding=None, rigs=None):
    """Change sync settings: live (bool), scope VISIBLE|SELECTED|COLLECTION, collection name, textures (bool), max_texture_size 256-2048, encoding RAW|PNG|ORIGINAL, rigs (bool)."""
    st = _settings()
    if collection is not None:
        col = bpy.data.collections.get(collection)
        if col is None:
            raise ValueError(f"No collection named {collection!r}")
        st.collection = col
    if scope is not None:
        scope = str(scope).upper()
        if scope not in _SCOPES:
            raise ValueError(f"scope must be one of {_SCOPES}")
        st.scope = scope
    if live is not None:
        st.live = bool(live)
    if textures is not None:
        st.textures = bool(textures)
    if max_texture_size is not None:
        v = str(int(max_texture_size))
        if v not in _SIZES:
            raise ValueError(f"max_texture_size must be one of {_SIZES}")
        st.max_texture_size = v
    if encoding is not None:
        encoding = str(encoding).upper()
        if encoding not in _ENCODINGS:
            raise ValueError(f"encoding must be one of {_ENCODINGS}")
        st.texture_encoding = encoding
    if rigs is not None:
        st.rigs = bool(rigs)
    _eng().need_full = True
    return status()["settings"]


def push():
    """Run a full sync pass now (works while Live Sync is off). Studio then needs waitSynced."""
    eng = _eng()
    eng.need_full = True
    eng.tick()
    return {"stats": dict(eng.stats), "lastPassMs": round(eng.last_pass_ms, 1)}


def resync():
    """Re-evaluate everything and resend whatever Studio is missing."""
    eng = _eng()
    eng.invalidate_all()
    for s in eng.sessions.values():
        s.sent = {}
        s.initial = True
    return {"sessions": len(eng.sessions)}


def asset_ids():
    """Roblox ids saved in this .blend by past uploads: objects' assetID (model) and mesh ids, materials' texture ids, actions' animation ids."""
    import json
    objects, materials, actions = [], [], []
    for ob in bpy.data.objects:
        aid = _engine_mod.read_asset_id(ob)
        meshes = ob.get(_engine_mod.MESH_IDS_PROP)
        if aid or meshes:
            objects.append({"name": ob.name, "assetID": aid or None,
                            "meshIds": _ids_of(meshes)})
    for ma in bpy.data.materials:
        raw = ma.get(_engine_mod.TEXTURE_IDS_PROP)
        if raw:
            materials.append({"name": ma.name, "textureIds": _ids_of(raw)})
    for act in bpy.data.actions:
        raw = act.get(_engine_mod.ANIM_ID_PROP)
        if isinstance(raw, str):
            try:
                d = json.loads(raw)
            except ValueError:
                continue
            actions.append({"name": act.name, "animationId": str(d.get("id") or ""), "creator": d.get("creator")})
    return {"objects": objects, "materials": materials, "actions": actions}


def check(names=None, limit=40):
    """Roblox readiness of the synced objects (or the named ones): size in studs, triangles, MeshParts and a list of problems. Only objects with problems are listed unless names are given."""
    import hashlib

    import numpy as np

    st = _settings()
    if names is not None:
        names = [names] if isinstance(names, str) else list(names)
        obs = []
        for n in names:
            ob = bpy.data.objects.get(n)
            if ob is None:
                raise ValueError(f"No object named {n!r}")
            obs.append(ob)
    elif st.scope == "COLLECTION" and st.collection:
        obs = [o for o in st.collection.all_objects if o.visible_get()]
    elif st.scope == "SELECTED":
        obs = list(bpy.context.selected_objects)
    else:
        obs = [o for o in bpy.context.scene.objects if o.visible_get()]
    eng = _eng()
    # -- Baked here (and cached for the next sync), so this works without Studio connected
    mat_warnings, mat_memo, sync = {}, {}, eng.settings()
    dg = bpy.context.evaluated_depsgraph_get()
    out, twins, total, checked = [], {}, 0, 0
    for ob in obs:
        if ob.type not in _engine_mod.GEOM_TYPES:
            continue
        ev = ob.evaluated_get(dg)
        try:
            me = ev.to_mesh()
        except RuntimeError:
            me = None
        if me is None:
            continue
        checked += 1
        issues = []
        try:
            me.calc_loop_triangles()
            nt, nv = len(me.loop_triangles), len(me.vertices)
            if nt == 0:
                issues.append("no faces: nothing will reach Studio")
                out.append({"name": ob.name, "tris": 0, "issues": issues})
                continue
            total += nt
            co = np.empty(nv * 3, np.float32)
            me.vertices.foreach_get("co", co)
            co = co.reshape(nv, 3)
            mats = np.empty(nt, np.int32)
            me.loop_triangles.foreach_get("material_index", mats)
            slots, counts = np.unique(mats, return_counts=True)
            parts = int(sum(-(-int(c) // geometry.MAX_TRIS) for c in counts))
            if int(counts.max()) > geometry.MAX_TRIS:
                issues.append(f"{int(counts.max())} triangles in one material: over Roblox's {geometry.MAX_TRIS} per mesh, so it is split")
            if len(slots) > 1:
                issues.append(f"{len(slots)} materials in use = {parts} MeshParts; bake to one material unless that's intended")
            size = [round(float(v), 2) for v in ob.dimensions]
            if max(size) > 2048:
                issues.append("larger than 2048 studs, the biggest a part can be")
            elif max(size) < 0.05:
                issues.append("smaller than 0.05 studs, a part's minimum size")
            lo, hi = co.min(axis=0), co.max(axis=0)
            slack = float((hi - lo).max()) * 0.05 + 1e-4
            if bool(((lo - slack) > 0).any() or ((hi + slack) < 0).any()):
                issues.append("origin is outside the mesh; it becomes the model's pivot")
            ec = np.zeros(len(me.edges), np.int32)
            le = np.empty(len(me.loops), np.int32)
            me.loops.foreach_get("edge_index", le)
            np.add.at(ec, le, 1)
            holes, bad = int((ec == 1).sum()), int((ec > 2).sum())
            if holes > ob.get("_open_edges", 0):  # those were opened on purpose, by the MCP server's bl.trim
                issues.append(f"{holes} open edges: Roblox hides backfaces, so holes show")
            if bad:
                issues.append(f"{bad} edges shared by more than two faces")
            used = [ob.material_slots[i].material for i in slots if i < len(ob.material_slots)]
            textured = any(m is not None and m.node_tree is not None and any(n.type == "TEX_IMAGE" for n in m.node_tree.nodes)
                           for m in used)
            if textured:
                if not me.uv_layers:
                    issues.append("image textures but no UV map")
                else:
                    uv = np.empty(len(me.loops) * 2, np.float32)
                    me.uv_layers.active.data.foreach_get("uv", uv)
                    if len(uv) and (float(uv.min()) < -0.001 or float(uv.max()) > 1.001):
                        issues.append("UVs leave the 0-1 square")
            if not any(m is not None for m in used):
                issues.append("no material: it arrives plain")
            for m in used:
                if m is not None:
                    eng._material(m, sync, mat_memo, mat_warnings)
                    issues.extend(f"material {m.name}: {w}" for w in mat_warnings.get(m.name, ()))
            if ob.name in eng.errors:
                issues.append(f"sync error: {eng.errors[ob.name]}")
            if not ob.modifiers:
                sig = hashlib.sha1(np.round(co, 4).tobytes() + mats.tobytes()
                                   + repr([m.name if m else "" for m in used]).encode()).hexdigest()
                twins.setdefault(sig, {}).setdefault(ob.data.name, []).append(ob.name)
            if issues or names is not None:
                out.append({"name": ob.name, "studs": size, "tris": nt, "meshParts": parts, "issues": issues})
        finally:
            ev.to_mesh_clear()
    # -- Identical content usually merges into one asset, but tiny float differences can split it; linked data never does
    copies = [sorted(n for group in by.values() for n in group)[:6] for by in twins.values() if len(by) > 1]
    res = {"ok": not copies and not any(o["issues"] for o in out), "checked": checked, "tris": total, "objects": out[:limit]}
    if len(out) > limit:
        res["omitted"] = len(out) - limit
    if copies:
        res["unlinkedCopies"] = copies
    return res


def _ids_of(raw):
    import json
    if not isinstance(raw, str):
        return None
    try:
        d = json.loads(raw)
    except ValueError:
        return None
    return {"creator": d.get("creator"), "count": len(d.get("ids") or {})}


def set_asset_id(object_name, asset_id):
    """Point an object at an existing Roblox model id so the next Studio upload (replace=true) publishes a new version of it; asset_id=None clears it."""
    ob = bpy.data.objects.get(object_name)
    if ob is None:
        raise ValueError(f"No object named {object_name!r}")
    if ob.library is not None:
        raise ValueError(f"{object_name!r} is linked from a library; set the id in its source file")
    prop = _engine_mod.ASSET_ID_PROP
    if asset_id is None or str(asset_id).strip() == "":
        if prop in ob:
            del ob[prop]
    else:
        v = str(asset_id).strip()
        if not v.isdigit():
            raise ValueError("asset_id must be numeric")
        ob[prop] = v
    _eng().need_full = True
    return {"name": ob.name, "assetID": _engine_mod.read_asset_id(ob) or None}


def roblox_scale_note():
    """How Blender units map to Roblox studs in BlenderBridge."""
    return {
        "note": "1 Blender unit = 1 stud times Studio's 'scale' setting (default 1). Roblox axes are (x, z, -y) of Blender's. "
                "Studio settings 'offset' and 'uploadOffset' shift the preview and placed uploads.",
    }


__all__ = ["help", "status", "start", "stop", "configure", "push", "resync", "check", "asset_ids", "set_asset_id",
           "roblox_scale_note"]


def register():
    import sys
    bpy.app.driver_namespace[NAMESPACE_KEY] = sys.modules[__name__]


def unregister():
    if bpy.app.driver_namespace.get(NAMESPACE_KEY) is not None:
        del bpy.app.driver_namespace[NAMESPACE_KEY]
