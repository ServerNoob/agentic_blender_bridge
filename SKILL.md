[SKILL.md](https://github.com/user-attachments/files/33328749/SKILL.md)
---
name: "blender-roblox-bridge"
description: "Use when making or editing 3D assets in Blender for Roblox: live-preview in Studio, sync checks, and uploading or re-versioning models via BlenderBridge with the Blender and Roblox Studio MCPs."
---

# Blender → Roblox Studio with BlenderBridge

BlenderBridge streams the open Blender scene into Studio as a live preview (EditableMesh/EditableImage) and publishes it as Roblox Model assets. The agent-ready build (Studio plugin **2.0-agent**, Blender add-on **1.1.0**) exposes a scripted API on both sides, so the whole loop runs through two MCPs:

- **Blender MCP** `execute_blender_code` → build or edit the scene with `bpy`, plus the add-on helpers.
- **Roblox Studio MCP** `execute_luau` (Edit DataModel) → drive the plugin through `CoreGui.BlenderBridgeAgent`.

Install locations: the plugin file is `BlenderBridge.rbxmx` in Studio's local Plugins folder: `%LOCALAPPDATA%\Roblox\Plugins` on Windows, `~/Documents/Roblox/Plugins` on macOS (Studio's Plugins tab › Plugins Folder opens it on either). Studio only loads local plugins at startup, so a restart is needed after replacing it. The add-on zip installs through Blender › Preferences › Get Extensions › Install from Disk.

## 1. Preflight (once per session)

Blender side:
```python
import bpy
bb = bpy.app.driver_namespace.get("blender_bridge")   # None → add-on missing/disabled or a pre-1.1 build
result = bb.status() if bb else {"error": "BlenderBridge helpers not loaded"}
```
Check `running` is true (otherwise `bb.start()`) and `lastError` is empty. `bb.help()` lists every helper. If `bb` is None but the add-on is enabled, the older add-on is installed: everything on the Studio side still works, and asset ids can be read/written directly as the `assetID` custom property on objects.

Studio side (call `list_roblox_studios` first for the `studio_id`; it changes every time Studio restarts):
```lua
local api = game:GetService("CoreGui"):FindFirstChild("BlenderBridgeAgent")
if not api then return "BlenderBridge plugin not loaded (Studio must be restarted after installing a local plugin)" end
return api.Call:Invoke("connect", { timeout = 45 })   -- picks the only/last Blender window and waits for the sync
```
With several Blender windows open, pass `{ file = "name.blend" }` or `{ port = 51581 }` (see `instances`).

## 2. Calling the Studio API

`api.Call:Invoke(command, args)` returns a **JSON string**: `{"ok":true,...}` or `{"ok":false,"error":"..."}`. Return it straight from `execute_luau` to read it, or `HttpService:JSONDecode` it to branch in Luau. `args` can be a Lua table or a JSON string. `Call:Invoke("help")` documents every command. The folder's attributes (`State`, `File`, `Settled`, `Objects`, `Pending`, `Uploading`, `Job`, `JobProgress`) allow cheap polling, and `api.Event` fires `("state"|"log", payload)`.

| Command | Use |
|---|---|
| `status` | connection, Blender file, sync state, stats, settings, log tail |
| `connect` / `disconnect` / `instances` | pick and connect a Blender window |
| `waitSynced {timeout, quiet}` | **call after every Blender edit** before reading or uploading; `settled=false` means it timed out |
| `objects {filter}` | preview objects: name, built, pending, tris, `assetId`, rig/animations, Studio instance path |
| `groups` | what `upload` would publish, with the existing `assetId` per group |
| `account` | signed-in user and their groups (possible creators) |
| `upload {...}` → `job {id, wait}` | publish; see §4 |
| `focus {object? \| target="uploaded", distance?}` | aim the Studio camera before `screen_capture` |
| `playAnim` / `stopAnims` / `camera` | preview rigs and the Blender camera |
| `settings {set={...}}`, `resync`, `clear`, `log`, `history`, `placeGreyboxes`, `cancel`, `jobs` | misc |

Waiting commands cap at 120 s. Keep each `execute_luau` call short, and poll long work instead of blocking.

## 3. The edit loop

1. Edit in Blender via `execute_blender_code` (objects, materials, modifiers, armatures/actions).
2. Studio: `waitSynced`. It always watches for at least `quiet` seconds itself, so a change made just before the call isn't missed. Typical small edits settle in about 2 s.
3. Studio: `objects` → confirm `built=true`, `pending=false` and plausible `tris`. Blender: `bb.status()["objectErrors"]` and `materialWarnings` explain anything missing.
4. Verify visually: Studio `focus {object="Name"}` then `screen_capture`; Blender `get_screenshot_of_window_as_image` for comparison.

Conversions to keep in mind:
- 1 Blender unit = 1 stud × the Studio setting `scale` (default 1). Roblox position = Blender (x, z, −y).
- Objects sharing a mesh (linked duplicates, collection or Geometry Nodes instances) become ONE uploaded model placed several times. Asset names come from Blender object names (trailing numbers stripped), so name objects deliberately before uploading.
- Only what the sync scope covers reaches Studio: `bb.configure(scope="VISIBLE"|"SELECTED"|"COLLECTION", collection="Name")`. `bb.configure(live=False)` + `bb.push()` gives manual control.
- Materials: Principled BSDF inputs bake to SurfaceAppearance maps (Color/Normal/Metalness/Roughness/Emissive). `textures=False` sends flat average colours. Max texture size is 2048 (`max_texture_size`).
- Plain box meshes are flagged greybox; with the Studio setting `greyboxParts=true` they show and place as Parts (no upload).
- Rigged meshes (Armature modifier) arrive skinned with bones; Blender actions become animations (`playAnim` to preview, uploaded alongside the model).

## 4. Uploading and re-versioning

Uploading creates assets on the user's (or a group's) Roblox account, so **only upload when the user asked for it**, and confirm the creator when it's ambiguous (`account` lists the groups).

```lua
local r = api.Call:Invoke("upload", { only = { "Crate" }, creator = "user", description = "...", wait = 100 })
-- creator can also be a group id, "group" (the saved group) or { type = "Group", id = 123 }
```
- It runs as a background job on the plugin's own thread. Asset requests are spaced about 2 s apart and retried when throttled, so many meshes and textures take a while. If `wait` returns `state = "running"`, poll `job { wait = 60 }`.
- Finished job items give `assetId`, `version`, `replaced`, mesh/image/animation ids and `placed`. The copies go in `Workspace.BlenderBridgeUploaded`, with `AssetId`/`BlenderId` attributes, offset by the setting `uploadOffset` (default 20 studs up).
- **Re-versioning:** after an upload, Blender objects get an `assetID` custom property, plus reusable mesh/texture ids on objects and materials. The next `upload` with `replace = true` (the default) publishes a **new version of that same asset** via `CreateAssetVersionAsync` instead of a new asset. Unchanged meshes and textures are reused rather than uploaded again; only changed content is.
  - To version an asset that wasn't uploaded from this .blend: `upload { assetIds = { Crate = "123456" } }`, or in Blender `bb.set_asset_id("Crate", "123456")`.
  - `replace = false` forces a brand-new asset.
- Save the .blend after uploading (`bpy.ops.wm.save_mainfile()` once it has a path) so the ids persist. An unsaved file loses them on close.
- `history { source = true }` returns a Lua table of every id from past uploads; `bb.asset_ids()` lists what the .blend remembers.
- Uploaded copies placed in the user's place persist when it is saved. Remove test copies you made.

## 5. Troubleshooting

| Symptom | Fix |
|---|---|
| `BlenderBridgeAgent` missing | Plugin not installed, or Studio not restarted since installing it |
| connect: "No Blender windows found" | The Blender add-on server is stopped (`bb.start()`), or Studio's localhost HTTP permission for the plugin was denied |
| upload: "CreateAssetAsync and CreateAssetVersionAsync are not available yet" | The user must enable Studio's asset-creation APIs and restart Studio. Ask them; you can't toggle it |
| objects stay `pending` | Check Blender `bb.status()["objectErrors"]`, run `resync`, and read `log` |
| upload: "Nothing to upload" | Sync not settled, the scope excludes the object, or it's a greybox |
| several Blender windows | Run `instances`, then `connect { file = ... }` |

The live preview folder `Workspace.BlenderBridge` is non-archivable (never saved with the place) and is cleared when the connection drops. Call `disconnect` when finished so the preview doesn't sit in the user's place.
