# Armature rigs: rest-pose skinned geometry, bone frames, live pose transforms and sampled actions

import hashlib
import re

import bpy
import numpy as np

from . import geometry
from .protocol import content_key

C = np.array([[1, 0, 0], [0, 0, 1], [0, -1, 0]], np.float64)
MAX_INFLUENCES = 4
STATIC_BONE = "BlenderBridgeStatic"
_BONE_PATH = re.compile(r'^pose\.bones\["((?:[^"\\]|\\.)*)"\]\.(\w+)$')


def armature_modifier(ob):
    # -- The first live Armature modifier that deforms by vertex groups, or None
    if ob is None or ob.type != "MESH":
        return None
    for m in ob.modifiers:
        if (m.type == "ARMATURE" and m.show_viewport and m.use_vertex_groups
                and m.object is not None and m.object.type == "ARMATURE"):
            return m
    return None


def deform_bones(arm):
    # -- Deform bones parents-first; each parent is the nearest deforming ancestor (-1 = none)
    names, parents, index = [], [], {}

    def nearest(b):
        p = b.parent
        while p is not None and not p.use_deform:
            p = p.parent
        return p

    def visit(b):
        if b.use_deform:
            index[b.name] = len(names)
            names.append(b.name)
            p = nearest(b)
            parents.append(index[p.name] if p is not None else -1)
        for c in b.children:
            visit(c)

    for b in arm.data.bones:
        if b.parent is None:
            visit(b)
    return names, parents


def _flat_props(owner):
    out = []
    for p in owner.bl_rna.properties:
        pid = p.identifier
        if pid in ("rna_type", "name") or p.type == "COLLECTION":
            continue
        try:
            v = getattr(owner, pid)
        except AttributeError:
            continue
        if p.type == "POINTER":
            v = getattr(v, "name", None)
        elif getattr(p, "is_array", False):
            try:
                v = tuple(v)
            except TypeError:
                v = None
        out.append((pid, v if isinstance(v, (int, float, str, bool, tuple, type(None))) else str(v)))
    return tuple(out)


def modifier_signature(ob):
    return tuple((m.name, m.type, _flat_props(m)) for m in ob.modifiers)


def rest_signature(arm):
    mats = np.array([np.array(b.matrix_local) for b in arm.data.bones], np.float64).round(5)
    meta = tuple((b.name, b.use_deform, b.parent.name if b.parent else "") for b in arm.data.bones)
    return content_key("rest", meta, mats.tobytes())


def context_matrix(ob, arm):
    # -- Armature space -> mesh object data space
    return np.array(ob.matrix_world.inverted() @ arm.matrix_world, np.float64)


def _orthonormal(R):
    U, _, Vt = np.linalg.svd(R)
    Q = U @ Vt
    if np.linalg.det(Q) < 0:
        U[:, -1] *= -1
        Q = U @ Vt
    return Q


def part_frames(mats, X, B):
    # -- Armature-space bone matrices (n,4,4) -> rigid frames in Roblox part space (R n,3,3 and p n,3)
    M = X[None] @ mats
    R = np.einsum("ij,njk->nik", B @ C, M[:, :3, :3])
    p = np.einsum("ij,nj->ni", B @ C, M[:, :3, 3])
    R = np.stack([_orthonormal(r) for r in R]) if len(R) else R
    return R, p


def _to4(R, p):
    n = len(R)
    W = np.zeros((n, 4, 4))
    W[:, :3, :3] = R
    W[:, :3, 3] = p
    W[:, 3, 3] = 1
    return W


def local_transforms(rest, pose, parents):
    # -- Bone.Transform per bone: (local rest)^-1 @ (local pose), as (pos n,3, quat n,4 xyzw)
    Wr, Wp = _to4(*rest), _to4(*pose)
    n = len(parents)
    out = np.zeros((n, 7))
    for i, par in enumerate(parents):
        if par >= 0:
            Lr = np.linalg.inv(Wr[par]) @ Wr[i]
            Lp = np.linalg.inv(Wp[par]) @ Wp[i]
        else:
            Lr, Lp = Wr[i], Wp[i]
        T = np.linalg.inv(Lr) @ Lp
        out[i, :3] = T[:3, 3]
        out[i, 3:] = _quat(_orthonormal(T[:3, :3]))
    return out


def _quat(R):
    # -- Rotation matrix -> quaternion (x, y, z, w)
    t = R[0, 0] + R[1, 1] + R[2, 2]
    if t > 0:
        s = np.sqrt(t + 1.0) * 2
        w, x, y, z = 0.25 * s, (R[2, 1] - R[1, 2]) / s, (R[0, 2] - R[2, 0]) / s, (R[1, 0] - R[0, 1]) / s
    elif R[0, 0] > R[1, 1] and R[0, 0] > R[2, 2]:
        s = np.sqrt(1.0 + R[0, 0] - R[1, 1] - R[2, 2]) * 2
        w, x, y, z = (R[2, 1] - R[1, 2]) / s, 0.25 * s, (R[0, 1] + R[1, 0]) / s, (R[0, 2] + R[2, 0]) / s
    elif R[1, 1] > R[2, 2]:
        s = np.sqrt(1.0 + R[1, 1] - R[0, 0] - R[2, 2]) * 2
        w, x, y, z = (R[0, 2] - R[2, 0]) / s, (R[0, 1] + R[1, 0]) / s, 0.25 * s, (R[1, 2] + R[2, 1]) / s
    else:
        s = np.sqrt(1.0 + R[2, 2] - R[0, 0] - R[1, 1]) * 2
        w, x, y, z = (R[1, 0] - R[0, 1]) / s, (R[0, 2] + R[2, 0]) / s, (R[1, 2] + R[2, 1]) / s, 0.25 * s
    q = np.array([x, y, z, w])
    return q if w >= 0 else -q


class Rig:
    __slots__ = ("arm", "names", "parents", "rest", "bones_header", "static")


def build_rig(ob, arm, X, B):
    # -- Bone list for the mesh header: [name, parentIndex, x, y, z, r00..r22] (Roblox part space, unscaled)
    rig = Rig()
    rig.arm = arm
    rig.names, rig.parents = deform_bones(arm)
    mats = np.array([np.array(arm.data.bones[n].matrix_local) for n in rig.names], np.float64).reshape(-1, 4, 4)
    rig.rest = part_frames(mats, X, B)
    R, p = rig.rest
    rig.bones_header = [
        [n, int(rig.parents[i])] + [round(float(v), 6) + 0.0 for v in p[i]] + [round(float(v), 6) + 0.0 for v in R[i].reshape(-1)]
        for i, n in enumerate(rig.names)
    ]
    rig.static = False
    return rig


def extract_rest(ob, rig, uv_names, color_names, suspend):
    # -- Evaluates the mesh with its Armature modifiers off (bind pose) and reads skin weights
    mods = [m for m in ob.modifiers if m.type == "ARMATURE" and m.show_viewport]
    suspend(True)
    try:
        for m in mods:
            m.show_viewport = False
        dg = bpy.context.evaluated_depsgraph_get()
        obe = ob.evaluated_get(dg)
        try:
            me = obe.to_mesh()
        except RuntimeError:
            return None
        try:
            raw = geometry.extract_from_mesh(me, uv_names, color_names)
            if raw is not None:
                _read_weights(ob, me, rig, raw)
        finally:
            obe.to_mesh_clear()
    finally:
        for m in mods:
            m.show_viewport = True
        bpy.context.evaluated_depsgraph_get()
        suspend(False)
    return raw


def _read_weights(ob, me, rig, raw):
    index = {n: i for i, n in enumerate(rig.names)}
    group_bone = {vg.index: index[vg.name] for vg in ob.vertex_groups if vg.name in index}
    nv = len(me.vertices)
    idx = np.zeros((nv, MAX_INFLUENCES), np.int32)
    w = np.zeros((nv, MAX_INFLUENCES), np.float64)
    static = len(rig.names)
    unweighted = False
    for v in me.vertices:
        infl = [(g.weight, group_bone[g.group]) for g in v.groups if g.group in group_bone and g.weight > 1e-6]
        if not infl:
            idx[v.index, 0] = static
            w[v.index, 0] = 1.0
            unweighted = True
            continue
        infl.sort(reverse=True)
        infl = infl[:MAX_INFLUENCES]
        total = sum(x[0] for x in infl)
        for j, (wt, b) in enumerate(infl):
            idx[v.index, j] = b
            w[v.index, j] = wt / total
    # -- Quantize to bytes that sum to exactly 255
    q = np.floor(w * 255 + 0.5).astype(np.int32)
    diff = 255 - q.sum(axis=1)
    q[np.arange(nv), np.argmax(w, axis=1)] += diff
    raw.skin_idx = idx.astype(np.uint8)
    raw.skin_w = np.clip(q, 0, 255).astype(np.uint8)
    if unweighted and not rig.static:
        rig.static = True
        rig.bones_header.append([STATIC_BONE, -1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1])


def live_pose(arm_eval, rig, X, B):
    # -- Current (evaluated) pose as Bone.Transform values, flattened and rounded
    mats = np.array([np.array(arm_eval.pose.bones[n].matrix) for n in rig.names], np.float64).reshape(-1, 4, 4)
    T = local_transforms(rig.rest, part_frames(mats, X, B), rig.parents)
    return [round(float(v), 5) + 0.0 for v in T.reshape(-1)]


# ------------------------------------------------------------ actions

def action_fcurves(action):
    try:
        fcs = list(action.fcurves)
    except (AttributeError, RuntimeError):
        fcs = []
    if fcs:
        return fcs
    out = []
    for layer in getattr(action, "layers", ()):
        for strip in layer.strips:
            for bag in getattr(strip, "channelbags", ()):
                out.extend(bag.fcurves)
    return out


def rig_actions(arm):
    # -- Actions that key this armature's pose bones: the active one, NLA strips, and any other matching action
    bone_names = {b.name for b in arm.data.bones}
    found = []
    seen = set()

    def add(a):
        if a is not None and a.name not in seen:
            seen.add(a.name)
            found.append(a)

    ad = arm.animation_data
    if ad is not None:
        add(ad.action)
        for track in ad.nla_tracks:
            for strip in track.strips:
                add(strip.action)
    for a in bpy.data.actions:
        if a.name in seen:
            continue
        for fc in action_fcurves(a):
            m = _BONE_PATH.match(fc.data_path)
            if m and m.group(1).replace('\\"', '"') in bone_names:
                add(a)
                break
    return [a for a in found if any(_BONE_PATH.match(fc.data_path) for fc in action_fcurves(a))]


def action_signature(action):
    h = hashlib.blake2b(digest_size=12)
    h.update(repr((tuple(action.frame_range), action.use_cyclic)).encode())
    for fc in action_fcurves(action):
        n = len(fc.keyframe_points)
        for prop in ("co", "handle_left", "handle_right"):
            arr = np.empty(n * 2, np.float32)
            fc.keyframe_points.foreach_get(prop, arr)
            h.update(arr.tobytes())
        meta = (fc.data_path, fc.array_index, fc.mute, tuple(k.interpolation for k in fc.keyframe_points),
                tuple(m.type for m in fc.modifiers))
        h.update(repr(meta).encode())
    return h.hexdigest()


def action_loops(action):
    if action.use_cyclic:
        return True
    return any(m.type == "CYCLES" for fc in action_fcurves(action) for m in fc.modifiers)


def needs_scene_sampling(arm):
    # -- Constraints or drivers mean fcurves alone don't describe the motion
    if any(c.enabled for pb in arm.pose.bones for c in pb.constraints):
        return True
    ad = arm.animation_data
    return ad is not None and len(ad.drivers) > 0


def _basis(pb, ch, frame):
    from mathutils import Euler, Matrix, Quaternion, Vector

    def val(prop, i, default):
        fc = ch.get((pb.name, prop, i))
        return fc.evaluate(frame) if fc is not None else default

    loc = Vector([val("location", i, 0.0) for i in range(3)])
    scl = Vector([val("scale", i, 1.0) for i in range(3)])
    mode = pb.rotation_mode
    if mode == "QUATERNION":
        q = Quaternion([val("rotation_quaternion", i, d) for i, d in enumerate((1.0, 0.0, 0.0, 0.0))])
        rot = q.normalized().to_matrix().to_4x4()
    elif mode == "AXIS_ANGLE":
        a = [val("rotation_axis_angle", i, d) for i, d in enumerate((0.0, 0.0, 1.0, 0.0))]
        rot = Matrix.Rotation(a[0], 4, Vector(a[1:]).normalized() if Vector(a[1:]).length > 0 else Vector((0, 1, 0)))
    else:
        rot = Euler([val("rotation_euler", i, 0.0) for i in range(3)], mode).to_matrix().to_4x4()
    return Matrix.Translation(loc) @ rot @ Matrix.Diagonal(scl.to_4d())


def sample_fk(arm, action, frames, names):
    # -- Evaluates fcurves directly (no scene changes): pose matrices per frame for the given bones
    ch = {}
    for fc in action_fcurves(action):
        m = _BONE_PATH.match(fc.data_path)
        if m and not fc.mute:
            ch[(m.group(1).replace('\\"', '"'), m.group(2), fc.array_index)] = fc
    bones = arm.data.bones
    order = []

    def visit(b):
        order.append(b)
        for c in b.children:
            visit(c)

    for b in bones:
        if b.parent is None:
            visit(b)
    rest_inv = {b.name: b.matrix_local.inverted() for b in bones}
    out = np.zeros((len(frames), len(names), 4, 4))
    for fi, f in enumerate(frames):
        pose = {}
        for b in order:
            basis = _basis(arm.pose.bones[b.name], ch, f)
            if b.parent is None:
                pose[b.name] = b.matrix_local @ basis
            else:
                pose[b.name] = pose[b.parent.name] @ (rest_inv[b.parent.name] @ b.matrix_local) @ basis
        for ni, n in enumerate(names):
            out[fi, ni] = np.array(pose[n])
    return out


def sample_scene(arm, action, frames, names, suspend):
    # -- Plays the action through the scene (constraints, IK, drivers) and restores everything afterwards
    scene = bpy.context.scene
    ad = arm.animation_data_create()
    prev_action = ad.action
    prev_slot = getattr(ad, "action_slot", None)
    prev_nla = ad.use_nla
    prev_frame, prev_sub = scene.frame_current, scene.frame_subframe
    out = np.zeros((len(frames), len(names), 4, 4))
    suspend(True)
    try:
        ad.use_nla = False
        ad.action = action
        if hasattr(ad, "action_slot") and ad.action_slot is None and len(getattr(action, "slots", ())):
            ad.action_slot = action.slots[0]
        for fi, f in enumerate(frames):
            scene.frame_set(int(f))
            ae = arm.evaluated_get(bpy.context.evaluated_depsgraph_get())
            for ni, n in enumerate(names):
                out[fi, ni] = np.array(ae.pose.bones[n].matrix)
    finally:
        ad.action = prev_action
        if prev_slot is not None and hasattr(ad, "action_slot"):
            try:
                ad.action_slot = prev_slot
            except (TypeError, RuntimeError):
                pass
        ad.use_nla = prev_nla
        scene.frame_set(prev_frame, subframe=prev_sub)
        suspend(False)
    return out


def build_anim(action, arm, rig, X, B, fps, suspend):
    # -- Samples one action at the scene frame rate into Roblox Bone.Transform keyframes
    start, end = action.frame_range
    start, end = int(round(start)), int(round(end))
    if end < start:
        end = start
    frames = list(range(start, end + 1))
    if needs_scene_sampling(arm):
        mats = sample_scene(arm, action, frames, rig.names, suspend)
    else:
        mats = sample_fk(arm, action, frames, rig.names)
    data = np.zeros((len(frames), len(rig.names), 7), np.float32)
    for fi in range(len(frames)):
        data[fi] = local_transforms(rig.rest, part_frames(mats[fi], X, B), rig.parents)
    # -- "+ 0.0" folds -0.0 into 0.0 so identical motion always hashes the same
    data = (np.round(data, 5) + 0.0).astype("<f4")
    payload = data.tobytes()
    header = {
        "t": "anim",
        "name": action.name,
        "fps": round(float(fps), 4),
        "n": len(frames),
        "nb": len(rig.names),
        "bones": rig.names,
        "parents": rig.parents,
        "loop": action_loops(action),
    }
    header["k"] = content_key("anim", action.name, header["fps"], header["loop"], rig.names, rig.parents, payload)
    return header, payload
