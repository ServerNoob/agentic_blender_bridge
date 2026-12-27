# Active camera: live transform + FOV, and the camera's motion over the scene frame range

import hashlib
import math

import bpy
import numpy as np

from . import rigging

C = np.array([[1, 0, 0], [0, 0, 1], [0, -1, 0]], np.float64)


def vertical_fov(ob, scene):
    # -- Blender lens/sensor -> vertical FOV in degrees (None for orthographic/panoramic)
    cam = ob.data
    if cam is None or cam.type != "PERSP":
        return None
    r = scene.render
    aspect = (r.resolution_x * r.pixel_aspect_x) / max(r.resolution_y * r.pixel_aspect_y, 1e-6)
    lens = max(cam.lens, 1e-4)
    fit = cam.sensor_fit
    if fit == "AUTO":
        fit = "HORIZONTAL" if aspect >= 1.0 else "VERTICAL"
        sensor = cam.sensor_width
    else:
        sensor = cam.sensor_width if fit == "HORIZONTAL" else cam.sensor_height
    half = math.atan(sensor / 2.0 / lens)
    if fit == "HORIZONTAL":
        half = math.atan(math.tan(half) / aspect)
    return round(math.degrees(half * 2.0), 4)


def frame_of(matrix):
    # -- Camera world matrix -> Roblox position + row-major rotation (camera axes need no conversion)
    m = np.array(matrix, np.float64)
    lin = m[:3, :3]
    scl = np.linalg.norm(lin, axis=0)
    if np.any(scl < 1e-9):
        return None
    rot = C @ (lin / scl)
    u, _, vt = np.linalg.svd(rot)
    rot = u @ vt
    pos = C @ m[:3, 3]
    return [round(float(x), 6) for x in pos], [round(float(x), 6) for x in rot.reshape(-1)]


def chain(ob):
    out = []
    seen = set()
    stack = [ob]
    while stack:
        o = stack.pop()
        if o is None or o.name in seen:
            continue
        seen.add(o.name)
        out.append(o)
        stack.append(o.parent)
        for c in o.constraints:
            stack.append(getattr(c, "target", None))
    return out


def _anim_of(idb):
    return getattr(idb, "animation_data", None)


def is_animated(ob):
    for o in chain(ob) + [ob.data]:
        ad = _anim_of(o)
        if ad is not None and (ad.action is not None or len(ad.drivers) > 0 or len(ad.nla_tracks) > 0):
            return True
        if isinstance(o, bpy.types.Object) and any(c.enabled for c in o.constraints):
            return True
    return False


def anim_signature(ob, scene):
    # -- Everything the sampled motion depends on, so it is only resampled when something changed
    h = hashlib.blake2b(digest_size=10)
    h.update(repr((ob.name, scene.frame_start, scene.frame_end, scene.render.fps, scene.render.fps_base,
                   scene.render.resolution_x, scene.render.resolution_y)).encode())
    for o in chain(ob) + [ob.data]:
        h.update(o.name.encode())
        ad = _anim_of(o)
        keyed = ad is not None and (ad.action is not None or len(ad.nla_tracks) > 0)
        if isinstance(o, bpy.types.Object):
            # -- Keyed transforms change every frame, so only static ones are part of the signature
            if not keyed:
                h.update(np.array(o.matrix_basis, np.float32).tobytes())
            h.update(repr((o.parent.name if o.parent else "", o.parent_type, o.parent_bone,
                           [(c.type, c.enabled, getattr(getattr(c, "target", None), "name", "")) for c in o.constraints])).encode())
            if o.type == "ARMATURE":
                h.update(rigging.rest_signature(o).encode())
        elif isinstance(o, bpy.types.Camera):
            h.update(repr((None if keyed else o.lens, o.sensor_width, o.sensor_height, o.sensor_fit, o.type)).encode())
        if ad is not None:
            if ad.action is not None:
                h.update(rigging.action_signature(ad.action).encode())
            for tr in ad.nla_tracks:
                for st in tr.strips:
                    if st.action is not None:
                        h.update(rigging.action_signature(st.action).encode())
            h.update(str(len(ad.drivers)).encode())
    return h.hexdigest()


def _main_view():
    # -- The biggest 3D viewport in any window: (area, WINDOW region, RegionView3D)
    wm = getattr(bpy.context, "window_manager", None)
    best, size = None, -1
    for win in (wm.windows if wm else ()):
        screen = win.screen
        if screen is None:
            continue
        for area in screen.areas:
            if area.type != "VIEW_3D":
                continue
            region = next((r for r in area.regions if r.type == "WINDOW"), None)
            rv3d = getattr(area.spaces.active, "region_3d", None)
            if region is None or rv3d is None:
                continue
            if region.width * region.height > size:
                best, size = (area, region, rv3d), region.width * region.height
    return best


def viewport_state(scene):
    # -- What the 3D viewport sees: view matrix + lens (viewport lens uses a 72mm sensor, fit to the longer side)
    found = _main_view()
    if found is None:
        return None
    area, region, rv3d = found
    f = frame_of(rv3d.view_matrix.inverted())
    if f is None:
        return None
    fov = None
    if rv3d.view_perspective == "CAMERA" and scene.camera is not None:
        fov = vertical_fov(scene.camera, scene)
    elif rv3d.is_perspective:
        aspect = region.width / max(region.height, 1)
        half = math.atan(36.0 / max(area.spaces.active.lens, 1e-4))
        if aspect >= 1.0:
            half = math.atan(math.tan(half) / aspect)
        fov = round(math.degrees(half * 2.0), 4)
    return {"p": f[0], "r": f[1], "fov": fov}


def live_state(scene):
    ob = scene.camera
    if ob is None:
        return None
    f = frame_of(ob.matrix_world)
    if f is None:
        return None
    return {
        "name": ob.name,
        "p": f[0],
        "r": f[1],
        "fov": vertical_fov(ob, scene),
        "anim": is_animated(ob),
    }


def sample(scene, suspend):
    # -- Plays the scene frame range once and records the active camera each frame
    ob = scene.camera
    if ob is None:
        return None
    fps = scene.render.fps / (scene.render.fps_base or 1.0)
    start, end = scene.frame_start, max(scene.frame_end, scene.frame_start)
    prev_frame, prev_sub = scene.frame_current, scene.frame_subframe
    frames = []
    fovs = []
    suspend(True)
    try:
        for f in range(start, end + 1):
            scene.frame_set(f)
            fr = frame_of(ob.matrix_world)
            if fr is None:
                fr = ([0.0, 0.0, 0.0], [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0])
            frames.extend(fr[0] + fr[1])
            fovs.append(vertical_fov(ob, scene))
    finally:
        scene.frame_set(prev_frame, subframe=prev_sub)
        suspend(False)
    fixed = all(v == fovs[0] for v in fovs)
    return {
        "t": "camanim",
        "name": ob.name,
        "fps": round(float(fps), 4),
        "n": len(fovs),
        "f": frames,
        "fov": fovs[0] if fixed else fovs,
    }
