# Add-on preferences (server) and per-scene sync settings

import secrets

import bpy
from bpy.props import BoolProperty, EnumProperty, IntProperty, PointerProperty, StringProperty

ADDON_ID = __package__


def get():
    return bpy.context.scene.blender_bridge


def addon_prefs():
    addon = bpy.context.preferences.addons.get(ADDON_ID)
    return addon.preferences if addon else None


def _engine():
    from . import runtime
    return runtime.engine


def _on_scope(self, context):
    _engine().need_full = True


def _on_texture(self, context):
    eng = _engine()
    eng.need_full = True
    eng.broadcast_config()


def _on_live(self, context):
    _engine().need_full = True


class BridgeSceneSettings(bpy.types.PropertyGroup):
    # -- Counts an agent's steps. Blender's undo takes it back too, which is how the agent finds the right undo step
    agent_step: IntProperty(options={"HIDDEN"})
    live: BoolProperty(name="Live Sync", default=True, update=_on_live,
                       description="Stream every change to Roblox Studio as it happens")
    scope: EnumProperty(
        name="Sync", default="VISIBLE", update=_on_scope,
        items=[
            ("VISIBLE", "Visible", "Every visible object, including collection and Geometry Nodes instances"),
            ("SELECTED", "Selected", "Only selected objects"),
            ("COLLECTION", "Collection", "Only objects inside one collection"),
        ],
    )
    collection: PointerProperty(name="Collection", type=bpy.types.Collection, update=_on_scope)
    textures: BoolProperty(name="Textures", default=True, update=_on_texture,
                           description="Bake and send texture maps (off = flat average colors)")
    max_texture_size: EnumProperty(
        name="Max Size", default="1024", update=_on_texture,
        items=[("256", "256", ""), ("512", "512", ""), ("1024", "1024", ""), ("2048", "2048", "")],
        description="Largest texture edge sent to Roblox (EditableImage limit is 2048)",
    )
    texture_encoding: EnumProperty(
        name="Transfer", default="RAW", update=_on_texture,
        items=[
            ("RAW", "Raw (fastest)", "Raw RGBA compressed with Zstd; decoded natively in Studio"),
            ("PNG", "PNG", "Blender encodes PNG, decoded in Studio with png-luau"),
            ("ORIGINAL", "Original files", "Send untouched PNG files when possible; other formats go as PNG"),
        ],
    )
    rigs: BoolProperty(name="Rigs & Animations", default=True, update=_on_texture,
                       description="Send armature-deformed meshes as skinned meshes with bones, live posing and actions as animations (off: send the posed mesh)")
    live_paint: BoolProperty(name="Live Texture Paint", default=True,
                             description="Resend painted images while in Texture Paint mode")
    watch_files: BoolProperty(name="Watch Texture Files", default=True,
                              description="Reload textures automatically when their files change on disk")


def _on_host(self, context):
    from . import runtime
    # -- Never listen on the network without a token
    if self.host != "127.0.0.1" and not self.token:
        self.token = secrets.token_urlsafe(24)
    if runtime.running():
        runtime.start_server()


def _on_agents(self, context):
    from . import link
    link.start()


class BB_OT_token(bpy.types.Operator):
    bl_idname = "blender_bridge.token"
    bl_label = "Access Token"
    bl_description = "Copy the network access token, or replace it with a new one"

    action: EnumProperty(items=[("COPY", "Copy", ""), ("NEW", "New Token", "")])

    def execute(self, context):
        from . import runtime
        ap = addon_prefs()
        if self.action == "NEW":
            ap.token = secrets.token_urlsafe(24)
            if runtime.running():
                runtime.start_server()
        context.window_manager.clipboard = ap.token
        self.report({"INFO"}, "Access token copied")
        return {"FINISHED"}


class BridgePreferences(bpy.types.AddonPreferences):
    bl_idname = ADDON_ID

    port: IntProperty(name="First Port", default=51580, min=1024, max=65528,
                      description="Each Blender uses the first free port of the 8 from here, or of 8 from 28580 or 38580, so Studio can list and switch between them")
    host: EnumProperty(
        name="Listen On", default="127.0.0.1", update=_on_host,
        items=[("127.0.0.1", "This computer only", ""), ("0.0.0.0", "Local network", "Other computers can connect with the access token. Traffic isn't encrypted, so only use this on a network you trust")],
    )
    token: StringProperty(name="Access Token", subtype="PASSWORD", options={"HIDDEN"},
                          description="Studio on another computer must send this token (plugin setting 'token')")
    auto_start: BoolProperty(name="Start Server Automatically", default=True)
    agents: BoolProperty(name="Let Agents Work in This Window", default=True, update=_on_agents,
                         description="Lets BlenderBridge's MCP server run Python here when you ask your agent to use your open Blender. Only programs of your own user on this computer can connect")

    def draw(self, context):
        col = self.layout.column()
        col.prop(self, "port")
        col.prop(self, "host")
        if self.host != "127.0.0.1":
            row = col.row(align=True)
            row.label(text="Other computers need the access token; traffic isn't encrypted", icon="LOCKED")
            row.operator(BB_OT_token.bl_idname, text="Copy Token", icon="COPYDOWN").action = "COPY"
            row.operator(BB_OT_token.bl_idname, text="", icon="FILE_REFRESH").action = "NEW"
        col.prop(self, "auto_start")
        col.prop(self, "agents")


classes = (BridgeSceneSettings, BB_OT_token, BridgePreferences)


def register():
    for c in classes:
        bpy.utils.register_class(c)
    bpy.types.Scene.blender_bridge = PointerProperty(type=BridgeSceneSettings)


def unregister():
    del bpy.types.Scene.blender_bridge
    for c in reversed(classes):
        bpy.utils.unregister_class(c)
