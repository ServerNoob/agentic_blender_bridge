# Blender MCP server

Gives an AI agent its own Blenders, without windows, or lets it work in the Blender you have open. One small program (Rust, one dependency) with everything inside: it needs Blender 4.2 or newer and nothing else. No account, API key or telemetry.

## Tools

| Tool | What it does |
|---|---|
| `run` | Python in Blender, plus `bl`, helpers that place, join, cut and bake parts correctly. A script that fails is undone completely, and outdated Blender names get a suggested fix |
| `look` | The model from several angles in one picture: textures, clay, parts, wireframe, normals |
| `check` | What pictures hide: floating parts and how far to move them, flickering faces, holes, triangles nobody would miss, and what Roblox can't use |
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

On Windows the file is `blender-roblox-mcp.exe`. Run it with `doctor` to check that it finds and can use Blender, and to see its version and the add-on's. If a Mac refuses to open a copy you downloaded with a browser, run `xattr -d com.apple.quarantine blender-roblox-mcp`.

| Environment variable | |
|---|---|
| `BLENDER` | Path of Blender, if it isn't in the usual place |
| `BLENDER_MCP_MAX` | How many Blenders may work at once, for all chats together. The default leaves about 2 GB of memory and two cores for each |

## Good to know

- Scripts have the same access to your computer as Blender itself, as in other Blender MCPs.
- Blender starts at the first tool call and quits when the chat ends. Unsaved work is kept in `~/.blender_bridge/recovered`.
- Your own Blender window is left alone, unless the agent is told to use session `user`; see below.
- With the BlenderBridge add-on installed, session `main` and any made with `studio=true` can be previewed live in Roblox Studio.
- `bl.trim` removes triangles that don't show: faces buried inside other parts, cuts in flat areas, and curves finer than the eye can tell. It measures how far the surface moves and stays within a tolerance.
- Several chats can work at the same time, each with its own Blenders. See [Several agents at once](../README.md#several-agents-at-once).
- Only `textures` and `bl.texture` use the internet, to reach Poly Haven.

## Working in your open Blender

Ask the agent to use your open Blender. It then passes `session=user`, and every tool works there. All it needs is the BlenderBridge add-on (1.5 or newer), not another Blender MCP.

- Each step of the agent is one step in Blender's undo history, so Ctrl+Z takes it back. A script that fails is taken back at once.
- The agent can't undo your own changes, or open a file over unsaved ones, unless it says you agreed.
- It sees what you have selected, your mode and your view, puts you back in the mode you were in, and waits while you drag, paint or render.
- `variants` and `tune` search in separate Blenders, so your window stays usable meanwhile.
- With several windows open, `session list` names each one.

Only programs of your own user on this computer can connect: the add-on puts a new random key in `~/.blender_bridge/windows` each time Blender starts, and nothing gets in without it. To switch this off, clear **Let Agents Work in This Window** in the add-on's preferences.

## Build and test

```bash
cargo build --release
```

```bash
python3 tests/e2e.py target/release/blender-roblox-mcp --online
```

The group `window` tests an open window and opens one for a few seconds, with its own settings. Add `--addon ../blender_bridge.zip` to run it.

`build.sh` makes the files in `programs`: on a Mac the Mac one, and with mingw-w64 the Windows one too; in Git Bash on Windows only the Windows one. `src` is the server; `blender` is the Python that runs inside Blender and is built into the program.
