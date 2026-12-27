# Sync engine: scene -> content-addressed resources + instances, diffed per connected Studio

import json
import math
import time

import bpy
import numpy as np

from . import camera, geometry, greybox, imaging, materials, protocol, rigging
from .protocol import content_key

GEOM_TYPES = {"MESH", "CURVE", "SURFACE", "FONT", "META", "CURVES_LEGACY"}
NON_MESH_TYPES = GEOM_TYPES - {"MESH"}
C = np.array([[1, 0, 0], [0, 0, 1], [0, -1, 0]], np.float64)
INT_MAX = 2147483647
BACKLOG_LIMIT = 96 * 1024 * 1024
EVICT_AFTER = 120.0
RECONCILE_EVERY = 2.0


class Session:
    def __init__(self, client):
        self.client = client
        self.ready = False
        self.label = "Roblox Studio"
        self.known = {"tex": set(), "mat": set(), "mesh": set(), "asset": set(), "anim": set()}
        self.sent = {}
        self.sent_pose = {}
        self.raw_only = set()
        self.initial = True
        self.last_stats = None
        self.last_ids = None
        self.last_cam = None
        self.viewport = False
        self.last_vp = None
        # -- Id of the newest flush request not answered yet
        self.flush = None

    def send(self, header, payload=None, compress=True):
        for part in protocol.split(protocol.encode(header, payload, compress)):
            self.client.send_text(part)

    def send_text(self, text):
        for part in protocol.split(text):
            self.client.send_text(part)

    @property
    def backlog(self):
        return self.client.pending_bytes


class GeoEntry:
    __slots__ = ("ver", "sig", "parts", "tris", "box")


class Engine:
    def __init__(self):
        self.sessions = {}
        # -- Which Blender window this is (instance id + port), echoed in hello
        self.identity = {}
        self.textures = {}
        self.tex_msgs = {}
        self.mats = {}
        self.meshes = {}
        self.assets = {}
        self.asset_keys = {}
        self.touched = {}
        self.mat_cache = {}
        self.geo_cache = {}
        self.geo_ver = {}
        self.image_ver = {}
        self.instances = {}
        self.instancers = set()
        self.plain = {}
        self.meta_owner = {}
        self.tex_mats = {}
        self.suspended = False
        self.skin_cache = {}
        self.poses = {}
        self.anims = {}
        self.anim_cache = {}
        self.rig_anims = {}
        self.ids = {"meshes": {}, "textures": {}}
        self.warnings = {}
        self.need_full = True
        self.dirty_geo = set()
        self.dirty_xf = set()
        self.last_full = 0.0
        self.last_pass_ms = 0.0
        self.last_evict = time.monotonic()
        self.selection_sig = None
        self.stats = {}
        self.gen = 0
        self.cam_state = None
        self.cam_anim = None
        self.errors = {}

    # ------------------------------------------------------------ settings

    @staticmethod
    def prefs():
        from . import prefs
        return prefs.get()

    def settings(self):
        p = self.prefs()
        return {"textures": bool(p.textures), "max_size": int(p.max_texture_size)}

    def config_message(self):
        p = self.prefs()
        return {"t": "config", "textures": bool(p.textures), "maxTex": int(p.max_texture_size),
                "encoding": p.texture_encoding, "scope": p.scope, "zstd": protocol.has_zstd()}

    # ------------------------------------------------------------ sessions

    def file_path(self):
        return bpy.data.filepath

    def on_open(self, client):
        s = Session(client)
        self.sessions[client.id] = s
        s.send({"t": "hello", "proto": protocol.PROTOCOL_VERSION, "app": "blender",
                "version": bpy.app.version_string, "file": bpy.path.basename(self.file_path()) or "untitled.blend",
                "path": self.file_path(), "flush": True, **self.identity})
        s.send(self.config_message())

    def on_close(self, cid):
        self.sessions.pop(cid, None)

    def on_message(self, cid, text):
        s = self.sessions.get(cid)
        if s is None:
            return
        try:
            msg = protocol.decode(text)
        except ValueError:
            return
        t = msg.get("t")
        if t == "hello":
            have = msg.get("have") or {}
            for kind in s.known:
                s.known[kind] = set(have.get(kind) or [])
            s.label = msg.get("place") or "Roblox Studio"
            s.ready = True
            s.sent = {}
            s.sent_pose = {}
            s.initial = True
            s.last_ids = None
            s.last_cam = None
            s.viewport = bool(msg.get("viewport"))
            s.last_vp = None
        elif t == "viewport":
            s.viewport = bool(msg.get("on"))
            s.last_vp = None
        elif t == "need":
            for kind in ("tex", "mat", "mesh", "asset", "anim"):
                for k in msg.get(kind) or []:
                    s.known[kind].discard(k)
            for k in msg.get("raw") or []:
                s.raw_only.add(k)
            self._resend_needed(s, msg)
        elif t == "release":
            for kind in ("tex", "mat", "mesh", "asset", "anim"):
                for k in msg.get(kind) or []:
                    s.known[kind].discard(k)
        elif t == "config":
            self._apply_remote_config(msg)
        elif t == "resync":
            s.sent = {}
            s.sent_pose = {}
            s.initial = True
            s.last_cam = None
        elif t == "camanim":
            self._send_camera_anim(s)
        elif t == "flush":
            s.flush = msg.get("id")
            self.need_full = True
        elif t == "ping":
            s.send({"t": "pong", "ts": msg.get("ts")})
        elif t == "setmeta":
            self._set_meta(s, msg)

    def _set_meta(self, s, msg):
        # -- Writes uploaded Roblox ids back: model id + mesh ids on every object of the batch, texture ids on their materials
        aid = str(msg.get("assetID") or "").strip()
        if not aid.isdigit():
            return
        creator = str(msg.get("creator") or "")
        meshes = _clean_ids(msg.get("meshes"))
        textures = _clean_ids(msg.get("textures"))
        uids = {self.meta_owner.get(iid) for iid in msg.get("ids") or []}
        uids.discard(None)
        written = []
        for ob in bpy.data.objects:
            if ob.session_uid in uids and ob.library is None:
                ob[ASSET_ID_PROP] = aid
                if meshes:
                    _merge_ids(ob, MESH_IDS_PROP, creator, meshes)
                written.append(ob.name)
        mats = {}
        for tkey, tid in textures.items():
            for name in self.tex_mats.get(tkey, ()):
                mats.setdefault(name, {})[tkey] = tid
        for name, ids in mats.items():
            ma = bpy.data.materials.get(name)
            if ma is not None and ma.library is None:
                _merge_ids(ma, TEXTURE_IDS_PROP, creator, ids)
        anims = msg.get("anims")
        if isinstance(anims, dict):
            for action_name, info in anims.items():
                act = bpy.data.actions.get(action_name)
                aid_ = str((info or {}).get("id") or "").strip() if isinstance(info, dict) else ""
                if act is not None and act.library is None and aid_.isdigit():
                    act[ANIM_ID_PROP] = json.dumps({"creator": creator, "id": aid_, "key": str(info.get("key") or "")},
                                                   separators=(",", ":"))
        self.need_full = True
        s.send({"t": "metaok", "ids": msg.get("ids") or [], "assetID": aid, "objects": written, "materials": sorted(mats)})

    def _apply_remote_config(self, msg):
        p = self.prefs()
        changed = False
        if "textures" in msg and bool(msg["textures"]) != p.textures:
            p.textures = bool(msg["textures"])
            changed = True
        if "maxTex" in msg:
            v = str(int(msg["maxTex"]))
            if v in ("256", "512", "1024", "2048") and v != p.max_texture_size:
                p.max_texture_size = v
                changed = True
        if "encoding" in msg and msg["encoding"] in ("RAW", "PNG", "ORIGINAL") and msg["encoding"] != p.texture_encoding:
            p.texture_encoding = msg["encoding"]
            changed = True
        if changed:
            self.broadcast_config()
            self.need_full = True

    def broadcast_config(self):
        for s in self.sessions.values():
            s.send(self.config_message())

    # ------------------------------------------------------------ change tracking

    def _suspend(self, on):
        self.suspended = bool(on)

    def on_depsgraph(self, depsgraph, frame=False):
        if self.suspended:
            return
        for u in depsgraph.updates:
            idb = u.id
            if isinstance(idb, bpy.types.Object):
                orig = idb.original
                uid = orig.session_uid
                if u.is_updated_geometry:
                    self.dirty_geo.add(uid)
                    self._bump(("o", uid))
                    # -- Posing a rig re-evaluates its mesh without touching the mesh data itself
                    if orig.data is not None and rigging.armature_modifier(orig) is None:
                        self._bump(("d", orig.data.session_uid))
                    self._drop_pointer_cache(uid)
                if u.is_updated_transform:
                    self.dirty_xf.add(uid)
                if not u.is_updated_geometry and not u.is_updated_transform:
                    self.need_full = True
            elif isinstance(idb, bpy.types.Image):
                self.image_ver[idb.original.name] = self.image_ver.get(idb.original.name, 0) + 1
                self.need_full = True
            elif isinstance(idb, bpy.types.Mesh):
                self._bump(("d", idb.original.session_uid))
            elif isinstance(idb, (bpy.types.Curve, bpy.types.MetaBall, bpy.types.Armature)):
                pass
            elif frame and isinstance(idb, (bpy.types.Action, bpy.types.Key, bpy.types.Camera, bpy.types.Scene)):
                # -- Playback re-evaluates these every frame; their effect already shows up on the objects
                pass
            else:
                self.need_full = True

    def _bump(self, key):
        self.geo_ver[key] = self.geo_ver.get(key, 0) + 1

    def bump_image(self, name):
        self.image_ver[name] = self.image_ver.get(name, 0) + 1
        self.need_full = True

    def invalidate_all(self):
        self.geo_cache.clear()
        self.skin_cache.clear()
        self.anim_cache.clear()
        self.mat_cache.clear()
        imaging.clear_cache()
        self.geo_ver.clear()
        self.need_full = True

    def invalidate_geometry(self):
        self.geo_cache.clear()
        self.need_full = True

    def _drop_pointer_cache(self, parent_uid):
        for k in [k for k in self.geo_cache if k[0][0] == "p" and k[0][2] == parent_uid]:
            del self.geo_cache[k]

    # ------------------------------------------------------------ main tick

    def tick(self):
        if not any(s.ready for s in self.sessions.values()):
            return
        if any(s.ready and s.backlog > BACKLOG_LIMIT for s in self.sessions.values()):
            return
        now = time.monotonic()
        if any(s.flush is not None for s in self.sessions.values()):
            # -- Lets the depsgraph handler see edits a script has just made, so nothing is served from cache
            bpy.context.view_layer.update()
            self.need_full = True
        if self.prefs().scope == "SELECTED":
            sig = tuple(sorted(o.name for o in bpy.context.selected_objects)) if bpy.context.view_layer else ()
            if sig != self.selection_sig:
                self.selection_sig = sig
                self.need_full = True
        if not self.need_full and now - self.last_full > RECONCILE_EVERY and self.last_pass_ms < 60:
            self.need_full = True
        if self.need_full or any(s.ready and s.initial for s in self.sessions.values()):
            self._full_pass()
        elif self.dirty_geo or self.dirty_xf:
            self._fast_pass()
        self._camera_tick()
        if now - self.last_evict > 10.0:
            self._evict()
            self.last_evict = now
        if not self.need_full:
            self.answer_flush(True)

    def answer_flush(self, live):
        # -- Queued behind everything the pass sent; live=False means Live Sync is off and nothing was sent
        for s in self.sessions.values():
            if s.flush is not None and s.ready:
                s.send({"t": "flushed", "id": s.flush, "live": live})
                s.flush = None

    def _full_pass(self):
        t0 = time.perf_counter()
        self.need_full = False
        self.dirty_geo.clear()
        self.dirty_xf.clear()
        dg = bpy.context.evaluated_depsgraph_get()
        settings = self.settings()
        scope = self._scope_filter()
        mat_memo = {}
        new = {}
        plain = {}
        instancers = set()
        warnings = {}
        cols = self._collection_map()
        deferred = {}
        realized = set()
        meta_owner = {}
        poses = {}
        cam = bpy.context.scene.camera
        cam_chain = None if cam is None else cam.name

        def emit(ob, ident, matrix, as_plain):
            iid, gkey, name, col, owner = ident
            if not scope(owner):
                return
            if as_plain and not owner.visible_get():
                return
            meta = _meta_object(ob, owner, as_plain)
            try:
                res = self._instance_state(ob, gkey, name, col, matrix, dg, settings, mat_memo, warnings, meta, as_plain, True)
            except Exception as e:
                # -- One broken object keeps its last state instead of stopping the whole sync
                self._object_error(name, e)
                if iid in self.instances:
                    new[iid] = self.instances[iid]
                if as_plain:
                    plain[owner.session_uid] = (iid, gkey, name, col, owner.name)
                return
            if res is not None:
                state, pose = res
                if cam_chain is not None and _attached(owner, cam_chain):
                    state = state[:10] + (True,)
                new[iid] = state
                if pose is not None:
                    poses[iid] = pose
                if meta is not None:
                    meta_owner[iid] = meta.session_uid
                if as_plain:
                    plain[owner.session_uid] = (iid, gkey, name, col, owner.name)

        for inst in dg.object_instances:
            ob = inst.object
            if ob.type not in GEOM_TYPES:
                continue
            ident = self._identify(inst, cols)
            if ident is None:
                continue
            owner = ident[4]
            if not inst.is_instance and ob.type in NON_MESH_TYPES:
                deferred[owner.session_uid] = ident
                continue
            if inst.is_instance and self._is_self_instance(inst, owner):
                # -- Curves/text/metaballs report their evaluated mesh as an instance of themselves
                uid = owner.session_uid
                realized.add(uid)
                ident = (f"o{uid}", ("o", uid), owner.name, cols.get(uid, ""), owner)
                emit(ob, ident, inst.matrix_world, True)
                continue
            if inst.is_instance:
                instancers.add(owner.session_uid)
            emit(ob, ident, inst.matrix_world, not inst.is_instance)
        for uid, ident in deferred.items():
            if uid not in realized:
                ob = ident[4].evaluated_get(dg)
                emit(ob, ident, ob.matrix_world, True)
        self.instances = new
        self.plain = plain
        self.meta_owner = meta_owner
        self.poses = poses
        self.ids = _collect_ids()
        self.instancers = instancers
        self.warnings = warnings
        self.gen += 1
        self._update_stats()
        for s in self.sessions.values():
            if s.ready:
                self._sync_session(s)
        self.last_full = time.monotonic()
        self.last_pass_ms = (time.perf_counter() - t0) * 1000.0
        self._update_stats()

    def _fast_pass(self):
        t0 = time.perf_counter()
        dirty = self.dirty_geo | self.dirty_xf
        self.dirty_geo.clear()
        self.dirty_xf.clear()
        targets = []
        for uid in dirty:
            if uid in self.instancers:
                return self._full_pass()
            entry = self.plain.get(uid)
            if entry is None:
                orig = self._find_object(uid)
                if orig is not None and orig.type in GEOM_TYPES:
                    return self._full_pass()
                continue
            targets.append((uid, entry))
        if not targets:
            return
        dg = bpy.context.evaluated_depsgraph_get()
        settings = self.settings()
        mat_memo = {}
        warnings = dict(self.warnings)
        changed = []
        for uid, (iid, gkey, name, col, oname) in targets:
            orig = bpy.data.objects.get(oname)
            if orig is None or orig.session_uid != uid:
                return self._full_pass()
            ob = orig.evaluated_get(dg)
            if ob.is_instancer:
                return self._full_pass()
            gkey = self._geo_key(orig)
            try:
                res = self._instance_state(ob, gkey, name, col, ob.matrix_world, dg, settings, mat_memo, warnings, orig, True, False)
            except Exception as e:
                self._object_error(name, e)
                continue
            if res is None:
                return self._full_pass()
            state, pose = res
            old = self.instances.get(iid)
            if old is not None and old[10]:
                state = state[:10] + (True,)
            self.instances[iid] = state
            if pose is not None:
                self.poses[iid] = pose
            changed.append(iid)
        self.warnings = warnings
        self.last_pass_ms = (time.perf_counter() - t0) * 1000.0
        self._update_stats()
        for s in self.sessions.values():
            if s.ready:
                self._sync_session(s, ids=changed)

    def _object_error(self, name, e):
        msg = f"{type(e).__name__}: {e}"
        if self.errors.get(name) != msg:
            self.errors[name] = msg
            import traceback
            print(f"[BlenderBridge] Couldn't sync {name}: {msg}")
            traceback.print_exc()

    @staticmethod
    def _find_object(uid):
        for o in bpy.data.objects:
            if o.session_uid == uid:
                return o
        return None

    # ------------------------------------------------------------ scene evaluation

    def _scope_filter(self):
        p = self.prefs()
        if p.scope == "SELECTED":
            sel = {o.session_uid for o in bpy.context.selected_objects}
            return lambda o: o.session_uid in sel
        if p.scope == "COLLECTION" and p.collection is not None:
            members = {o.session_uid for o in p.collection.all_objects}
            return lambda o: o.session_uid in members
        return lambda o: True

    @staticmethod
    def _collection_map():
        out = {}
        scene = bpy.context.scene
        for col in [scene.collection] + list(scene.collection.children_recursive):
            for o in col.objects:
                out.setdefault(o.session_uid, col.name)
        return out

    @staticmethod
    def _geo_key(orig):
        # -- Objects without modifiers evaluate to their mesh datablock, so they share one cache entry
        if orig.type == "MESH" and orig.data is not None and len(orig.modifiers) == 0:
            return ("d", orig.data.session_uid)
        return ("o", orig.session_uid)

    @staticmethod
    def _is_self_instance(inst, owner):
        orig = inst.object.original
        if orig is None or orig.session_uid != owner.session_uid or owner.type not in NON_MESH_TYPES:
            return False
        pid = [x for x in inst.persistent_id if x != INT_MAX]
        return pid == [0]

    def _identify(self, inst, cols):
        ob = inst.object
        orig = ob.original
        if orig is None:
            return None
        if not inst.is_instance:
            return f"o{orig.session_uid}", self._geo_key(orig), orig.name, cols.get(orig.session_uid, ""), orig
        parent = inst.parent
        if parent is None or parent.original is None:
            return None
        powner = parent.original
        pid = ".".join(str(x) for x in inst.persistent_id if x != INT_MAX)
        iid = f"i{powner.session_uid}:{pid}"
        col = cols.get(powner.session_uid, "")
        if orig.session_uid != powner.session_uid:
            gkey = self._geo_key(orig)
            name = f"{powner.name}.{orig.name}"
        else:
            data = ob.data
            if data is None:
                return None
            gkey = ("p", data.as_pointer(), powner.session_uid)
            name = f"{powner.name}.{data.name}"
        return iid, gkey, name, col, powner

    def _material(self, mat, settings, memo, warnings):
        mk = mat.name if mat is not None else None
        hit = memo.get(mk)
        if hit is not None:
            return hit
        sig, surf, ctx = materials.signature(mat, tuple(sorted(settings.items())), self.image_ver)
        res = self.mat_cache.get(sig)
        if res is None:
            res = materials.bake(mat, surf, ctx, settings)
            if len(self.mat_cache) > 1024:
                for k in list(self.mat_cache)[:256]:
                    del self.mat_cache[k]
            self.mat_cache[sig] = res
        for tex in res.textures:
            self.textures[tex.key] = tex
            if mat is not None:
                self.tex_mats.setdefault(tex.key, set()).add(mat.name)
        self.mats[res.key] = res.desc
        if res.warnings:
            warnings[res.name] = res.warnings
        memo[mk] = res
        return res

    def _instance_state(self, ob, gkey, name, col, matrix, dg, settings, mat_memo, warnings, meta=None, plain=False, full=True):
        xf = _decompose(matrix)
        if xf is None:
            return None
        pos, rot, scl, bake = xf
        slots = [ms.material for ms in ob.material_slots] or [None]
        mres = [self._material(m, settings, mat_memo, warnings) for m in slots]
        specs = tuple((r.uv[0], tuple(round(x, 7) for x in r.uv[1]), r.vcolor) for r in mres)
        orig = ob.original
        mod = rigging.armature_modifier(orig) if plain and orig is not None and self.prefs().rigs else None
        if mod is not None:
            return self._skinned_state(ob, orig, mod, name, col, xf, dg, mres, specs, meta, full)
        bake_sig = None if bake is None else tuple(np.round(bake, 6).reshape(-1).tolist())
        ck = (gkey, bake_sig)
        ver = self.geo_ver.get(gkey, 0)
        entry = self.geo_cache.get(ck)
        if entry is None or entry.ver != ver or entry.sig != specs:
            uv_names = {sp[0] for sp in specs}
            color_names = {sp[2] for sp in specs if sp[2] is not None}
            raw = geometry.extract(ob, dg, uv_names, color_names)
            entry = GeoEntry()
            entry.ver, entry.sig, entry.parts, entry.tris = ver, specs, [], 0
            entry.box = greybox.candidate(raw)
            if raw is not None:
                for part in geometry.build_parts(raw, specs, bake):
                    self.meshes[part.key] = (part.header, part.payload, part.tris)
                    entry.parts.append((part.slot, part.key, part.center + part.size))
                    entry.tris += part.tris
            self.geo_cache[ck] = entry
        if not entry.parts:
            return None
        parts = tuple((mkey, mres[min(slot, len(mres) - 1)].key) for slot, mkey, _ in entry.parts)
        pp = [box for _, _, box in entry.parts]
        akey = self.asset_keys.get(parts)
        if akey is None:
            akey = content_key("asset", [list(p) for p in parts])
            self.asset_keys[parts] = akey
        if akey not in self.assets:
            self.assets[akey] = [list(p) for p in parts]
        gb = None
        if entry.box is not None:
            gb = _greybox(entry.box, pos, rot, scl, bake, mres)
        return (name, akey, pos, rot, scl, col, pp, read_asset_id(meta), None, gb, False), None

    def _skinned_state(self, ob, orig, mod, name, col, xf, dg, mres, specs, meta, full):
        # -- Rigged mesh: bind-pose geometry + skeleton (cached until the rest shape changes), plus the live pose
        pos, rot, scl, bake = xf
        arm = mod.object
        B = bake if bake is not None else np.diag(scl)
        X = rigging.context_matrix(orig, arm)
        rest_sig = rigging.rest_signature(arm)
        sig = (self.geo_ver.get(("d", orig.data.session_uid), 0), rigging.modifier_signature(orig), rest_sig,
               tuple(np.round(X, 5).reshape(-1)), tuple(np.round(B, 5).reshape(-1)), specs)
        entry = self.skin_cache.get(orig.session_uid)
        if entry is None or entry["sig"] != sig:
            rig = rigging.build_rig(orig, arm, X, B)
            uv_names = {sp[0] for sp in specs}
            color_names = {sp[2] for sp in specs if sp[2] is not None}
            raw = rigging.extract_rest(orig, rig, uv_names, color_names, self._suspend)
            parts = []
            tris = 0
            if raw is not None and raw.skin_idx is not None:
                for part in geometry.build_parts(raw, specs, B, bones=rig.bones_header):
                    self.meshes[part.key] = (part.header, part.payload, part.tris)
                    parts.append((part.slot, part.key, [0.0, 0.0, 0.0, 1.0, 1.0, 1.0]))
                    tris += part.tris
            entry = {"sig": sig, "rig": rig, "parts": parts, "tris": tris}
            self.skin_cache[orig.session_uid] = entry
        if not entry["parts"]:
            return None
        rig = entry["rig"]
        if any(p[1] not in self.meshes for p in entry["parts"]):
            # -- Meshes were evicted while cached: rebuild them
            self.skin_cache.pop(orig.session_uid, None)
            return self._skinned_state(ob, orig, mod, name, col, xf, dg, mres, specs, meta, full)
        parts = tuple((mkey, mres[min(slot, len(mres) - 1)].key) for slot, mkey, _ in entry["parts"])
        pp = [box for _, _, box in entry["parts"]]
        akey = self.asset_keys.get(parts)
        if akey is None:
            akey = content_key("asset", [list(p) for p in parts])
            self.asset_keys[parts] = akey
        if akey not in self.assets:
            self.assets[akey] = [list(p) for p in parts]
        if full or orig.session_uid not in self.rig_anims:
            self.rig_anims[orig.session_uid] = self._rig_anims(arm, rig, X, B, rest_sig)
        anim_keys = self.rig_anims[orig.session_uid]
        pose = rigging.live_pose(arm.evaluated_get(dg), rig, X, B)
        state = (name, akey, pos, rot if bake is None else [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0], [1.0, 1.0, 1.0],
                 col, pp, read_asset_id(meta), (arm.name, tuple(anim_keys)), None, False)
        return state, pose

    def _rig_anims(self, arm, rig, X, B, rest_sig):
        # -- Every action for this armature, sampled once and cached by content
        scene = bpy.context.scene
        fps = scene.render.fps / (scene.render.fps_base or 1.0)
        keys = []
        ctx = (rest_sig, tuple(np.round(X, 5).reshape(-1)), tuple(np.round(B, 5).reshape(-1)), round(fps, 4),
               rigging.needs_scene_sampling(arm))
        for action in rigging.rig_actions(arm):
            ck = (action.name, rigging.action_signature(action), ctx)
            key = self.anim_cache.get(ck)
            if key is None or key not in self.anims:
                try:
                    header, payload = rigging.build_anim(action, arm, rig, X, B, fps, self._suspend)
                except Exception as e:
                    print(f"[BlenderBridge] Couldn't sample action {action.name}: {e}")
                    continue
                key = header["k"]
                self.anims[key] = (header, payload)
                self.anim_cache[ck] = key
                if len(self.anim_cache) > 512:
                    for k in list(self.anim_cache)[:128]:
                        del self.anim_cache[k]
            keys.append(key)
        return keys

    # ------------------------------------------------------------ sending

    def _sync_session(self, s, ids=None):
        if s.backlog > BACKLOG_LIMIT:
            self.need_full = True
            return
        enc = self.prefs().texture_encoding
        initial = s.initial
        if initial:
            s.initial = False
            s.send({"t": "sync", "phase": "begin"})
        for iid in (self.instances.keys() if ids is None else ids):
            st = self.instances.get(iid)
            if st is None or s.sent.get(iid) == st:
                continue
            self._ensure_asset(s, st[1], enc)
            name, akey, pos, rot, scl, col, pp, aid, rig, gb, attached = st
            msg = {"t": "inst", "id": iid, "n": name, "a": akey, "p": pos, "r": rot, "s": scl, "c": col, "pp": pp}
            if aid:
                msg["m"] = aid
            if gb is not None:
                msg["gb"] = gb
            if attached:
                msg["cam"] = True
            if rig is not None:
                for k in rig[1]:
                    self._ensure_anim(s, k)
                msg["rig"] = {"name": rig[0], "an": list(rig[1])}
            s.send(msg)
            s.sent[iid] = st
        for iid in (self.poses.keys() if ids is None else ids):
            pose = self.poses.get(iid)
            if pose is not None and iid in s.sent and s.sent_pose.get(iid) != pose:
                s.send({"t": "pose", "id": iid, "T": pose})
                s.sent_pose[iid] = pose
        if ids is None:
            for iid in [iid for iid in s.sent_pose if iid not in self.poses]:
                del s.sent_pose[iid]
            gone = [iid for iid in s.sent if iid not in self.instances]
            for iid in gone:
                del s.sent[iid]
            if gone:
                s.send({"t": "del", "ids": gone})
        if initial:
            s.send({"t": "sync", "phase": "end"})
        # -- With the file they belong to: actions of two files can have the same name
        ids = (self.file_path(), self.ids)
        if ids != s.last_ids:
            s.last_ids = ids
            s.send({"t": "ids", "path": ids[0], "meshes": self.ids["meshes"], "textures": self.ids["textures"], "anims": self.ids["anims"]})
        if self.stats != s.last_stats:
            s.last_stats = dict(self.stats)
            s.send(dict(self.stats, t="stats"))

    def _ensure_asset(self, s, akey, enc):
        if akey in s.known["asset"]:
            return
        parts = self.assets.get(akey)
        if parts is None:
            return
        for mkey, matkey in parts:
            self._ensure_mesh(s, mkey)
            self._ensure_mat(s, matkey, enc)
        s.send({"t": "asset", "k": akey, "parts": parts})
        s.known["asset"].add(akey)
        self.touched[akey] = time.monotonic()

    def _ensure_anim(self, s, key):
        if key in s.known["anim"]:
            return
        a = self.anims.get(key)
        if a is None:
            return
        s.send(a[0], a[1])
        s.known["anim"].add(key)

    def _ensure_mesh(self, s, mkey):
        if mkey in s.known["mesh"]:
            return
        m = self.meshes.get(mkey)
        if m is None:
            return
        s.send(m[0], m[1])
        s.known["mesh"].add(mkey)

    def _ensure_mat(self, s, matkey, enc):
        if matkey in s.known["mat"]:
            return
        desc = self.mats.get(matkey)
        if desc is None:
            return
        for tkey in desc["maps"].values():
            self._ensure_tex(s, tkey, enc)
        s.send(dict(desc, t="mat", k=matkey))
        s.known["mat"].add(matkey)

    def _ensure_tex(self, s, tkey, enc):
        if tkey in s.known["tex"]:
            return
        tex = self.textures.get(tkey)
        if tex is None:
            return
        s.send_text(self._tex_message(tex, "RAW" if tkey in s.raw_only else enc))
        s.known["tex"].add(tkey)

    def _tex_message(self, tex, enc):
        ck = (tex.key, enc)
        msg = self.tex_msgs.get(ck)
        if msg is not None:
            return msg
        header = {"t": "tex", "k": tex.key, "w": tex.w, "h": tex.h, "role": tex.role}
        msg = None
        if enc == "ORIGINAL" and tex.source is not None:
            img = bpy.data.images.get(tex.source)
            if img is not None:
                data, fmt = imaging.original_file_bytes(img)
                if data is not None:
                    msg = protocol.encode(dict(header, enc=fmt), data, compress=False)
        if msg is None and enc in ("PNG", "ORIGINAL"):
            rgba = np.frombuffer(tex.rgba, np.uint8).reshape(tex.h, tex.w, 4)
            msg = protocol.encode(dict(header, enc="png"), imaging.encode_png(rgba), compress=False)
        if msg is None:
            msg = protocol.encode(dict(header, enc="rgba"), tex.rgba)
        self.tex_msgs[ck] = msg
        return msg

    def _resend_needed(self, s, msg):
        enc = self.prefs().texture_encoding
        for k in msg.get("tex") or []:
            self._ensure_tex(s, k, enc)
        for k in msg.get("mesh") or []:
            self._ensure_mesh(s, k)
        for k in msg.get("mat") or []:
            self._ensure_mat(s, k, enc)
        for k in msg.get("asset") or []:
            self._ensure_asset(s, k, enc)
        for k in msg.get("anim") or []:
            self._ensure_anim(s, k)

    # ------------------------------------------------------------ camera

    def _camera_tick(self):
        scene = bpy.context.scene
        if scene is not None and scene.camera is not None:
            bpy.context.evaluated_depsgraph_get()
        state = camera.live_state(scene) if scene is not None else None
        msg = {"t": "cam", "none": True} if state is None else dict(state, t="cam")
        for s in self.sessions.values():
            if s.ready and s.last_cam != msg:
                s.last_cam = msg
                s.send(msg)
        if scene is not None and self.wants_viewport():
            vp = camera.viewport_state(scene)
            vmsg = {"t": "vp", "none": True} if vp is None else dict(vp, t="vp")
            for s in self.sessions.values():
                if s.ready and s.viewport and s.last_vp != vmsg:
                    s.last_vp = vmsg
                    s.send(vmsg)

    def wants_viewport(self):
        return any(s.ready and s.viewport for s in self.sessions.values())

    def _send_camera_anim(self, s):
        scene = bpy.context.scene
        if scene is None or scene.camera is None:
            s.send({"t": "camanim", "none": True})
            return
        sig = camera.anim_signature(scene.camera, scene)
        if self.cam_anim is None or self.cam_anim[0] != sig:
            data = camera.sample(scene, self._suspend)
            if data is None:
                s.send({"t": "camanim", "none": True})
                return
            self.cam_anim = (sig, dict(data, k=sig))
        s.send(self.cam_anim[1])

    # ------------------------------------------------------------ housekeeping

    def _evict(self):
        now = time.monotonic()
        live_assets = {st[1] for st in self.instances.values()}
        live_mesh, live_mat, live_tex = set(), set(), set()
        for a in live_assets:
            for mk, mt in self.assets.get(a, ()):
                live_mesh.add(mk)
                live_mat.add(mt)
        for mt in live_mat:
            desc = self.mats.get(mt)
            if desc:
                live_tex.update(desc["maps"].values())
        for store, live in ((self.assets, live_assets), (self.meshes, live_mesh), (self.mats, live_mat), (self.textures, live_tex)):
            for k in list(store):
                if k in live:
                    self.touched[k] = now
                elif now - self.touched.setdefault(k, now) > EVICT_AFTER:
                    del store[k]
                    self.touched.pop(k, None)
        live_anims = {k for st in self.instances.values() if st[8] is not None for k in st[8][1]}
        for k in list(self.anims):
            if k in live_anims:
                self.touched[k] = now
            elif now - self.touched.setdefault(k, now) > EVICT_AFTER:
                del self.anims[k]
                self.touched.pop(k, None)
        for ck in [ck for ck in self.tex_msgs if ck[0] not in self.textures]:
            del self.tex_msgs[ck]
        for pk in [pk for pk, ak in self.asset_keys.items() if ak not in self.assets]:
            del self.asset_keys[pk]

    def _update_stats(self):
        assets = {st[1] for st in self.instances.values()}
        tris = 0
        for st in self.instances.values():
            for mk, _ in self.assets.get(st[1], ()):
                m = self.meshes.get(mk)
                if m:
                    tris += m[2]
        self.stats = {
            "objects": len(self.instances),
            "assets": len(assets),
            "meshes": len(self.meshes),
            "textures": len(self.textures),
            "tris": tris,
            "rigs": sum(1 for st in self.instances.values() if st[8] is not None),
            "anims": len(self.anims),
            "ms": round(self.last_pass_ms, 1),
        }

    def reset(self):
        self.__init__()


ASSET_ID_PROP = "assetID"
MESH_IDS_PROP = "robloxMeshIDs"
TEXTURE_IDS_PROP = "robloxTextureIDs"
ANIM_ID_PROP = "robloxAnimationID"
MAX_IDS = 256


def _clean_ids(raw):
    out = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            v = str(v).strip()
            if isinstance(k, str) and v.isdigit():
                out[k] = v
    return out


def _read_ids(idb, prop):
    raw = idb.get(prop)
    if not isinstance(raw, str):
        return "", {}
    try:
        data = json.loads(raw)
    except ValueError:
        return "", {}
    if not isinstance(data, dict):
        return "", {}
    return str(data.get("creator") or ""), _clean_ids(data.get("ids"))


def _merge_ids(idb, prop, creator, ids):
    # -- Content-hash -> asset id map on a datablock; a different creator starts a fresh map
    old_creator, old = _read_ids(idb, prop)
    merged = dict(old) if old_creator == creator else {}
    for k in ids:
        merged.pop(k, None)
    merged.update(ids)
    while len(merged) > MAX_IDS:
        merged.pop(next(iter(merged)))
    idb[prop] = json.dumps({"creator": creator, "ids": merged}, separators=(",", ":"))


def _collect_ids():
    # -- Every mesh/texture id saved in the file, so Studio reuses uploads instead of re-uploading unchanged content
    meshes, textures = {}, {}
    for ob in bpy.data.objects:
        if MESH_IDS_PROP in ob:
            creator, ids = _read_ids(ob, MESH_IDS_PROP)
            for k, v in ids.items():
                meshes[k] = [creator, v]
    for ma in bpy.data.materials:
        if TEXTURE_IDS_PROP in ma:
            creator, ids = _read_ids(ma, TEXTURE_IDS_PROP)
            for k, v in ids.items():
                textures[k] = [creator, v]
    anims = {}
    for act in bpy.data.actions:
        raw = act.get(ANIM_ID_PROP)
        if isinstance(raw, str):
            try:
                d = json.loads(raw)
            except ValueError:
                continue
            if isinstance(d, dict) and str(d.get("id", "")).isdigit():
                anims[act.name] = [str(d.get("creator") or ""), str(d["id"]), str(d.get("key") or "")]
    return {"meshes": meshes, "textures": textures, "anims": anims}


def _meta_object(ob, owner, as_plain):
    # -- Metadata lives on the real object: the object itself, or a collection instance's source object
    if as_plain:
        return owner
    orig = ob.original
    if orig is not None and orig.session_uid != owner.session_uid and isinstance(orig, bpy.types.Object):
        return orig
    return None


def read_asset_id(ob):
    if ob is None:
        return ""
    v = ob.get(ASSET_ID_PROP)
    if isinstance(v, bool) or v is None:
        return ""
    if isinstance(v, float):
        v = int(v)
    v = str(v).strip()
    return v if v.isdigit() else ""


def _decompose(matrix):
    # -- World matrix -> Roblox-space (pos, rot 3x3 row-major, scale xyz, bake-or-None); Roblox = (x, z, -y)
    m = matrix
    idx = (0, 2, 1)
    sgn = (1.0, 1.0, -1.0)
    lin = [[sgn[i] * sgn[j] * m[idx[i]][idx[j]] for j in range(3)] for i in range(3)]
    pos = [m[0][3], m[2][3], -m[1][3]]
    det = (lin[0][0] * (lin[1][1] * lin[2][2] - lin[1][2] * lin[2][1])
           - lin[0][1] * (lin[1][0] * lin[2][2] - lin[1][2] * lin[2][0])
           + lin[0][2] * (lin[1][0] * lin[2][1] - lin[1][1] * lin[2][0]))
    if not math.isfinite(det) or abs(det) < 1e-12:
        return None
    scl = [math.sqrt(lin[0][j] ** 2 + lin[1][j] ** 2 + lin[2][j] ** 2) for j in range(3)]
    rot = [[lin[i][j] / scl[j] for j in range(3)] for i in range(3)]
    ortho = True
    for a in range(3):
        for b in range(a, 3):
            d = rot[0][a] * rot[0][b] + rot[1][a] * rot[1][b] + rot[2][a] * rot[2][b]
            if abs(d - (1.0 if a == b else 0.0)) > 1e-4:
                ortho = False
    if ortho and det > 0:
        return (_r(pos), _r(rot[0] + rot[1] + rot[2]), _r(scl), None)
    return (_r(pos), [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0], [1.0, 1.0, 1.0], np.array(lin, np.float64))


def _r(v):
    return [round(float(x), 6) for x in v]


def _attached(owner, cam_name):
    # -- Parented (at any depth) to the active camera, like a first-person viewmodel
    o = owner.parent
    depth = 0
    while o is not None and depth < 64:
        if o.name == cam_name:
            return True
        o = o.parent
        depth += 1
    return False


def _greybox(cand, pos, rot, scl, bake, mres):
    if bake is not None:
        lin = np.asarray(bake, np.float64)
    else:
        lin = np.array(rot, np.float64).reshape(3, 3) * np.array(scl, np.float64)[None, :]
    res = greybox.fit(cand, np.array(pos, np.float64), lin)
    if res is None:
        return None
    center, R, size, slot = res
    desc = mres[min(slot, len(mres) - 1)].desc
    return {"p": _r(center), "r": _r(R.reshape(-1)), "s": _r(size), "c": list(desc.get("avg") or [163, 162, 165]),
            "mat": desc.get("name") or "Default"}
