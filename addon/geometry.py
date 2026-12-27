# Evaluated mesh -> compact per-material EditableMesh buffers (Roblox axes: x, z, -y)


import numpy as np

from .protocol import content_key

MAX_TRIS = 20000
IDENTITY_UV = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0)


class Raw:
    __slots__ = ("pos", "loop_vert", "tri_loops", "tri_mat", "normals", "uvs", "colors", "tri_count", "skin_idx", "skin_w")


class Part:
    __slots__ = ("slot", "key", "header", "payload", "tris", "center", "size")


def _to_rbx(v):
    return np.stack([v[:, 0], v[:, 2], -v[:, 1]], axis=1)


def extract(ob, depsgraph, uv_names, color_names):
    try:
        me = ob.to_mesh()
    except RuntimeError:
        return None
    if me is None:
        return None
    try:
        return _extract_mesh(me, uv_names, color_names)
    finally:
        ob.to_mesh_clear()


def _extract_mesh(me, uv_names, color_names):
    if hasattr(me, "calc_loop_triangles"):
        me.calc_loop_triangles()
    tris = me.loop_triangles
    t = len(tris)
    if t == 0:
        return None
    r = Raw()
    r.tri_count = t
    r.skin_idx = None
    r.skin_w = None
    tl = np.empty(t * 3, np.int32)
    tris.foreach_get("loops", tl)
    r.tri_loops = tl.reshape(t, 3)
    tm = np.empty(t, np.int32)
    tris.foreach_get("material_index", tm)
    r.tri_mat = tm

    nv = len(me.vertices)
    pos = np.empty(nv * 3, np.float32)
    me.vertices.foreach_get("co", pos)
    r.pos = _to_rbx(pos.reshape(nv, 3))

    nl = len(me.loops)
    lv = np.empty(nl, np.int32)
    me.loops.foreach_get("vertex_index", lv)
    r.loop_vert = lv

    cn = np.empty(nl * 3, np.float32)
    if hasattr(me, "corner_normals"):
        me.corner_normals.foreach_get("vector", cn)
    else:
        me.calc_normals_split()
        me.loops.foreach_get("normal", cn)
    r.normals = _to_rbx(cn.reshape(nl, 3))

    r.uvs = {}
    layers = me.uv_layers
    default_uv = next((l for l in layers if l.active_render), layers.active)
    for name in uv_names:
        layer = layers.get(name) if name else default_uv
        if layer is None:
            layer = default_uv
        if layer is None:
            r.uvs[name] = np.zeros((nl, 2), np.float32)
            continue
        arr = np.empty(nl * 2, np.float32)
        layer.data.foreach_get("uv", arr)
        r.uvs[name] = arr.reshape(nl, 2)

    r.colors = {}
    for name in color_names:
        r.colors[name] = _corner_colors(me, name, lv)
    return r


extract_from_mesh = _extract_mesh


def _corner_colors(me, name, lv):
    attrs = getattr(me, "color_attributes", None)
    attr = None
    if attrs is not None:
        attr = attrs.get(name) if name else attrs.active_color
        if attr is None and name:
            attr = me.attributes.get(name)
        if attr is None and len(attrs):
            attr = attrs.active_color or attrs[0]
    if attr is None or attr.data_type not in ("FLOAT_COLOR", "BYTE_COLOR") or attr.domain not in ("POINT", "CORNER"):
        return None
    n = len(attr.data)
    arr = np.empty(n * 4, np.float32)
    attr.data.foreach_get("color", arr)
    arr = arr.reshape(n, 4)
    if attr.domain == "POINT":
        arr = arr[lv]
    rgb = np.clip(arr[:, :3], 0, 1)
    rgb = np.where(rgb <= 0.0031308, rgb * 12.92, 1.055 * np.power(rgb, 1 / 2.4) - 0.055)
    out = np.empty((len(arr), 4), np.uint8)
    out[:, :3] = np.clip(rgb * 255 + 0.5, 0, 255).astype(np.uint8)
    out[:, 3] = np.clip(arr[:, 3] * 255 + 0.5, 0, 255).astype(np.uint8)
    return out


def _unique_rows(a):
    a = np.ascontiguousarray(a)
    u, inv = np.unique(a, axis=0, return_inverse=True)
    return u, inv.reshape(-1)


def build_parts(raw, slot_specs, bake=None, bones=None):
    # -- slot_specs[i] = (uv_name, uv_affine, color_name_or_None); bake = 3x3 matrix in Roblox axes or None
    # -- bones = skeleton header for skinned meshes (raw carries skin_idx / skin_w per vertex)
    nslots = max(1, len(slot_specs))
    mats = np.clip(raw.tri_mat, 0, nslots - 1)
    flip = False
    nmat = None
    if bake is not None:
        bake = np.asarray(bake, np.float64)
        flip = np.linalg.det(bake) < 0
        nmat = np.linalg.pinv(bake).T
    parts = []
    for slot in np.unique(mats):
        slot = int(slot)
        uv_name, affine, color_name = slot_specs[slot] if slot < len(slot_specs) else ("", IDENTITY_UV, None)
        sel = raw.tri_loops[mats == slot]
        for start in range(0, len(sel), MAX_TRIS):
            parts.append(_part(raw, slot, sel[start:start + MAX_TRIS], uv_name, affine, color_name, bake, nmat, flip, bones))
    return parts


def _part(raw, slot, tris, uv_name, affine, color_name, bake, nmat, flip, bones=None):
    nt = len(tris)
    corners = tris.reshape(-1)

    vidx = raw.loop_vert[corners]
    vuniq, tri_v = np.unique(vidx, return_inverse=True)
    pos = raw.pos[vuniq].astype(np.float64)
    nrm = raw.normals[corners].astype(np.float64)
    if bake is not None:
        pos = pos @ bake.T
        nrm = nrm @ nmat.T
    skinned = bones is not None and raw.skin_idx is not None
    if skinned:
        # -- Skinned meshes stay in object space: bones are bound to these exact coordinates
        center = np.zeros(3)
        extent = np.ones(3)
        size = np.ones(3)
        pos = np.round(pos, 5) + 0.0
    else:
        # -- Normalize to a unit box so parts that differ only by per-axis scale share one mesh (Size restores it)
        bmin, bmax = pos.min(axis=0), pos.max(axis=0)
        center = (bmin + bmax) * 0.5
        extent = bmax - bmin
        size = np.where(extent > 1e-6, extent, 1.0)
        pos = np.round((pos - center) / size, 5) + 0.0
    nrm = nrm * size
    ln = np.linalg.norm(nrm, axis=1, keepdims=True)
    nrm = np.where(ln > 1e-12, nrm / np.where(ln > 1e-12, ln, 1), np.array([0.0, 1.0, 0.0]))
    pos = pos.astype(np.float32)
    nrm_u, tri_n = _unique_rows((np.round(nrm, 4) + 0.0).astype(np.float32))

    uv = raw.uvs.get(uv_name)
    if uv is None:
        uv = np.zeros((len(raw.loop_vert), 2), np.float32)
    uv = uv[corners].astype(np.float64)
    a, b, c, d, e, f = affine
    if affine != IDENTITY_UV:
        uv = np.stack([a * uv[:, 0] + b * uv[:, 1] + c, d * uv[:, 0] + e * uv[:, 1] + f], axis=1)
    uv = np.stack([uv[:, 0], 1.0 - uv[:, 1]], axis=1)
    uv_u, tri_u = _unique_rows(np.round(uv, 6).astype(np.float32))

    cols = raw.colors.get(color_name) if color_name is not None else None
    if cols is not None:
        col_u, tri_c = _unique_rows(cols[corners])
    else:
        col_u, tri_c = np.zeros((0, 4), np.uint8), None

    order = [0, 2, 1] if flip else [0, 1, 2]
    tv = tri_v.reshape(nt, 3)[:, order]
    tn = tri_n.reshape(nt, 3)[:, order]
    tu = tri_u.reshape(nt, 3)[:, order]

    chunks = [
        pos.astype("<f4").tobytes(),
        nrm_u.astype("<f4").tobytes(),
        uv_u.astype("<f4").tobytes(),
        col_u.astype(np.uint8).tobytes(),
        tv.astype("<u2").tobytes(),
        tn.astype("<u2").tobytes(),
        tu.astype("<u2").tobytes(),
    ]
    if tri_c is not None:
        chunks.append(tri_c.reshape(nt, 3)[:, order].astype("<u2").tobytes())
    if skinned:
        chunks.append(raw.skin_idx[vuniq].astype(np.uint8).tobytes())
        chunks.append(raw.skin_w[vuniq].astype(np.uint8).tobytes())
    payload = b"".join(chunks)
    counts = [len(pos), len(nrm_u), len(uv_u), len(col_u), nt]
    p = Part()
    p.slot = slot
    p.key = content_key("mesh", counts, payload, bones if skinned else None)
    p.tris = nt
    p.payload = payload
    p.center = [round(float(x), 6) for x in center]
    p.size = [round(float(x), 6) if extent[i] > 1e-6 else 0.0 for i, x in enumerate(size)]
    p.header = {
        "t": "mesh", "k": p.key,
        "nv": counts[0], "nn": counts[1], "nu": counts[2], "nc": counts[3], "nt": nt,
    }
    if skinned:
        p.header["bones"] = bones
    return p
