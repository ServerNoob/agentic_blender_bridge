---
name: blender-roblox-bridge
description: "Builds and edits 3D models in Blender for Roblox, previews them live in Roblox Studio, checks they are Roblox-ready, and uploads or re-versions them as Roblox assets through BlenderBridge. Also renders icons of them. Use when making, fixing, texturing, rigging, optimizing, previewing or uploading any mesh, prop, map piece or rigged model for Roblox with the Blender and Roblox Studio MCPs, or from a reference picture."
---

# Blender to Roblox with BlenderBridge

- **blender-roblox** MCP (`run`, `look`, `check`, `compare`, `tune`, `variants`, `session`...): builds in a Blender of your own, in the background. With `session = "user"` on every tool it works in the window the user has open.
- **Roblox Studio MCP**: `execute_luau` with `datamodel_type = "Edit"` calls BlenderBridge's plugin, which mirrors Blender into `Workspace.BlenderBridge` and uploads.

If a part is missing or fails, read [setup.md](setup.md). Before any upload, read [upload.md](upload.md).

## Build

1. **Plan** the parts, their sizes in studs and what each one touches. A character is about 5.5 studs tall; 1 Blender unit = 1 stud.
2. **Block out** everything in one `run` with the `bl` helpers, and pass `look`. Fix the largest error first: silhouette, then details.
3. **With a reference picture** (saved to a file, plain or transparent background), write the script with numbers from `P` and let `tune` find them. Give a front and a side view if you can. `tune` only sees outlines, so place inner details yourself.
4. **Finish** in this order: `bl.join`, `bl.trim`, `bl.smooth`, `bl.pivot`, `bl.bake`, then `check` until it's clean or you can say why something is deliberate.
5. **Save** with `session save`, then preview in Studio. If the file is meant for someone else, `export` a .glb, or tell the user first: a .blend or .fbx can hold full paths, and with them their user name.

In the user's window, change only what they asked for. If a tool says they changed or didn't save something, ask before passing `overwrite`.

## Triangles

Every triangle should change what a player sees.

- **Leave out what never shows:** the underside of what stands on the ground, the back of what hangs on a wall, faces inside other parts. `bl.trim` removes buried faces by itself; name the sides only you can know about, as in `bl.trim(ob, unseen=("bottom", "back"))`. Keep all sides of anything a player can pick up, flip or walk around.
- **Don't pass `sides`** to round shapes: `bl` picks them by size. Pass more only for something large and seen up close.
- **Texture instead of geometry** for what doesn't change the outline: planks, panel lines, small rivets, engravings.
- **Bevel** only the edges that catch light, with 1 segment.
- **Budget:** under 300 for small props, 300-1,500 for furniture and crates, up to 5,000 for a hero asset. Things placed by the hundred deserve the least. Roblox's limit is 20,000 per mesh.

When `check` says a model would look much the same with fewer, run `bl.trim`, then `look` again. If a curve got too blunt, undo and pass `tolerance=0.002`; for distant scenery try `0.015`.

## Model for Roblox

- **One object, one material** per prop: each material becomes another MeshPart. Keep separate only what moves.
- **Repeats share mesh data** (`bl.copy`, or `ob.copy()` without copying `ob.data`), so they upload as one asset.
- **Origin = pivot:** bottom center for props, grip for held items, hinge for doors.
- **Object names become asset names**, without trailing numbers.
- **Materials:** Principled BSDF. Roblox can't use procedural textures or Bump until `bl.bake` turns them into images. A flat color needs no texture. Texture size: 256 px for about 2 studs, 512 for 4, 1024 for 8.
- **Rigs:** an Armature modifier arrives skinned and its actions become animations. Apply bone scale and rotation, use at most 4 bones per vertex, don't weight the root bone, and trim before rigging.

## Icons

Run the script that comes with this skill: `run` with `file` = the full path of `icon.py`, next to this file, and `params = {"objects": ["Crate"], "path": "<full path>.png", "size": 256}`. It frames the objects on a transparent background and leaves the scene alone. `view` changes the side: `[0, -1, 0]` is the front. Then look at the picture at the size players will see it, and pick a simpler view if the shape doesn't read.

If you render with `bpy` yourself, first set every `use_stamp_...` of `scene.render` to False. Otherwise the PNG holds the full path of the .blend.

## Preview in Studio

Other agents may be working on other games on this computer, each with a Blender called `main` and a Studio of its own. So:

- Take the `studio_id` whose `name` is your game from `list_roblox_studios`. Unsaved places are all called Place1: look at what's in them, or ask.
- Connect by `instance`. The first result from each Blender ends with the exact line, and `session list` repeats it.

```lua
local call = game:GetService("CoreGui").BlenderBridgeAgent.Call
return call:Invoke("connect", { instance = "1798346832244978900-main" })
```

If `connect` refuses because a Studio or Blender belongs to someone else, you most likely have the wrong id. Don't pass `switch` or `share` unless the user wants that.

After each change in Blender, sync, verify and aim the camera in one call:

```lua
return game:GetService("CoreGui").BlenderBridgeAgent.Call:Invoke("verify", { object = "Crate" })
```

It's done when `settled` is true and `notBuilt` is empty; if not, `note` says why. No sleeps are needed. Then use `screen_capture`, from two angles before you call a shape finished (`camera_position` and `look_at_position`, from the `center` and `size` it returned). Studio's lighting and materials are what count.

Every command returns JSON with `ok`. `call:Invoke("help", { command = "playAnim" })` explains one; without a command it lists all of them. When finished, run `disconnect`: it clears the preview, which is never saved with the place.

**Boxes** don't need a mesh: after `settings { set = { greyboxParts = true } }`, plain boxes preview as Parts and `placeGreyboxes` copies them into the place. **Big scenes:** sync one collection with `bb.configure(scope="COLLECTION", collection="Props")`, where `bb = bpy.app.driver_namespace["blender_bridge"]`. Upload each piece once, finish it in the place (collision, tags) and keep it as a template. After that a changed layout needs no upload: sync, then clone the templates to the pivots and sizes of the objects in that collection's folder under `Workspace.BlenderBridge`, and compare the result with the preview.
