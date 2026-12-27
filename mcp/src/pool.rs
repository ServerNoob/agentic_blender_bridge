//! All the Blenders: named sessions, and spare ones for trying variants.

use crate::blender::Blender;
use crate::util::*;
use serde_json::{json, Value};
use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

const MAX_SESSIONS: usize = 6;

#[derive(Default)]
pub struct Pool {
    sessions: Mutex<Vec<(String, Arc<Blender>)>>,
    spare: Mutex<(Vec<Blender>, Option<Instant>)>,
    pub variants: Mutex<HashMap<String, HashMap<u64, PathBuf>>>,
}

/// A spare Blender that goes back to the pool by itself
pub struct Loan<'a>(&'a Pool, Option<Blender>);

impl std::ops::Deref for Loan<'_> {
    type Target = Blender;
    fn deref(&self) -> &Blender {
        self.1.as_ref().unwrap()
    }
}

impl Drop for Loan<'_> {
    fn drop(&mut self) {
        if let Some(b) = self.1.take().filter(|b| b.alive() && !b.is_busy()) {
            let mut s = self.0.spare.lock().unwrap();
            s.0.push(b);
            s.1 = Some(Instant::now());
        }
    }
}

impl Pool {
    pub fn list(&self) -> Vec<(String, Arc<Blender>)> {
        self.sessions.lock().unwrap().clone()
    }

    pub fn get(&self, name: &str) -> Res<Arc<Blender>> {
        let mut all = self.sessions.lock().unwrap();
        if let Some(i) = all.iter().position(|s| s.0 == name) {
            if !all[i].1.alive() {
                all[i].1 = revive(&all[i].1)?;
            }
            return Ok(all[i].1.clone());
        }
        let b = match name {
            "main" => Blender::start(name, None, false, true)?,
            n if is_window(n) => Blender::window(n)?,
            _ => {
                let open: Vec<&str> = all.iter().map(|s| s.0.as_str()).collect();
                return say(format!("No session named '{name}'. Open: {}. Make one with session action=new", if open.is_empty() { "none".into() } else { open.join(", ") }));
            }
        };
        all.push((name.into(), Arc::new(b)));
        Ok(all.last().unwrap().1.clone())
    }

    pub fn create(&self, name: &str, file: Option<&Path>, clean: bool) -> Res<Arc<Blender>> {
        let mut all = self.sessions.lock().unwrap();
        if is_window(name) || all.iter().any(|s| s.0 == name) {
            return say(format!("Session '{name}' already exists"));
        }
        if all.iter().filter(|s| !s.1.is_live()).count() >= MAX_SESSIONS {
            return say(format!("{MAX_SESSIONS} Blenders are open already. Close one first"));
        }
        let b = Arc::new(Blender::start(name, file, clean, true)?);
        all.push((name.into(), b.clone()));
        Ok(b)
    }

    pub fn restart(&self, name: &str) -> Res<Arc<Blender>> {
        let mut all = self.sessions.lock().unwrap();
        match all.iter().position(|s| s.0 == name) {
            Some(i) => {
                let old = all[i].1.clone();
                if old.is_live() && old.alive() {
                    return say("That's the user's own Blender: it can't be restarted from here");
                }
                // -- If it still answers, nothing has to be lost
                if old.alive() && !old.is_busy() {
                    if let Some(tmp) = old.hello()["tmp"].as_str() {
                        let dir = Path::new(tmp).join("cp_now");
                        let _ = std::fs::create_dir_all(&dir);
                        let _ = old.call(&Ctx::quiet(), "save_copy", json!({"file": dir.join("now.blend")}), 60.0);
                    }
                }
                all[i].1 = revive(&old)?;
                Ok(all[i].1.clone())
            }
            None => {
                drop(all);
                self.get(name)
            }
        }
    }

    pub fn remove(&self, name: &str) -> Res<Arc<Blender>> {
        let mut all = self.sessions.lock().unwrap();
        match all.iter().position(|s| s.0 == name) {
            Some(i) => Ok(all.remove(i).1),
            None => say(format!("No session named '{name}'")),
        }
    }

    pub fn borrow(&self) -> Res<Loan<'_>> {
        let mut s = self.spare.lock().unwrap();
        while let Some(b) = s.0.pop() {
            if b.alive() {
                return Ok(Loan(self, Some(b)));
            }
        }
        drop(s);
        Ok(Loan(self, Some(Blender::start("variant", None, true, false)?)))
    }

    /// Closes spare Blenders nobody used for five minutes
    pub fn reap(&self) {
        loop {
            std::thread::sleep(Duration::from_secs(30));
            let idle = {
                let mut s = self.spare.lock().unwrap();
                if s.1.is_some_and(|t| t.elapsed() > Duration::from_secs(300)) { std::mem::take(&mut s.0) } else { vec![] }
            };
            for b in idle {
                b.close();
            }
        }
    }

    pub fn close_all(&self) {
        let spare = std::mem::take(&mut self.spare.lock().unwrap().0);
        let all = std::mem::take(&mut *self.sessions.lock().unwrap());
        std::thread::scope(|s| {
            for b in &spare {
                s.spawn(move || b.close());
            }
            for (_, b) in &all {
                s.spawn(move || b.close());
            }
        });
    }
}

/// Whether a session name means a window the user has open
pub fn is_window(name: &str) -> bool {
    name == "user" || name.starts_with("user:")
}

/// A new Blender in place of a dead or stuck one, with the scene from its last undo point
fn revive(old: &Blender) -> Res<Arc<Blender>> {
    if old.is_live() {
        return Ok(Arc::new(Blender::window(&old.name)?));
    }
    old.kill();
    let new = Blender::start(&old.name, None, old.clean, true)?;
    if let Some(file) = old.last_checkpoint() {
        new.call(&Ctx::quiet(), "restore", json!({"file": file, "path": old.path()}), 120.0)?;
    }
    if let Some(tmp) = old.hello()["tmp"].as_str().filter(|t| t.contains("blender_mcp_")) {
        let _ = std::fs::remove_dir_all(tmp);
    }
    old.close();
    Ok(Arc::new(new))
}

/// Runs jobs 0..count on spare Blenders, `wide` at a time, and returns the results in order
pub fn spread<T: Send>(wide: usize, count: usize, job: impl Fn(usize) -> T + Sync) -> Vec<T> {
    let next = std::sync::atomic::AtomicUsize::new(0);
    let done: Mutex<Vec<(usize, T)>> = Mutex::default();
    std::thread::scope(|s| {
        for _ in 0..wide.min(count) {
            s.spawn(|| loop {
                let i = next.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
                if i >= count {
                    break;
                }
                let r = job(i);
                done.lock().unwrap().push((i, r));
            });
        }
    });
    let mut done = done.into_inner().unwrap();
    done.sort_by_key(|d| d.0);
    done.into_iter().map(|d| d.1).collect()
}

pub fn text(v: &Value) -> &str {
    v["text"].as_str().unwrap_or_default()
}
