# Resolves a material node graph into a hashable expression tree, then bakes it to pixels with numpy

import math

import numpy as np

from . import imaging

LUMA = np.array([0.2126, 0.7152, 0.0722], np.float32)
DEFAULT_BASE = (0.8, 0.8, 0.8)
CONST_SIZE = 4


def C(*v):
    return ("c", tuple(round(float(x), 6) for x in v))


ONE = C(1.0)
ZERO = C(0.0)


class Ctx:
    def __init__(self, versions):
        self.versions = versions
        self.images = {}
        self.uv = None
        self.vcolor = None
        self.warnings = []

    def warn(self, text):
        if text not in self.warnings:
            self.warnings.append(text)


# ---------------------------------------------------------------- phase 1: expression tree

def _default(sock):
    v = getattr(sock, "default_value", None)
    if v is None:
        return ZERO
    try:
        vals = tuple(v)
    except TypeError:
        return C(v)
    if len(vals) >= 3:
        return C(*vals[:3])
    return C(*vals)


def _as_float(e):
    if e[0] == "c":
        v = e[1]
        return e if len(v) == 1 else C(float(np.dot(np.array(v[:3], np.float32), LUMA)))
    return ("bw", e, 1) if _is_color(e) else e


def _as_color(e):
    if e[0] == "c":
        v = e[1]
        return e if len(v) == 3 else C(v[0], v[0], v[0])
    return e if _is_color(e) else ("rgb", e, 3)


def _is_color(e):
    if e[0] == "c":
        return len(e[1]) == 3
    return e[-1] == 3


def link_of(sock):
    if not sock.is_linked:
        return None
    for lk in sock.links:
        if not getattr(lk, "is_muted", False) and getattr(lk, "is_valid", True):
            return lk
    return None


def build(sock, ctx, stack=(), want=None):
    lk = link_of(sock)
    if lk is None:
        e = _default(sock)
    else:
        e = _out(lk.from_node, lk.from_socket, ctx, stack, fallback=sock)
    if want == 1:
        return _as_float(e)
    if want == 3:
        return _as_color(e)
    return e


def _inp(node, *names):
    for n in names:
        s = node.inputs.get(n)
        if s is not None and getattr(s, "enabled", True):
            return s
    for n in names:
        s = node.inputs.get(n)
        if s is not None:
            return s
    return None


def _inp_id(node, ident):
    for s in node.inputs:
        if s.identifier == ident:
            return s
    return None


def _out(node, osock, ctx, stack, fallback):
    t = node.type
    if node.mute:
        for il in node.internal_links:
            if il.to_socket == osock:
                return build(il.from_socket, ctx, stack)
        return _default(fallback)
    if t == "REROUTE":
        return build(node.inputs[0], ctx, stack)
    if t == "GROUP_INPUT":
        if not stack:
            return _default(fallback)
        gnode = stack[-1]
        for s in gnode.inputs:
            if s.identifier == osock.identifier:
                return build(s, ctx, stack[:-1])
        return _default(fallback)
    if t == "GROUP":
        tree = node.node_tree
        if tree is None:
            return _default(fallback)
        out_node = None
        for n in tree.nodes:
            if n.type == "GROUP_OUTPUT" and (out_node is None or getattr(n, "is_active_output", False)):
                out_node = n
        if out_node is None:
            return _default(fallback)
        for s in out_node.inputs:
            if s.identifier == osock.identifier:
                return build(s, ctx, stack + (node,))
        return _default(fallback)
    if t in ("RGB", "VALUE"):
        return _default(osock)
    if t == "TEX_IMAGE":
        return _tex_image(node, osock, ctx, stack)
    if t in ("VERTEX_COLOR", "ATTRIBUTE"):
        if t == "ATTRIBUTE" and getattr(node, "attribute_type", "GEOMETRY") != "GEOMETRY":
            ctx.warn(f"Attribute node '{node.name}' ({node.attribute_type}) is not supported")
            return _default(fallback)
        name = node.layer_name if t == "VERTEX_COLOR" else node.attribute_name
        if ctx.vcolor is None:
            ctx.vcolor = name or ""
        return ONE if osock.name in ("Alpha", "Fac") else C(1, 1, 1)
    if t in ("SEPARATE_COLOR", "SEPRGB", "SEPARATE_XYZ", "SEPHSV"):
        src = build(node.inputs[0], ctx, stack, want=3)
        idx = [o for o in node.outputs].index(osock)
        mode = getattr(node, "mode", "RGB")
        if t == "SEPHSV":
            mode = "HSV"
        if mode in ("HSV", "HSL"):
            src = ("tohsv", src, 3)
        return ("sep", src, idx, 1)
    if t in ("COMBINE_COLOR", "COMBRGB", "COMBINE_XYZ", "COMBHSV"):
        r, g, b = (build(node.inputs[i], ctx, stack, want=1) for i in range(3))
        e = ("comb", r, g, b, 3)
        mode = "HSV" if t == "COMBHSV" else getattr(node, "mode", "RGB")
        return ("fromhsv", e, 3) if mode in ("HSV", "HSL") else e
    if t == "MIX":
        return _mix_new(node, osock, ctx, stack)
    if t == "MIX_RGB":
        fac = build(node.inputs["Fac"], ctx, stack, want=1)
        a = build(node.inputs["Color1"], ctx, stack, want=3)
        b = build(node.inputs["Color2"], ctx, stack, want=3)
        return _blend(node.blend_type, fac, a, b, node.use_clamp, ctx, 3)
    if t == "MATH":
        a = build(node.inputs[0], ctx, stack, want=1)
        b = build(node.inputs[1], ctx, stack, want=1)
        c = build(node.inputs[2], ctx, stack, want=1)
        if node.operation not in MATH_OPS:
            ctx.warn(f"Math operation {node.operation} is not supported")
            return a
        return ("math", node.operation, bool(node.use_clamp), a, b, c, 1)
    if t == "INVERT":
        fac = build(_inp(node, "Fac"), ctx, stack, want=1)
        col = build(_inp(node, "Color"), ctx, stack, want=3)
        return ("invert", fac, col, 3)
    if t == "GAMMA":
        return ("gamma", build(node.inputs["Color"], ctx, stack, want=3), build(node.inputs["Gamma"], ctx, stack, want=1), 3)
    if t == "BRIGHTCONTRAST":
        return ("bc", build(node.inputs["Color"], ctx, stack, want=3), build(node.inputs["Bright"], ctx, stack, want=1),
                build(node.inputs["Contrast"], ctx, stack, want=1), 3)
    if t == "HUE_SAT":
        return ("huesat", build(node.inputs["Hue"], ctx, stack, want=1), build(node.inputs["Saturation"], ctx, stack, want=1),
                build(node.inputs["Value"], ctx, stack, want=1), build(node.inputs["Fac"], ctx, stack, want=1),
                build(node.inputs["Color"], ctx, stack, want=3), 3)
    if t == "RGBTOBW":
        return ("bw", build(node.inputs[0], ctx, stack, want=3), 1)
    if t == "CLAMP":
        return ("clamp", getattr(node, "clamp_type", "MINMAX"), build(node.inputs["Value"], ctx, stack, want=1),
                build(node.inputs["Min"], ctx, stack, want=1), build(node.inputs["Max"], ctx, stack, want=1), 1)
    if t == "MAP_RANGE":
        if getattr(node, "data_type", "FLOAT") != "FLOAT":
            ctx.warn("Map Range (vector) is not supported")
            return _default(fallback)
        if node.interpolation_type not in ("LINEAR", "STEPPED", "SMOOTHSTEP", "SMOOTHERSTEP"):
            ctx.warn(f"Map Range {node.interpolation_type} is not supported")
        vals = [build(node.inputs[n], ctx, stack, want=1) for n in ("Value", "From Min", "From Max", "To Min", "To Max", "Steps")]
        return ("maprange", node.interpolation_type, bool(node.clamp), *vals, 1)
    if t == "VALTORGB":
        fac = build(node.inputs["Fac"], ctx, stack, want=1)
        lut = _ramp_lut(node.color_ramp)
        idx = 1 if osock.name == "Alpha" else 0
        return ("lut", lut, fac, idx, 1 if idx else 3)
    if t == "CURVE_RGB":
        luts = _curve_luts(node.mapping)
        return ("curves", luts, build(node.inputs["Fac"], ctx, stack, want=1), build(node.inputs["Color"], ctx, stack, want=3), 3)
    if t == "CURVE_FLOAT":
        luts = _curve_luts(node.mapping, single=True)
        return ("curvef", luts, build(node.inputs["Factor"], ctx, stack, want=1), build(node.inputs["Value"], ctx, stack, want=1), 1)
    if t == "NORMAL_MAP":
        return _default(fallback)
    ctx.warn(f"Node '{node.bl_label}' ({t}) can't be baked; using the socket's own value")
    return _default(fallback)


def _mix_new(node, osock, ctx, stack):
    dt = node.data_type
    if dt == "RGBA":
        fac = build(_inp_id(node, "Factor_Float"), ctx, stack, want=1)
        a = build(_inp_id(node, "A_Color"), ctx, stack, want=3)
        b = build(_inp_id(node, "B_Color"), ctx, stack, want=3)
        e = _blend(node.blend_type, fac, a, b, node.clamp_result, ctx, 3)
    elif dt == "FLOAT":
        fac = build(_inp_id(node, "Factor_Float"), ctx, stack, want=1)
        a = build(_inp_id(node, "A_Float"), ctx, stack, want=1)
        b = build(_inp_id(node, "B_Float"), ctx, stack, want=1)
        e = _blend("MIX", fac, a, b, False, ctx, 1)
    else:
        fac = build(_inp_id(node, "Factor_Float"), ctx, stack, want=1)
        a = build(_inp_id(node, "A_Vector"), ctx, stack, want=3)
        b = build(_inp_id(node, "B_Vector"), ctx, stack, want=3)
        e = _blend("MIX", fac, a, b, False, ctx, 3)
    if getattr(node, "clamp_factor", True):
        e = e[:2] + (("clampf", e[2], 1),) + e[3:]
    return e


BLENDS = {"MIX", "ADD", "MULTIPLY", "SUBTRACT", "SCREEN", "DIVIDE", "DIFFERENCE", "DARKEN", "LIGHTEN", "OVERLAY", "EXCLUSION"}


def _blend(mode, fac, a, b, clamp, ctx, ch):
    if mode not in BLENDS:
        ctx.warn(f"Mix blend mode {mode} baked as plain Mix")
        mode = "MIX"
    return ("blend", mode, fac, a, b, bool(clamp), ch)


def _tex_image(node, osock, ctx, stack):
    img = node.image
    if img is None:
        ctx.warn(f"Image Texture '{node.name}' has no image")
        return C(*imaging.MISSING_COLOR[:3]) if osock.name == "Color" else ONE
    if img.source not in ("FILE", "GENERATED", "TILED"):
        ctx.warn(f"Image '{img.name}' source {img.source} is not supported")
    if img.source == "TILED":
        ctx.warn(f"UDIM image '{img.name}': only the first tile is used")
    if getattr(node, "projection", "FLAT") != "FLAT":
        ctx.warn(f"Image '{img.name}' uses {node.projection} projection; baked as flat UV")
    uv = _uv_mapping(node.inputs.get("Vector"), ctx, stack)
    if ctx.uv is None:
        ctx.uv = uv
    elif ctx.uv != uv:
        ctx.warn("Images use different UV mappings; the first one is used")
    sig = imaging.image_signature(img, ctx.versions.get(img.name, 0))
    ctx.images[img.name] = img
    w, h = sig[2]
    chan = "a" if osock.name == "Alpha" else "rgb"
    return ("img", img.name, sig, (w, h), chan, 1 if chan == "a" else 3)


def _uv_mapping(sock, ctx, stack):
    # -- Returns (uv_map_name, (a, b, c, d, e, f)) for uv' = [a b c; d e f] @ [u v 1]
    ident = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0)
    if sock is None:
        return ("", ident)
    lk = link_of(sock)
    if lk is None:
        return ("", ident)
    node = lk.from_node
    mat = ident
    hops = 0
    while node is not None and hops < 32:
        hops += 1
        t = node.type
        if t == "REROUTE":
            lk = link_of(node.inputs[0])
            node = lk.from_node if lk else None
            if node is None:
                return ("", mat)
            continue
        if t == "MAPPING":
            m = _mapping_affine(node)
            mat = _affine_mul(mat, m)
            lk = link_of(node.inputs["Vector"])
            if lk is None:
                return ("", mat)
            node = lk.from_node
            continue
        if t == "UVMAP":
            return (node.uv_map or "", mat)
        if t == "TEX_COORD":
            if lk.from_socket.name != "UV":
                ctx.warn(f"Texture coordinates '{lk.from_socket.name}' can't be mapped; using UV")
            return ("", mat)
        ctx.warn(f"Texture vector from '{node.bl_label}' can't be mapped; using UV")
        return ("", mat)
    return ("", mat)


def _mapping_affine(node):
    vt = node.vector_type
    loc = node.inputs["Location"].default_value if "Location" in node.inputs else (0, 0, 0)
    rot = node.inputs["Rotation"].default_value if "Rotation" in node.inputs else (0, 0, 0)
    scl = node.inputs["Scale"].default_value if "Scale" in node.inputs else (1, 1, 1)
    c, s = math.cos(rot[2]), math.sin(rot[2])
    if vt in ("POINT", "VECTOR", "NORMAL"):
        lx, ly = (loc[0], loc[1]) if vt == "POINT" else (0.0, 0.0)
        return (c * scl[0], -s * scl[1], lx, s * scl[0], c * scl[1], ly)
    sx = 1.0 / scl[0] if scl[0] else 0.0
    sy = 1.0 / scl[1] if scl[1] else 0.0
    a, b, d, e = c * sx, s * sx, -s * sy, c * sy
    return (a, b, -(a * loc[0] + b * loc[1]), d, e, -(d * loc[0] + e * loc[1]))


def _affine_mul(outer, inner):
    a, b, c, d, e, f = outer
    g, h, i, j, k, l = inner
    return (a * g + b * j, a * h + b * k, a * i + b * l + c, d * g + e * j, d * h + e * k, d * i + e * l + f)


def _ramp_lut(ramp, n=256):
    xs = np.linspace(0, 1, n)
    vals = np.array([tuple(ramp.evaluate(float(x))) for x in xs], np.float32)
    return ("lutdata", tuple(np.round(vals, 5).reshape(-1).tolist()), n)


def _curve_luts(mapping, single=False, n=256):
    try:
        mapping.initialize()
    except Exception:
        pass
    xs = np.linspace(0, 1, n)
    curves = mapping.curves
    if single:
        tables = [[mapping.evaluate(curves[0], float(x)) for x in xs]]
    else:
        c = curves[3]
        tables = [[mapping.evaluate(curves[i], mapping.evaluate(c, float(x))) for x in xs] for i in range(3)]
    return ("lutdata", tuple(np.round(np.array(tables, np.float32), 5).reshape(-1).tolist()), n)


# ---------------------------------------------------------------- shader resolution

class Surface:
    def __init__(self):
        self.base = C(*DEFAULT_BASE)
        self.alpha = ONE
        self.metal = ZERO
        self.rough = C(0.5)
        self.normal = None
        self.emit = C(0, 0, 0)
        self.emit_strength = ZERO


def resolve_material(mat, ctx):
    s = Surface()
    if mat is None:
        return s
    if not mat.use_nodes or mat.node_tree is None:
        s.base = C(*mat.diffuse_color[:3])
        s.alpha = C(mat.diffuse_color[3])
        s.metal = C(mat.metallic)
        s.rough = C(mat.roughness)
        return s
    out = None
    for n in mat.node_tree.nodes:
        if n.type == "OUTPUT_MATERIAL" and n.target in ("ALL", "EEVEE"):
            if out is None or n.is_active_output:
                out = n
    if out is None:
        ctx.warn("No Material Output node")
        s.base = C(*mat.diffuse_color[:3])
        return s
    lk = link_of(out.inputs["Surface"])
    if lk is None:
        s.base = C(0, 0, 0)
        return s
    _shader(lk.from_node, lk.from_socket, s, ctx, (), depth=0)
    return s


def _shader(node, osock, s, ctx, stack, depth):
    if depth > 16:
        return
    t = node.type
    if node.mute:
        for il in node.internal_links:
            if il.to_socket == osock:
                lk = link_of(il.from_socket)
                if lk:
                    _shader(lk.from_node, lk.from_socket, s, ctx, stack, depth + 1)
                return
        return
    if t == "REROUTE":
        lk = link_of(node.inputs[0])
        if lk:
            _shader(lk.from_node, lk.from_socket, s, ctx, stack, depth + 1)
        return
    if t == "GROUP" and node.node_tree:
        for n in node.node_tree.nodes:
            if n.type == "GROUP_OUTPUT":
                for i in n.inputs:
                    if i.identifier == osock.identifier:
                        lk = link_of(i)
                        if lk:
                            _shader(lk.from_node, lk.from_socket, s, ctx, stack + (node,), depth + 1)
                        return
        return
    if t == "GROUP_INPUT" and stack:
        g = stack[-1]
        for i in g.inputs:
            if i.identifier == osock.identifier:
                lk = link_of(i)
                if lk:
                    _shader(lk.from_node, lk.from_socket, s, ctx, stack[:-1], depth + 1)
                return
        return
    if t == "BSDF_PRINCIPLED":
        s.base = build(node.inputs["Base Color"], ctx, stack, want=3)
        s.metal = build(node.inputs["Metallic"], ctx, stack, want=1)
        s.rough = build(node.inputs["Roughness"], ctx, stack, want=1)
        s.alpha = build(node.inputs["Alpha"], ctx, stack, want=1)
        s.normal = _normal(node.inputs.get("Normal"), ctx, stack)
        es = _inp(node, "Emission Color", "Emission")
        if es is not None:
            s.emit = build(es, ctx, stack, want=3)
        st = node.inputs.get("Emission Strength")
        s.emit_strength = build(st, ctx, stack, want=1) if st is not None else ONE
        return
    if t in ("BSDF_DIFFUSE", "BSDF_TOON", "SUBSURFACE_SCATTERING", "BSDF_SHEEN", "BSDF_VELVET", "BSDF_TRANSLUCENT"):
        s.base = build(node.inputs["Color"], ctx, stack, want=3)
        s.rough = C(1.0)
        s.normal = _normal(node.inputs.get("Normal"), ctx, stack)
        return
    if t in ("BSDF_GLOSSY", "BSDF_ANISOTROPIC", "BSDF_METALLIC"):
        col = _inp(node, "Color", "Base Color")
        s.base = build(col, ctx, stack, want=3) if col else C(1, 1, 1)
        rs = node.inputs.get("Roughness")
        s.rough = build(rs, ctx, stack, want=1) if rs else C(0.2)
        s.metal = C(1.0)
        s.normal = _normal(node.inputs.get("Normal"), ctx, stack)
        return
    if t == "EEVEE_SPECULAR":
        s.base = build(node.inputs["Base Color"], ctx, stack, want=3)
        s.rough = build(node.inputs["Roughness"], ctx, stack, want=1)
        s.normal = _normal(node.inputs.get("Normal"), ctx, stack)
        return
    if t == "EMISSION":
        col = build(node.inputs["Color"], ctx, stack, want=3)
        s.base = col
        s.emit = col
        s.emit_strength = build(node.inputs["Strength"], ctx, stack, want=1)
        s.rough = C(1.0)
        return
    if t == "BSDF_TRANSPARENT":
        s.alpha = ZERO
        return
    if t == "MIX_SHADER":
        fac = build(node.inputs[0], ctx, stack, want=1)
        l1, l2 = link_of(node.inputs[1]), link_of(node.inputs[2])
        n1 = l1.from_node if l1 else None
        n2 = l2.from_node if l2 else None
        tr1 = n1 is not None and n1.type == "BSDF_TRANSPARENT"
        tr2 = n2 is not None and n2.type == "BSDF_TRANSPARENT"
        if tr1 and not tr2 and l2:
            _shader(n2, l2.from_socket, s, ctx, stack, depth + 1)
            s.alpha = ("math", "MULTIPLY", False, s.alpha, fac, ZERO, 1)
            return
        if tr2 and not tr1 and l1:
            _shader(n1, l1.from_socket, s, ctx, stack, depth + 1)
            inv = ("math", "SUBTRACT", False, ONE, fac, ZERO, 1)
            s.alpha = ("math", "MULTIPLY", False, s.alpha, inv, ZERO, 1)
            return
        pick = l1
        if fac[0] == "c" and fac[1][0] > 0.5 and l2:
            pick = l2
        elif fac[0] != "c":
            ctx.warn("Mix Shader with a varying factor: only the first shader is baked")
        if pick is None:
            pick = l2 or l1
        if pick:
            _shader(pick.from_node, pick.from_socket, s, ctx, stack, depth + 1)
        return
    if t == "ADD_SHADER":
        for i in (0, 1):
            lk = link_of(node.inputs[i])
            if lk and lk.from_node.type not in ("EMISSION",):
                _shader(lk.from_node, lk.from_socket, s, ctx, stack, depth + 1)
                break
        for i in (0, 1):
            lk = link_of(node.inputs[i])
            if lk and lk.from_node.type == "EMISSION":
                en = lk.from_node
                s.emit = build(en.inputs["Color"], ctx, stack, want=3)
                s.emit_strength = build(en.inputs["Strength"], ctx, stack, want=1)
        return
    col = _inp(node, "Base Color", "Color")
    if col is not None:
        s.base = build(col, ctx, stack, want=3)
    ctx.warn(f"Shader '{node.bl_label}' approximated from its color input")


def _normal(sock, ctx, stack):
    if sock is None:
        return None
    lk = link_of(sock)
    hops = 0
    while lk is not None and hops < 16:
        hops += 1
        n = lk.from_node
        if n.mute:
            return None
        if n.type == "REROUTE":
            lk = link_of(n.inputs[0])
            continue
        if n.type == "NORMAL_MAP":
            if n.space != "TANGENT":
                ctx.warn(f"Normal Map space {n.space} is not supported (tangent only)")
                return None
            col = build(n.inputs["Color"], ctx, stack, want=3)
            strength = build(n.inputs["Strength"], ctx, stack, want=1)
            return ("nmap", col, strength, 3)
        if n.type == "BUMP":
            ctx.warn("Bump node: height is ignored, only its input normal is used")
            lk = link_of(n.inputs["Normal"])
            continue
        ctx.warn(f"Normal from '{n.bl_label}' can't be baked")
        return None
    return None


# ---------------------------------------------------------------- phase 2: bake

MATH_OPS = {"ADD", "SUBTRACT", "MULTIPLY", "DIVIDE", "MULTIPLY_ADD", "POWER", "LOGARITHM", "SQRT", "INVERSE_SQRT",
            "ABSOLUTE", "EXPONENT", "MINIMUM", "MAXIMUM", "LESS_THAN", "GREATER_THAN", "SIGN", "COMPARE",
            "SMOOTH_MIN", "SMOOTH_MAX", "ROUND", "FLOOR", "CEIL", "TRUNC", "FRACT", "MODULO", "FLOORED_MODULO",
            "WRAP", "SNAP", "PINGPONG", "SINE", "COSINE", "TANGENT", "ARCSINE", "ARCCOSINE", "ARCTANGENT",
            "ARCTAN2", "SINH", "COSH", "TANH", "RADIANS", "DEGREES"}


def image_leaves(e, out):
    if isinstance(e, tuple):
        if e and e[0] == "img":
            out.append(e)
            return out
        for x in e:
            if isinstance(x, tuple):
                image_leaves(x, out)
    return out


def is_const(e):
    return not image_leaves(e, [])


def target_size(exprs, max_size):
    w = h = 0
    for e in exprs:
        for leaf in image_leaves(e, []):
            lw, lh = leaf[3]
            if lw * lh > w * h:
                w, h = lw, lh
    if w == 0 or h == 0:
        return CONST_SIZE, CONST_SIZE
    return imaging.fit_size(w, h, max_size)


class Baker:
    def __init__(self, ctx, w, h):
        self.ctx = ctx
        self.w, self.h = w, h
        self.memo = {}

    def ev(self, e):
        m = self.memo.get(id(e))
        if m is not None and m[0] is e:
            return m[1]
        v = self._ev(e)
        self.memo[id(e)] = (e, v)
        return v

    def _ev(self, e):
        k = e[0]
        if k == "c":
            return np.array(e[1], np.float32).reshape(1, 1, -1)
        if k == "img":
            img = self.ctx.images[e[1]]
            arr = imaging.load_linear(img, e[2])
            arr = imaging.resize(arr, self.w, self.h) if arr.shape[0] > 1 or arr.shape[1] > 1 else arr
            return arr[:, :, 3:4] if e[4] == "a" else arr[:, :, :3]
        if k == "bw":
            v = self.ev(e[1])
            return (v[:, :, :3] @ LUMA).reshape(v.shape[0], v.shape[1], 1) if v.shape[2] >= 3 else v
        if k == "rgb":
            v = self.ev(e[1])
            return np.repeat(v, 3, axis=2) if v.shape[2] == 1 else v
        if k == "clampf":
            return np.clip(self.ev(e[1]), 0, 1)
        if k == "maxc":
            v = self.ev(e[1])
            return np.max(v, axis=2, keepdims=True)
        if k == "sep":
            v = self.ev(e[1])
            return v[:, :, e[2]:e[2] + 1]
        if k == "comb":
            r, g, b = (self.ev(x) for x in e[1:4])
            shp = np.broadcast_shapes(r.shape, g.shape, b.shape)
            return np.concatenate([np.broadcast_to(r, shp), np.broadcast_to(g, shp), np.broadcast_to(b, shp)], axis=2)
        if k == "tohsv":
            return _rgb_to_hsv(self.ev(e[1]))
        if k == "fromhsv":
            return _hsv_to_rgb(self.ev(e[1]))
        if k == "blend":
            return _blend_eval(e[1], self.ev(e[2]), self.ev(e[3]), self.ev(e[4]), e[5])
        if k == "math":
            r = _math_eval(e[1], self.ev(e[3]), self.ev(e[4]), self.ev(e[5]))
            return np.clip(r, 0, 1) if e[2] else r
        if k == "invert":
            f, c = self.ev(e[1]), self.ev(e[2])
            return c * (1 - f) + (1 - c) * f
        if k == "gamma":
            c, g = self.ev(e[1]), self.ev(e[2])
            return np.where(c > 0, np.power(np.maximum(c, 1e-8), g), c)
        if k == "bc":
            c, br, ct = self.ev(e[1]), self.ev(e[2]), self.ev(e[3])
            a = 1 + ct
            return np.maximum(a * c + (br - ct * 0.5), 0)
        if k == "huesat":
            hue, sat, val, fac, col = (self.ev(x) for x in e[1:6])
            hsv = _rgb_to_hsv(col)
            hsv = np.concatenate([np.mod(hsv[:, :, 0:1] + hue - 0.5, 1.0), np.clip(hsv[:, :, 1:2] * sat, 0, None),
                                  hsv[:, :, 2:3] * val], axis=2)
            return col * (1 - fac) + _hsv_to_rgb(hsv) * fac
        if k == "clamp":
            v, lo, hi = self.ev(e[2]), self.ev(e[3]), self.ev(e[4])
            if e[1] == "RANGE":
                lo, hi = np.minimum(lo, hi), np.maximum(lo, hi)
            return np.minimum(np.maximum(v, lo), hi)
        if k == "maprange":
            mode, clamp = e[1], e[2]
            v, fmin, fmax, tmin, tmax, steps = (self.ev(x) for x in e[3:9])
            d = fmax - fmin
            f = np.where(np.abs(d) > 1e-12, (v - fmin) / np.where(np.abs(d) > 1e-12, d, 1), 0)
            if mode == "STEPPED":
                f = np.where(steps > 0, np.floor(f * (steps + 1)) / np.where(steps > 0, steps, 1), f)
            elif mode == "SMOOTHSTEP":
                f = np.clip(f, 0, 1)
                f = f * f * (3 - 2 * f)
            elif mode == "SMOOTHERSTEP":
                f = np.clip(f, 0, 1)
                f = f * f * f * (f * (f * 6 - 15) + 10)
            r = tmin + f * (tmax - tmin)
            if clamp and mode in ("LINEAR", "STEPPED"):
                r = np.clip(r, np.minimum(tmin, tmax), np.maximum(tmin, tmax))
            return r
        if k == "lut":
            data = np.array(e[1][1], np.float32).reshape(e[1][2], 4)
            f = np.clip(self.ev(e[2]), 0, 1)[:, :, 0]
            xs = np.linspace(0, 1, data.shape[0])
            if e[3] == 1:
                return np.interp(f, xs, data[:, 3]).astype(np.float32)[:, :, None]
            return np.stack([np.interp(f, xs, data[:, i]) for i in range(3)], axis=2).astype(np.float32)
        if k == "curves":
            n = e[1][2]
            data = np.array(e[1][1], np.float32).reshape(3, n)
            fac, col = self.ev(e[2]), self.ev(e[3])
            xs = np.linspace(0, 1, n)
            out = np.stack([np.interp(np.clip(col[:, :, i], 0, 1), xs, data[i]) for i in range(3)], axis=2).astype(np.float32)
            return col * (1 - fac) + out * fac
        if k == "curvef":
            n = e[1][2]
            data = np.array(e[1][1], np.float32).reshape(1, n)
            fac, v = self.ev(e[2]), self.ev(e[3])
            xs = np.linspace(0, 1, n)
            out = np.interp(np.clip(v[:, :, 0], 0, 1), xs, data[0]).astype(np.float32)[:, :, None]
            return v * (1 - fac) + out * fac
        if k == "nmap":
            c = self.ev(e[1])
            st = self.ev(e[2])
            n = c * 2.0 - 1.0
            n = np.concatenate([n[:, :, :2] * st, n[:, :, 2:3]], axis=2)
            ln = np.sqrt(np.sum(n * n, axis=2, keepdims=True))
            return n / np.maximum(ln, 1e-8)
        raise ValueError(f"unknown expression {k}")

    def full(self, e, ch):
        v = self.ev(e)
        if v.shape[2] != ch:
            v = np.repeat(v[:, :, :1], ch, axis=2) if ch == 3 else (v[:, :, :3] @ LUMA)[:, :, None]
        return np.broadcast_to(v, (self.h, self.w, ch)).astype(np.float32)


def _blend_eval(mode, f, a, b, clamp):
    if mode == "MIX":
        r = a + f * (b - a)
    elif mode == "ADD":
        r = a + f * b
    elif mode == "MULTIPLY":
        r = a * (1 - f + f * b)
    elif mode == "SUBTRACT":
        r = a - f * b
    elif mode == "SCREEN":
        r = 1 - (1 - f + f * (1 - b)) * (1 - a)
    elif mode == "DIVIDE":
        safe = np.where(np.abs(b) > 1e-8, b, 1)
        r = np.where(np.abs(b) > 1e-8, a * (1 - f) + f * a / safe, a)
    elif mode == "DIFFERENCE":
        r = a * (1 - f) + f * np.abs(a - b)
    elif mode == "EXCLUSION":
        r = np.maximum(a * (1 - f) + f * (a + b - 2 * a * b), 0)
    elif mode == "DARKEN":
        r = a * (1 - f) + f * np.minimum(a, b)
    elif mode == "LIGHTEN":
        r = a * (1 - f) + f * np.maximum(a, b)
    else:
        r = np.where(a < 0.5, a * (1 - f + 2 * f * b), 1 - (1 - f + 2 * f * (1 - b)) * (1 - a))
    return np.clip(r, 0, 1) if clamp else r


def _math_eval(op, a, b, c):
    with np.errstate(all="ignore"):
        if op == "ADD": r = a + b
        elif op == "SUBTRACT": r = a - b
        elif op == "MULTIPLY": r = a * b
        elif op == "DIVIDE": r = np.where(b != 0, a / np.where(b != 0, b, 1), 0)
        elif op == "MULTIPLY_ADD": r = a * b + c
        elif op == "POWER": r = np.where(a >= 0, np.power(np.abs(a), b), 0)
        elif op == "LOGARITHM": r = np.where((a > 0) & (b > 0), np.log(np.maximum(a, 1e-12)) / np.log(np.maximum(b, 1e-12)), 0)
        elif op == "SQRT": r = np.sqrt(np.maximum(a, 0))
        elif op == "INVERSE_SQRT": r = np.where(a > 0, 1 / np.sqrt(np.maximum(a, 1e-12)), 0)
        elif op == "ABSOLUTE": r = np.abs(a)
        elif op == "EXPONENT": r = np.exp(a)
        elif op == "MINIMUM": r = np.minimum(a, b)
        elif op == "MAXIMUM": r = np.maximum(a, b)
        elif op == "LESS_THAN": r = (a < b).astype(np.float32)
        elif op == "GREATER_THAN": r = (a > b).astype(np.float32)
        elif op == "SIGN": r = np.sign(a)
        elif op == "COMPARE": r = (np.abs(a - b) <= np.maximum(c, 1e-5)).astype(np.float32)
        elif op == "SMOOTH_MIN": r = np.minimum(a, b)
        elif op == "SMOOTH_MAX": r = np.maximum(a, b)
        elif op == "ROUND": r = np.floor(a + 0.5)
        elif op == "FLOOR": r = np.floor(a)
        elif op == "CEIL": r = np.ceil(a)
        elif op == "TRUNC": r = np.trunc(a)
        elif op == "FRACT": r = a - np.floor(a)
        elif op == "MODULO": r = np.where(b != 0, np.fmod(a, np.where(b != 0, b, 1)), 0)
        elif op == "FLOORED_MODULO": r = np.where(b != 0, a - np.floor(a / np.where(b != 0, b, 1)) * b, 0)
        elif op == "WRAP":
            rng = b - c
            r = np.where(rng != 0, a - rng * np.floor((a - c) / np.where(rng != 0, rng, 1)), c)
        elif op == "SNAP": r = np.where(b != 0, np.floor(a / np.where(b != 0, b, 1)) * b, 0)
        elif op == "PINGPONG":
            r = np.where(b != 0, np.abs(np.mod(a - b, 2 * np.where(b != 0, b, 1)) - b), 0)
        elif op == "SINE": r = np.sin(a)
        elif op == "COSINE": r = np.cos(a)
        elif op == "TANGENT": r = np.tan(a)
        elif op == "ARCSINE": r = np.arcsin(np.clip(a, -1, 1))
        elif op == "ARCCOSINE": r = np.arccos(np.clip(a, -1, 1))
        elif op == "ARCTANGENT": r = np.arctan(a)
        elif op == "ARCTAN2": r = np.arctan2(a, b)
        elif op == "SINH": r = np.sinh(a)
        elif op == "COSH": r = np.cosh(a)
        elif op == "TANH": r = np.tanh(a)
        elif op == "RADIANS": r = np.radians(a)
        elif op == "DEGREES": r = np.degrees(a)
        else: r = a
    return np.nan_to_num(np.asarray(r, np.float32))


def _rgb_to_hsv(c):
    r, g, b = c[:, :, 0], c[:, :, 1], c[:, :, 2]
    mx = np.maximum(np.maximum(r, g), b)
    mn = np.minimum(np.minimum(r, g), b)
    d = mx - mn
    s = np.where(mx > 0, d / np.where(mx > 0, mx, 1), 0)
    safe = np.where(d > 0, d, 1)
    h = np.where(mx == r, (g - b) / safe, np.where(mx == g, 2 + (b - r) / safe, 4 + (r - g) / safe))
    h = np.where(d > 0, np.mod(h / 6.0, 1.0), 0)
    return np.stack([h, s, mx], axis=2).astype(np.float32)


def _hsv_to_rgb(hsv):
    h, s, v = hsv[:, :, 0], hsv[:, :, 1], hsv[:, :, 2]
    i = np.floor(h * 6.0)
    f = h * 6.0 - i
    p, q, t = v * (1 - s), v * (1 - s * f), v * (1 - s * (1 - f))
    i = np.mod(i, 6).astype(np.int32)
    r = np.choose(i, [v, q, p, p, t, v])
    g = np.choose(i, [t, v, v, q, p, p])
    b = np.choose(i, [p, p, t, v, v, q])
    return np.stack([r, g, b], axis=2).astype(np.float32)
