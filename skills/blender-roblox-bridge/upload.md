# Upload to Roblox

Only when the user asks: it creates permanent assets on a real account.

1. In Blender, run `print(bpy.app.driver_namespace["blender_bridge"].check())`. It lists materials that can't be synced and copies that would become separate assets.
2. In Studio, run `groups`. It shows what would be published, which existing assets would be updated, and `creates`: each model also makes mesh and image assets, so 60 props can be 400 assets. Tell the user that number.
3. If it isn't clear whether they belong to the user or a group, run `account` and ask. Two games may have different owners, so always pass `creator`.

```lua
return game:GetService("CoreGui").BlenderBridgeAgent.Call:Invoke("upload", {
	only = { "Crate" }, creator = "user", description = "Wooden crate", wait = 100,
})   -- creator may also be a group id
```

4. While the job is `running`, poll with `job { wait = 100 }`. Never start a second upload to retry.
5. **Save the .blend** (`session save`; if it has no file yet, ask where). It holds the asset ids: without them the next upload makes duplicates.
6. Read `get_console_output`. "Failed to upload TexturePack" (HTTP 429) means players may see that piece without its texture, though Studio shows it. Wait about 95 seconds and set its SurfaceAppearance's color map again, before you copy the piece around the map.
7. The copies are in `Workspace.BlenderBridgeUploaded`, anchored. Move the ones the user wants and delete the rest. Report each asset's name, id and version.

Objects that were uploaded before get a **new version of the same asset**. `replace = false` makes a new asset instead. To update an asset this .blend doesn't know, pass `assetIds = { Crate = "123456" }`.
