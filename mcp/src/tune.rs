//! Finds the numbers that make a script's model match a reference best: CMA-ES, spread over several Blenders.

use crate::pool::{spread, text, Loan, Pool};
use crate::util::*;
use serde_json::{json, Map, Value};
use std::sync::Mutex;
use std::time::Instant;

pub struct Param {
    pub name: String,
    low: f64,
    high: f64,
    start: f64,
}

impl Param {
    fn at(&self, x: f64) -> f64 {
        let v = self.low + (self.high - self.low) * x.clamp(0.0, 1.0);
        // -- Five digits are plenty, and read better in the script the agent keeps
        let digits = 10f64.powi(4 - (self.high - self.low).abs().log10().floor() as i32);
        (v * digits).round() / digits
    }
}

pub fn params(v: &Value) -> Res<Vec<Param>> {
    let Some(map) = v.as_object().filter(|m| !m.is_empty() && m.len() <= 20) else { return say("params needs 1 to 20 entries like {\"width\": [0.5, 2]}") };
    map.iter().map(|(name, r)| {
        let n: Vec<f64> = r.as_array().into_iter().flatten().filter_map(Value::as_f64).collect();
        match n[..] {
            [low, high] if low < high => Ok(Param { name: name.clone(), low, high, start: (low + high) / 2.0 }),
            [low, high, start] if low < high && (low..=high).contains(&start) => Ok(Param { name: name.clone(), low, high, start }),
            _ => say(format!("params.{name} must be [low, high] or [low, high, start], with low < high")),
        }
    }).collect()
}

/// xorshift64*, seeded the same every time so a run can be repeated
struct Rng(u64);

impl Rng {
    fn unit(&mut self) -> f64 {
        self.0 ^= self.0 >> 12;
        self.0 ^= self.0 << 25;
        self.0 ^= self.0 >> 27;
        (self.0.wrapping_mul(0x2545_F491_4F6C_DD1D) >> 11) as f64 / (1u64 << 53) as f64
    }
    fn normal(&mut self) -> f64 {
        (-2.0 * (1.0 - self.unit()).ln()).sqrt() * (std::f64::consts::TAU * self.unit()).cos()
    }
    /// Points that cover every parameter's whole range evenly (Latin hypercube)
    fn cover(&mut self, count: usize, dims: usize) -> Vec<Vec<f64>> {
        let mut out = vec![vec![0.0; dims]; count];
        for d in 0..dims {
            let mut slot: Vec<usize> = (0..count).collect();
            for i in (1..count).rev() {
                slot.swap(i, (self.unit() * (i + 1) as f64) as usize);
            }
            for (o, s) in out.iter_mut().zip(slot) {
                o[d] = (s as f64 + self.unit()) / count as f64;
            }
        }
        out
    }
}

/// Eigenvalues and vectors (columns) of a small symmetric matrix, by Jacobi rotations
fn eigen(mut a: Vec<Vec<f64>>) -> (Vec<f64>, Vec<Vec<f64>>) {
    let n = a.len();
    let mut v: Vec<Vec<f64>> = (0..n).map(|i| (0..n).map(|j| (i == j) as u8 as f64).collect()).collect();
    for _ in 0..60 {
        let off: f64 = (0..n).flat_map(|i| (0..i).map(move |j| (i, j))).map(|(i, j)| a[i][j] * a[i][j]).sum();
        if off < 1e-22 {
            break;
        }
        for p in 0..n {
            for q in p + 1..n {
                if a[p][q].abs() < 1e-300 {
                    continue;
                }
                let theta = (a[q][q] - a[p][p]) / (2.0 * a[p][q]);
                let t = (if theta >= 0.0 { 1.0 } else { -1.0 }) / (theta.abs() + (theta * theta + 1.0).sqrt());
                let c = 1.0 / (t * t + 1.0).sqrt();
                let s = t * c;
                for r in a.iter_mut().chain(v.iter_mut()) {
                    (r[p], r[q]) = (c * r[p] - s * r[q], s * r[p] + c * r[q]);
                }
                for k in 0..n {
                    (a[p][k], a[q][k]) = (c * a[p][k] - s * a[q][k], s * a[p][k] + c * a[q][k]);
                }
            }
        }
    }
    ((0..n).map(|i| a[i][i]).collect(), v)
}

/// Covariance matrix adaptation (Hansen's tutorial, arXiv 1604.00772): learns which numbers matter and how they depend on each other
struct Cma {
    lambda: usize,
    weights: Vec<f64>,
    mu_eff: f64,
    mean: Vec<f64>,
    sigma: f64,
    path_c: Vec<f64>,
    path_s: Vec<f64>,
    cov: Vec<Vec<f64>>,
    axes: Vec<Vec<f64>>,
    scale: Vec<f64>,
    generation: i32,
}

impl Cma {
    fn new(mean: Vec<f64>, sigma: f64, lambda: usize) -> Self {
        let n = mean.len();
        let raw: Vec<f64> = (1..=lambda / 2).map(|i| (lambda as f64 / 2.0 + 0.5).ln() - (i as f64).ln()).collect();
        let sum: f64 = raw.iter().sum();
        let weights: Vec<f64> = raw.iter().map(|w| w / sum).collect();
        let unit: Vec<Vec<f64>> = (0..n).map(|i| (0..n).map(|j| (i == j) as u8 as f64).collect()).collect();
        Cma { lambda, mu_eff: 1.0 / weights.iter().map(|w| w * w).sum::<f64>(), weights, mean, sigma, path_c: vec![0.0; n], path_s: vec![0.0; n],
              cov: unit.clone(), axes: unit, scale: vec![1.0; n], generation: 0 }
    }

    fn ask(&self, rng: &mut Rng) -> Vec<Vec<f64>> {
        let n = self.mean.len();
        (0..self.lambda).map(|_| {
            let z: Vec<f64> = (0..n).map(|i| rng.normal() * self.scale[i]).collect();
            (0..n).map(|i| self.mean[i] + self.sigma * (0..n).map(|j| self.axes[i][j] * z[j]).sum::<f64>()).collect()
        }).collect()
    }

    /// points: best first
    fn tell(&mut self, points: &[Vec<f64>]) {
        let nn = self.mean.len();
        let (n, m) = (nn as f64, self.mu_eff);
        let cc = (4.0 + m / n) / (n + 4.0 + 2.0 * m / n);
        let cs = (m + 2.0) / (n + m + 5.0);
        let c1 = 2.0 / ((n + 1.3).powi(2) + m);
        let cmu = (1.0 - c1).min(2.0 * (m - 2.0 + 1.0 / m) / ((n + 2.0).powi(2) + m));
        let damp = 1.0 + 2.0 * (((m - 1.0) / (n + 1.0)).sqrt() - 1.0).max(0.0) + cs;
        let chi = n.sqrt() * (1.0 - 1.0 / (4.0 * n) + 1.0 / (21.0 * n * n));
        let old = self.mean.clone();
        self.generation += 1;
        self.mean = (0..nn).map(|i| self.weights.iter().zip(points).map(|(w, p)| w * p[i]).sum()).collect();
        let y: Vec<f64> = (0..nn).map(|i| (self.mean[i] - old[i]) / self.sigma).collect();
        // -- C^(-1/2) y, through the axes
        let z: Vec<f64> = (0..nn).map(|j| (0..nn).map(|i| self.axes[i][j] * y[i]).sum::<f64>() / self.scale[j]).collect();
        for i in 0..nn {
            let w: f64 = (0..nn).map(|j| self.axes[i][j] * z[j]).sum();
            self.path_s[i] = (1.0 - cs) * self.path_s[i] + (cs * (2.0 - cs) * m).sqrt() * w;
        }
        let len = self.path_s.iter().map(|x| x * x).sum::<f64>().sqrt();
        let steady = len / (1.0 - (1.0 - cs).powi(2 * self.generation)).sqrt() / chi < 1.4 + 2.0 / (n + 1.0);
        for i in 0..nn {
            self.path_c[i] = (1.0 - cc) * self.path_c[i] + if steady { (cc * (2.0 - cc) * m).sqrt() * y[i] } else { 0.0 };
        }
        let lost = if steady { 0.0 } else { c1 * cc * (2.0 - cc) };
        for i in 0..nn {
            for j in 0..nn {
                let many: f64 = self.weights.iter().zip(points).map(|(w, p)| w * (p[i] - old[i]) * (p[j] - old[j])).sum::<f64>() / self.sigma.powi(2);
                self.cov[i][j] = (1.0 - c1 - cmu + lost) * self.cov[i][j] + c1 * self.path_c[i] * self.path_c[j] + cmu * many;
            }
        }
        self.sigma = (self.sigma * ((cs / damp) * (len / chi - 1.0)).exp()).min(0.5);
        let (values, axes) = eigen(self.cov.clone());
        self.scale = values.iter().map(|v| v.max(1e-14).sqrt()).collect();
        self.axes = axes;
    }

    fn done(&self) -> bool {
        self.sigma * self.scale.iter().cloned().fold(0.0, f64::max) < 0.0015
    }
}

/// One spare Blender per worker, set up with the scene, the script and the references
pub fn tune(pool: &Pool, ctx: &Ctx, main: &crate::blender::Blender, a: &Map<String, Value>) -> Res<Value> {
    let ps = params(&a["params"])?;
    let script = a["script"].as_str().unwrap_or_default();
    let seconds = a.get("seconds").and_then(Value::as_f64).unwrap_or(30.0).clamp(3.0, 600.0);
    let get = |k: &str| a.get(k).cloned().unwrap_or(Value::Null);
    let values = |x: &[f64]| -> Value { ps.iter().zip(x).map(|(p, x)| (p.name.clone(), json!(p.at(*x)))).collect::<Map<_, _>>().into() };
    let base = folder().join(format!("tune{}.blend", number()));
    main.call(ctx, "save_copy", json!({"file": base}), 120.0)?;
    ctx.progress("Starting Blenders");
    let setup = json!({"base": base, "script": script, "reference": get("reference"), "target": get("target"), "flat": get("flat")});
    let share = Share::take(at_once());
    let ready: Vec<Res<Loan>> = spread(share.size(), share.size(), |_| {
        let b = pool.borrow()?;
        b.call(ctx, "tune_setup", setup.clone(), 120.0)?;
        Ok(b)
    });
    let team: Vec<Mutex<Loan>> = ready.into_iter().collect::<Res<Vec<_>>>()?.into_iter().map(Mutex::new).collect();

    let begin = Instant::now();
    let error: Mutex<Option<String>> = Mutex::default();
    let tried = std::sync::atomic::AtomicUsize::new(0);
    let score = |points: &[Vec<f64>]| -> Vec<f64> {
        let next = std::sync::atomic::AtomicUsize::new(0);
        let out: Vec<Mutex<f64>> = points.iter().map(|_| Mutex::new(f64::NEG_INFINITY)).collect();
        std::thread::scope(|s| {
            for b in &team {
                s.spawn(|| loop {
                    let i = next.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
                    if i >= points.len() || ctx.stop() || begin.elapsed().as_secs_f64() > seconds * 1.5 {
                        break;
                    }
                    // -- Outside its range a number is clamped, and the further out the worse
                    let far: f64 = points[i].iter().map(|x| (x - x.clamp(0.0, 1.0)).powi(2)).sum();
                    match b.lock().unwrap().call(ctx, "tune_try", json!({"values": values(&points[i])}), 60.0) {
                        Ok(v) => {
                            *out[i].lock().unwrap() = v["score"].as_f64().unwrap_or(f64::NEG_INFINITY) - far;
                            tried.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
                        }
                        Err(e) => { error.lock().unwrap().get_or_insert(e.to_string()); }
                    }
                });
            }
        });
        out.into_iter().map(|m| m.into_inner().unwrap()).collect()
    };

    let n = ps.len();
    let mut rng = Rng(0x9E37_79B9_7F4A_7C15);
    let start: Vec<f64> = ps.iter().map(|p| (p.start - p.low) / (p.high - p.low)).collect();
    let mut points = vec![start.clone()];
    points.extend(rng.cover((6 + 3 * n).max(team.len() * 4), n));
    let scores = score(&points);
    let first = scores[0];
    let mut ranked: Vec<(f64, Vec<f64>)> = scores.into_iter().zip(points).collect();
    ranked.sort_by(|a, b| b.0.total_cmp(&a.0));
    let mut best = ranked[0].clone();
    if best.0 == f64::NEG_INFINITY {
        return say(format!("The script failed for every value tried. First error:\n{}", error.into_inner().unwrap().unwrap_or("stopped before any result".into())));
    }
    let good = if a.get("reference").is_some_and(|r| !r.is_null()) { 0.992 } else { f64::INFINITY };
    let mut lambda = (4 + (3.0 * (n as f64).ln()) as usize).max(6).next_multiple_of(team.len());
    // -- When one search settles, the next starts from another good point with more tries per step
    'all: for round in 0..6 {
        let from = ranked.iter().filter(|r| r.0 > f64::NEG_INFINITY).nth(round).unwrap_or(&best).1.clone();
        let mut cma = Cma::new(from, 0.18, lambda);
        let (mut top, mut still) = (f64::NEG_INFINITY, 0);
        while !cma.done() && still < 12 + n {
            if ctx.stop() || begin.elapsed().as_secs_f64() > seconds || best.0 >= good {
                break 'all;
            }
            let points = cma.ask(&mut rng);
            let mut got: Vec<(f64, Vec<f64>)> = score(&points).into_iter().zip(points).collect();
            got.sort_by(|a, b| b.0.total_cmp(&a.0));
            still = if got[0].0 > top + 1e-4 { 0 } else { still + 1 };
            top = top.max(got[0].0);
            if got[0].0 > best.0 {
                best = got[0].clone();
            }
            cma.tell(&got.into_iter().map(|g| g.1).collect::<Vec<_>>());
            ctx.progress(&format!("Best so far {:.3} after {} tries", best.0, tried.load(std::sync::atomic::Ordering::Relaxed)));
        }
        lambda = (lambda * 2).min(48);
    }
    let took = begin.elapsed().as_secs_f64();
    drop(team);
    let _ = std::fs::remove_file(&base);
    if ctx.stop() {
        return say("Cancelled");
    }
    let mut out = main.call(ctx, "run", json!({"code": script, "params": values(&best.1), "label": "tune"}), 180.0)?;
    let mut lines = vec![format!("Tried {} versions in {took:.0} s on {} Blenders{}. Score {} -> {:.3}", tried.into_inner(), share.size(), share.note(), if first.is_finite() { format!("{first:.3}") } else { "failed".into() }, best.0)];
    for (p, x) in ps.iter().zip(&best.1) {
        let edge = if *x < 0.01 { " (at the low end: try a lower one)" } else if *x > 0.99 { " (at the high end: try a higher one)" } else { "" };
        lines.push(format!("  {} = {}{edge}", p.name, p.at(*x)));
    }
    lines.push("Applied to the scene as one step (session undo takes it back):".into());
    lines.push(text(&out).into());
    if good.is_finite() {
        let seen = main.call(ctx, "compare", json!({"reference": get("reference"), "target": get("target"), "flat": get("flat")}), 180.0)?;
        lines.push(text(&seen).into());
        out["images"] = seen["images"].clone();
    }
    out["text"] = lines.join("\n").into();
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn search(n: usize, f: impl Fn(&[f64]) -> f64) -> (f64, usize) {
        let mut rng = Rng(7);
        let mut cma = Cma::new(vec![0.5; n], 0.2, 12);
        let (mut best, mut tries) = (f64::INFINITY, 0);
        while !cma.done() && tries < 20_000 {
            let mut p = cma.ask(&mut rng);
            tries += p.len();
            p.sort_by(|a, b| f(a).total_cmp(&f(b)));
            best = best.min(f(&p[0]));
            cma.tell(&p);
        }
        (best, tries)
    }

    #[test]
    fn finds_the_bottom_of_a_bowl() {
        let (best, tries) = search(5, |x| x.iter().enumerate().map(|(i, v)| (v - 0.1 * i as f64 - 0.2).powi(2)).sum());
        assert!(best < 1e-4 && tries < 1500, "{best} {tries}");
    }

    #[test]
    fn follows_numbers_that_depend_on_each_other() {
        // Rosenbrock's valley, scaled into the unit square
        let (best, _) = search(2, |x| { let (a, b) = (x[0] * 2.0, x[1] * 2.0); (1.0 - a).powi(2) + 100.0 * (b - a * a).powi(2) });
        assert!(best < 1e-3, "{best}");
    }

    #[test]
    fn eigen_rebuilds_the_matrix() {
        let a = vec![vec![4.0, 1.0, 0.5], vec![1.0, 3.0, -0.7], vec![0.5, -0.7, 2.0]];
        let (w, v) = eigen(a.clone());
        for i in 0..3 {
            for j in 0..3 {
                let x: f64 = (0..3).map(|k| v[i][k] * w[k] * v[j][k]).sum();
                assert!((x - a[i][j]).abs() < 1e-9);
            }
        }
    }

    #[test]
    fn values_are_rounded_and_stay_in_range() {
        let p = &params(&json!({"w": [0.5, 2.0]})).unwrap()[0];
        assert_eq!((p.at(-3.0), p.at(9.0), p.at(0.5)), (0.5, 2.0, 1.25));
        assert!(params(&json!({"w": [2, 1]})).is_err() && params(&json!({})).is_err());
    }
}
