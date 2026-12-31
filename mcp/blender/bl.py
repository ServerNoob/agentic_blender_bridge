"""Modeling helpers, available as `bl` in every script. Sizes and positions are world units (1 unit = 1 stud), Z up.
Every function returns the object, with rotation and scale already applied unless noted."""

import math
import os
import tempfile
import time

import bmesh
import bpy
import numpy as np
from mathutils import Matrix, Vector
from mathutils.bvhtree import BVHTree


# ---------------------------------------------------------------- making parts

def mesh(name, verts, faces, mat=None):
    """Object from raw vertices and faces; normals are made to point outward."""
    me = bpy.data.meshes.new(name)
    me.from_pydata([tuple(v) for v in verts], [], [tuple(f) for f in faces])
    ob = bpy.data.objects.new(name, me)
    bpy.context.scene.collection.objects.link(ob)
    _bm(ob, lambda bm: bmesh.ops.recalc_face_normals(bm, faces=bm.faces))
    if mat:
        paint(ob, mat)
    return ob


def box(name, size, at=(0, 0, 0), anchor="bottom", mat=None):
    """Box of full size (x, y, z). `at` is where its anchor goes: bottom, center or top."""
    x, y, z = (s / 2 for s in size)
    v = [(sx * x, sy * y, sz * z) for sz in (-1, 1) for sx, sy in ((-1, -1), (1, -1), (1, 1), (-1, 1))]
    f = [(0, 3, 2, 1), (4, 5, 6, 7), (0, 1, 5, 4), (1, 2, 6, 5), (2, 3, 7, 6), (3, 0, 4, 7)]
    return _place(mesh(name, v, f, mat), at, anchor, z)


def _sides(radius):
    """As many as it takes to look round: a corner may stick out 0.03 studs, so a bolt gets 6 and a barrel 18"""
    n = math.pi / math.acos(1 - min(0.03 / max(radius, 1e-6), 1))
    return min(32, max(6, 2 * math.ceil(n / 2)))


def cylinder(name, radius, height, at=(0, 0, 0), top=None, sides=None, anchor="bottom", mat=None):
    """Upright cylinder; `top` is a different top radius (0 = cone). sides: chosen by size, here and in all round shapes."""
    top = radius if top is None else top
    return lathe(name, [(radius, 0), (top, height)], at=Vector(at) - Vector((0, 0, _drop(anchor, height))), sides=sides, mat=mat)


def sphere(name, radius, at=(0, 0, 0), sides=None, anchor="center", mat=None):
    """UV sphere; radius may be (x, y, z) for an ellipsoid."""
    r = Vector(radius) if hasattr(radius, "__len__") else Vector((radius,) * 3)
    sides = sides or _sides(max(r))
    rings = max(3, sides // 2)
    prof = [(math.sin(math.pi * i / rings), -math.cos(math.pi * i / rings)) for i in range(rings + 1)]
    ob = lathe(name, prof, sides=sides, mat=mat)
    ob.data.transform(Matrix.Diagonal((*r, 1)))
    return _place(ob, at, anchor, r.z)


def lathe(name, profile, at=(0, 0, 0), sides=None, mat=None):
    """Spins a [(radius, z), ...] outline (bottom to top) around Z, closed at both ends: bottles, wheels, barrels."""
    sides = sides or _sides(max(r for r, _ in profile))
    verts, rings = [], []
    for r, z in profile:
        if r < 1e-6:
            rings.append([len(verts)])
            verts.append((0, 0, z))
        else:
            rings.append(list(range(len(verts), len(verts) + sides)))
            verts += [(r * math.cos(2 * math.pi * i / sides), r * math.sin(2 * math.pi * i / sides), z) for i in range(sides)]
    faces = []
    for a, b in zip(rings, rings[1:]):
        for i in range(sides):
            j = (i + 1) % sides
            f = [a[i % len(a)], a[j % len(a)], b[j % len(b)], b[i % len(b)]]
            f = list(dict.fromkeys(f))
            if len(f) > 2:
                faces.append(f)
    for ring in (rings[0], rings[-1]):
        if len(ring) > 1:
            faces.append(ring)
    ob = mesh(name, verts, faces, mat)
    ob.location = at
    return ob


def extrude(name, outline, depth, at=(0, 0, 0), plane="XZ", mat=None):
    """Solid from a flat outline [(a, b), ...] drawn in `plane` (XY, XZ or YZ), `depth` thick and centered on it."""
    axis = {"XY": lambda a, b, d: (a, b, d), "XZ": lambda a, b, d: (a, d, b), "YZ": lambda a, b, d: (d, a, b)}[plane]
    n = len(outline)
    v = [axis(a, b, d) for d in (-depth / 2, depth / 2) for a, b in outline]
    f = [tuple(range(n)), tuple(range(2 * n - 1, n - 1, -1))] + [(i, (i + 1) % n, n + (i + 1) % n, n + i) for i in range(n)]
    ob = mesh(name, v, f, mat)
    ob.location = at
    return ob


def beam(name, start, end, width, depth=None, mat=None):
    """Square bar from point to point: legs, rails, braces. No rotation math needed."""
    a, b = Vector(start), Vector(end)
    ob = box(name, (width, depth or width, (b - a).length), anchor="center", mat=mat)
    return _aim(ob, a, b)


def rod(name, start, end, radius, end_radius=None, sides=None, mat=None):
    """Round bar from point to point."""
    a, b = Vector(start), Vector(end)
    n = (b - a).length
    ob = lathe(name, [(radius, -n / 2), (radius if end_radius is None else end_radius, n / 2)], sides=sides, mat=mat)
    return _aim(ob, a, b)


def tube(name, points, radius, sides=None, closed=False, smooth=True, mat=None):
    """Round tube through points: handles, cables, pipes. `radius` may be a list, one per point. sides: 4, 8, 12..."""
    cu = bpy.data.curves.new(name, "CURVE")
    cu.dimensions = "3D"
    radii = radius if hasattr(radius, "__len__") else [radius] * len(points)
    sides = sides or (4 if max(radii) < 0.04 else 8 if max(radii) < 0.4 else 12)
    cu.bevel_depth, cu.bevel_resolution, cu.use_fill_caps = 1.0, max(0, sides // 4 - 1), True
    sp = cu.splines.new("BEZIER" if smooth else "POLY")
    pts = sp.bezier_points if smooth else sp.points
    pts.add(len(points) - 1)
    for p, co, r in zip(pts, points, radii):
        p.co = Vector(co) if smooth else (*co, 1)
        p.radius = r
        if smooth:
            p.handle_left_type = p.handle_right_type = "AUTO"
    cu.resolution_u = 4
    sp.use_cyclic_u = closed
    tmp = bpy.data.objects.new(name, cu)
    bpy.context.scene.collection.objects.link(tmp)
    ob = to_mesh(tmp)
    if mat:
        paint(ob, mat)
    return ob


# ---------------------------------------------------------------- placing

def bounds(*obs):
    """World box of one or more objects, modifiers included: .min .max .center .size"""
    dg = bpy.context.evaluated_depsgraph_get()
    pts = [o.evaluated_get(dg).matrix_world @ Vector(c) for o in _objs(obs) for c in o.evaluated_get(dg).bound_box]
    lo = Vector(min(p[i] for p in pts) for i in range(3))
    hi = Vector(max(p[i] for p in pts) for i in range(3))
    return type("Bounds", (), {"min": lo, "max": hi, "center": (lo + hi) / 2, "size": hi - lo,
                               "__repr__": lambda s: f"Bounds(min={tuple(round(x, 3) for x in lo)}, max={tuple(round(x, 3) for x in hi)})"})()


def attach(ob, to, side="top", overlap=0.02, offset=(0, 0)):
    """Moves ob against a side of `to` (top, bottom, left -X, right +X, front -Y, back +Y), centered plus offset,
    sunk in by `overlap` so there is no gap."""
    axis, sign = {"top": (2, 1), "bottom": (2, -1), "left": (0, -1), "right": (0, 1), "front": (1, -1), "back": (1, 1)}[side]
    a, b = bounds(ob), bounds(to)
    move = b.center - a.center
    move[axis] = (b.max[axis] - a.min[axis] - overlap) if sign > 0 else (b.min[axis] - a.max[axis] + overlap)
    for i, d in zip([i for i in range(3) if i != axis], offset):
        move[i] += d
    ob.matrix_world = Matrix.Translation(move) @ ob.matrix_world
    bpy.context.view_layer.update()
    return ob


def ground(*obs, z=0.0):
    """Moves objects together so the lowest point sits at z."""
    obs = _objs(obs)
    d = z - bounds(*obs).min.z
    for o in obs:
        if o.parent not in obs:
            o.matrix_world = Matrix.Translation((0, 0, d)) @ o.matrix_world
    bpy.context.view_layer.update()
    return obs[0] if len(obs) == 1 else obs


def rotate(ob, degrees, axis="Z", about=None):
    """Rotates around a world point (default: its own center) and applies the rotation."""
    c = Vector(about) if about is not None else bounds(ob).center
    ob.matrix_world = Matrix.Translation(c) @ Matrix.Rotation(math.radians(degrees), 4, axis) @ Matrix.Translation(-c) @ ob.matrix_world
    return apply(ob)


def ring(ob, count, center=(0, 0, 0), axis="Z", linked=True):
    """Copies ob evenly around a center: spokes, bolts, table legs. Returns every copy, ob included."""
    out, c = [ob], Vector(center)
    bpy.context.view_layer.update()
    for i in range(1, count):
        n = copy(ob, linked=linked)
        n.matrix_world = Matrix.Translation(c) @ Matrix.Rotation(2 * math.pi * i / count, 4, axis) @ Matrix.Translation(-c) @ ob.matrix_world
        out.append(n)
    bpy.context.view_layer.update()
    return out


def copy(ob, at=None, linked=True, name=None):
    """Copy that shares the mesh (one Roblox asset), or its own mesh with linked=False."""
    n = ob.copy()
    if not linked:
        n.data = ob.data.copy()
    n.name = name or ob.name
    for c in ob.users_collection or [bpy.context.scene.collection]:
        c.objects.link(n)
    if at is not None:
        n.location = at
    bpy.context.view_layer.update()
    return n


def mirror(ob, axis="X", about=(0, 0, 0), name=None):
    """Separate mirrored copy across a world plane, with correct normals."""
    n = copy(ob, linked=False, name=name)
    s = Matrix.Scale(-1, 4, {"X": (1, 0, 0), "Y": (0, 1, 0), "Z": (0, 0, 1)}[axis])
    c = Vector(about)
    n.matrix_world = Matrix.Translation(c) @ s @ Matrix.Translation(-c) @ ob.matrix_world
    return apply(n)


# ---------------------------------------------------------------- shaping and finishing

def apply(ob, modifiers=False):
    """Applies rotation and scale (location and origin stay), and optionally modifiers. Fixes flipped normals."""
    if modifiers and ob.modifiers:
        dg = bpy.context.evaluated_depsgraph_get()
        me = bpy.data.meshes.new_from_object(ob.evaluated_get(dg), preserve_all_data_layers=True, depsgraph=dg)
        ob.modifiers.clear()
        ob.data = me
    elif ob.data.users > 1:
        ob.data = ob.data.copy()
    loc = ob.matrix_world.to_translation()
    m = ob.matrix_world.copy()
    m.translation = (0, 0, 0)
    ob.data.transform(m)
    if m.determinant() < 0:
        ob.data.flip_normals()
    ob.matrix_world = Matrix.Translation(loc)
    ob.data.update()
    bpy.context.view_layer.update()
    return ob


def bevel(ob, width=0.03, segments=1, angle=30):
    """Rounds hard edges so they catch light."""
    m = ob.modifiers.new("Bevel", "BEVEL")
    m.width, m.segments, m.angle_limit, m.limit_method = width, segments, math.radians(angle), "ANGLE"
    return apply(ob, modifiers=True)


def cut(ob, *tools, keep=False):
    """Subtracts tools from ob."""
    return _boolean(ob, tools, "DIFFERENCE", keep)


def fuse(ob, *tools, keep=False):
    """Merges tools into ob as one watertight solid (removes hidden inner faces)."""
    return _boolean(ob, tools, "UNION", keep)


def join(name, *obs):
    """Combines objects into one mesh, geometry unchanged. The first one's origin and materials come first."""
    obs = _objs(obs)
    for o in obs:
        apply(o, modifiers=True)
    base = obs[0]
    bm = bmesh.new()
    mats = []
    for o in obs:
        me = o.data.copy()
        me.transform(base.matrix_world.inverted() @ o.matrix_world)
        remap = []
        for m in (list(o.data.materials) or [None]):
            if m not in mats:
                mats.append(m)
            remap.append(mats.index(m))
        for p in me.polygons:
            p.material_index = remap[min(p.material_index, len(remap) - 1)]
        bm.from_mesh(me)
        bpy.data.meshes.remove(me)
    out = bpy.data.meshes.new(name)
    bm.to_mesh(out)
    bm.free()
    if mats != [None]:
        for m in mats:
            out.materials.append(m)
    base.data = out
    if any(OPEN in o for o in obs):
        base[OPEN] = sum(o.get(OPEN, 0) for o in obs)
    for o in obs[1:]:
        bpy.data.objects.remove(o)
    base.name = name
    bpy.context.view_layer.update()
    return base


def pivot(ob, at="bottom"):
    """Moves the origin only: bottom, center, top, or a world point. This becomes the Roblox pivot."""
    b = bounds(ob)
    p = Vector((b.center.x, b.center.y, {"bottom": b.min.z, "center": b.center.z, "top": b.max.z}[at])) if isinstance(at, str) else Vector(at)
    if ob.data.users > 1:
        ob.data = ob.data.copy()
    ob.data.transform(Matrix.Translation(-(ob.matrix_world.inverted() @ p)))
    ob.matrix_world.translation = p
    bpy.context.view_layer.update()
    return ob


def smooth(ob, angle=40):
    """Smooth shading, except across edges sharper than angle. 0 = flat."""
    if angle <= 0:
        ob.data.shade_flat()
        return ob
    ob.data.shade_smooth()
    if hasattr(ob.data, "set_sharp_from_angle"):
        ob.data.set_sharp_from_angle(angle=math.radians(angle))
    return ob


def clean(ob, distance=0.0005):
    """Merges doubled vertices, removes loose pieces and makes normals point outward."""
    def f(bm):
        bmesh.ops.remove_doubles(bm, verts=bm.verts, dist=distance)
        bmesh.ops.dissolve_degenerate(bm, edges=bm.edges, dist=1e-6)
        bmesh.ops.delete(bm, geom=[v for v in bm.verts if not v.link_faces], context="VERTS")
        bmesh.ops.recalc_face_normals(bm, faces=bm.faces)
    return _bm(ob, f)


def decimate(ob, triangles):
    """Reduces to about this many triangles."""
    ob.data.calc_loop_triangles()
    n = len(ob.data.loop_triangles)
    if n > triangles:
        ob.modifiers.new("Decimate", "DECIMATE").ratio = triangles / n
        apply(ob, modifiers=True)
    return ob


def trim(ob, tolerance=0.005, unseen=()):
    """Removes the triangles nobody would miss: faces buried inside other parts, cuts in flat areas, and curves finer than the
    eye can tell. tolerance: how far the outline may move, as a part of the size (0 = nothing may move). unseen: sides that
    are never seen where it will stand, such as ("bottom", "back"). Use it after join, before smooth and bake."""
    me = ob.data
    if me.shape_keys or ob.vertex_groups:
        raise ValueError(f"{ob.name} is rigged or has shape keys: trim before that, because moving parts can uncover faces")
    apply(ob, modifiers=True)
    me = ob.data
    solid = [not _see_through(m) for m in me.materials] or [True]
    size = max(ob.dimensions)
    # -- Moving corners would shift a picture that is already laid out on them
    textured = bool(me.uv_layers) and any(n.type == "TEX_IMAGE" for m in me.materials if m and m.node_tree for n in m.node_tree.nodes)
    bm = bmesh.new()
    bm.from_mesh(me)
    before = sum(e.is_boundary for e in bm.edges)
    bmesh.ops.remove_doubles(bm, verts=bm.verts, dist=size * 1e-6)
    _flatten(bm)
    if tolerance > 0 and not textured:
        bm = _coarser(bm, tolerance, size)
        _flatten(bm)
    bm.normal_update()
    hidden = _buried(bm, size, solid)
    low, high = bounds(ob).min - ob.matrix_world.translation, bounds(ob).max - ob.matrix_world.translation
    for side in [unseen] if isinstance(unseen, str) else unseen:
        axis, sign = {"left": (0, -1), "right": (0, 1), "front": (1, -1), "back": (1, 1), "bottom": (2, -1), "top": (2, 1)}[side]
        edge = (high if sign > 0 else low)[axis]
        hidden |= {f for f in bm.faces if f.normal[axis] * sign > 0.99 and abs(f.calc_center_median()[axis] - edge) < size * 0.01}
    if len(hidden) < len(bm.faces):
        bmesh.ops.delete(bm, geom=list(hidden), context="FACES")
    bmesh.ops.delete(bm, geom=[v for v in bm.verts if not v.link_faces], context="VERTS")
    # -- Where faces were taken out on purpose, check must not call it a hole
    ob[OPEN] = ob.get(OPEN, 0) + max(0, sum(e.is_boundary for e in bm.edges) - before)
    bm.to_mesh(me)
    bm.free()
    me.update()
    bpy.context.view_layer.update()
    return ob


OPEN = "_open_edges"


def _see_through(m):
    b = next((n for n in m.node_tree.nodes if n.type == "BSDF_PRINCIPLED"), None) if m and m.node_tree else None
    if not b:
        return False
    alpha, glass = b.inputs["Alpha"], b.inputs.get("Transmission Weight")
    return bool(alpha.links) or alpha.default_value < 0.99 or bool(glass and (glass.links or glass.default_value > 0.01))


def _flatten(bm):
    """Joins faces that lie in one plane; what is drawn stays exactly the same"""
    bmesh.ops.dissolve_limit(bm, angle_limit=math.radians(0.2), verts=bm.verts, edges=bm.edges, delimit={"MATERIAL", "UV", "SHARP", "SEAM"})


def _buried(bm, size, solid):
    """Faces that can't be seen from anywhere outside. A face hides what's behind it only from the side it's drawn on"""
    tree = BVHTree.FromBMesh(bm)
    faces = list(bm.faces)
    golden = math.pi * (3 - math.sqrt(5))
    sky = [Vector((math.sqrt(1 - z * z) * math.cos(golden * i), math.sqrt(1 - z * z) * math.sin(golden * i), z))
           for i, z in ((i, 0.99 - 0.95 * i / 71) for i in range(72))]
    # -- All around at 3 and 10 degrees: how you see behind a sign that stands close to its wall
    flat = [Vector((math.cos(a) * math.cos(e), math.sin(a) * math.cos(e), math.sin(e)))
            for e in map(math.radians, (10, 3)) for a in (math.pi * i / 10 for i in range(20))]
    tiny = size * 2e-5

    rays = 0

    def blocks(normal, index, d):
        return normal.dot(d) > 0 and solid[min(faces[index].material_index, len(solid) - 1)]

    def seen(p, d):
        nonlocal rays
        for _ in range(64):
            rays += 1
            hit, normal, index, _far = tree.ray_cast(p, d)
            if hit is None:
                return True
            if blocks(normal, index, d):
                return False
            p = hit + d * tiny
        return False

    def inside(p, ways):
        """In the material of another part, not in the air between parts: every way out leaves one more part than it enters"""
        nonlocal rays
        for d in ways:
            q, depth = p, 0
            for _ in range(64):
                rays += 1
                hit, normal, index, _far = tree.ray_cast(q, d)
                if hit is None:
                    break
                if solid[min(faces[index].material_index, len(solid) - 1)]:
                    depth += 1 if normal.dot(d) > 0 else -1
                q = hit + d * tiny
            if depth < 1:
                return False
        return True

    corners = {}
    for t in bm.calc_loop_triangles():
        corners.setdefault(t[0].face, []).append([x.vert.co for x in t])
    maybe = []
    for f, tris in corners.items():
        n = f.normal
        turn = n.to_track_quat("Z", "Y")
        ways = [turn @ d for d in sky]
        spots = []
        for a, b, c in tris:
            mid = (a + b + c) / 3
            spots += [mid] + [mid.lerp(x, 0.95) for x in (a, b, c, (a + b) / 2, (b + c) / 2, (c + a) / 2)]
        if not any(seen(p + n * tiny, d) for d in ways for p in spots):
            maybe.append((f, tris, spots, [turn @ d for d in flat] + ways[::2]))

    # -- These seem hidden. Before one goes, look closer: at more places, and from lower down. A single free ray proves nothing,
    # -- as it can slip through the seam between two faces. The largest come first; what there's no time for stays
    every = np.array([v.co for v in bm.verts] + [(e.verts[0].co + e.verts[1].co) / 2 for e in bm.edges]).reshape(-1, 3)
    maybe.sort(key=lambda m: -m[0].calc_area())
    out, rays = set(), 0
    for f, tris, spots, ways in maybe:
        n, few = f.normal, ways[::50]
        # -- A small face isn't worth it: too little of it would show
        small = max((p - q).length for t in tris for p in t for q in tris[0]) < size * 0.05
        if rays > 6_000_000 and not small:
            continue
        air = [] if small else [p for p in (p + n * tiny for p in spots + _gaps(tris, n, every, size)) if not inside(p, few)]
        if not any(seen(p, d) and seen(p, d + few[0] * 0.004) for p in air for d in ways):
            out.add(f)
    return out


def _gaps(tris, n, every, size):
    """Places on a face where it may show between the things in front of it: in a grid, along the rim and beside their corners"""
    out = []
    for a, b, c in tris:
        u, v, mid = b - a, c - a, (a + b + c) / 3
        k = min(8, max(2, math.ceil(max(u.length, v.length, (c - b).length) / size * 16)))
        out += [a + u * ((i + 0.5) / k) + v * ((j + 0.5) / k) for i in range(k) for j in range(k - i - 1)]
        out += [p.lerp(mid, min(0.05, size * 0.001 / max((p - mid).length, 1e-9))) for q, r in ((a, b), (b, c), (c, a)) for p in (q.lerp(r, i / k) for i in range(k))]
    a, up = np.array(tris[0][0]), np.array(n)
    high = (every - a) @ up
    front = high > size * 1e-6
    if front.any():
        near, high = every[front], high[front]
        near = near - np.outer(high, up)
        x = n.orthogonal().normalized()
        x, y = np.array(x), np.array(n.cross(x))
        # -- Just past each corner, both ways: one of them is in the gap
        near = np.concatenate([near + (x * i + y * j) * size * 0.002 for i in (-1, 1) for j in (-1, 1)])
        on = np.zeros(len(near), bool)
        for a, b, c in tris:
            on |= np.all([(near - np.array(p)) @ np.array(n.cross(q - p)) > 0 for p, q in ((a, b), (b, c), (c, a))], axis=0)
        # -- What is closest to the face is what hides it
        out += [Vector(p) for p in near[on][np.argsort(np.tile(high, 4)[on], kind="stable")[:80]]]
    return out


def _coarser(bm, tolerance, size):
    """Each separate piece with as few triangles as keep its surface within the tolerance"""
    left, pieces = set(bm.verts), []
    while left:
        todo, piece = [left.pop()], set()
        while todo:
            v = todo.pop()
            piece.add(v)
            for e in v.link_edges:
                w = e.other_vert(v)
                if w in left:
                    left.remove(w)
                    todo.append(w)
        pieces.append(piece)
    bm.verts.index_update()
    pieces = [{v.index for v in p} for p in pieces]
    out, known = bmesh.new(), {}
    whole = bpy.data.meshes.new("_trim")
    bm.to_mesh(whole)
    ob = bpy.data.objects.new("_trim", whole)
    bpy.context.scene.collection.objects.link(ob)
    m = ob.modifiers.new("Decimate", "DECIMATE")
    m.use_collapse_triangulate = False
    try:
        for keep in pieces:
            part = bm.copy()
            bmesh.ops.delete(part, geom=[v for v in part.verts if v.index not in keep], context="VERTS")
            me = bpy.data.meshes.new("_trim")
            part.to_mesh(me)
            me.calc_loop_triangles()
            count = len(me.loop_triangles)
            co = [v.co for v in me.vertices]
            dims = sorted(max(c[i] for c in co) - min(c[i] for c in co) for i in range(3))
            # -- Measured on the whole object, as a small part covers few pixels, but never so much that a thin one loses its shape
            allowed = max(min(size * tolerance, dims[0] * 0.08), size * tolerance * 0.3)
            if count > 12:
                key = (count, len(co), *(round(d / size, 3) for d in dims))
                shape = _surface(me)
                even = _without_loops(part, shape, allowed)
                ob.data = me

                def at(n):
                    m.ratio = n / count
                    bpy.context.view_layer.update()
                    return bpy.data.meshes.new_from_object(ob.evaluated_get(bpy.context.evaluated_depsgraph_get()))
                low, high, best = 4, count, None
                if key in known:
                    low = high = known[key]
                    best = at(low) if low < count else None
                    if best and not _near(shape, _surface(best), allowed):
                        bpy.data.meshes.remove(best)
                        low, high, best = 4, count, None
                while high - low > max(1, count // 40):
                    n = (low + high) // 2
                    new = at(n)
                    if new.polygons and _near(shape, _surface(new), allowed):
                        high = n
                        if best:
                            bpy.data.meshes.remove(best)
                        best = new
                    else:
                        low = n
                        bpy.data.meshes.remove(new)
                known[key] = high
                # -- Evenly spaced edges look better than fewer crooked ones, unless there are far fewer
                even.calc_loop_triangles()
                if not best or high > len(even.loop_triangles) * 0.5:
                    if best:
                        bpy.data.meshes.remove(best)
                    best = even
                else:
                    bpy.data.meshes.remove(even)
                ob.data = whole
                bpy.data.meshes.remove(me)
                me = best
            part.free()
            out.from_mesh(me)
            ob.data = whole
            bpy.data.meshes.remove(me)
    finally:
        bpy.data.objects.remove(ob)
        bpy.data.meshes.remove(whole)
    bm.free()
    return out


def _without_loops(bm, shape, allowed):
    """Takes whole edge loops out of round and bent shapes, every second, third or fourth one, while the surface stays near"""
    best = bm.copy()
    going, end = len(bm.faces) < 4000, time.monotonic() + 2
    while going:
        going = False
        for family in range(len(_loops(best))):
            if time.monotonic() > end:
                break
            for step in (2, 3, 4):
                new = best.copy()
                families = _loops(new)
                if family >= len(families):
                    new.free()
                    break
                gone = [e for loop in families[family][1::step] for e in loop]
                if gone:
                    bmesh.ops.dissolve_edges(new, edges=gone, use_verts=True)
                me = bpy.data.meshes.new("_trim")
                new.to_mesh(me)
                good = gone and len(new.faces) > 3 and len(new.verts) < len(best.verts) and _near(shape, _surface(me), allowed)
                bpy.data.meshes.remove(me)
                if good:
                    best.free()
                    best, going = new, True
                    break
                new.free()
    me = bpy.data.meshes.new("_trim")
    best.to_mesh(me)
    best.free()
    return me


def _loops(bm):
    """Runs of edge loops that lie side by side, in order, such as the lines along a barrel. A real corner ends a run"""
    def inner(e):
        a = e.link_faces
        return len(a) == 2 and e.smooth and not e.seam and a[0].material_index == a[1].material_index and e.calc_face_angle(4) < 0.9

    loop_of, loops = {}, []
    for first in bm.edges:
        if first in loop_of or not inner(first):
            continue
        loop = [first]
        loop_of[first] = len(loops)
        for v in first.verts:
            e = first
            while len(v.link_edges) == 4:
                e = next((x for x in v.link_edges if not set(x.link_faces) & set(e.link_faces)), None)
                if e is None or e in loop_of or not inner(e):
                    break
                loop_of[e] = len(loops)
                loop.append(e)
                v = e.other_vert(v)
        loops.append(loop)

    beside = [[] for _ in loops]
    for i, loop in enumerate(loops):
        for f in loop[0].link_faces:
            if len(f.verts) == 4:
                j = loop_of.get(next((e for e in f.edges if not set(e.verts) & set(loop[0].verts)), None))
                if j is not None and j != i and j not in beside[i]:
                    beside[i].append(j)
    done, families = set(), []
    for start in sorted(range(len(loops)), key=lambda i: len(beside[i])):
        if start in done:
            continue
        run, i = [], start
        while i is not None:
            done.add(i)
            run.append(loops[i])
            i = next((j for j in beside[i] if j not in done), None)
        if len(run) > 1:
            families.append(run)
    return families


def _surface(me):
    """A mesh to measure distances to, and points all over it"""
    me.calc_loop_triangles()
    co = [v.co.copy() for v in me.vertices]
    tris = [tuple(t.vertices) for t in me.loop_triangles]
    points = co + [(co[a] + co[b] + co[c]) / 3 for a, b, c in tris] + [(co[e.vertices[0]] + co[e.vertices[1]]) / 2 for e in me.edges]
    return BVHTree.FromPolygons(co, tris, all_triangles=True), points[::max(1, len(points) // 3000)]


def _near(a, b, limit):
    return all(tree.find_nearest(p, limit)[0] is not None for tree, points in ((a[0], b[1]), (b[0], a[1])) for p in points)


def to_mesh(ob):
    """Turns a curve, text or metaball object into a mesh object."""
    dg = bpy.context.evaluated_depsgraph_get()
    me = bpy.data.meshes.new_from_object(ob.evaluated_get(dg), depsgraph=dg)
    n = bpy.data.objects.new(ob.name, me)
    n.matrix_world = ob.matrix_world
    for c in ob.users_collection:
        c.objects.link(n)
    name = ob.name
    bpy.data.objects.remove(ob)
    n.name = name
    # -- Curves bring their own UVs, which would mix badly with parts that have none
    while n.data.uv_layers:
        n.data.uv_layers.remove(n.data.uv_layers[0])
    return clean(n)


# ---------------------------------------------------------------- materials and textures

def material(name, color=(0.8, 0.8, 0.8), rough=0.6, metal=0.0, emit=0.0):
    """Principled material (reused by name). Color is sRGB 0-1 or "#rrggbb", as in Roblox's color picker."""
    if isinstance(color, str):
        color = [int(color.lstrip("#")[i:i + 2], 16) / 255 for i in (0, 2, 4)]
    m = bpy.data.materials.get(name) or bpy.data.materials.new(name)
    if not m.node_tree:
        m.use_nodes = True
    b = next(n for n in m.node_tree.nodes if n.type == "BSDF_PRINCIPLED")
    lin = tuple(c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in color[:3])
    b.inputs["Base Color"].default_value = (*lin, 1)
    b.inputs["Roughness"].default_value, b.inputs["Metallic"].default_value = rough, metal
    if emit:
        b.inputs["Emission Color"].default_value, b.inputs["Emission Strength"].default_value = (*lin, 1), emit
    m.diffuse_color = (*lin, 1)
    m.roughness, m.metallic = rough, metal
    return m


def texture(id, tile=2.0, size=1, name=None, tint=None):
    """Material from a Poly Haven texture (find ids with the textures tool). Repeats every `tile` studs from all sides, so it needs
    no UVs; bake afterwards for Roblox. size: 1 or 2 (thousand pixels). tint: "#rrggbb" multiplied over it."""
    files = _polyhaven(f"https://api.polyhaven.com/files/{id}")
    m = material(name or id, rough=0.8)
    nt = m.node_tree
    b = next(n for n in nt.nodes if n.type == "BSDF_PRINCIPLED")
    where, scale = nt.nodes.new("ShaderNodeTexCoord"), nt.nodes.new("ShaderNodeMapping")
    scale.inputs["Scale"].default_value = (1 / tile,) * 3
    nt.links.new(where.outputs["Object"], scale.inputs["Vector"])
    for kind, socket in (("Diffuse", "Base Color"), ("Rough", "Roughness")):
        kind = next((k for k in files if k.lower() in (kind.lower(), {"Diffuse": "col_01", "Rough": "roughness"}[kind])), None)
        if not kind:
            continue
        pick = files[kind].get(f"{size}k") or files[kind]["1k"]
        url = (pick.get("jpg") or pick["png"])["url"]
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, url.rsplit("/", 1)[1])
            with open(path, "wb") as f:
                f.write(_polyhaven(url, raw=True))
            img = bpy.data.images.load(path)
            img.pack()
        t = nt.nodes.new("ShaderNodeTexImage")
        t.image, t.projection, t.projection_blend = img, "BOX", 0.2
        if socket != "Base Color":
            img.colorspace_settings.name = "Non-Color"
        nt.links.new(scale.outputs["Vector"], t.inputs["Vector"])
        out = t.outputs["Color"]
        if tint and socket == "Base Color":
            mix = nt.nodes.new("ShaderNodeVectorMath")
            mix.operation = "MULTIPLY"
            mix.inputs[1].default_value = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in (int(tint.lstrip("#")[i:i + 2], 16) / 255 for i in (0, 2, 4))]
            nt.links.new(out, mix.inputs[0])
            out = mix.outputs[0]
        nt.links.new(out, b.inputs[socket])
    return m


_kept = {}


def _polyhaven(url, raw=False, keep=False):
    if url in _kept:
        return _kept[url]
    import requests
    try:
        r = requests.get(url, headers={"User-Agent": "blender-mcp-client"}, timeout=30)
    except requests.RequestException as e:
        raise ValueError(f"Can't reach Poly Haven: {type(e).__name__}")
    if r.status_code != 200:
        raise ValueError("Poly Haven has nothing by that id: search with the textures tool" if r.status_code in (400, 404) else f"Poly Haven answered {r.status_code}")
    out = r.content if raw else r.json()
    if keep:
        _kept[url] = out
    return out


def paint(ob, mat):
    """Uses one material (object or name) for the whole mesh."""
    ob.data.materials.clear()
    ob.data.materials.append(bpy.data.materials[mat] if isinstance(mat, str) else mat)
    for p in ob.data.polygons:
        p.material_index = 0
    return ob


def unwrap(ob, margin=0.01):
    """Automatic UVs, packed inside 0-1."""
    with _edit(ob):
        bpy.ops.mesh.select_all(action="SELECT")
        bpy.ops.uv.smart_project(angle_limit=math.radians(66), island_margin=margin)
    return ob


def bake(ob, size=512, maps=("color",), samples=8):
    """Turns all of ob's materials, procedural and image textures included, into images on a single new material with
    fresh UVs. maps: color, roughness, metal, normal (normal also captures Bump). Images are packed in the .blend."""
    sc = bpy.context.scene
    if ob.data.users > 1:
        ob.data = ob.data.copy()
    mats = [m for m in ob.data.materials if m]
    if not mats:
        raise ValueError(f"{ob.name} has no material to bake")
    # -- Always a new layout: parts joined from different sources often have UVs that overlap or cover only some faces.
    # -- Existing textures keep reading the old one (active_render) while the new one (active) is baked to
    uvs = ob.data.uv_layers
    if len(uvs) > 7:
        raise ValueError(f"{ob.name} has 8 UV maps: remove one first")
    new_uv = uvs.new(name="Baked", do_init=False).name
    uvs.active = uvs[new_uv]
    unwrap(ob)
    old = (sc.render.engine, sc.cycles.samples if hasattr(sc, "cycles") else None)
    images, added, relink = {}, [], []
    try:
        sc.render.engine = "CYCLES"
        sc.cycles.samples = samples
        for kind in maps:
            img = bpy.data.images.new(f"{ob.name}_{kind}", size, size)
            img.colorspace_settings.name = "sRGB" if kind == "color" else "Non-Color"
            images[kind] = img
            for m in mats:
                nt = m.node_tree
                t = nt.nodes.new("ShaderNodeTexImage")
                t.image = img
                nt.nodes.active = t
                added.append((nt, t))
                if kind in ("color", "metal"):
                    # -- Sent through emission: a diffuse bake would come out black on metal
                    out = next((n for n in nt.nodes if n.type == "OUTPUT_MATERIAL" and n.is_active_output), None)
                    b = next((n for n in nt.nodes if n.type == "BSDF_PRINCIPLED"), None)
                    if not out or not b:
                        raise ValueError(f"{m.name} needs a Principled BSDF to bake {kind}")
                    src = b.inputs["Base Color" if kind == "color" else "Metallic"]
                    em = nt.nodes.new("ShaderNodeEmission")
                    added.append((nt, em))
                    if src.links:
                        nt.links.new(src.links[0].from_socket, em.inputs["Color"])
                    else:
                        v = src.default_value
                        em.inputs["Color"].default_value = tuple(v) if kind == "color" else (v, v, v, 1)
                    surf = out.inputs["Surface"]
                    relink.append((nt, surf.links[0].from_socket if surf.links else None, surf))
                    nt.links.new(em.outputs[0], surf)
            with _only(ob):
                bpy.ops.object.bake(type={"roughness": "ROUGHNESS", "normal": "NORMAL"}.get(kind, "EMIT"), margin=max(2, size // 64))
            for nt, src, surf in relink:
                if src:
                    nt.links.new(src, surf)
            relink.clear()
            for nt, n in added:
                nt.nodes.remove(n)
            added.clear()
            img.pack()
    finally:
        for nt, src, surf in relink:
            if src:
                nt.links.new(src, surf)
        for nt, n in added:
            nt.nodes.remove(n)
        sc.render.engine = old[0]
        if old[1] is not None:
            sc.cycles.samples = old[1]
    uvs = ob.data.uv_layers
    for name in [u.name for u in uvs if u.name != new_uv]:
        uvs.remove(uvs[name])
    uvs[new_uv].active_render = True
    uvs[new_uv].name = "UVMap"
    first = next(n for n in mats[0].node_tree.nodes if n.type == "BSDF_PRINCIPLED")
    new = material(f"{ob.name}_baked", rough=first.inputs["Roughness"].default_value, metal=first.inputs["Metallic"].default_value)
    nt = new.node_tree
    b = next(n for n in nt.nodes if n.type == "BSDF_PRINCIPLED")
    for kind, img in images.items():
        t = nt.nodes.new("ShaderNodeTexImage")
        t.image = img
        if kind == "normal":
            nm = nt.nodes.new("ShaderNodeNormalMap")
            nt.links.new(t.outputs["Color"], nm.inputs["Color"])
            nt.links.new(nm.outputs["Normal"], b.inputs["Normal"])
        else:
            nt.links.new(t.outputs["Color"], b.inputs[{"color": "Base Color", "roughness": "Roughness", "metal": "Metallic"}[kind]])
    return paint(ob, new)


# ---------------------------------------------------------------- internals

def _objs(obs):
    return [o for x in obs for o in (x if isinstance(x, (list, tuple)) else [x])]


def _drop(anchor, height):
    return {"bottom": 0, "center": height / 2, "top": height}[anchor]


def _place(ob, at, anchor, half):
    ob.location = Vector(at) + Vector((0, 0, {"bottom": half, "center": 0, "top": -half}[anchor]))
    bpy.context.view_layer.update()
    return ob


def _aim(ob, a, b):
    ob.matrix_world = Matrix.Translation((a + b) / 2) @ (b - a).to_track_quat("Z", "Y").to_matrix().to_4x4()
    return apply(ob)


def _bm(ob, f):
    bm = bmesh.new()
    bm.from_mesh(ob.data)
    f(bm)
    bm.to_mesh(ob.data)
    bm.free()
    ob.data.update()
    return ob


def _boolean(ob, tools, op, keep):
    tools = _objs(tools)
    bpy.context.view_layer.update()
    b = bounds(ob)
    # -- These would silently do nothing useful, and that is easy to miss in a picture
    for t in tools:
        c = bounds(t)
        if any(c.min[i] > b.max[i] or c.max[i] < b.min[i] for i in range(3)):
            raise ValueError(f"{t.name} {c} doesn't touch {ob.name} {b}")
        if op == "DIFFERENCE" and all(c.min[i] > b.min[i] and c.max[i] < b.max[i] for i in range(3)) and not _crosses(ob, t):
            raise ValueError(f"{t.name} {c} is completely inside or outside the surface of {ob.name} {b}, so the cut wouldn't show. Make it stick out")
    for t in tools:
        m = ob.modifiers.new("Boolean", "BOOLEAN")
        m.object, m.operation, m.solver = t, op, "EXACT"
    bpy.context.view_layer.update()
    apply(ob, modifiers=True)
    if not ob.data.polygons:
        raise ValueError(f"{op.lower()} left {ob.name} empty: check that the shapes overlap and are closed")
    if not keep:
        for t in tools:
            bpy.data.objects.remove(t)
    return ob


def _crosses(a, b):
    trees = []
    for o in (a, b):
        bm = bmesh.new()
        bm.from_object(o, bpy.context.evaluated_depsgraph_get())
        bm.transform(o.matrix_world)
        trees.append(BVHTree.FromBMesh(bm))
        bm.free()
    return bool(trees[0].overlap(trees[1]))


class _only:
    def __init__(self, ob):
        self.ob = ob

    def __enter__(self):
        vl = bpy.context.view_layer
        self.was = (vl.objects.active, [o for o in vl.objects if o.select_get()])
        if bpy.context.mode != "OBJECT":
            bpy.ops.object.mode_set(mode="OBJECT")
        for o in self.was[1]:
            o.select_set(False)
        self.ob.select_set(True)
        vl.objects.active = self.ob

    def __exit__(self, *_):
        self.ob.select_set(False)
        for o in self.was[1]:
            o.select_set(True)
        bpy.context.view_layer.objects.active = self.was[0]


class _edit(_only):
    def __enter__(self):
        super().__enter__()
        bpy.ops.object.mode_set(mode="EDIT")

    def __exit__(self, *a):
        bpy.ops.object.mode_set(mode="OBJECT")
        super().__exit__(*a)
