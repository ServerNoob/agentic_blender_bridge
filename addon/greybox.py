# Detects meshes that are plain rectangular boxes so Studio can show them as Parts

import numpy as np

MAX_TRIS = 48


class Candidate:
    __slots__ = ("pts", "tris", "slots")


def candidate(raw):
    # -- Mesh-level check: exactly 8 distinct corners (Roblox axes, object space)
    if raw is None or raw.tri_count > MAX_TRIS:
        return None
    pos = np.asarray(raw.pos, np.float64)
    if len(pos) < 8:
        return None
    span = float(np.ptp(pos, axis=0).max()) if len(pos) else 0.0
    if span <= 1e-9:
        return None
    q = np.round(pos / (span * 1e-5)).astype(np.int64)
    uniq, inv = np.unique(q, axis=0, return_inverse=True)
    if len(uniq) != 8:
        return None
    inv = inv.reshape(-1)
    pts = np.zeros((8, 3), np.float64)
    np.add.at(pts, inv, pos)
    pts /= np.bincount(inv, minlength=8)[:, None]
    c = Candidate()
    c.pts = pts
    c.tris = inv[raw.loop_vert[raw.tri_loops]]
    c.slots = np.asarray(raw.tri_mat, np.int64)
    return c


def fit(cand, pos, lin):
    # -- World-space check (catches skew from transforms); returns (center, rot rows, size, slot) or None
    W = cand.pts @ lin.T + pos
    a, b, c = W[cand.tris[:, 0]], W[cand.tris[:, 1]], W[cand.tris[:, 2]]
    n = np.cross(b - a, c - a)
    area = np.linalg.norm(n, axis=1) * 0.5
    span = float(np.ptp(W, axis=0).max())
    if span <= 1e-9:
        return None
    keep = area > (span * span) * 1e-9
    if not keep.any():
        return None
    unit = n[keep] / (2.0 * area[keep])[:, None]
    axes = []
    for u in unit:
        for ax in axes:
            if abs(float(u @ ax)) > 0.9999:
                break
        else:
            axes.append(u)
            if len(axes) > 3:
                return None
    if len(axes) != 3:
        return None
    for i in range(3):
        for j in range(i + 1, 3):
            if abs(float(axes[i] @ axes[j])) > 1e-4:
                return None
    tol = span * 1e-4 + 1e-7
    lo, hi = [], []
    for ax in axes:
        p = W @ ax
        l, h = float(p.min()), float(p.max())
        if h - l <= tol:
            return None
        near_lo = np.abs(p - l) <= tol
        near_hi = np.abs(p - h) <= tol
        if not np.all(near_lo | near_hi) or near_lo.sum() != 4 or near_hi.sum() != 4:
            return None
        lo.append(l)
        hi.append(h)
    ext = [hi[i] - lo[i] for i in range(3)]
    cent = (a + b + c)[keep] / 3.0
    kept_area = area[keep]
    for i, ax in enumerate(axes):
        # -- Both faces along each axis must be fully covered
        par = np.abs(unit @ ax) > 0.9999
        side = cent @ ax
        face = ext[(i + 1) % 3] * ext[(i + 2) % 3]
        for v in (lo[i], hi[i]):
            on = par & (np.abs(side - v) <= tol)
            if abs(float(kept_area[on].sum()) - face) > face * 0.01:
                return None
    # -- Order/sign axes to follow the object's own axes, then keep the frame right-handed
    obj = lin / np.maximum(np.linalg.norm(lin, axis=0), 1e-12)
    order, used = [], set()
    for j in range(3):
        best, bi, bs = -1.0, 0, 1.0
        for i in range(3):
            if i in used:
                continue
            d = float(obj[:, j] @ axes[i])
            if abs(d) > best:
                best, bi, bs = abs(d), i, (1.0 if d >= 0 else -1.0)
        used.add(bi)
        order.append((bi, bs))
    cols = [axes[i] * s for i, s in order]
    size = [ext[i] for i, _ in order]
    R = np.stack(cols, axis=1)
    if np.linalg.det(R) < 0:
        R[:, 2] *= -1.0
    center = sum(axes[i] * (lo[i] + hi[i]) * 0.5 for i in range(3))
    slots = cand.slots[keep]
    per = np.bincount(slots, weights=kept_area, minlength=int(slots.max()) + 1)
    return center, R, size, int(per.argmax())
