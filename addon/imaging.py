# Image loading, color-space conversion, resampling and PNG encoding (numpy only)

import os
import struct
import zlib

import numpy as np

MISSING_COLOR = (1.0, 0.0, 1.0, 1.0)
LINEAR_SPACES = {"Non-Color", "Raw", "Linear", "Linear Rec.709", "Linear Rec.2020", "Linear CIE-XYZ E",
                 "Linear FilmLight E-Gamut", "ACEScg", "ACES2065-1", "Linear ACES", "Linear ACEScg", "XYZ"}

_cache = {}


def srgb_to_linear(c):
    c = np.clip(c, 0.0, None)
    return np.where(c <= 0.04045, c / 12.92, ((c + 0.055) / 1.055) ** 2.4).astype(np.float32)


def linear_to_srgb(c):
    c = np.clip(c, 0.0, 1.0)
    return np.where(c <= 0.0031308, c * 12.92, 1.055 * np.power(c, 1.0 / 2.4) - 0.055).astype(np.float32)


def is_data_image(img):
    cs = img.colorspace_settings
    return bool(getattr(cs, "is_data", False)) or cs.name in {"Non-Color", "Raw", "Generic Data"}


def _needs_srgb_decode(img):
    # -- Byte images store display-encoded values; float images are already linear
    if img.is_float or is_data_image(img):
        return False
    return cs_name_is_linear(img.colorspace_settings.name) is False


def cs_name_is_linear(name):
    return name in LINEAR_SPACES or name.lower().startswith("linear")


def image_signature(img, version):
    try:
        size = tuple(img.size)
    except Exception:
        size = (0, 0)
    fp = img.filepath_raw or ""
    mtime = 0
    try:
        path = _abspath(img)
        if path and os.path.isfile(path):
            mtime = os.path.getmtime(path)
    except Exception:
        pass
    return (img.name, version, size, fp, mtime, img.colorspace_settings.name, img.alpha_mode, img.source,
            bool(img.packed_file), img.is_dirty)


def _abspath(img):
    import bpy
    fp = img.filepath_raw
    if not fp:
        return ""
    try:
        return bpy.path.abspath(fp, library=img.library)
    except Exception:
        return bpy.path.abspath(fp)


def file_path(img):
    return _abspath(img)


def load_linear(img, sig):
    # -- Returns (H, W, 4) float32 rows top-to-bottom; RGB in scene-linear (or raw for data images), A raw
    key = ("lin", sig)
    hit = _cache.get(key)
    if hit is not None:
        return hit
    w, h = (0, 0)
    try:
        w, h = img.size
    except Exception:
        pass
    arr = None
    if w > 0 and h > 0:
        try:
            ch = img.channels
            buf = np.empty(w * h * ch, dtype=np.float32)
            img.pixels.foreach_get(buf)
            buf = buf.reshape(h, w, ch)
            if ch == 4:
                arr = buf
            elif ch == 3:
                arr = np.concatenate([buf, np.ones((h, w, 1), np.float32)], axis=2)
            elif ch == 2:
                arr = np.concatenate([np.repeat(buf[:, :, :1], 3, axis=2), buf[:, :, 1:2]], axis=2)
            else:
                arr = np.concatenate([np.repeat(buf[:, :, :1], 3, axis=2), np.ones((h, w, 1), np.float32)], axis=2)
            arr = arr[::-1]
            if _needs_srgb_decode(img):
                arr = np.concatenate([srgb_to_linear(arr[:, :, :3]), arr[:, :, 3:4]], axis=2)
            arr = np.ascontiguousarray(arr, dtype=np.float32)
        except Exception:
            arr = None
    if arr is None:
        arr = np.array(MISSING_COLOR, np.float32).reshape(1, 1, 4)
    _remember(key, arr)
    return arr


def _remember(key, value):
    if len(_cache) > 64:
        for k in list(_cache.keys())[:16]:
            _cache.pop(k, None)
    _cache[key] = value


def clear_cache():
    _cache.clear()


def fit_size(w, h, max_size):
    s = min(1.0, max_size / float(max(w, h, 1)))
    return max(1, int(round(w * s))), max(1, int(round(h * s)))


def resize(arr, w, h):
    # -- Box-filter halving for quality downscales, then bilinear to the exact size
    sh, sw = arr.shape[:2]
    if (sw, sh) == (w, h):
        return arr
    while sw >= w * 2 and sh >= h * 2:
        arr = _halve(arr)
        sh, sw = arr.shape[:2]
    if (sw, sh) == (w, h):
        return arr
    return _bilinear(arr, w, h)


def _halve(arr):
    h, w = arr.shape[:2]
    h2, w2 = h // 2, w // 2
    a = arr[: h2 * 2, : w2 * 2]
    return (a[0::2, 0::2] + a[1::2, 0::2] + a[0::2, 1::2] + a[1::2, 1::2]) * 0.25


def _bilinear(arr, w, h):
    sh, sw = arr.shape[:2]
    ys = (np.arange(h, dtype=np.float32) + 0.5) * (sh / h) - 0.5
    xs = (np.arange(w, dtype=np.float32) + 0.5) * (sw / w) - 0.5
    ys = np.clip(ys, 0, sh - 1)
    xs = np.clip(xs, 0, sw - 1)
    y0 = np.floor(ys).astype(np.int64)
    x0 = np.floor(xs).astype(np.int64)
    y1 = np.minimum(y0 + 1, sh - 1)
    x1 = np.minimum(x0 + 1, sw - 1)
    fy = (ys - y0)[:, None, None]
    fx = (xs - x0)[None, :, None]
    top = arr[y0][:, x0] * (1 - fx) + arr[y0][:, x1] * fx
    bot = arr[y1][:, x0] * (1 - fx) + arr[y1][:, x1] * fx
    return (top * (1 - fy) + bot * fy).astype(np.float32)


def to_rgba8(rgb, alpha):
    # -- rgb (H,W,3) and alpha (H,W) floats in [0,1] -> contiguous uint8 RGBA bytes
    h, w = rgb.shape[:2]
    out = np.empty((h, w, 4), np.uint8)
    out[:, :, :3] = np.clip(rgb * 255.0 + 0.5, 0, 255).astype(np.uint8)
    out[:, :, 3] = np.clip(alpha * 255.0 + 0.5, 0, 255).astype(np.uint8)
    return out


def encode_png(rgba8):
    h, w = rgba8.shape[:2]
    raw = np.empty((h, w * 4 + 1), np.uint8)
    raw[:, 0] = 0
    raw[:, 1:] = rgba8.reshape(h, w * 4)
    body = zlib.compress(raw.tobytes(), 6)

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", body) + chunk(b"IEND", b""))


def original_file_bytes(img):
    # -- Raw PNG file bytes when the image is an unmodified PNG on disk or packed
    if img.is_dirty or img.source != "FILE":
        return None, None
    data = None
    if img.packed_file is not None:
        try:
            data = bytes(img.packed_file.data)
        except Exception:
            data = None
    else:
        path = _abspath(img)
        if path and os.path.isfile(path) and os.path.getsize(path) < 48 * 1024 * 1024:
            with open(path, "rb") as f:
                data = f.read()
    if not data:
        return None, None
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return data, "png"
    return None, None
