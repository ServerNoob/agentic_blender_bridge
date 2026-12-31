# Set up and fix BlenderBridge

Needs the Blender add-on 1.6+ and the Studio plugin 2.4+. In Blender, `bpy.app.driver_namespace["blender_bridge"]` fails without the add-on. In Studio, `call:Invoke("help", { command = "help" })` answers if the plugin is there, and the `Version` attribute of `CoreGui.BlenderBridgeAgent` is its version. `blender-roblox-mcp doctor`, in the plugin's `programs` folder, shows the MCP server's version, and from 1.3 on the add-on's.

**Install or update both** (offer it, then do it). The files are two folders above this one, or at https://github.com/ServerNoob/agentic_blender_bridge.

- **Studio:** copy `BlenderBridge.rbxmx` into the Plugins folder (Windows `%LOCALAPPDATA%\Roblox\Plugins`, macOS `~/Documents/Roblox/Plugins`). The user then restarts Studio and allows the plugin to connect to `localhost`.
- **Blender:** with every Blender closed, run `blender --command extension install-file -r user_default -e blender_bridge.zip`.

| Problem | Fix |
|---|---|
| blender-roblox can't find Blender | Set the `BLENDER` environment variable to its path. `blender-roblox-mcp doctor` checks everything |
| `connect` finds no Blender | Run `bb.status()` in Blender. If `running` is false, `bb.start()`, and read `lastError`. If it's true, the user must allow `localhost` for the plugin in Studio |
| Objects stay in `notBuilt` | Read `log` in the answer and `bb.status()["objectErrors"]`, then run `resync` |
| An object isn't in the preview | It's hidden, outside the sync scope, or has no faces |
| A texture is missing or flat | `bb.check()` names the material's problem. It usually needs `bl.bake` |
| "CreateAssetAsync ... not available yet" | The user must turn on **CreateAssetAsync Luau API** in File > Beta Features and restart Studio |
| It asks for an access token | Blender runs on another computer. The user copies the token from the add-on's preferences into the plugin setting `token` |
