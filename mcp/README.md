# Blender MCP server

Gives an AI agent its own Blenders, without windows. One small program (Rust, one dependency) with everything inside: it needs Blender 4.2 or newer and nothing else. No account, API key or telemetry.

## Tools

| Tool | What it does |
|---|---|
| `run` | Python in Blender, plus `bl`, helpers that place, join, cut and bake parts correctly. A script that fails is undone completely, and outdated Blender names get a suggested fix |
| `look` | The model from several angles in one picture: textures, clay, parts, wireframe, normals |
| `check` | What pictures hide: floating parts and how far to move them, flickering faces, holes, and what Roblox can't use |
| `compare` | Scores the outline against one or more reference pictures and says where it's too wide or narrow |
| `tune` | Tries hundreds of versions on several Blenders and finds the numbers that match the reference best |
| `variants` | Tries up to 12 different scripts at once and shows them side by side |
| `inspect`, `api` | The scene as text, and this exact Blender version's API |
| `textures` | Searches Poly Haven's free textures |
| `session` | Files, undo, import and export, and separate Blenders for agents that work at the same time |

## Set up

The Claude plugin includes it. For other MCP clients, use the full path of the program in `programs`:

```json
{ "mcpServers": { "blender-roblox": { "command": "/path/to/programs/blender-roblox-mcp" } } }
```

On Windows the file is `blender-roblox-mcp.exe`. Run it with `doctor` to check that it finds and can use Blender. If a Mac refuses to open a copy you downloaded with a browser, run `xattr -d com.apple.quarantine blender-roblox-mcp`.

| Environment variable | |
|---|---|
| `BLENDER` | Path of Blender, if it isn't in the usual place |
| `BLENDER_MCP_MAX` | How many Blenders may work at once. The default leaves about 2 GB of memory and two cores for each |

## Good to know

- Scripts have the same access to your computer as Blender itself, as in other Blender MCPs.
- Blender starts at the first tool call and quits when the chat ends. Unsaved work is kept in `~/.blender_bridge/recovered`.
- Your own Blender window is left alone, unless the agent is told to use session `user`. That needs the [MCP for Blender](https://github.com/ahujasid/mcp-for-blender) add-on running in it.
- With the BlenderBridge add-on installed, session `main` and any made with `studio=true` can be previewed live in Roblox Studio.
- Only `textures` and `bl.texture` use the internet, to reach Poly Haven.

## Build and test

```bash
cargo build --release
```

```bash
python3 tests/e2e.py target/release/blender-roblox-mcp --online
```

`build.sh` makes the files in `programs` on a Mac. `src` is the server; `blender` is the Python that runs inside Blender and is built into the program.
