//! One Blender: a windowless process of ours, or a window the user has open.

use crate::util::*;
use serde_json::{json, Value};
use std::collections::HashMap;
use std::io::{BufRead, BufReader, Read, Write};
use std::net::{Shutdown, TcpStream};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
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
    /// False once Blender has gone
    open: AtomicBool,
}

pub struct Blender {
    pub name: String,
    pub clean: bool,
    to: To,
    /// Where requests are written
    input: Mutex<Option<Box<dyn Write + Send>>>,
    shared: Arc<Shared>,
    path: Mutex<String>,
    busy: Mutex<bool>,
    free: Condvar,
    /// Whether the agent has been told how Studio finds this one
    told: AtomicBool,
}

enum To {
    Process { child: Mutex<Child>, log: PathBuf },
    /// The user's window, through the BlenderBridge add-on
    Window(TcpStream),
}

/// A Blender window the add-on told us about, in a file only this user can read
pub struct Window {
    pub pid: u64,
    port: u16,
    key: String,
    pub file: String,
}

impl Window {
    pub fn label(&self) -> String {
        format!("user:{} ({})", self.pid, if self.file.is_empty() { "not saved yet" } else { &self.file })
    }
}

/// Every window that answers, with its connection
pub fn windows() -> Vec<(Window, TcpStream)> {
    let files = std::fs::read_dir(home().join("windows")).into_iter().flatten().flatten().map(|f| f.path());
    let mut all: Vec<_> = files.filter(|p| p.extension().is_some_and(|e| e == "json")).filter_map(|p| {
        let v: Value = serde_json::from_slice(&std::fs::read(&p).ok()?).ok()?;
        let w = Window { pid: v["pid"].as_u64()?, port: v["port"].as_u64()?.try_into().ok()?, key: v["key"].as_str()?.into(), file: v["file"].as_str()?.into() };
        match TcpStream::connect_timeout(&([127, 0, 0, 1], w.port).into(), Duration::from_secs(3)) {
            Ok(c) => Some((w, c)),
            Err(e) => {
                // -- Refused: left behind by a Blender that crashed. A busy one is only slow
                if e.kind() == std::io::ErrorKind::ConnectionRefused {
                    let _ = std::fs::remove_file(&p);
                }
                None
            }
        }
    }).collect();
    all.sort_by_key(|w| w.0.pid);
    all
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
        let options = json!({"bridge": !clean, "recover": if recover { json!(home().join("recovered")) } else { Value::Null }, "name": name, "project": project(),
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
        let (stdin, stdout) = (child.stdin.take().unwrap(), child.stdout.take().unwrap());
        Ok(Self::on(name, clean, To::Process { child: Mutex::new(child), log }, Box::new(stdin), stdout))
    }

    fn on(name: &str, clean: bool, to: To, input: Box<dyn Write + Send>, output: impl Read + Send + 'static) -> Self {
        let shared = Arc::new(Shared { start: Mutex::new(Start::Waiting), started: Condvar::new(), waiting: Mutex::default(), open: AtomicBool::new(true) });
        let s = shared.clone();
        std::thread::spawn(move || listen(BufReader::new(output), &s));
        Blender { name: name.into(), clean, to, input: Mutex::new(Some(input)), shared, path: Mutex::default(), busy: Mutex::new(false), free: Condvar::new(), told: AtomicBool::new(false) }
    }

    /// A window the user has open. The name is "user", or "user:" and its process id when there are several
    pub fn window(name: &str) -> Res<Self> {
        let mut found = windows();
        if let Some(pid) = name.strip_prefix("user:") {
            found.retain(|w| w.0.pid.to_string() == pid);
        }
        if found.len() > 1 {
            return say(format!("Several Blender windows are open. Pass one of these as session: {}", found.iter().map(|w| w.0.label()).collect::<Vec<_>>().join(", ")));
        }
        let Some((w, mut c)) = found.pop() else {
            return say("No open Blender window found. The user needs Blender open with the BlenderBridge add-on 1.5 or newer, and 'Let Agents Work in This Window' on in its preferences. \
                        To put a model from another session in a window, use session show");
        };
        let _ = c.set_nodelay(true);
        let hello = json!({"key": w.key, "name": name, "project": project(), "python": scripts()?});
        c.write_all(format!("{hello}\n").as_bytes())?;
        Ok(Self::on(name, false, To::Window(c.try_clone()?), Box::new(c.try_clone()?), c))
    }

    pub fn is_live(&self) -> bool {
        matches!(self.to, To::Window(_))
    }

    pub fn alive(&self) -> bool {
        // -- A crashing process stops talking a moment before it's gone
        self.shared.open.load(Ordering::Relaxed) && self.running()
    }

    fn running(&self) -> bool {
        match &self.to {
            To::Process { child, .. } => matches!(child.lock().unwrap().try_wait(), Ok(None)),
            To::Window(_) => true,
        }
    }

    pub fn is_busy(&self) -> bool {
        *self.busy.lock().unwrap()
    }

    /// What Blender said when it was ready: version, studioPort, tmp, recover
    pub fn hello(&self) -> Value {
        if let Start::Ready(v) = &*self.shared.start.lock().unwrap() { v.clone() } else { Value::Null }
    }

    /// How Studio finds exactly this one, when it can be previewed there. Other chats have a "main" too
    pub fn studio(&self) -> Option<String> {
        let hello = self.hello();
        let port = hello["studioPort"].as_u64()?;
        Some(hello["instance"].as_str().map_or(format!("port = {port}"), |i| format!("instance = \"{i}\"")))
    }

    /// What the agent has to know once about this Blender
    pub fn news(&self) -> String {
        if self.told.swap(true, Ordering::Relaxed) {
            return String::new();
        }
        let mut out = self.studio().map(|s| format!("\nTo preview this in Studio: connect {{ {s} }}")).unwrap_or_default();
        let hello = self.hello();
        let others: Vec<&str> = hello["others"].as_array().into_iter().flatten().filter_map(Value::as_str).collect();
        if !others.is_empty() {
            out += &format!("\nAnother agent also works in this window ({}). Ask the user whether that's intended before you change anything", others.join(", "));
        }
        out
    }

    pub fn path(&self) -> String {
        self.path.lock().unwrap().clone()
    }

    pub fn tail(&self) -> String {
        let To::Process { log, .. } = &self.to else { return String::new() };
        let text = String::from_utf8_lossy(&std::fs::read(log).unwrap_or_default()).into_owned();
        let lines: Vec<&str> = text.lines().filter(|l| !l.contains("Saved") && !l.starts_with("Info: ")).collect();
        lines[lines.len().saturating_sub(8)..].join("\n")
    }

    pub fn call(&self, ctx: &Ctx, tool: &str, args: Value, seconds: f64) -> Res<Value> {
        let limit = Duration::from_secs_f64(seconds.clamp(1.0, 7200.0));
        {
            let start = self.shared.start.lock().unwrap();
            let (start, late) = self.shared.started.wait_timeout_while(start, Duration::from_secs(if self.is_live() { 30 } else { 120 }), |s| matches!(s, Start::Waiting)).unwrap();
            match (&*start, self.is_live()) {
                (Start::Dead, true) => return say("The user's Blender refused the connection or closed. Try again"),
                (Start::Dead, false) => return say(format!("Blender quit while starting:\n{}", self.tail())),
                (_, true) if late.timed_out() => return say("The user's Blender is open but doesn't answer: it's busy. Try again in a moment"),
                (_, false) if late.timed_out() => return say("Blender is taking over two minutes to start. Try again, or use session restart"),
                _ => {}
            }
        }
        let _turn = {
            let busy = self.busy.lock().unwrap();
            let (mut busy, late) = self.free.wait_timeout_while(busy, limit, |b| *b).unwrap();
            if late.timed_out() {
                return say(format!("Blender '{}' is still busy with an earlier request. Wait{}", self.name, self.or_restart()));
            }
            *busy = true;
            Turn(self)
        };
        let out = self.ask(ctx, tool, args, limit)?;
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
        if let To::Process { child, .. } = &self.to {
            let mut c = child.lock().unwrap();
            let _ = c.kill();
            let _ = c.wait();
        }
    }

    /// Asks it to save unsaved work and quit. Returns the recovery file, if it made one. The user's window just stays open
    pub fn close(&self) -> Option<String> {
        let log = match &self.to {
            To::Process { log, .. } => log,
            To::Window(c) => {
                let _ = c.shutdown(Shutdown::Both);
                return None;
            }
        };
        let recover = self.hello()["recover"].as_str().map(String::from);
        self.input.lock().unwrap().take();
        let t = Instant::now();
        while self.running() && t.elapsed() < Duration::from_secs(20) {
            std::thread::sleep(Duration::from_millis(10));
        }
        self.kill();
        let _ = std::fs::remove_file(log);
        recover.filter(|p| Path::new(p).exists())
    }

    fn or_restart(&self) -> &'static str {
        if self.is_live() { " for it" } else { ", or use session restart to go back to the last undo point" }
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
    s.open.store(false, Ordering::Relaxed);
    let mut start = s.start.lock().unwrap();
    if matches!(*start, Start::Waiting) {
        *start = Start::Dead;
    }
    drop(start);
    s.started.notify_all();
    // -- Dropping the senders wakes everyone who still waits
    s.waiting.lock().unwrap().clear();
}

impl Blender {
    fn send(&self, v: &Value) -> bool {
        let mut line = v.to_string().into_bytes();
        line.push(b'\n');
        self.input.lock().unwrap().as_mut().is_some_and(|i| i.write_all(&line).and_then(|_| i.flush()).is_ok())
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
                return say(format!("No answer after {} s: a single Blender operation is taking very long. Call again to wait{}", start.elapsed().as_secs(), self.or_restart()));
            }
            let s = start.elapsed().as_secs() / 5;
            if s > told {
                told = s;
                ctx.progress(&format!("Blender is working ({tool})"));
            }
        }
    }
}
