//! MCP server that gives AI agents their own Blenders, without windows, for building Roblox models.
//! Speaks JSON-RPC over stdin and stdout, one message per line.

mod blender;
mod pool;
mod tools;
mod tune;
mod util;

use serde_json::{json, Map, Value};
use std::collections::HashMap;
use std::io::{BufRead, Write};
use std::sync::{Arc, Mutex};
use util::*;

pub const VERSION: &str = env!("CARGO_PKG_VERSION");
const PROTOCOLS: [&str; 4] = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"];
const HELP: &str = "Gives AI agents their own Blenders. An MCP client starts it with no arguments.

  doctor      check that Blender can be found, started and drawn with
  --version   print the version

Environment: BLENDER (path, if it isn't in the usual place), BLENDER_MCP_MAX (how many Blenders may work at once)";

fn main() {
    match std::env::args().nth(1).as_deref() {
        None => serve(),
        Some("doctor") => std::process::exit(doctor()),
        Some("--version" | "-V") => println!("blender-roblox-mcp {VERSION}"),
        Some(_) => println!("{HELP}"),
    }
}

fn send(msg: Value) {
    let mut line = msg.to_string();
    line.push('\n');
    let mut out = std::io::stdout().lock();
    // -- A client that has gone also closes stdin, which ends the main loop
    let _ = out.write_all(line.as_bytes()).and_then(|_| out.flush());
}

fn content(out: &Value) -> Vec<Value> {
    let mut items = vec![json!({"type": "text", "text": pool::text(out)})];
    for path in out["images"].as_array().into_iter().flatten().filter_map(Value::as_str) {
        if let Ok(data) = std::fs::read(path) {
            items.push(json!({"type": "image", "data": base64(&data), "mimeType": "image/png"}));
            let _ = std::fs::remove_file(path);
        }
    }
    items
}

fn serve() {
    let pool = Arc::new(pool::Pool::default());
    let running: Arc<Mutex<HashMap<String, Arc<Ctx>>>> = Arc::default();
    let p = pool.clone();
    std::thread::spawn(move || p.reap());
    for line in std::io::stdin().lock().split(b'\n') {
        let Ok(line) = line else { break };
        let Ok(req) = serde_json::from_slice::<Value>(&line) else { continue };
        let (method, params) = (req["method"].as_str().unwrap_or_default().to_string(), req["params"].clone());
        if method == "notifications/cancelled" {
            if let Some(ctx) = running.lock().unwrap().get(&params["requestId"].to_string()) {
                ctx.cancelled.store(true, std::sync::atomic::Ordering::Relaxed);
            }
            continue;
        }
        let Some(id) = req.get("id").cloned().filter(|_| !method.is_empty()) else { continue };
        let result = match method.as_str() {
            "tools/call" => {
                let token = params["_meta"]["progressToken"].clone();
                let ctx = Arc::new(Ctx::new(Box::new(move |n, text| {
                    if !token.is_null() {
                        send(json!({"jsonrpc": "2.0", "method": "notifications/progress", "params": {"progressToken": token, "progress": n, "message": text}}));
                    }
                })));
                running.lock().unwrap().insert(id.to_string(), ctx.clone());
                let (pool, running) = (pool.clone(), running.clone());
                std::thread::spawn(move || {
                    let args = params["arguments"].as_object().cloned().unwrap_or_else(Map::new);
                    let name = params["name"].as_str().unwrap_or_default();
                    let done = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| tools::handle(&pool, &ctx, name, args)));
                    let result = match done {
                        Ok(Ok(out)) => json!({"content": content(&out)}),
                        Ok(Err(e)) => json!({"content": [{"type": "text", "text": e.to_string()}], "isError": true}),
                        Err(_) => json!({"content": [{"type": "text", "text": "Server error: see the MCP log"}], "isError": true}),
                    };
                    running.lock().unwrap().remove(&id.to_string());
                    // -- MCP: a cancelled request gets no answer
                    if !ctx.stop() {
                        send(json!({"jsonrpc": "2.0", "id": id, "result": result}));
                    }
                });
                continue;
            }
            "initialize" => {
                let asked = params["protocolVersion"].as_str().unwrap_or_default();
                json!({"protocolVersion": if PROTOCOLS.contains(&asked) { asked } else { PROTOCOLS[0] }, "capabilities": {"tools": {}},
                       "serverInfo": {"name": "blender-roblox", "version": VERSION}, "instructions": tools::INSTRUCTIONS})
            }
            "tools/list" => {
                let list: Vec<Value> = tools::tools().iter().map(|(name, reads, about, props, required)| json!({"name": name, "description": about,
                    "inputSchema": {"type": "object", "properties": props, "required": required}, "annotations": {"readOnlyHint": reads}})).collect();
                json!({"tools": list})
            }
            "ping" => json!({}),
            _ => {
                send(json!({"jsonrpc": "2.0", "id": id, "error": {"code": -32601, "message": format!("Unknown method {method}")}}));
                continue;
            }
        };
        send(json!({"jsonrpc": "2.0", "id": id, "result": result}));
    }
    pool.close_all();
    let _ = std::fs::remove_dir_all(folder());
    // -- Calls still waiting would keep their threads alive
    std::process::exit(0);
}

fn doctor() -> i32 {
    println!("blender-roblox-mcp {VERSION}");
    let check = || -> Res<()> {
        println!("Blender: {}", blender::find()?.display());
        let t = std::time::Instant::now();
        let b = blender::Blender::start("doctor", None, false, false)?;
        let ctx = Ctx::quiet();
        b.call(&ctx, "run", json!({"code": "bl.box('Box', (1, 1, 1))"}), 60.0)?;
        let hello = b.hello();
        println!("Started Blender {} in {:.1} s", hello["version"].as_str().unwrap_or("?"), t.elapsed().as_secs_f64());
        for shading in ["clay", "material"] {
            b.call(&ctx, "look", json!({"shading": shading, "size": 128}), 180.0)?;
            println!("Pictures work ({shading})");
        }
        match hello["studioPort"].as_u64() {
            Some(p) => println!("BlenderBridge add-on: {}, on, port {p}", hello["addon"].as_str().unwrap_or("?")),
            None => println!("BlenderBridge add-on: not installed or not enabled, so no live preview in Roblox Studio. Everything else works"),
        }
        println!("Blenders at once on this computer: {}", at_once());
        b.close();
        Ok(())
    };
    let r = check();
    let _ = std::fs::remove_dir_all(folder());
    match r {
        Ok(()) => println!("All good"),
        Err(e) => {
            println!("Problem: {e}");
            return 1;
        }
    }
    0
}
