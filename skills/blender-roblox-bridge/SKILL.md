---
name: blender-roblox-bridge
description: "Builds and edits 3D models in Blender for Roblox, previews them live in Roblox Studio, checks they are Roblox-ready, and uploads or re-versions them as Roblox assets through BlenderBridge. Use when making, fixing, texturing, rigging, previewing or uploading any mesh, prop, map piece or rigged model for Roblox with the Blender and Roblox Studio MCPs."
---

# Blender to Roblox with BlenderBridge

BlenderBridge mirrors the open Blender scene into Studio (`Workspace.BlenderBridge`) and publishes it as Model assets. Two tools drive it:

- **Blender MCP**, Python tool (`execute_blender_code`): `bpy` plus the add-on's helpers, `bb`.
- **Roblox Studio MCP**, `execute_luau` with `datamodel_type = "Edit"`: the plugin's API, `call`.

Needs add-on 1.3+ and plugin 2.2+. If either is missing or older (no `bb`, `bb.check` or `verify`), offer to install both. When this skill came from the plugin marketplace, the files are two folders above this one: copy `BlenderBridge.rbxmx` into Studio's Plugins folder (macOS `~/Documents/Roblox/Plugins`, Windows `%LOCALAPPDATA%\Roblox\Plugins`) and restart Studio; with Blender closed, run `blender --command extension install-file -r user_default -e blender_bridge.zip`. Otherwise get them from https://github.com/ServerNoob/agentic_blender_bridge.

## Connect (once per session)

```python
import bpy, json
bb = bpy.app.driver_namespace["blender_bridge"]   # KeyError: add-on missing or disabled
s = bb.status()
if not s["running"]: s = bb.start()
print(s["running"], s["port"], s["lastError"], s["settings"])
```

```lua
local call = game:GetService("CoreGui").BlenderBridgeAgent.Call
return call:Invoke("connect", { timeout = 45 })
```

If several Blender windows are open, add `file = "name.blend"` or `port = 51581`. Get the `studio_id` from `list_roblox_studios`; it changes when Studio restarts.

`call:Invoke(command, args)` always returns a JSON string: `{"ok":true,...}` or `{"ok":false,"error":"..."}`. For anything not covered here, ask for one command's docs with `call:Invoke("help", { command = "upload" })`. `bb.help()` lists the Blender helpers.

## Work loop

Do as much as possible per call: build a whole asset in one script, and end that script with the check.

1. **Edit and check in Blender.** End each script with:
   ```python
   print(json.dumps(bpy.app.driver_namespace["blender_bridge"].check()))
   ```
   It lists only objects with problems (triangles, extra materials, UVs, holes, pivots, materials that can't be baked) and `unlinkedCopies`. Fix them, or note why one is deliberate (an open edge nobody sees is fine). `check("Crate")` reports one object even if it's clean.
2. **Sync, verify and frame** in one Studio call:
   ```lua
   return game:GetService("CoreGui").BlenderBridgeAgent.Call:Invoke("verify", { object = "Crate" })
   ```
   Done when `settled` is true and `notBuilt` is empty. It waits for Blender to confirm every change was sent, so no sleeps are needed. If `settled` is false, `note` says why (usually Blender is still baking): call it again. Leave out `object` to frame everything.
3. **Look** with `screen_capture`. Studio's view is what counts, since its lighting and materials differ from Blender's. Look from a second angle before calling a shape finished: pass `camera_position` and `look_at_position`, using `center` and `size` from step 2.

Compare against the request or reference, fix the largest error first, and repeat. While blocking out, Blender's own viewport image is enough; go to Studio once shape or material matters.

## Model for Roblox

- **Scale:** 1 Blender unit = 1 stud. A character is about 5.5 studs tall. Blender (x, y, z) arrives as Roblox (x, z, -y).
- **Triangles:** 20,000 per mesh is Roblox's hard limit; denser meshes get split. Spend far less: hundreds for small props, a few thousand for a hero asset. Count after modifiers.
- **One object, one material** per prop. Each material in use becomes another MeshPart. Join static pieces; keep separate only what moves.
- **Repeats must share mesh data** (`new = ob.copy()`, never `ob.data.copy()`). That guarantees one asset however many times it is placed; separate copies can end up as several.
- **Closed surfaces with outward normals.** Backfaces are invisible, so give thin things thickness.
- **Origin = pivot:** bottom center for props, grip for held items, hinge for doors.
- **Names become asset names** (trailing numbers are dropped). Name objects before uploading.
- **Shape before texture:** get the silhouette right, then bevel hard edges so they catch light.

**Materials.** Use Principled BSDF. Image textures, vertex colors, Mix, Math, Color Ramp and similar color nodes are baked automatically. Noise, Voronoi, Wave and other procedural textures, and Bump, are **not**: bake them to images first. Use one UV map inside 0-1 and tangent-space OpenGL normal maps. Flat color needs no texture. Roblox suggests 256 px for about 2 studs, 512 for 4 and 1024 for 8; raise the 1024 sync cap with `bb.configure(max_texture_size=2048)` only for a reason.

**Rigs.** A mesh with an Armature modifier arrives skinned, and its actions become animations. Apply bone scale and rotation, use at most 4 bones per vertex, and don't weight the root bone. Preview with `playAnim { object = "Dog", anim = "Walk" }`.

**Boxes.** A plain 8-corner box doesn't need a mesh asset. Run `settings { set = { greyboxParts = true } }` and such boxes preview as Parts, are skipped by uploads, and are copied into the place with `placeGreyboxes`. The setting is off by default and stays on until changed.

**Big scenes.** Sync one collection at a time: `bb.configure(scope="COLLECTION", collection="Props")`.

## Upload (only when the user asks)

Uploading creates permanent assets on a real account. If it isn't clear whether they belong to the user or a group, run `account` and ask. Run `groups` first: it shows exactly what will be published and which existing assets will be updated.

```lua
return game:GetService("CoreGui").BlenderBridgeAgent.Call:Invoke("upload", {
	only = { "Crate" }, creator = "user", description = "Wooden crate", wait = 100,
})   -- creator may also be a group id
```

- If the job is still `running`, poll with `job { wait = 100 }`. Never start a second upload to retry.
- Objects uploaded before are **updated in place** (a new version of the same asset id). `replace = false` forces a new asset. To update an asset this .blend doesn't know: `assetIds = { Crate = "123456" }`.
- **Save the .blend afterwards** (`bpy.ops.wm.save_mainfile()`), or the ids are lost and the next upload makes duplicates. If it has never been saved, ask the user where.
- Copies land anchored in `Workspace.BlenderBridgeUploaded`. Move the ones the user wants and delete the rest.
- Report each asset's name, id and version.

When finished, run `disconnect` to clear the preview. It is never saved with the place.

## Problems

| Symptom | Fix |
|---|---|
| `BlenderBridgeAgent` missing | `BlenderBridge.rbxmx` isn't in Studio's Plugins folder, or Studio wasn't restarted after adding it |
| No Blender windows found | Run `bb.start()`. Otherwise the user must allow the plugin's `localhost` access in Studio |
| `verify` names objects in `notBuilt` | Read its `log` and `bb.status()["objectErrors"]`, then run `resync` |
| Object isn't in the preview | It's hidden, outside the sync scope, or has no faces |
| Texture missing or flat | Read the material's issues in `bb.check()`; it usually needs baking |
| "CreateAssetAsync ... not available yet" | The user must enable **CreateAssetAsync Luau API** in File > Beta Features and restart Studio |
| "Nothing to upload" | Not synced yet, out of scope, or a plain box while `greyboxParts` is on |
| Needs an access token | Blender is on another computer. The user copies the token from the add-on's preferences into the plugin setting `token` |
