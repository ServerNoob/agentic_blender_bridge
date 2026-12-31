//! What the agent sees: the tools, their descriptions, and the ones that need more than one Blender.

use crate::blender::{find, quiet, windows, Blender};
use crate::pool::{is_window, spread, text, Pool};
use crate::util::*;
use serde_json::{json, Map, Value};
use std::process::{Command, Stdio};
use std::sync::OnceLock;

type Args = Map<String, Value>;

pub const INSTRUCTIONS: &str = "Blender for building Roblox models. It runs without a window; use look to see. When the user wants you in the Blender they have open, or asks about what they selected there, pass session=user everywhere. 1 unit = 1 stud, Z up, front is -Y.
Work in this order: plan the parts and how they connect; block out with bl helpers in one script and pass look; compare with the reference or request and fix the largest error first; details and materials; check until clean; save.
Trust check over pictures for gaps and contact. With a reference picture, put the proportions in P and let tune find them instead of adjusting by eye. If a shape could go several ways, use variants. Spend triangles only on what is seen: leave out sides that never show, model small or flat details as texture, and let bl choose how round things are (don't pass sides) unless they're seen up close. \
Finish: join static parts into one object, bl.trim, bl.smooth, origin at the bottom (bl.pivot), bake to one material.";

/// name, only reads, description, arguments, required ones
type Tool = (&'static str, bool, String, Value, &'static [&'static str]);

pub fn tools() -> &'static Vec<Tool> {
    static T: OnceLock<Vec<Tool>> = OnceLock::new();
    T.get_or_init(|| {
        let n = at_once();
        let (s, num, yes) = (json!({"type": "string"}), json!({"type": "number"}), json!({"type": "boolean"}));
        let session = json!({"type": "string", "description": "Which Blender. Default main; user = the Blender window the user has open"});
        let target = json!({"description": "Object or collection name(s). Default: everything visible", "anyOf": [s, {"type": "array", "items": s}]});
        let view = json!({"anyOf": [s, {"type": "array", "items": num}]});
        let views = json!({"description": "front, back, left, right, top, bottom, low, three_quarter, three_quarter_back, camera, user (what they see in session user), or a direction [x, y, z] towards the viewer", "type": "array", "items": view});
        let shading = json!({"type": "string", "enum": ["material", "render", "clay", "parts", "wire", "normals"],
            "description": "material: textures under even light (default). render: the scene's own lights. clay: shape. parts: a color per object. wire: topology. normals: red = facing the wrong way"});
        let reference = json!({"description": "Path of a picture showing the front, or several: {\"front\": path, \"right\": path}", "anyOf": [s, {"type": "object"}]});
        let flat = json!({"type": "boolean", "description": "The reference is a drawing without perspective"});
        let params = json!({"type": "object", "description": "Numbers for P in the script"});
        vec![
            ("run", false, "Run Python in Blender. Each script is one step: an error rolls the scene back, success returns what changed plus any geometry problems, and session undo takes it back. \
              Ready to use: bpy, bmesh, math, np, Vector, Matrix and bl, helpers that place parts correctly without rotation math:\n\
              bl.box(name, size, at, anchor, mat) cylinder sphere lathe(profile) extrude(outline, depth, plane) beam(a, b, width) rod(a, b, radius) tube(points, radius)\n\
              bl.attach(ob, to, side, overlap) ground bounds rotate ring(ob, count) copy mirror pivot\n\
              bl.bevel cut fuse join trim smooth clean decimate apply\n\
              bl.material(name, '#rrggbb', rough, metal) texture(id, tile) paint unwrap bake(ob, size, maps)\n\
              Signatures: api 'bl'. Variables don't last between calls; get objects from bpy.data.objects. Pass look to see the result in the same call.".into(),
             json!({"code": s, "file": {"type": "string", "description": "A .py file to run instead of code"}, "look": {"description": "true, or arguments for look", "anyOf": [yes, {"type": "object"}]},
                "params": params, "timeout": {"type": "number", "description": "Seconds, default 60"}, "check": {"type": "boolean", "description": "Report geometry problems (default true)"},
                "keep_on_error": {"type": "boolean", "description": "Keep partial changes when it fails"}, "session": session}), &[]),
            ("look", true, "See the model as one image of several angles, framed automatically. Doesn't change the scene. Default: three_quarter, front, right, back.".into(),
             json!({"target": target, "views": views, "shading": shading, "size": {"type": "number", "description": "Pixels, default 768. Smaller costs less"},
                "focus": {"type": "array", "items": num, "description": "Point to look at, for close-ups with radius"}, "radius": {"type": "number", "description": "How much to show around focus"},
                "frames": {"type": "array", "items": {"type": "integer"}, "description": "Animation frames to show instead of angles"}, "session": session}), &[]),
            ("check", true, "Measure what pictures hide: parts that float or don't touch (and how far to move them), flickering overlapping faces, holes, inside-out meshes, and what Roblox can't use \
              (over 20,000 triangles, several materials, procedural textures, missing UVs), and how many triangles nobody would miss. Run it before calling a model finished.".into(),
             json!({"target": target, "session": session}), &[]),
            ("compare", true, "Score the model's outline against reference pictures with a plain or transparent background, and say at which heights it is too wide or narrow. Returns reference, model and overlay side by side.".into(),
             json!({"reference": reference, "target": target, "view": {"description": "Side a single picture shows, default front", "anyOf": view["anyOf"]},
                "search": {"type": "boolean", "description": "Find the best matching angle of a single picture first"}, "flat": flat, "session": session}), &["reference"]),
            ("variants", false, format!("Try 2 to 12 scripts at once in separate Blenders ({n} at a time here), each starting from a copy of the current scene, and get one numbered picture plus checks for each. \
              Shown as clay by default, which is fastest. For choosing between different designs. The scene itself doesn't change until you adopt one."),
             json!({"scripts": {"type": "array", "items": s}, "target": target, "views": views, "shading": shading, "size": num, "reference": reference, "flat": flat, "timeout": num, "session": session}), &["scripts"]),
            ("tune", false, format!("Find the best numbers for a script automatically: tries hundreds of versions on {n} Blender{} and applies the one whose outline matches the reference best. The script builds the model from P, such as P['width'], \
              and round() makes counts. Get the script working with run first, with 2 to 12 numbers for the proportions that matter. Two views give much better depth than one. Without a reference, the script sets a number called score (higher is better).", if n > 1 { "s" } else { "" }),
             json!({"script": s, "params": {"type": "object", "description": "Range of each number: {\"width\": [0.5, 2], \"height\": [1, 4, 2.5]}, the third being where to start"},
                "reference": reference, "target": target, "flat": flat, "seconds": {"type": "number", "description": "Time to search, default 30"}, "session": session}), &["script", "params"]),
            ("inspect", true, "Read the scene as text: every object with size, position, triangles and materials. With target: exact bounds, modifiers, material nodes, bones, asset ids.".into(),
             json!({"target": target, "session": session}), &[]),
            ("api", true, "Look up this exact Blender version: an operator (mesh.bevel), a type (BevelModifier), a node with its sockets (ShaderNodeBsdfPrincipled), 'bl' for the helpers, or words to search. \
              Use it instead of guessing: names change between versions.".into(), json!({"query": s, "session": session}), &["query"]),
            ("textures", true, "Search Poly Haven's free (CC0) photo textures, such as 'oak planks'. Returns ids with pictures; use one in a script with bl.texture(id), then bl.bake.".into(),
             json!({"query": s, "session": session}), &["query"]),
            ("session", false, "Manage Blenders and files. list; new (session=name, optional path; studio=true to preview in Roblox Studio); open or save (.blend path); import or export (path ending in .glb, .fbx, .obj or .stl, optional target); \
              undo (number=steps); adopt (number=variant); merge (source=session: copy its objects here); show (open a copy in a normal window for the user); restart; close. \
              Give each subagent its own session so they can build parts at the same time, then merge them.".into(),
             json!({"action": {"type": "string", "enum": ["list", "new", "open", "save", "import", "export", "undo", "adopt", "merge", "show", "restart", "close"]}, "session": session, "path": s, "target": target,
                "number": {"type": "integer"}, "source": s, "overwrite": yes, "studio": yes}), &["action"]),
        ]
    })
}

/// Whether a value fits a schema's type; only the parts these tools use
fn fits(v: &Value, schema: &Value) -> bool {
    if let Some(any) = schema["anyOf"].as_array() {
        return any.iter().any(|s| fits(v, s));
    }
    match schema["type"].as_str() {
        Some("string") => v.is_string(),
        Some("number") => v.is_number(),
        Some("integer") => v.is_i64() || v.is_u64(),
        Some("boolean") => v.is_boolean(),
        Some("array") => v.is_array(),
        Some("object") => v.is_object(),
        _ => true,
    }
}

pub fn handle(pool: &Pool, ctx: &Ctx, name: &str, mut a: Args) -> Res<Value> {
    let Some((name, _, _, props, required)) = tools().iter().find(|t| t.0 == name) else {
        return say(format!("Unknown tool {name}"));
    };
    a.retain(|_, v| !v.is_null());
    let known: Vec<&str> = props.as_object().unwrap().keys().map(String::as_str).collect();
    for (k, v) in a.iter_mut() {
        let Some(schema) = props.get(k) else { return say(format!("{name} has no argument {k}. It takes: {}", known.join(", "))) };
        let list = v.as_str().filter(|s| s.starts_with('[')).and_then(|s| serde_json::from_str::<Value>(s).ok());
        if let Some(list) = list.filter(|l| schema["anyOf"].is_array() && fits(l, schema)) {
            *v = list;
        }
        if !fits(v, schema) {
            // -- Models sometimes send a list or object as text
            match v.as_str().and_then(|s| serde_json::from_str::<Value>(s).ok()).filter(|p| fits(p, schema)) {
                Some(p) => *v = p,
                None => return say(format!("{name}: {k} should be {}", schema["type"].as_str().map(|t| format!("of type {t}")).unwrap_or_else(|| schema["anyOf"].to_string()))),
            }
        }
    }
    for k in *required {
        if a.get(*k).map_or(true, |v| v == "") {
            return say(format!("{name} needs {k}"));
        }
    }
    match *name {
        "run" => {
            if let Some(f) = a.remove("file") {
                let path = expand(f.as_str().unwrap_or_default());
                let code = std::fs::read_to_string(&path).map_err(|e| Fail::Say(format!("Can't read {}: {e}", path.display())))?;
                // -- Some Windows editors start a file with a byte order mark, which Python's compile() refuses
                a.insert("code".into(), code.trim_start_matches('\u{feff}').into());
            }
            if a.get("code").map_or(true, |c| c == "") {
                return say("Pass code or file");
            }
            let seconds = seconds(&a, "timeout");
            on(pool, ctx, "run", a, seconds + 60.0)
        }
        "variants" => variants(pool, ctx, &a),
        "tune" => {
            let main = ready(pool, session_of(&a))?;
            crate::tune::tune(pool, ctx, &main, &a)
        }
        "session" => session(pool, ctx, a),
        tool => on(pool, ctx, tool, a, 180.0),
    }
}

fn session_of(a: &Args) -> &str {
    a.get("session").and_then(Value::as_str).filter(|s| !s.is_empty()).unwrap_or("main")
}

fn seconds(a: &Args, key: &str) -> f64 {
    a.get(key).and_then(Value::as_f64).unwrap_or(60.0).clamp(1.0, 3600.0)
}

/// The session's Blender. If it died since the last call, it's brought back, but the agent has to know before it goes on
fn ready(pool: &Pool, name: &str) -> Res<std::sync::Arc<Blender>> {
    let died = pool.list().iter().any(|(n, b)| n == name && !b.is_live() && !b.alive());
    let b = pool.get(name)?;
    if died {
        return say("Blender quit after the last call and was restarted from the last undo point, so the last change may be gone. Nothing was done now: inspect the scene, then go on");
    }
    Ok(b)
}

/// Runs a tool in the session the call names, and brings a crashed Blender back
fn on(pool: &Pool, ctx: &Ctx, tool: &str, mut a: Args, limit: f64) -> Res<Value> {
    let name = session_of(&a).to_string();
    a.remove("session");
    let b = ready(pool, &name)?;
    match b.call(ctx, tool, a.into(), limit) {
        Err(Fail::Crash) => {
            if b.is_live() {
                return say("The user's Blender window closed before it answered. Ask them to open it again");
            }
            let why = b.tail();
            pool.get(&name)?;
            say(format!("Blender crashed and was restarted from the last undo point, so the last change is gone. Try it a different way.\n{}", why.chars().rev().take(500).collect::<Vec<_>>().into_iter().rev().collect::<String>()))
        }
        Ok(mut out) => {
            let news = b.news();
            if !news.is_empty() {
                out["text"] = format!("{}{news}", text(&out)).into();
            }
            Ok(out)
        }
        e => e,
    }
}

fn variants(pool: &Pool, ctx: &Ctx, a: &Args) -> Res<Value> {
    let name = session_of(a);
    let main = ready(pool, name)?;
    let scripts: Vec<&str> = a["scripts"].as_array().into_iter().flatten().filter_map(Value::as_str).collect();
    if !(2..=12).contains(&scripts.len()) {
        return say("Pass 2 to 12 scripts");
    }
    let batch = folder().join(format!("variants{}", number()));
    std::fs::create_dir_all(&batch)?;
    let base = batch.join("base.blend");
    main.call(ctx, "save_copy", json!({"file": base}), 120.0)?;
    let (limit, reference) = (seconds(a, "timeout"), a.get("reference"));
    let get = |k: &str| a.get(k).cloned().unwrap_or(Value::Null);
    let per_side = (scripts.len() as f64).sqrt().round().max(1.0);
    let size = (a.get("size").and_then(Value::as_f64).unwrap_or(1024.0) / per_side).clamp(192.0, 2048.0) as u32;
    let ended = std::sync::atomic::AtomicUsize::new(0);
    let one = |i: usize| -> Res<(std::path::PathBuf, Value, String)> {
        if ctx.stop() {
            return say("Cancelled");
        }
        let b: &Blender = &*pool.borrow()?;
        b.call(ctx, "open_file", json!({"path": base}), 120.0)?;
        b.call(ctx, "run", json!({"code": scripts[i], "timeout": limit, "check": false}), limit + 60.0)?;
        let mut info = text(&b.call(ctx, "check", json!({"target": get("target")}), 120.0)?).to_string();
        let seen = match reference {
            Some(r) => b.call(ctx, "compare", json!({"reference": r, "target": get("target"), "flat": get("flat"), "number": i + 1}), 120.0)?,
            None => {
                let mut v = json!({"target": get("target"), "views": a.get("views").cloned().unwrap_or(json!(["three_quarter", "front"])), "size": size, "number": i + 1});
                v["shading"] = a.get("shading").cloned().unwrap_or("clay".into());
                b.call(ctx, "look", v, 120.0)?
            }
        };
        if reference.is_some() {
            info = format!("{}\n{info}", text(&seen).lines().next().unwrap_or_default());
        }
        let file = batch.join(format!("{}.blend", i + 1));
        b.call(ctx, "save_copy", json!({"file": file}), 120.0)?;
        std::fs::write(file.with_extension("py"), scripts[i])?;
        ctx.progress(&format!("{} of {} variants done", ended.fetch_add(1, std::sync::atomic::Ordering::Relaxed) + 1, scripts.len()));
        // -- Moved out: that Blender's own folder may go away
        let pic = batch.join(format!("{}.png", i + 1));
        std::fs::copy(seen["images"][0].as_str().unwrap_or_default(), &pic)?;
        Ok((file, json!(pic), info))
    };
    let share = Share::take(scripts.len());
    let done = spread(share.size(), scripts.len(), one);
    drop(share);
    let (mut lines, mut files, mut pics) = (vec![], std::collections::HashMap::new(), vec![]);
    for (i, d) in done.iter().enumerate() {
        let body = match d {
            Ok((file, pic, info)) => {
                files.insert(i as u64 + 1, file.clone());
                pics.push(pic.clone());
                info.clone()
            }
            Err(e) => format!("FAILED: {}", e.to_string().replace("The scene was rolled back to before this script, so fix it and run all of it again.", "").trim()),
        };
        lines.push(format!("[{}] {}", i + 1, body.replace('\n', "\n    ")));
    }
    if pics.is_empty() {
        return say(lines.join("\n"));
    }
    if let Some(old) = pool.variants.lock().unwrap().insert(name.into(), files) {
        if let Some(dir) = old.values().next().and_then(|f| f.parent()) {
            let _ = std::fs::remove_dir_all(dir);
        }
    }
    if pics.len() > 1 {
        let made = main.call(ctx, "contact_sheet", json!({"files": pics, "columns": if reference.is_some() { json!(1) } else { Value::Null }}), 120.0)?;
        pics = made["images"].as_array().cloned().unwrap_or_default();
    }
    lines.push("Nothing changed yet. Take one with session action=adopt number=N, or combine the best ideas in a new script.".into());
    Ok(json!({"text": lines.join("\n"), "images": pics}))
}

fn session(pool: &Pool, ctx: &Ctx, a: Args) -> Res<Value> {
    let name = session_of(&a).to_string();
    let get = |k: &str| a.get(k).cloned().unwrap_or(Value::Null);
    let path = a.get("path").and_then(Value::as_str).map(expand);
    let full = |p: &std::path::PathBuf| std::path::absolute(p).unwrap_or_else(|_| p.clone());
    let send = |tool: &str, args: Value| {
        let mut args = args.as_object().cloned().unwrap_or_default();
        args.retain(|_, v| !v.is_null());
        args.insert("session".into(), name.clone().into());
        on(pool, ctx, tool, args, 600.0)
    };
    let need = || path.as_ref().map(full).ok_or(Fail::Say("Pass path".into()));
    match a["action"].as_str().unwrap_or_default() {
        "list" => {
            let mut out: Vec<String> = pool.list().iter().map(|(n, b)| {
                let hello = b.hello();
                let mut line = format!("{n}: {}", if b.is_live() { "the user's own window" } else if b.alive() { "running" } else { "stopped" });
                if let Some(v) = hello["version"].as_str() {
                    line += &format!(", Blender {v}");
                }
                if let Some(v) = hello["addon"].as_str() {
                    line += &format!(", BlenderBridge add-on {v}");
                }
                if let Some(s) = b.studio() {
                    line += &format!(", in Studio: connect {{ {s} }}");
                }
                if !b.path().is_empty() {
                    line += &format!(", {}", b.path());
                }
                line + if b.is_busy() { ", busy" } else { "" }
            }).collect();
            if out.is_empty() {
                out.push("No Blender running yet; the first tool call starts 'main'".into());
            }
            // -- By process id: "user" and "user:123" can be the same window
            for (w, _) in windows() {
                out.push(format!("Open window: {}", w.label()));
            }
            out.push(format!("Up to {} variants run at the same time on this computer. MCP server {}", at_once(), crate::VERSION));
            Ok(json!({"text": out.join("\n")}))
        }
        "new" => {
            if !a.contains_key("session") {
                return say("Pass session: a name for it");
            }
            let file = path.as_ref().map(full);
            if let Some(f) = file.as_ref().filter(|f| !f.is_file()) {
                return say(format!("No such file: {}", f.display()));
            }
            pool.create(&name, file.as_deref(), a.get("studio") != Some(&Value::Bool(true)))?.call(ctx, "inspect", json!({}), 180.0)
        }
        "open" => send("open_file", json!({"path": need()?, "overwrite": get("overwrite")})),
        "save" => send("save", json!({"path": path.as_ref().map(full), "overwrite": get("overwrite")})),
        "import" => send("import_file", json!({"path": need()?})),
        "export" => send("export", json!({"path": need()?, "target": get("target"), "overwrite": get("overwrite")})),
        "undo" => send("undo", json!({"steps": get("number"), "overwrite": get("overwrite")})),
        "merge" => {
            let source = a.get("source").and_then(Value::as_str).filter(|s| *s != name).ok_or(Fail::Say("Pass source: the session to take objects from".into()))?;
            let file = folder().join(format!("part{}.blend", number()));
            ready(pool, source)?.call(ctx, "save_copy", json!({"file": file}), 180.0)?;
            let out = send("merge", json!({"file": file}));
            let _ = std::fs::remove_file(&file);
            out
        }
        "adopt" => {
            let files = pool.variants.lock().unwrap().get(&name).cloned().unwrap_or_default();
            let Some((n, file)) = a.get("number").and_then(Value::as_u64).and_then(|n| files.get_key_value(&n)) else {
                let mut have: Vec<_> = files.keys().collect();
                have.sort();
                return say(if have.is_empty() { "No variants yet: run variants first".into() } else { format!("Pass number: one of {have:?}") });
            };
            if is_window(&name) {
                // -- Loading the variant's file would replace the user's whole scene; running its script is a normal step
                let code = std::fs::read_to_string(file.with_extension("py"))?;
                return send("run", json!({"code": code, "timeout": 600, "label": format!("adopt variant {n}")}));
            }
            send("load_state", json!({"file": file, "label": format!("adopt variant {n}")}))
        }
        "restart" => {
            pool.restart(&name)?;
            send("inspect", json!({}))
        }
        "close" => {
            let b = pool.remove(&name)?;
            let kept = b.close();
            pool.variants.lock().unwrap().remove(&name);
            if b.is_live() {
                return Ok(json!({"text": "Disconnected. The user's Blender stays open"}));
            }
            Ok(json!({"text": format!("Closed {name}{}", kept.map(|f| format!(". Unsaved work was kept in {f}")).unwrap_or_default())}))
        }
        "show" if is_window(&name) => say("The user already sees this one"),
        "show" => {
            let file = text(&send("save_shown", json!({"folder": home().join("shown"), "name": name}))?).to_string();
            let exe = find()?;
            let app = exe.ancestors().find(|p| p.extension().is_some_and(|e| e == "app"));
            let launcher = exe.with_file_name("blender-launcher.exe");
            let mut cmd = match app {
                Some(app) => {
                    let mut c = Command::new("open");
                    c.args(["-n", "-a"]).arg(app).arg("--args").arg(&file);
                    c
                }
                None => {
                    let mut c = Command::new(if launcher.is_file() { launcher } else { exe });
                    c.arg(&file);
                    c
                }
            };
            quiet(&mut cmd).stdin(Stdio::null()).stdout(Stdio::null()).stderr(Stdio::null()).spawn()?;
            Ok(json!({"text": format!("Opened a copy in a normal Blender window: {file}. To keep working in it together with the user, use session=user once it's open")}))
        }
        other => say(format!("Unknown action {other}")),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn wrong_arguments_are_explained_before_any_blender_starts() {
        let (pool, ctx) = (Pool::default(), Ctx::quiet());
        let ask = |n: &str, a: Value| handle(&pool, &ctx, n, a.as_object().unwrap().clone()).unwrap_err().to_string();
        assert!(ask("look", json!({"veiws": []})).contains("It takes: target, views"));
        assert_eq!(ask("api", json!({})), "api needs query");
        assert!(ask("look", json!({"views": 5})).contains("of type array"));
        assert_eq!(ask("variants", json!({"scripts": "[\"a\"]", "session": "nope"})).split('.').next().unwrap(), "No session named 'nope'");
        assert_eq!(ask("nope", json!({})), "Unknown tool nope");
    }

    #[test]
    fn definitions_stay_small() {
        let all: usize = tools().iter().map(|t| t.2.len() + t.3.to_string().len()).sum::<usize>() + INSTRUCTIONS.len();
        assert!(all / 4 < 3200, "about {} tokens", all / 4);
    }
}
