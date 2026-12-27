//! Small things the standard library doesn't have.

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::OnceLock;
use std::time::Instant;

#[derive(Debug, Clone)]
pub enum Fail {
    /// Shown to the agent as is
    Say(String),
    Crash,
}

pub type Res<T> = Result<T, Fail>;

pub fn say<T>(text: impl Into<String>) -> Res<T> {
    Err(Fail::Say(text.into()))
}

impl From<std::io::Error> for Fail {
    fn from(e: std::io::Error) -> Self {
        Fail::Say(e.to_string())
    }
}

impl std::fmt::Display for Fail {
    fn fmt(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
        f.write_str(match self {
            Fail::Say(s) => s,
            Fail::Crash => "Blender crashed",
        })
    }
}

type Notify = Box<dyn Fn(f64, &str) + Send + Sync>;

/// One tool call: whether the client cancelled it, and how to tell it about progress
pub struct Ctx {
    pub cancelled: AtomicBool,
    pub started: Instant,
    notify: Notify,
}

impl Ctx {
    pub fn new(notify: Notify) -> Self {
        Ctx { cancelled: AtomicBool::new(false), started: Instant::now(), notify }
    }

    pub fn quiet() -> Self {
        Self::new(Box::new(|_, _| {}))
    }

    pub fn stop(&self) -> bool {
        self.cancelled.load(Ordering::Relaxed)
    }

    /// Progress is always the seconds so far, so it only ever goes up, as MCP asks
    pub fn progress(&self, text: &str) {
        (self.notify)(self.started.elapsed().as_secs_f64(), text);
    }
}

pub fn home() -> PathBuf {
    let var = if cfg!(windows) { "USERPROFILE" } else { "HOME" };
    std::env::var_os(var).map(PathBuf::from).unwrap_or_else(std::env::temp_dir).join(".blender_bridge")
}

pub fn expand(path: &str) -> PathBuf {
    match path.strip_prefix("~/").or_else(|| path.strip_prefix("~\\")) {
        Some(rest) => home().parent().map(|h| h.join(rest)).unwrap_or_else(|| path.into()),
        None => path.into(),
    }
}

/// This run's own folder: the Python that Blender loads, logs and variants
pub fn folder() -> &'static Path {
    static DIR: OnceLock<PathBuf> = OnceLock::new();
    DIR.get_or_init(|| {
        let nanos = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map(|d| d.as_nanos()).unwrap_or(0);
        let dir = std::env::temp_dir().join(format!("blender_roblox_mcp_{}_{nanos}", std::process::id()));
        // -- create_dir fails if it exists, so nobody else can have prepared this folder
        #[cfg(unix)]
        let made = {
            use std::os::unix::fs::DirBuilderExt;
            std::fs::DirBuilder::new().mode(0o700).create(&dir)
        };
        #[cfg(not(unix))]
        let made = std::fs::create_dir(&dir);
        made.expect("can't create a temporary folder");
        dir
    })
}

/// The name of the folder this chat works in, so the user and other agents can tell its Blenders from theirs
pub fn project() -> String {
    let dir = std::env::var_os("CLAUDE_PROJECT_DIR").map(PathBuf::from).or_else(|| std::env::current_dir().ok()).unwrap_or_default();
    if Some(dir.as_path()) == home().parent() {
        return String::new();
    }
    dir.file_name().unwrap_or_default().to_string_lossy().into_owned()
}

pub fn number() -> u64 {
    static N: AtomicU64 = AtomicU64::new(0);
    N.fetch_add(1, Ordering::Relaxed) + 1
}

pub fn base64(data: &[u8]) -> String {
    const SET: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut out = String::with_capacity(data.len().div_ceil(3) * 4);
    for c in data.chunks(3) {
        let n = (c[0] as u32) << 16 | (*c.get(1).unwrap_or(&0) as u32) << 8 | *c.get(2).unwrap_or(&0) as u32;
        for i in 0..4 {
            out.push(if i <= c.len() { SET[(n >> (18 - 6 * i)) as usize & 63] as char } else { '=' });
        }
    }
    out
}

#[cfg(target_os = "macos")]
fn memory() -> u64 {
    extern "C" {
        fn sysctlbyname(name: *const u8, old: *mut u64, len: *mut usize, new: *const u8, new_len: usize) -> i32;
    }
    let (mut v, mut len) = (0u64, 8usize);
    // SAFETY: the name ends in NUL, and v and len describe an 8-byte buffer, which is what hw.memsize fills
    let r = unsafe { sysctlbyname(c"hw.memsize".as_ptr().cast(), &mut v, &mut len, std::ptr::null(), 0) };
    if r == 0 { v } else { 0 }
}

#[cfg(windows)]
fn memory() -> u64 {
    #[repr(C)]
    struct Status {
        length: u32,
        load: u32,
        values: [u64; 7],
    }
    #[link(name = "kernel32")]
    extern "system" {
        fn GlobalMemoryStatusEx(s: *mut Status) -> i32;
    }
    let mut s = Status { length: std::mem::size_of::<Status>() as u32, load: 0, values: [0; 7] };
    // SAFETY: s has the layout of MEMORYSTATUSEX and its length field is set
    if unsafe { GlobalMemoryStatusEx(&mut s) } != 0 { s.values[0] } else { 0 }
}

#[cfg(not(any(windows, target_os = "macos")))]
fn memory() -> u64 {
    let text = std::fs::read_to_string("/proc/meminfo").unwrap_or_default();
    text.split_whitespace().nth(1).and_then(|x| x.parse::<u64>().ok()).unwrap_or(0) * 1024
}

/// How many Blenders may work at once: about 2 GB and two cores each, so the computer stays usable
pub fn at_once() -> usize {
    static N: OnceLock<usize> = OnceLock::new();
    *N.get_or_init(|| {
        if let Some(n) = std::env::var("BLENDER_MCP_MAX").ok().and_then(|v| v.parse::<usize>().ok()) {
            return n.clamp(1, 32);
        }
        let gb = match memory() {
            0 => 8,
            b => ((b as f64) / (1u64 << 30) as f64).round() as usize,
        };
        let cores = std::thread::available_parallelism().map(|n| n.get()).unwrap_or(4);
        (cores / 2).min(gb.saturating_sub(2) / 2).clamp(1, 8)
    })
}

/// The Blenders this call may keep busy. Every chat runs its own server, so they share out at_once() through locked files:
/// the system unlocks those of a server that is killed
pub struct Share(Vec<std::fs::File>, usize);

impl Share {
    pub fn take(most: usize) -> Self {
        Self::of(&home().join("busy"), most)
    }

    fn of(dir: &Path, most: usize) -> Self {
        let _ = std::fs::create_dir_all(dir);
        let open = |i| std::fs::OpenOptions::new().create(true).truncate(false).write(true).open(dir.join(format!("{i}.lock"))).ok();
        Share((0..at_once()).filter_map(open).filter(|f| f.try_lock().is_ok()).take(most).collect(), most.min(at_once()))
    }

    /// At least one, so nobody has to wait for another chat
    pub fn size(&self) -> usize {
        self.0.len().max(1)
    }

    pub fn note(&self) -> &'static str {
        if self.size() < self.1 { " (other chats are using the rest)" } else { "" }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn chats_share_the_blenders() {
        let dir = folder().join("busy test");
        let first = Share::of(&dir, 99);
        assert_eq!((first.size(), first.note()), (at_once(), ""));
        let second = Share::of(&dir, 99);
        assert_eq!((second.size(), second.0.len()), (1, 0));
        drop(first);
        assert_eq!(Share::of(&dir, 99).size(), at_once());
    }

    #[test]
    fn base64_matches_the_standard() {
        for (a, b) in [("", ""), ("f", "Zg=="), ("fo", "Zm8="), ("foo", "Zm9v"), ("foobar", "Zm9vYmFy")] {
            assert_eq!(base64(a.as_bytes()), b);
        }
        assert_eq!(base64(&[0xff, 0xfe, 0xfd]), "//79");
    }

    #[test]
    fn some_blenders_are_always_allowed() {
        assert!(at_once() >= 1 && memory() > 0);
    }
}
