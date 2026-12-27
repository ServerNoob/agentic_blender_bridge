# 3D View sidebar panel and operators

import bpy

from . import link, prefs, runtime


class BB_OT_server(bpy.types.Operator):
    bl_idname = "blender_bridge.server"
    bl_label = "Start/Stop Server"
    bl_description = "Start or stop the BlenderBridge WebSocket server"

    action: bpy.props.EnumProperty(items=[("START", "Start", ""), ("STOP", "Stop", "")])

    def execute(self, context):
        if self.action == "START":
            runtime.user_stopped = False
            runtime.start_server()
            if runtime.server is None:
                self.report({"ERROR"}, runtime.last_error or "Could not start server")
                return {"CANCELLED"}
        else:
            runtime.user_stopped = True
            runtime.stop_server()
        return {"FINISHED"}


class BB_OT_resync(bpy.types.Operator):
    bl_idname = "blender_bridge.resync"
    bl_label = "Resync Everything"
    bl_description = "Re-evaluate every object and material and resend anything Studio is missing"

    def execute(self, context):
        runtime.engine.invalidate_all()
        for s in runtime.engine.sessions.values():
            s.sent = {}
            s.initial = True
        return {"FINISHED"}


class BB_OT_push(bpy.types.Operator):
    bl_idname = "blender_bridge.push"
    bl_label = "Push Now"
    bl_description = "Send the current scene once (useful while Live Sync is off)"

    def execute(self, context):
        runtime.engine.need_full = True
        runtime.engine.tick()
        return {"FINISHED"}


class VIEW3D_PT_blender_bridge(bpy.types.Panel):
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Bridge"
    bl_label = "BlenderBridge"

    def draw(self, context):
        layout = self.layout
        st = context.scene.blender_bridge
        eng = runtime.engine
        ap = prefs.addon_prefs()

        box = layout.box()
        if runtime.running():
            ready = [s for s in eng.sessions.values() if s.ready]
            row = box.row()
            row.label(text=f"Listening on port {runtime.server.port}", icon="CHECKMARK")
            row.operator(BB_OT_server.bl_idname, text="", icon="PAUSE").action = "STOP"
            if ready:
                for s in ready:
                    box.label(text=f"Connected: {s.label}", icon="LINKED")
            else:
                box.label(text="Waiting for Roblox Studio...", icon="TIME")
        else:
            row = box.row()
            row.label(text="Server stopped", icon="UNLINKED")
            row.operator(BB_OT_server.bl_idname, text="Start", icon="PLAY").action = "START"
        if link.connected():
            box.label(text="Agent connected to this window", icon="CONSOLE")
        if runtime.last_error:
            box.label(text=runtime.last_error, icon="ERROR")

        col = layout.column(align=True)
        col.prop(st, "live", toggle=True, icon="REC" if st.live else "PAUSE")
        if not st.live:
            col.operator(BB_OT_push.bl_idname, icon="EXPORT")
        layout.prop(st, "scope", expand=True)
        if st.scope == "COLLECTION":
            layout.prop(st, "collection", text="")

        tb = layout.box()
        tb.label(text="Textures", icon="TEXTURE")
        tb.prop(st, "textures")
        sub = tb.column()
        sub.enabled = st.textures
        sub.prop(st, "max_texture_size")
        sub.prop(st, "texture_encoding")
        sub.prop(st, "live_paint")
        sub.prop(st, "watch_files")

        # -- Rigs: armature-deformed meshes go over as skinned meshes with live posing and animations
        rb = layout.box()
        rb.prop(st, "rigs", icon="ARMATURE_DATA")
        if st.rigs and eng.stats.get("rigs"):
            rb.label(text=f"{eng.stats.get('rigs', 0)} rigged object(s) · {eng.stats.get('anims', 0)} animation(s)")

        s = eng.stats
        if s:
            sb = layout.box()
            sb.label(text="Scene", icon="INFO")
            grid = sb.grid_flow(columns=2, even_columns=True, align=True)
            grid.label(text=f"Objects: {s.get('objects', 0)}")
            grid.label(text=f"Unique: {s.get('assets', 0)}")
            grid.label(text=f"Meshes: {s.get('meshes', 0)}")
            grid.label(text=f"Textures: {s.get('textures', 0)}")
            grid.label(text=f"Tris: {s.get('tris', 0):,}")
            grid.label(text=f"Pass: {s.get('ms', 0)} ms")
        layout.operator(BB_OT_resync.bl_idname, icon="FILE_REFRESH")

        # -- Roblox asset id saved on the active object by Studio's Upload All
        ob = context.active_object
        if ob is not None and "assetID" in ob:
            ab = layout.box()
            ab.label(text=f"Roblox asset: {ob['assetID']}", icon="CHECKMARK")
            ab.prop(ob, '["assetID"]', text="Asset ID")

        if eng.warnings:
            wb = layout.box()
            wb.label(text="Material notes", icon="ERROR")
            for name, items in list(eng.warnings.items())[:8]:
                wb.label(text=name, icon="MATERIAL")
                for w in items[:4]:
                    wb.label(text="   " + w)


classes = (BB_OT_server, BB_OT_resync, BB_OT_push, VIEW3D_PT_blender_bridge)


def register():
    for c in classes:
        bpy.utils.register_class(c)


def unregister():
    for c in reversed(classes):
        bpy.utils.unregister_class(c)
