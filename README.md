# BlenderBridge (agent-ready)

Live-preview your Blender scene inside Roblox Studio, then publish it as Roblox Model assets, by hand or fully automated by an AI agent.

This is an agent-focused build of BlenderBridge. On top of the original live preview and upload, it adds:

- A **Blender MCP server** that gives an agent its own Blenders in the background, with checks for floating parts and a search that matches a model to a reference picture. See [mcp](mcp/README.md).
- A **scriptable API in the Studio plugin** (`CoreGui.BlenderBridgeAgent`) that other plugins and AI agents can call. Agents can connect to Blender, wait for a sync to finish, inspect objects, upload and poll upload jobs.
- **Helper functions in the Blender add-on** that agents can reach from Blender's Python.
- An optional **agent skill** describing the full Blender → Studio workflow for Claude (or any agent with a Blender MCP and the Roblox Studio MCP).

---

## Quick install for Claude

**Claude Code (terminal, or the Code tab of the Claude app):**

```
/plugin marketplace add ServerNoob/agentic_blender_bridge
/plugin install blender-roblox-bridge@blender-roblox-bridge
```

To get new versions automatically, open `/plugin` > Marketplaces > blender-roblox-bridge and turn on auto-update.

**Claude app or claude.ai:** Customize > Plugins > Add > Add marketplace, enter `ServerNoob/agentic_blender_bridge`, and add the blender-roblox-bridge plugin.

This installs the Blender MCP server (Mac and Windows) and the agent skill. It downloads the Studio plugin and Blender add-on too, but doesn't put those two into Studio and Blender. Ask Claude to "install BlenderBridge", or follow [Setup](#setup). Either way, turn on the Studio beta in step 1 yourself if you want to upload.

---

## What's in this repo

| File | What it is |
|---|---|
| `BlenderBridge.rbxmx` | Roblox Studio plugin (v2.4-agent) |
| `blender_bridge.zip`, `addon/` | Blender add-on / extension (v1.6.0), and its source. Build it with `blender --command extension build --source-dir addon --output-filepath blender_bridge.zip` |
| `programs/`, `mcp/` | The Blender MCP server (v1.3.0): programs for Mac and Windows, and their source |
| `skills/blender-roblox-bridge/` | Optional: instructions an AI agent loads to use the bridge |
| `.claude-plugin/` | Makes this repo a Claude plugin marketplace |
| `check_versions.py` | Checks the version numbers before a release, see [Releasing](#releasing) |
| `THIRD_PARTY_NOTICES.md` | License of the PNG library bundled in the plugin |

## Requirements

- **Roblox Studio**, signed in. Uploads need the **CreateAssetAsync Luau API** beta feature (step 1).
- **Blender 4.2 or newer**, which supports extensions.
- Both programs on the same computer. Studio connects to Blender over `localhost`; the add-on can listen on the local network if you change its setting (see [Security](#security)).

---

## Setup

### 1. Enable the CreateAssetAsync Luau API beta in Roblox Studio

The upload feature uses `AssetService:CreateAssetAsync` and `AssetService:CreateAssetVersionAsync`. These are still a Studio beta, and they stay off until you turn them on yourself, even if you're auto-enrolled in betas.

1. Open Roblox Studio.
2. Go to **File › Beta Features**.
3. Tick **CreateAssetAsync Luau API**.
4. Click **Save**, then **restart Studio**.

If you skip this, the live preview still works, but uploads fail with:
`CreateAssetAsync and CreateAssetVersionAsync are not available yet`.

> Roblox only allows these APIs from **local plugins**, which is why BlenderBridge is installed as a file (step 2) and not from the Creator Store. Roblox also limits them to about **30 requests per minute**; the plugin spaces and retries its requests automatically.

### 2. Install the Studio plugin

1. Download `BlenderBridge.rbxmx`.
2. Open your local plugins folder. The easiest way is Studio's **Plugins** tab › **Plugins Folder**. You can also go there directly:
   - **Windows:** `%LOCALAPPDATA%\Roblox\Plugins`
   - **macOS:** `~/Documents/Roblox/Plugins`
3. Copy `BlenderBridge.rbxmx` into that folder. If an older `BlenderBridge.rbxmx` is there, replace it.
4. **Restart Studio.** Local plugins only load when Studio starts.
5. A **BlenderBridge** button appears in the Plugins toolbar. It opens a small status panel showing the connection state, a Connect/Disconnect button and the recent log.
6. The first time the plugin talks to Blender, Studio asks whether **BlenderBridge may connect to `localhost`**. Click **Allow**.

### 3. Install the Blender add-on

1. Download `blender_bridge.zip` (don't unzip it).
2. In Blender, open **Edit › Preferences › Get Extensions**.
3. Open the **⌄** menu at the top right and choose **Install from Disk…**, then select `blender_bridge.zip`.
4. Make sure **BlenderBridge** is enabled under **Add-ons**.
5. Optional, in the add-on's preferences:
   - **First Port** (default `51580`). Each Blender takes the first free port of the 8 from here, or of 8 from `28580` or `38580`. Those are there because Windows sometimes reserves a whole block of ports for WSL or Hyper-V.
   - **Listen On:** *This computer only* (default) or *Local network* (needs an access token, see [Security](#security)).
   - **Start Server Automatically** (default on).

The add-on's panel is in the 3D Viewport sidebar: press **N** and open the **Bridge** tab. From there you can start/stop the server, toggle **Live Sync**, choose what syncs (*Visible*, *Selected* or one *Collection*), and set texture options.

### 4. Connect

With Blender open (server running) and Studio open on any place:

- **By hand:** open the BlenderBridge panel in Studio and click **Connect**. Your Blender scene appears in `Workspace.BlenderBridge` and updates live as you edit.
- **From an agent:** see [Using it with AI agents](#using-it-with-ai-agents).

The live preview folder is **never saved** with your place (it's non-archivable), and it's cleared when you disconnect.

---

## Uploading and updating assets

An upload turns each unique Blender mesh into a Roblox **Model** asset. It uploads the mesh, its textures as a `SurfaceAppearance`, and, for rigged meshes, the bones and animations. Copies are placed in `Workspace.BlenderBridgeUploaded`.

- Objects that share a mesh (linked duplicates, collection instances, Geometry Nodes instances) become **one** asset placed several times.
- Asset names come from Blender object names (trailing numbers are dropped), so name objects before uploading.
- After an upload, the add-on writes the Roblox ids back into the .blend:
  - the model id as an `assetID` custom property on each object
  - mesh and texture ids on the objects and materials, so unchanged content is reused instead of re-uploaded.
- **Updating instead of duplicating:** when an object already has an `assetID` and *replace* is on (the default), the next upload publishes a **new version of the same asset** with `CreateAssetVersionAsync`. Anything that uses that asset id picks up the new version. Only changed meshes/textures are uploaded again.
- **Save your .blend after uploading**, or it forgets the ids and the next upload creates new assets.

Uploads can go to your own account or to a group you belong to.

---

## Using it with AI agents

The bridge is designed to be driven end to end by an agent with two MCP servers:

- a **Blender MCP** to build and edit the scene: the one [included here](mcp/README.md), which works in the background or in the Blender window you have open
- the **Roblox Studio MCP** (`execute_luau`) to drive the plugin

### Studio API

The plugin creates `game.CoreGui.BlenderBridgeAgent`, which contains a `BindableFunction` named `Call`. Every call returns a **JSON string**:

```lua
local api = game:GetService("CoreGui"):WaitForChild("BlenderBridgeAgent")
print(api.Call:Invoke("help"))                       -- every command and its arguments
print(api.Call:Invoke("help", { command = "upload" })) -- just one
print(api.Call:Invoke("connect", { timeout = 45 }))  -- connect and wait for the first sync
```

| Command | What it does |
|---|---|
| `status` | Connection, Blender file, sync state, stats, settings, recent log |
| `instances` / `connect` / `disconnect` | List Blender windows and connect to one (`{ instance = "..." }`, or `session`, `file` or `port` when only one matches) |
| `waitSynced { timeout }` | Wait until Blender confirms every change was sent and Studio has built it (`verify` does this too) |
| `verify { object }` | One call after each edit: waits for the sync, lists only what failed to arrive, and frames the object for a screenshot |
| `objects { filter }` | Objects in the preview: built/pending, triangle count, saved `assetId`, rig and animations, Studio instance path |
| `groups` | What an upload would publish, how many assets that makes (`creates`), and which existing asset each one would update |
| `account` | The signed-in user and their groups |
| `upload { ... }` | Start an upload job (see below) |
| `job { id, wait }` / `jobs` / `cancel` | Check, wait for or cancel upload jobs |
| `focus { object \| target = "uploaded" }` | Point the Studio camera at the preview or the uploaded copies (handy before a screenshot) |
| `playAnim` / `stopAnims` / `camera` | Preview rig animations and the Blender camera |
| `settings`, `resync`, `clear`, `log`, `history`, `placeGreyboxes` | Everything else |

Uploading:

```lua
api.Call:Invoke("upload", {
	only = { "Crate" },        -- object or group names (default: everything in the preview)
	creator = "user",          -- or a group id, or { type = "Group", id = 123 }
	replace = true,            -- update existing assets with CreateAssetVersionAsync
	assetIds = { Crate = "123456" }, -- optional: update this existing asset instead
	description = "Wooden crate",
	wait = 100,                -- optional: block up to 100 s (otherwise poll "job")
})
```

Each finished job reports the model `assetId`, its `version`, whether it `replaced` an existing asset, the mesh/image/animation ids, and the paths of the placed copies.

The `BlenderBridgeAgent` folder also mirrors live state in attributes (`State`, `File`, `Settled`, `Objects`, `Pending`, `Uploading`, `Job`, `JobProgress`), and its `Event` fires on state changes and new log lines.

### Several agents at once

You can have several Claude chats open, each working on its own game in its own Studio window:

- Every chat runs its own Blenders. They all call theirs `main`, so `connect` takes an `instance`, which is unique. The MCP server tells the agent which one is its own.
- `connect` refuses to guess. It also refuses a Blender that another Studio window previews (unless `share = true`), and to take a Studio window away from another agent (unless `switch = true`).
- When a Blender closes, Studio only reconnects to that same one, never to another that got its port.
- Plugin settings and upload history are saved for each place. Only `host`, `port` and `token` are shared.
- Chats share the computer: `tune` and `variants` use the Blenders that other chats leave free.
- If two chats have the same .blend open, the second one to save is told that the file has changed.

To choose by hand, click **Connect** in the Studio panel: it lists each Blender with its project folder.

### Blender helpers

```python
import bpy
bb = bpy.app.driver_namespace["blender_bridge"]
bb.status()                                    # server, Studio sessions, settings, stats, warnings, errors
bb.configure(scope="COLLECTION", collection="Props", max_texture_size=2048)
bb.push()                                      # sync now (useful with Live Sync off)
bb.check()                                     # Roblox readiness: triangles, materials, UVs, holes, pivots, unlinked copies
bb.asset_ids()                                 # Roblox ids saved in this .blend
bb.set_asset_id("Crate", "123456")             # make the next upload version this existing asset
```

`bb.help()` lists every helper. Blender's `/info` endpoint (`http://localhost:51580/info`) also reports whether the scene has unsent changes and whether Studio is connected.

### Agent skill

`skills/blender-roblox-bridge` teaches an agent the full loop: build and `check`, `verify` and screenshot, then upload or re-version, plus how to model for Roblox without wasting triangles. Setup and upload steps are in files of their own, read only when needed. In Claude, use the [quick install](#quick-install-for-claude). For other agents, copy the `blender-roblox-bridge` folder into the agent's skills folder.

---

## Security

- By default the add-on only listens on this computer.
- Connections from web pages are refused, so a site open in your browser can't read your scene.
- **Local network** mode requires an access token from every other computer. Copy it from the add-on's preferences, then set it in Studio's command bar: `game.CoreGui.BlenderBridgeAgent.Call:Invoke("settings", { set = { host = "192.168.1.20", token = "..." } })`. Traffic isn't encrypted, so only use this on a network you trust.
- Other programs running on this computer can connect without a token.
- The Blender MCP server runs the agent's Python with the same access to your computer as Blender itself. It opens no network port of its own.
- So that agents can work in your open Blender, the add-on also opens a second port that only this computer can reach. It needs a random key, kept in a file only your user can read. Clear **Let Agents Work in This Window** in the add-on's preferences to turn it off.

---

## Troubleshooting

| Problem | Fix |
|---|---|
| Uploads fail with "not available yet" | Enable **CreateAssetAsync Luau API** in **File › Beta Features** and restart Studio |
| No BlenderBridge button / `BlenderBridgeAgent` missing | The plugin must be in your local Plugins folder, and Studio must be restarted after adding it |
| "No Blender windows found" | Start the server in Blender's **Bridge** panel. Check that Studio was allowed to connect to `localhost`. If you changed the add-on's **First Port**, set the plugin's `port` to match: `Call:Invoke("settings", { set = { port = 51600 } })` |
| Objects never appear or stay pending | Check the **Bridge** panel's material notes and Blender's system console, then click **Resync Everything** |
| An upload created a new asset instead of a new version | The object had no `assetID` (unsaved .blend or a new object). Pass `assetIds`, or set the id with `bb.set_asset_id` |
| Several Blenders open | The panel's **Connect** button lists them. Agents call `instances`, then `connect { instance = ... }` |

---

## Releasing

Every part has its own version number. When a part's files change, raise its number everywhere it appears:

| Part | Where its number is |
|---|---|
| Blender add-on | `addon/blender_manifest.toml`, `addon/__init__.py`, this README. Then build `blender_bridge.zip` again |
| MCP server | `mcp/Cargo.toml`, `mcp/Cargo.lock`, this README. Then build the programs with `mcp/build.sh` |
| Studio plugin | `VERSION` in `BlenderBridge.rbxmx`, this README |
| Whole plugin | `.claude-plugin/plugin.json`, with every release, or installed copies won't update |

Then run `python3 check_versions.py`. It fails when a part changed without a new number, when numbers differ, or when the zip or the Windows program is older than its source. A Mac program that is older gives a warning, because it can only be built on a Mac.

To see which versions someone has: `blender-roblox-mcp doctor`, or `session list` for an agent, gives the MCP server and the add-on. `status` gives the Studio plugin.

---

## License

MIT. See `LICENSE`. The plugin bundles [png-luau](https://github.com/sircfenner/png-luau), also MIT; see `THIRD_PARTY_NOTICES.md`.
