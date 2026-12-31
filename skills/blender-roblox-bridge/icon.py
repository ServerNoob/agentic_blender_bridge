# A picture of objects for an icon: transparent background, framed by itself, no metadata. Run it with the run tool:
# file = this file, params = {"objects": ["Crate"], "path": "C:/folder/crate.png", "size": 256, "view": [0.75, -1, 0.6]}
# size is in pixels and view points from the object to the viewer; both can be left out. An existing file is replaced.
import os

obs = [bpy.data.objects[n] for n in P["objects"]]
obs += [c for o in obs for c in o.children_recursive if c not in obs]
view = Vector(P.get("view", (0.75, -1, 0.6))).normalized()
path = os.path.abspath(os.path.expanduser(P["path"]))

# -- A scene of its own, so nothing in the model changes
sc = bpy.data.scenes.new("Icon")
cam, world = bpy.data.objects.new("Icon", bpy.data.cameras.new("Icon")), bpy.data.worlds.new("Icon")
lights = []
try:
    for o in obs + [cam]:
        sc.collection.objects.link(o)
    sc.camera, sc.world = cam, world
    if not world.node_tree:
        world.use_nodes = True
    back = next(n for n in world.node_tree.nodes if n.type == "BACKGROUND")
    back.inputs[0].default_value = (0.5, 0.52, 0.55, 1)
    turn = view.to_track_quat("Z", "Y")
    # -- From the upper left of the viewer, and a weaker one from the right
    for way, energy in (((-0.6, 0.8, 1), 3), ((1, 0.1, 0.5), 1)):
        light = bpy.data.objects.new("Icon", bpy.data.lights.new("Icon", "SUN"))
        light.data.energy = energy
        light.rotation_euler = (turn @ Vector(way)).to_track_quat("Z", "Y").to_euler()
        sc.collection.objects.link(light)
        lights.append(light)

    r = sc.render
    r.engine = "BLENDER_EEVEE" if bpy.app.version >= (5, 0) else "BLENDER_EEVEE_NEXT"
    r.resolution_x = r.resolution_y = int(P.get("size", 256))
    r.film_transparent = True
    r.image_settings.file_format, r.image_settings.color_mode = "PNG", "RGBA"
    sc.view_settings.view_transform = "Standard"
    # -- Otherwise the PNG holds the path of the .blend
    for k in dir(r):
        if k.startswith("use_stamp"):
            setattr(r, k, False)

    # -- As close as it fits, then 4% of room on every side
    cam.data.lens = 85
    cam.rotation_euler = turn.to_euler()
    sc.view_layers[0].update()
    dg = sc.view_layers[0].depsgraph
    points = []
    for o in obs:
        if o.type in ("MESH", "CURVE", "SURFACE", "FONT", "META"):
            e = o.evaluated_get(dg)
            me = e.to_mesh()
            points += [x for v in me.vertices for x in e.matrix_world @ v.co]
            e.to_mesh_clear()
    where, _ = cam.camera_fit_coords(dg, points)
    cam.location = where
    cam.data.sensor_width *= 1.08
    middle = sum((Vector(points[i:i + 3]) for i in range(0, len(points), 3)), Vector()) / (len(points) / 3)
    cam.data.clip_start, cam.data.clip_end = 0.01, (where - middle).length * 10
    os.makedirs(os.path.dirname(path), exist_ok=True)
    r.filepath = path
    bpy.ops.render.render(write_still=True, scene=sc.name)
finally:
    bpy.data.scenes.remove(sc)
    bpy.data.worlds.remove(world)
    for o in lights + [cam]:
        data = o.data
        bpy.data.objects.remove(o)
        (bpy.data.cameras if o is cam else bpy.data.lights).remove(data)
print("Wrote", path)
