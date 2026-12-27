# BlenderBridge: live Blender -> Roblox Studio preview

bl_info = {
    "name": "BlenderBridge",
    "author": "BlenderBridge",
    "version": (1, 6, 0),
    "blender": (4, 2, 0),
    "location": "3D Viewport > Sidebar > Bridge",
    "description": "Live-preview your scene inside Roblox Studio with EditableMesh and EditableImage",
    "category": "Import-Export",
}

if "bpy" in locals():
    import importlib
    for _m in (protocol, ws, imaging, shading, materials, geometry, engine, prefs, runtime, link, ui, agent):  # noqa: F821
        importlib.reload(_m)

import bpy  # noqa: E402

from . import protocol, ws, imaging, shading, materials, geometry, engine, prefs, runtime, link, ui, agent  # noqa: E402,F401


def register():
    prefs.register()
    ui.register()
    runtime.register()
    link.register()
    # -- Agents reach the helpers via bpy.app.driver_namespace["blender_bridge"]
    agent.register()


def unregister():
    agent.unregister()
    link.unregister()
    runtime.unregister()
    ui.unregister()
    prefs.unregister()
