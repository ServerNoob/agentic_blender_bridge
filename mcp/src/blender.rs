//! One Blender: a windowless process of ours, or the window the user has open.

use crate::util::*;
use serde_json::{json, Value};
use std::collections::HashMap;
use std::io::{BufRead, BufReader, Read, Write};
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::mpsc::{channel, RecvTimeoutError, Sender};
use std::sync::{Arc, Condvar, Mutex, OnceLock};
use std::time::{Duration, Instant};

const MARK: &[u8] = b"\x1eBMCP ";
const PYTHON: [(&str, &str); 4] = [
    ("worker.py", include_str!("../blender/worker.py")),
    ("bmcp_timers.py", include_str!("../blender/bmcp_timers.py")),
    ("bmcp_tools.py", include_str!("../blender/bmcp_tools.py")),
    ("bl.py", include_str!("../blender/bl.py")),
];

/// The Python part, unpacked once per run
fn scripts() -> Res<&'static Path> {
    static DIR: OnceLock<Result<PathBuf, String>> = OnceLock::new();
    let dir = DIR.get_or_init(|| {
        let dir = folder().join("python");
        std::fs::create_dir_all(&dir).map_err(|e| e.to_string())?;
        for (name, text) in PYTHON {
            std::fs::write(dir.join(name), text).map_err(|e| e.to_string())?;
        }
        Ok(dir)
    });
    dir.as_deref().map_err(|e| Fail::Say(format!("Can't unpack the Blender scripts: {e}")))
}

pub fn find() -> Res<PathBuf> {
    let mut found: Vec<PathBuf> = std::env::var_os("BLENDER").filter(|v| !v.is_empty()).map(PathBuf::from).into_iter().collect();
    if let Some(p) = found.first() {
        if !p.exists() {
            return say(format!("BLENDER is set to {}, which doesn't exist", p.display()));
        }
    }
    let listed = |dir: &Path, want: &str| -> Vec<PathBuf> {
        let mut all: Vec<PathBuf> = std::fs::read_dir(dir).into_iter().flatten().flatten().map(|e| e.path())
            .filter(|p| p.file_name().is_some_and(|n| n.to_string_lossy().starts_with(want))).collect();
        // -- Newest version first; a plain "Blender.app" has no number and is the usual install
        let version = |p: &PathBuf| -> Vec<u32> {
            let name = p.file_name().unwrap_or_default().to_string_lossy().into_owned();
            name.split(|c: char| !c.is_ascii_digit()).filter_map(|n| n.parse().ok()).collect()
        };
        all.sort_by_key(|p| std::cmp::Reverse(version(p)));
        all.sort_by_key(|p| !version(p).is_empty() && cfg!(target_os = "macos"));
        all
    };
    let exe = if cfg!(windows) { "blender.exe" } else { "blender" };
    if let Some(path) = std::env::var_os("PATH") {
        found.extend(std::env::split_paths(&path).map(|d| d.join(exe)));
    }
    if cfg!(target_os = "macos") {
        found.extend(listed(Path::new("/Applications"), "Blender"));
        if let Some(h) = home().parent() {
            found.extend(listed(&h.join("Applications"), "Blender"));
        }
    } else if cfg!(windows) {
        for var in ["ProgramFiles", "ProgramFiles(x86)"] {
            if let Some(root) = std::env::var_os(var).map(PathBuf::from) {
                found.extend(listed(&root.join("Blender Foundation"), "Blender").into_iter().map(|p| p.join(exe)));
                found.push(root.join("Steam/steamapps/common/Blender").join(exe));
            }
        }
    } else {
        found.push("/snap/bin/blender".into());
    }
    for p in found {
        let p = if p.extension().is_some_and(|e| e == "app") { p.join("Contents/MacOS/Blender") } else { p };
        if p.is_file() {
            return Ok(p);
        }
    }
    say("Blender not found. Install Blender 4.2 or newer from blender.org, or set the BLENDER environment variable to its path")
}

pub fn quiet(cmd: &mut Command) -> &mut Command {
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(0x0800_0000); // CREATE_NO_WINDOW
    }
    cmd
}

enum Start {
    Waiting,
    Ready(Value),
    Dead,
}

/// What the thread that reads Blender's replies shares with the callers
struct Shared {
    start: Mutex<Start>,
    started: Condvar,
    waiting: Mutex<HashMap<u64, Sender<Value>>>,
}

pub struct Blender {
    pub name: String,
    pub clean: bool,
    own: Option<Own>,
    busy: Mutex<bool>,
    free: Condvar,
}

struct Own {
    child: Mutex<Child>,
    stdin: Mutex<Option<ChildStdin>>,
    shared: Arc<Shared>,
    log: PathBuf,
    path: Mutex<String>,
}

/// Holds a Blender for one request
struct Turn<'a>(&'a Blender);

impl Drop for Turn<'_> {
    fn drop(&mut self) {
        *self.0.busy.lock().unwrap() = false;
        self.0.free.notify_one();
    }
}

impl Blender {
    pub fn start(name: &str, file: Option<&Path>, clean: bool, recover: bool) -> Res<Self> {
        let log = folder().join(format!("blender{}.log", number()));
        let options = json!({"bridge": !clean, "recover": if recover { json!(home().join("recovered")) } else { Value::Null }, "name": name,
            // -- The same after a restart, so Studio finds it again
            "instance": format!("{}-{name}", folder().file_name().unwrap_or_default().to_string_lossy().rsplit('_').next().unwrap_or_default())});
        let mut cmd = Command::new(find()?);
        cmd.arg("-b");
        if clean {
            cmd.arg("--factory-startup");
        }
        if let Some(f) = file {
            cmd.arg(f);
        }
        cmd.arg("-P").arg(scripts()?.join("worker.py")).arg("--").arg(options.to_string());
        cmd.env("PYTHONDONTWRITEBYTECODE", "1");
        cmd.stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(std::fs::File::create(&log)?);
        let mut child = quiet(&mut cmd).spawn().map_err(|e| Fail::Say(format!("Can't start Blender: {e}")))?;
        let shared = Arc::new(Shared { start: Mutex::new(Start::Waiting), started: Condvar::new(), waiting: Mutex::default() });
        let (stdin, stdout) = (child.stdin.take(), child.stdout.take().unwrap());
        let s = shared.clone();
        std::thread::spawn(move || listen(BufReader::new(stdout), &s));
        let own = Own { child: Mutex::new(child), stdin: Mutex::new(stdin), shared, log, path: Mutex::default() };
        Ok(Blender { name: name.into(), clean, own: Some(own), busy: Mutex::new(false), free: Condvar::new() })
    }

    /// The Blender window the user has open, reached through the usual Blender MCP add-on
    pub fn live() -> Self {
        Blender { name: "user".into(), clean: false, own: None, busy: Mutex::new(false), free: Condvar::new() }
    }

    pub fn is_live(&self) -> bool {
        self.own.is_none()
    }

    pub fn alive(&self) -> bool {
        self.own.as_ref().map_or(true, |o| matches!(o.child.lock().unwrap().try_wait(), Ok(None)))
    }

    pub fn is_busy(&self) -> bool {
        *self.busy.lock().unwrap()
    }

    /// What Blender said when it was ready: version, studioPort, tmp, recover
    pub fn hello(&self) -> Value {
        match self.own.as_ref().map(|o| o.shared.start.lock().unwrap()) {
            Some(s) => if let Start::Ready(v) = &*s { v.clone() } else { Value::Null },
            None => Value::Null,
        }
    }

    pub fn path(&self) -> String {
        self.own.as_ref().map(|o| o.path.lock().unwrap().clone()).unwrap_or_default()
    }

    pub fn tail(&self) -> String {
        let Some(o) = &self.own else { return String::new() };
        let text = String::from_utf8_lossy(&std::fs::read(&o.log).unwrap_or_default()).into_owned();
        let lines: Vec<&str> = text.lines().filter(|l| !l.contains("Saved") && !l.starts_with("Info: ")).collect();
        lines[lines.len().saturating_sub(8)..].join("\n")
    }

    pub fn call(&self, ctx: &Ctx, tool: &str, args: Value, seconds: f64) -> Res<Value> {
        let limit = Duration::from_secs_f64(seconds.clamp(1.0, 7200.0));
        if let Some(o) = &self.own {
            let start = o.shared.start.lock().unwrap();
            let (start, late) = o.shared.started.wait_timeout_while(start, Duration::from_secs(120), |s| matches!(s, Start::Waiting)).unwrap();
            if late.timed_out() {
                return say("Blender is taking over two minutes to start. Try again, or use session restart");
            }
            if matches!(*start, Start::Dead) {
                return say(format!("Blender quit while starting:\n{}", self.tail()));
            }
        }
        let _turn = {
            let busy = self.busy.lock().unwrap();
            let (mut busy, late) = self.free.wait_timeout_while(busy, limit, |b| *b).unwrap();
            if late.timed_out() {
                return say(format!("Blender '{}' is still busy with an earlier request. Wait, or use session restart", self.name));
            }
            *busy = true;
            Turn(self)
        };
        let out = match &self.own {
            Some(o) => o.ask(ctx, tool, args, limit)?,
            None => ask_live(tool, args, limit)?,
        };
        match out.get("error").and_then(Value::as_str) {
            Some(e) => say(e),
            None => Ok(out),
        }
    }

    pub fn last_checkpoint(&self) -> Option<PathBuf> {
        let tmp = PathBuf::from(self.hello()["tmp"].as_str()?);
        let blends = std::fs::read_dir(tmp).ok()?.flatten().filter_map(|d| std::fs::read_dir(d.path()).ok()).flatten().flatten().map(|f| f.path());
        blends.filter(|p| p.extension().is_some_and(|e| e == "blend")).max_by_key(|p| p.metadata().and_then(|m| m.modified()).ok())
    }

    pub fn kill(&self) {
        if let Some(o) = &self.own {
            let mut c = o.child.lock().unwrap();
            let _ = c.kill();
            let _ = c.wait();
        }
    }

    /// Asks it to save unsaved work and quit. Returns the recovery file, if it made one
    pub fn close(&self) -> Option<String> {
        let o = self.own.as_ref()?;
        let recover = self.hello()["recover"].as_str().map(String::from);
        o.stdin.lock().unwrap().take();
        let t = Instant::now();
        while self.alive() && t.elapsed() < Duration::from_secs(20) {
            std::thread::sleep(Duration::from_millis(10));
        }
        self.kill();
        let _ = std::fs::remove_file(&o.log);
        recover.filter(|p| Path::new(p).exists())
    }
}

fn listen(mut from: impl BufRead, s: &Shared) {
    let mut line = Vec::new();
    while matches!(from.read_until(b'\n', &mut line), Ok(n) if n > 0) {
        if let Some(at) = line.windows(MARK.len()).position(|w| w == MARK) {
            if let Ok(v) = serde_json::from_slice::<Value>(&line[at + MARK.len()..]) {
                if v.get("ready").is_some() {
                    *s.start.lock().unwrap() = Start::Ready(v);
                    s.started.notify_all();
                } else if let Some(tx) = v["id"].as_u64().and_then(|id| s.waiting.lock().unwrap().remove(&id)) {
                    let _ = tx.send(v);
                }
            }
        }
        line.clear();
    }
    let mut start = s.start.lock().unwrap();
    if matches!(*start, Start::Waiting) {
        *start = Start::Dead;
    }
    drop(start);
    s.started.notify_all();
    // -- Dropping the senders wakes everyone who still waits
    s.waiting.lock().unwrap().clear();
}

impl Own {
    fn send(&self, v: &Value) -> bool {
        let mut line = v.to_string().into_bytes();
        line.push(b'\n');
        self.stdin.lock().unwrap().as_mut().is_some_and(|i| i.write_all(&line).and_then(|_| i.flush()).is_ok())
    }

    fn ask(&self, ctx: &Ctx, tool: &str, args: Value, limit: Duration) -> Res<Value> {
        let id = number();
        let (tx, rx) = channel();
        self.shared.waiting.lock().unwrap().insert(id, tx);
        if !self.send(&json!({"id": id, "tool": tool, "args": args})) {
            self.shared.waiting.lock().unwrap().remove(&id);
            return Err(Fail::Crash);
        }
        let start = Instant::now();
        let (mut told, mut stopping) = (0, None::<Instant>);
        loop {
            match rx.recv_timeout(Duration::from_millis(100)) {
                Ok(v) => {
                    if let Some(p) = v["path"].as_str() {
                        *self.path.lock().unwrap() = p.into();
                    }
                    return Ok(v);
                }
                Err(RecvTimeoutError::Disconnected) => return Err(Fail::Crash),
                Err(RecvTimeoutError::Timeout) => {}
            }
            if ctx.stop() && stopping.is_none() {
                self.send(&json!({"cancel": id}));
                stopping = Some(Instant::now());
            }
            if start.elapsed() > limit || stopping.is_some_and(|t| t.elapsed() > Duration::from_secs(10)) {
                self.shared.waiting.lock().unwrap().remove(&id);
                return say(format!("No answer after {} s: a single Blender operation is taking very long. Call again to wait for it, or use session restart to go back to the last undo point", start.elapsed().as_secs()));
            }
            let s = start.elapsed().as_secs() / 5;
            if s > told {
                told = s;
                ctx.progress(&format!("Blender is working ({tool})"));
            }
        }
    }
}

fn ask_live(tool: &str, args: Value, limit: Duration) -> Res<Value> {
    let quoted = |s: &str| Value::String(s.into()).to_string(); // a JSON string is also a valid Python one
    let dir = scripts()?.to_string_lossy().into_owned();
    // -- Another version of these modules may still be loaded from an earlier chat
    let code = format!(
        "import sys, json\nd = {dir}\nif getattr(sys.modules.get('bmcp_tools'), 'HERE', d) != d:\n    sys.modules.pop('bmcp_tools', None)\n    sys.modules.pop('bl', None)\n\
         sys.path.insert(0, d)\ntry:\n    import bmcp_tools as t\nfinally:\n    sys.path.pop(0)\nt.State.live = True\nt.State.path = bpy.data.filepath\n\
         try:\n    r = t.TOOLS[{tool}](**json.loads({args})) or {{}}\nexcept t.Fail as e:\n    r = {{'error': str(e)}}\nprint('BMCP' + json.dumps(r))",
        dir = quoted(&dir), tool = quoted(tool), args = quoted(&args.to_string()));
    let gone = || Fail::Say("Can't reach the user's Blender. It needs to be open with the MCP for Blender add-on running".into());
    let mut c = std::net::TcpStream::connect_timeout(&([127, 0, 0, 1], 9876).into(), Duration::from_secs(3)).map_err(|_| gone())?;
    c.set_read_timeout(Some(limit))?;
    c.write_all(json!({"type": "execute_code", "params": {"code": code}}).to_string().as_bytes())?;
    let (mut data, mut part) = (Vec::new(), vec![0; 1 << 16]);
    let got: Value = loop {
        let n = c.read(&mut part).map_err(|_| Fail::Say(format!("The user's Blender didn't answer in {} s", limit.as_secs())))?;
        if n == 0 {
            return say("The user's Blender closed the connection");
        }
        data.extend_from_slice(&part[..n]);
        if data.last() == Some(&b'}') || data.ends_with(b"\n") {
            if let Ok(v) = serde_json::from_slice(&data) {
                break v;
            }
        }
    };
    let text = got["result"]["result"].as_str().unwrap_or_default();
    match text.split_once("BMCP{").and_then(|(_, r)| serde_json::from_str(format!("{{{r}").trim()).ok()) {
        Some(v) => Ok(v),
        None => say(format!("The user's Blender returned an error: {}", got.to_string().chars().take(800).collect::<String>())),
    }
}
