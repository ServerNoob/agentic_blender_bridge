# Turns resolved surfaces into content-addressed Roblox textures and material descriptors

import numpy as np

from . import imaging, shading
from .protocol import content_key

ALPHA_OPAQUE = "Opaque"
ALPHA_BLEND = "Transparency"


class Texture:
    __slots__ = ("key", "w", "h", "rgba", "source", "role")

    def __init__(self, key, w, h, rgba, source, role):
        self.key, self.w, self.h, self.rgba, self.source, self.role = key, w, h, rgba, source, role


class MaterialResult:
    __slots__ = ("key", "desc", "textures", "uv", "vcolor", "warnings", "name")


def signature(mat, settings, versions):
    ctx = shading.Ctx(versions)
    surf = shading.resolve_material(mat, ctx)
    sig = repr((
        mat.name if mat else None,
        _mat_flags(mat),
        surf.base, surf.alpha, surf.metal, surf.rough, surf.normal, surf.emit, surf.emit_strength,
        ctx.uv, ctx.vcolor, settings,
    ))
    return sig, surf, ctx


def _mat_flags(mat):
    if mat is None:
        return (False, False)
    method = getattr(mat, "surface_render_method", None)
    uses_alpha = True if method is not None else getattr(mat, "blend_method", "OPAQUE") != "OPAQUE"
    return (uses_alpha, bool(getattr(mat, "use_backface_culling", False)))


def bake(mat, surf, ctx, settings):
    max_size = settings["max_size"] if settings["textures"] else shading.CONST_SIZE
    uses_alpha, culled = _mat_flags(mat)
    alpha = surf.alpha if uses_alpha else shading.ONE
    has_alpha = not (alpha[0] == "c" and alpha[1][0] >= 0.999)

    maps = {}

    # -- ColorMap: sRGB color + alpha
    w, h = shading.target_size([surf.base, alpha], max_size)
    bk = shading.Baker(ctx, w, h)
    rgb = imaging.linear_to_srgb(bk.full(surf.base, 3))
    a = np.clip(bk.full(alpha, 1)[:, :, 0], 0, 1) if has_alpha else np.ones((h, w), np.float32)
    maps["ColorMap"] = _tex(imaging.to_rgba8(rgb, a), "color", _passthrough_color(surf.base, alpha, has_alpha, max_size, ctx))

    # -- NormalMap: tangent space, OpenGL (+Y) like Roblox
    if surf.normal is not None:
        w, h = shading.target_size([surf.normal], max_size)
        bk = shading.Baker(ctx, w, h)
        n = bk.full(surf.normal, 3) * 0.5 + 0.5
        maps["NormalMap"] = _tex(imaging.to_rgba8(n, np.ones((h, w), np.float32)), "normal", _passthrough_normal(surf.normal, max_size, ctx))

    # -- Metalness/Roughness: linear grayscale
    if not (surf.metal[0] == "c" and surf.metal[1][0] <= 0.0):
        maps["MetalnessMap"] = _gray(surf.metal, ctx, max_size, "metal")
    maps["RoughnessMap"] = _gray(surf.rough, ctx, max_size, "rough")

    # -- Emission: Roblox renders (mask * strength * tint + light) * ColorMap
    tint, strength = (1.0, 1.0, 1.0), 0.0
    emit_const = surf.emit[0] == "c"
    str_const = surf.emit_strength[0] == "c"
    emit_zero = emit_const and max(surf.emit[1]) <= 0.0
    str_zero = str_const and surf.emit_strength[1][0] <= 0.0
    if not emit_zero and not str_zero:
        if emit_const:
            peak = max(surf.emit[1])
            tint = tuple(float(x / peak) for x in surf.emit[1])
            mask = shading.ONE if str_const else surf.emit_strength
            strength = peak * (surf.emit_strength[1][0] if str_const else 1.0)
        else:
            mask = ("maxc", surf.emit, 1)
            if not str_const:
                mask = ("math", "MULTIPLY", True, mask, surf.emit_strength, shading.ZERO, 1)
            strength = surf.emit_strength[1][0] if str_const else 1.0
        maps["EmissiveMask"] = _gray(mask, ctx, max_size, "emit")

    # -- Soft alpha (or Blender's Blended render method) blends smoothly in Roblox; pure on/off alpha stays a crisp cutout
    blended = has_alpha and (_wants_blend(mat) or _soft_alpha(a))
    avg = _average_color(maps["ColorMap"])
    # -- No material, or Blender's untouched default: no textures, so Studio uses a plain colored part (no SurfaceAppearance)
    default = _is_default(mat, surf, has_alpha, emit_zero or str_zero)
    if default:
        maps = {}
    tex_list = list(maps.values())
    desc = {
        "maps": {k: t.key for k, t in maps.items()},
        "alpha": ALPHA_BLEND if has_alpha else ALPHA_OPAQUE,
        "cull": culled,
        "tint": [round(x, 5) for x in tint],
        "emit": round(float(strength), 5),
        "avg": avg,
        "name": mat.name if mat else "Default",
    }
    if default:
        desc["default"] = True
    if blended and not default:
        desc["blend"] = True
    res = MaterialResult()
    res.key = content_key("mat", desc)
    res.desc = desc
    res.textures = tex_list
    res.uv = ctx.uv or ("", (1.0, 0.0, 0.0, 0.0, 1.0, 0.0))
    res.vcolor = ctx.vcolor
    res.warnings = list(ctx.warnings)
    res.name = desc["name"]
    return res


def _wants_blend(mat):
    if mat is None:
        return False
    return getattr(mat, "surface_render_method", None) == "BLENDED" or getattr(mat, "blend_method", None) == "BLEND"


def _soft_alpha(a):
    # -- More than a sliver of partly transparent pixels means the alpha is meant to fade, not cut
    partial = np.count_nonzero((a > 0.02) & (a < 0.98))
    return partial > max(a.size * 0.001, 1)


def _const(expr, n=1):
    return expr is not None and expr[0] == "c" and len(expr[1]) >= n


def _is_default(mat, surf, has_alpha, no_emission):
    # -- Matches a fresh Principled BSDF: 0.8 gray, not metallic, 0.5 rough, no normal, alpha or emission
    if mat is None:
        return True
    if has_alpha or not no_emission or surf.normal is not None:
        return False
    if not (_const(surf.base, 3) and _const(surf.metal) and _const(surf.rough)):
        return False
    base = surf.base[1]
    return (all(abs(float(v) - 0.8) < 0.002 for v in base[:3])
            and float(surf.metal[1][0]) <= 0.001
            and abs(float(surf.rough[1][0]) - 0.5) < 0.002)


def _gray(expr, ctx, max_size, role):
    w, h = shading.target_size([expr], max_size)
    bk = shading.Baker(ctx, w, h)
    v = np.clip(bk.full(expr, 1)[:, :, 0], 0, 1)
    rgb = np.repeat(v[:, :, None], 3, axis=2)
    return _tex(imaging.to_rgba8(rgb, np.ones((h, w), np.float32)), role, None)


def _tex(rgba8, role, source):
    h, w = rgba8.shape[:2]
    data = rgba8.tobytes()
    key = content_key("tex", w, h, data)
    return Texture(key, w, h, data, source, role)


def _average_color(tex):
    arr = np.frombuffer(tex.rgba, np.uint8).reshape(tex.h, tex.w, 4)
    return [int(x) for x in arr[:, :, :3].reshape(-1, 3).mean(axis=0).round()]


def _img_leaf(e, chan):
    return e[0] == "img" and e[4] == chan


def _fits(leaf, max_size):
    w, h = leaf[3]
    return 0 < w <= max_size and 0 < h <= max_size


def _passthrough_color(base, alpha, has_alpha, max_size, ctx):
    # -- The file itself can be sent when the ColorMap is exactly an sRGB image (and its own alpha)
    if not _img_leaf(base, "rgb") or not _fits(base, max_size):
        return None
    img = ctx.images.get(base[1])
    if img is None or img.is_float or imaging.is_data_image(img):
        return None
    if has_alpha and not (_img_leaf(alpha, "a") and alpha[1] == base[1]):
        return None
    return img.name


def _passthrough_normal(normal, max_size, ctx):
    if normal[0] != "nmap" or not _img_leaf(normal[1], "rgb") or normal[2] != shading.ONE:
        return None
    leaf = normal[1]
    if not _fits(leaf, max_size):
        return None
    img = ctx.images.get(leaf[1])
    if img is None or img.is_float or not imaging.is_data_image(img):
        return None
    return img.name
