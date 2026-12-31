"""Drives the real server and real Blenders. python3 tests/e2e.py path/to/blender-roblox-mcp [group ...] [--pictures folder] [--online]

The group window opens a real Blender window for a moment, with its own settings; it needs --addon path/to/blender_bridge.zip"""

import base64
import glob
import json
import os
import queue
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time

ARGS = sys.argv[1:]
ONLINE = "--online" in ARGS
PICTURES = ARGS[ARGS.index("--pictures") + 1] if "--pictures" in ARGS else None
ADDON = os.path.abspath(ARGS[ARGS.index("--addon") + 1]) if "--addon" in ARGS else None
SERVER = os.path.abspath(ARGS[0])
TMP = tempfile.mkdtemp(prefix="bmcp e2e ")  # the space is on purpose
# -- Its own home, so recovery files don't land in the real one
ENV = {**os.environ, "HOME": TMP, "USERPROFILE": TMP}
ENV.pop("CLAUDE_PROJECT_DIR", None)


class Client:
    def __init__(self, folder=None, env=None):
        self.p = subprocess.Popen([SERVER], stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env or ENV, cwd=folder)
        self.n, self.wait, self.progress, self.lock = 0, {}, [], threading.Lock()
        threading.Thread(target=self.read, daemon=True).start()
        self.info = self.ask("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "e2e", "version": "1"}})
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def read(self):
        for line in self.p.stdout:
            m = json.loads(line)  # anything that isn't JSON here is a bug
            if m.get("method") == "notifications/progress":
                self.progress.append(m["params"])
            elif m.get("id") in self.wait:
                self.wait.pop(m["id"]).put(m)

    def send(self, m):
        with self.lock:
            self.p.stdin.write(json.dumps(m).encode() + b"\n")
            self.p.stdin.flush()

    def post(self, method, params):
        with self.lock:
            self.n += 1
            n, q = self.n, queue.Queue()
            self.wait[n] = q
        self.send({"jsonrpc": "2.0", "id": n, "method": method, "params": params})
        return n, q

    def ask(self, method, params=None):
        return self.post(method, params or {})[1].get(timeout=400)

    def raw(self, tool, **a):
        t = time.time()
        r = self.ask("tools/call", {"name": tool, "arguments": a, "_meta": {"progressToken": "p"}})["result"]
        text = "\n".join(c["text"] for c in r["content"] if c["type"] == "text")
        pics = [base64.b64decode(c["data"]) for c in r["content"] if c["type"] == "image"]
        if PICTURES and pics:
            open(os.path.join(PICTURES, f"{GROUP}-{self.n}-{tool}.png"), "wb").write(pics[0])
        print(f"    {tool} {a.get('action', '')} {time.time() - t:.2f}s", flush=True)
        return text, pics, r.get("isError", False)

    def ok(self, tool, *want, **a):
        text, pics, bad = self.raw(tool, **a)
        assert not bad, f"{tool} failed: {text}"
        for w in want:
            assert w in text, f"{tool}: expected {w!r} in: {text}"
        self.pics = pics
        return text

    def bad(self, tool, *want, **a):
        text, _, bad = self.raw(tool, **a)
        assert bad, f"{tool} should have failed: {text}"
        for w in want:
            assert w in text, f"{tool}: expected {w!r} in: {text}"
        return text

    def close(self):
        self.p.stdin.close()
        self.p.wait(60)


def workers():
    if os.name == "nt":
        out = subprocess.run(["powershell", "-NoProfile", "-Command", "(Get-CimInstance Win32_Process -Filter \"Name='blender.exe'\").CommandLine"], capture_output=True, text=True).stdout
    else:
        out = subprocess.run(["ps", "-axo", "args"], capture_output=True, text=True).stdout
    return sum(os.path.basename(TMP) in x and "worker.py" in x for x in out.splitlines())


CUP = "bl.lathe('Cup',[(P['b'],0),(P['b'],0.12),(P['s'],0.3),(P['s'],1.2),(0.3,1.35),(P['w'],1.8),(P['w'],2.6),(0.8,3)],sides=24,mat=bl.material('Gold','#c9a227',0.3,0))"


def reference(m, code, view, name):
    """Draws a model to use as a reference picture, then takes it back"""
    m.ok("run", code=code)
    m.ok("look", views=[view], size=512, shading="clay")
    path = os.path.join(TMP, name)
    open(path, "wb").write(m.pics[0])
    m.ok("session", action="undo")
    return path


def basics(m):
    assert m.info["result"]["serverInfo"]["name"] == "blender-roblox"
    assert len(m.ask("tools/list")["result"]["tools"]) == 10
    assert m.ask("nope")["error"]["code"] == -32601
    m.ok("run", "+ Post: size (1, 1, 4)", code="bl.box('Post',(1,1,4),mat=bl.material('Wood','#7a4a25'))", look={"size": 256})
    assert m.pics and m.pics[0][:4] == b"\x89PNG"
    m.ok("run", "Floating", code="bl.box('Sign',(2,0.2,1),(0,0,4.5),mat='Wood')")
    m.ok("run", "~ Sign", code="bl.attach(bpy.data.objects['Sign'], bpy.data.objects['Post'], 'top')")
    m.ok("check", "no problems found")
    m.bad("run", "ZeroDivisionError", "line 2: 1/0", "rolled back", code="bl.box('Half',(1,1,1))\n1/0")
    assert "Half" not in m.ok("inspect", "Post", "Sign")
    m.bad("run", "IOR Level", code="bpy.data.materials['Wood'].node_tree.nodes['Principled BSDF'].inputs['Specular'].default_value=0")
    m.bad("run", "Stopped after 1 s", code="while True: pass", timeout=1)
    m.bad("run", "P holds the numbers", code="print(P['a'])")
    m.ok("run", "2.5", code="print(P['a'])", params={"a": 2.5})
    m.ok("run", "héllo ✓", code="print('héllo ✓')")
    m.ok("inspect", "world box", target="Sign")
    m.ok("api", "offset", query="mesh.bevel")
    m.ok("api", "bl.texture", query="bl")
    m.ok("look", target='["Post"]', views='["front","left"]', size=200)  # lists sent as text still work
    m.bad("look", "It takes", veiws=[])
    m.bad("look", "Close: Post", target="Pots")
    m.ok("session", "Back to before", action="undo")
    m.ok("session", "main: running", action="list")
    script = os.path.join(TMP, "part.py")
    open(script, "w", encoding="utf-8-sig", newline="\r\n").write("bl.sphere('Ball',1,(5,0,1))  # ünï")
    m.ok("run", "+ Ball", file=script)


def cancel(m):
    m.ok("run", code="bl.box('Keep',(1,1,1))")
    n, _ = m.post("tools/call", {"name": "run", "arguments": {"code": "bl.box('Gone',(1,1,1))\nwhile True: pass", "timeout": 60}})
    time.sleep(1)
    m.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": n}})
    t = time.time()
    assert "Gone" not in m.ok("inspect", "Keep")
    assert time.time() - t < 5 and n in m.wait, "a cancelled call must stop and get no answer"


def crash(m):
    m.ok("run", code="bl.box('First',(1,1,1))")
    m.ok("run", code="bl.box('Second',(1,1,1),(3,0,0))")
    m.bad("run", "Blender crashed and was restarted", code="import os; os._exit(3)" if os.name == "nt" else "import signal; signal.raise_signal(signal.SIGSEGV)")  # in this thread, so the script can't finish first
    m.ok("inspect", "First", "Second")
    m.ok("session", "First", "Second", action="restart")
    m.ok("run", code="bl.box('Third',(1,1,1),(6,0,0))")
    m.ok("session", "First", "Second", "Third", action="restart")
    # -- Dies between two calls: nothing may run on the older scene before the agent knows
    m.ok("run", "+ Lost", code="bl.box('Lost',(1,1,1),(9,0,0))\nimport os, threading; threading.Timer(0.5, lambda: os._exit(3)).start()")
    time.sleep(2)
    m.bad("run", "Blender quit after the last call", "Nothing was done", code="bl.box('Next',(1,1,1),(12,0,0))")
    text = m.ok("inspect", "Third")
    assert "Next" not in text and "Lost" not in text, text


def sessions(m):
    for s in ("wheels", "roof"):
        m.ok("session", "empty", action="new", session=s)
    m.bad("session", "already exists", action="new", session="roof")
    t, errors = time.time(), []

    def build(s, code):
        try:
            m.ok("run", session=s, code="import time; time.sleep(2)\n" + code)
        except AssertionError as e:
            errors.append(e)
    both = [threading.Thread(target=build, args=a) for a in (("wheels", "bl.cylinder('Wheel',0.5,0.3)"), ("roof", "bl.box('Roof',(3,2,0.5),(0,0,3))"))]
    [b.start() for b in both]
    [b.join() for b in both]
    assert not errors and time.time() - t < 3.8, "sessions must work at the same time"
    m.ok("session", "Added 1", action="merge", source="wheels")
    m.ok("session", "Added 1", action="merge", source="roof")
    m.ok("inspect", "Wheel", "Roof")
    m.ok("session", action="undo")
    assert "Roof" not in m.ok("inspect", "Wheel")
    kept = m.ok("session", "Unsaved work was kept in", action="close", session="wheels").split("kept in ")[1]
    assert os.path.isfile(kept)
    m.bad("inspect", "No session named", session="wheels")


def files(m):
    d = os.path.join(TMP, "ünï folder")
    m.bad("session", "pass path", action="save")
    m.ok("run", code="c=bl.box('Crate',(2,2,2),mat=bl.material('Paint','#aa3333')); bl.bevel(c)")
    m.ok("session", action="save", path=os.path.join(d, "a.blend"))
    m.ok("session", action="save", path=os.path.join(d, "b.blend"))
    m.ok("session", action="save", path=os.path.join(d, "b"))
    m.bad("session", "already exists", action="save", path=os.path.join(d, "a.blend"))
    m.bad("run", code="1/0")
    m.ok("session", "b.blend", action="save")  # still knows its file after a rollback
    for ext in ("glb", "fbx", "obj", "stl"):
        f = os.path.join(d, "crate." + ext)
        m.ok("session", "Exported 1 objects", action="export", path=f)
        m.bad("session", "already exists", action="export", path=f)
        text = m.ok("session", "+ ", action="import", path=f)
        assert "size (2, 2, 2)" in text, f"{ext} changed the size: {text}"
        m.ok("session", action="undo")
    m.bad("session", "Can't import", action="import", path=__file__)
    m.ok("session", "Opened", action="open", path=os.path.join(d, "a.blend"))
    m.bad("session", "No such file", action="open", path=os.path.join(d, "nope.blend"))


def matching(m):
    want = CUP.replace("P['b']", "0.9").replace("P['s']", "0.16").replace("P['w']", "0.95")
    ref = reference(m, want, "front", "ref.png")
    m.ok("run", code=CUP, params={"b": 0.6, "s": 0.35, "w": 0.7})
    m.ok("compare", "Outline match", "wider", reference=ref)
    m.ok("compare", "Outline match", reference=ref, search=True)
    again = "bpy.data.objects.remove(bpy.data.objects['Cup'])\n" + CUP
    text = m.ok("variants", "[2] Outline match 9", "[3] FAILED", scripts=[again.replace("P['b']", b).replace("P['s']", s).replace("P['w']", w) for b, s, w in (("0.6", "0.3", "0.7"), ("0.9", "0.16", "0.95"))] + ["bl.nope()"], reference=ref)
    assert m.pics, text
    m.ok("variants", "[2]", scripts=[again.replace("P['b']", b).replace("P['s']", "0.2").replace("P['w']", "0.8") for b in ("0.6", "0.9")])
    m.bad("session", "one of [1, 2]", action="adopt", number=7)
    m.ok("session", "adopt variant 2", action="adopt", number=2)
    m.ok("session", action="undo")
    m.progress.clear()
    text = m.ok("tune", "Applied", script=again, params={"b": [0.3, 1.5], "s": [0.05, 0.6], "w": [0.4, 1.5]}, reference=ref, seconds=15)
    print("      " + text.split("\nApplied")[0].replace("\n", "\n      "))
    got = {x.split(" = ")[0].strip(): float(x.split(" = ")[1].split()[0]) for x in text.splitlines() if " = " in x and x.startswith("  ")}
    for k, v in {"b": 0.9, "s": 0.16, "w": 0.95}.items():
        assert abs(got[k] - v) < 0.05, f"{k}: found {got[k]}, should be near {v}"
    assert m.progress and all(a["progress"] <= b["progress"] for a, b in zip(m.progress, m.progress[1:]))
    m.bad("tune", "failed for every value", "ZeroDivisionError", script="1/0", params={"a": [0, 1]}, reference=ref, seconds=3)
    m.bad("tune", "must set score", script="pass", params={"a": [0, 1]}, seconds=3)
    m.ok("tune", "Applied", script="bl.box('B',(P['a'],1,1),(5,0,0)); score=-(P['a']-2)**2", params={"a": [0.5, 5]}, seconds=4)


def two_views(m):
    make = "bl.box('Body',(P['w'],P['d'],P['h']),mat=bl.material('A','#888888')); bl.box('Mast',(0.2,P['m'],1),(0,0,P['h']-0.02),mat='A')"
    code = make.replace("P['w']", "3").replace("P['d']", "1.2").replace("P['h']", "1.6").replace("P['m']", "0.6")
    front, right = (reference(m, code, v, v + ".png") for v in ("front", "right"))
    text = m.ok("tune", "on average", script=make, params={"w": [1, 5], "d": [0.5, 4], "h": [0.8, 3], "m": [0.1, 1]}, reference={"front": front, "right": right}, seconds=15)
    print("      " + text.split("\nApplied")[0].replace("\n", "\n      "))
    got = {x.split(" = ")[0].strip(): float(x.split(" = ")[1].split()[0]) for x in text.splitlines() if " = " in x and x.startswith("  ")}
    for k, v in {"w": 3, "d": 1.2, "h": 1.6}.items():
        assert abs(got[k] / v - 1) < 0.08, f"{k}: found {got[k]}, should be near {v}"
    m.bad("compare", "Unknown view", reference={"frnt": front})
    m.ok("compare", "Outline match", reference=front, flat=True)


def finishing(m):
    m.ok("run", code="""
body=bl.box('Body',(3,2,1.5),mat=bl.material('Wood','#7a4a25'))
hole=bl.cylinder('Hole',0.3,3,(0,0,-0.5)); bl.cut(body,hole); bl.bevel(body,0.05)
hoop=bl.tube('Hoop',[(-1.5,0,1),(-2,0,0.8),(-1.5,0,0.5)],0.08,mat=bl.material('Iron','#3b3f46',0.4,0.8))
c=bl.join('Chest',body,hoop); bl.smooth(c); bl.pivot(c); bl.bake(c,128,('color','roughness','metal'))
im=next(n.image for n in c.data.materials[0].node_tree.nodes if n.type=='TEX_IMAGE' and 'color' in n.image.name)
px=np.array(im.pixels).reshape(-1,4)[:,:3]
assert (px[:,0]-px[:,2]>0.15).mean()>0.2 and ((px.max(1)-px.min(1)<0.1)&(px.max(1)>0.1)).mean()>0.02, 'both materials must be in the bake'
""", look={"size": 384})
    m.ok("check", "no problems found")
    m.bad("run", "doesn't touch", code="bl.cut(bpy.data.objects['Chest'], bl.box('Far',(1,1,1),(50,0,0)))")
    for s in ("render", "clay", "parts", "wire", "normals"):
        if s == "render":
            m.ok("run", code="bpy.context.scene.collection.objects.link(bpy.data.objects.new('Sun', bpy.data.lights.new('Sun','SUN')))")
        m.ok("look", shading=s, size=128, views=["three_quarter"])
    if ONLINE:
        m.ok("textures", "[1]", query="oak planks")
        m.ok("run", code="b=bl.box('Planks',(2,2,2),(6,0,0)); bl.paint(b,bl.texture('wood_planks',tile=2)); bl.bake(b,256,('color','roughness'))", look={"target": "Planks", "views": ["three_quarter"]})
        m.bad("run", "search with the textures tool", code="bl.texture('no_such_thing_here')")


def triangles(m):
    """Nothing is spent on what can't be seen, and what can be seen stays"""
    count = "def n(o): o.data.calc_loop_triangles(); return len(o.data.loop_triangles)\n"
    m.ok("run", "bolt 20 barrel", code=count + "print('bolt', n(bl.cylinder('Bolt',0.05,0.1)), 'barrel', n(bl.cylinder('Barrel',1.5,3,(5,0,0))))")
    m.ok("session", action="undo")
    m.ok("run", code="""
parts=[bl.box('Body',(3,2,1.2)), bl.extrude('Lid',[(math.cos(a),1.2+math.sin(a)) for a in (math.pi*i/24 for i in range(25))],3,plane='YZ')]
parts+=[bl.sphere(f'Knob{i}',0.07,(i*0.3-1.2,-1.05,0.6),sides=16) for i in range(9)]
bl.join('Chest',*parts)""")
    text = m.ok("check", "Too many triangles: Chest has", "bl.trim(ob)")
    assert "Chest." not in m.ok("inspect"), "check must clean up the copies it measures on"
    out = m.ok("run", code=count + """
o=bpy.data.objects['Chest']; a,size=n(o),o.dimensions.copy(); bl.trim(o); b=n(o)
assert b < a*0.25, (a,b)
assert (o.dimensions-size).length < 0.02, (size, o.dimensions)
top=max(p.normal.z for p in o.data.polygons); assert top > 0.9
bl.trim(o,unseen='bottom'); assert n(o) < b and not any(p.normal.z < -0.99 and p.center.z < -0.5 for p in o.data.polygons)
print(a,'->',b,'->',n(o))""")
    print("      " + out.splitlines()[0])
    text = m.ok("check")
    assert "Too many" not in text and "open edges" not in text, "what trim opened isn't a hole: " + text
    m.ok("run", code=count + """
crate=bl.cut(bl.box('Crate',(2,2,2)),bl.box('Inside',(1.8,1.8,2),(0,0,0.1))); a=n(crate); bl.trim(crate); assert n(crate)==a, 'the inside of an open crate shows'
glass=bl.material('Glass'); next(x for x in glass.node_tree.nodes if x.type=='BSDF_PRINCIPLED').inputs['Alpha'].default_value=0.3
for name,mat,want in (('Lamp',glass,24),('Solid',None,12)):
    o=bl.join(name,bl.box(name,(2,2,2),mat=mat),bl.box(name+'In',(1,1,1),(0,0,0.5),mat=bl.material('Red'))); bl.trim(o); assert n(o)==want,(name,n(o))
bpy.ops.mesh.primitive_grid_add(x_subdivisions=20,y_subdivisions=20); g=bpy.context.object; bl.trim(g,tolerance=0); assert n(g)==2
""")
    # -- A sign just in front of a wall hides little of it: from the side you see behind it
    m.ok("run", code="""
wall=bl.box('Wall',(34.43,0.5,8.58),mat=bl.material('Brick')); bl.cut(wall,*[bl.box('Window',(w,2,h),(x,0,z)) for w,h,x,z in ((2.37,3.01,3.92,-0.1),(3.6,2.52,8.02,1.5),(1.86,3.93,15.01,-0.1))])
front=lambda o: sum(p.area for p in o.data.polygons if p.normal.y<-0.99 and abs((o.matrix_world @ p.center).y+0.25)<0.001)
was=front(wall)
shop=bl.join('Shop',wall,bl.box('Sign',(4.16,0.15,2.51),(5.92,-0.355,1.15),mat=bl.material('Paint')),bl.box('Base',(34.83,0.9,0.8)))
bl.trim(shop); assert front(shop)>was-0.01, ('trim took visible wall', was, front(shop))
""")
    m.bad("run", "is rigged", code="o=bl.sphere('Arm',1); o.vertex_groups.new(name='Bone'); bl.trim(o)")


def checks(m):
    """What check says is true, and it says when it left something out"""
    # -- The nearest corner may be on the other part; the way to move is still this part's
    m.ok("run", code="bl.box('Ground',(20,20,1),(0,0,-1)); bl.box('Post',(1,1,3)); bl.box('Plate',(6,6,0.3),(0,0,5))")
    text = m.ok("check", "Floating: Plate", "move it (")
    move = text.split("move it (")[1].split(")")[0]
    m.ok("run", code=f"bpy.data.objects['Plate'].location+=Vector(({move}))")
    m.ok("check", "no problems found")
    # -- Many pieces
    m.ok("session", action="new", session="many")
    grid = "first=bl.box('Tile',(1,1,1),mat=bl.material('Stone'))\nfor i in range(1,{n}):\n    c=first.copy(); c.location=(i%30,i//30,0.5); bpy.context.scene.collection.objects.link(c)\n"
    m.ok("run", session="many", code=grid.format(n=900) + "bl.box('Lamp',(1,1,1),(3,3,4),mat='Stone'); bl.box('Rug',(0.5,0.5,1),(5,5,0),mat=bl.material('Red'))", check=False)
    t = time.time()
    m.ok("check", "Floating: Lamp", "Rug have faces in the same plane", session="many")
    assert time.time() - t < 20, "check is slow"
    m.ok("session", action="undo", session="many")
    m.ok("run", session="many", code=grid.format(n=900), check=False)
    text = m.ok("run", session="many", code="bl.box('A',(1,1,1),(2,2,1),mat='Stone'); bl.box('B',(1,1,1),(9,9,1),mat='Stone')")
    assert "Floating" not in text, "these stand on what was there before: " + text
    text = m.ok("run", "NOT CHECKED: floating parts and flicker", session="many", code="for i in range(5200): c=bpy.data.objects['Tile'].copy(); c.location=(i%70,i//70,9); bpy.context.scene.collection.objects.link(c)")
    m.ok("check", "NOT CHECKED: floating parts and flicker", session="many")


def pictures(m):
    """No picture holds the path of the .blend, which has the user's name in it"""
    def clean(path):
        data = open(path, "rb").read()
        assert data[:4] == b"\x89PNG" and b"tEXt" not in data and b"secret" not in data, path
    m.ok("run", code="bl.box('Crate',(2,2,2),mat=bl.material('Wood','#7a4a25')); bl.rod('Flag',(0,0,2),(0,0,5),0.1,mat='Wood')")
    m.ok("session", action="save", path=os.path.join(TMP, "secret name", "crate.blend"))
    for shading in ("material", "clay"):
        m.ok("look", size=64, views=["front"], shading=shading)
        assert b"tEXt" not in m.pics[0] and b"secret" not in m.pics[0]
        tile = m.ok("run", code="import bmcp_tools, os; print(os.path.join(bmcp_tools.TMP,'tile.png'))").splitlines()[0]
        clean(tile)
    # -- The icon script of the skill, as an agent runs it
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "skills", "blender-roblox-bridge", "icon.py")
    for size, view in ((256, [0.75, -1, 0.6]), (48, [0, -1, 0])):
        path = os.path.join(TMP, "icons", f"{size}.png")
        m.ok("run", "Wrote", file=script, params={"objects": ["Crate", "Flag"], "path": path, "size": size, "view": view})
        clean(path)
        m.ok("run", f"{size} True True", code=f"""
im=bpy.data.images.load({path!r}); a=np.array(im.pixels).reshape(im.size[1],im.size[0],4)[...,3]; bpy.data.images.remove(im)
y,x=np.nonzero(a>0.5); n=len(a)
print(n, bool(a[0,0]==a[-1,-1]==0), bool(min(y.min(),n-1-y.max())<=n*0.08 and min(x.min(),n-1-x.max(),y.min(),n-1-y.max())>=1))""")
    m.ok("run", "1 0 0", code="print(len(bpy.data.scenes),len(bpy.data.cameras),len(bpy.data.lights))")


def chats(m):
    """Two chats at the same time, each with its own game"""
    if not ADDON:
        return print("    skipped: no --addon")
    env, _ = with_addon()
    kart, farm = (Client(d, env) for d in (os.path.join(TMP, "kart"), os.path.join(TMP, "farm")) if not os.makedirs(d))
    try:
        version = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "addon", "blender_manifest.toml")).read().split('\nversion = "')[1].split('"')[0]
        first = [c.ok("run", "To preview this in Studio: connect { instance = ", code=f"bl.box('{n}',(1,1,1))") for c, n in ((kart, "Kart"), (farm, "Barn"))]
        ids = [t.split('instance = "')[1].split('"')[0] for t in first]
        assert ids[0] != ids[1] and all(i.endswith("-main") for i in ids), ids
        assert "To preview" not in kart.ok("inspect", "Kart"), "once is enough"
        assert "Barn" not in kart.ok("session", ids[0], f"add-on {version}", "MCP server " + kart.info["result"]["serverInfo"]["version"], action="list") + kart.ok("inspect")
        seen = {}
        for port in [p for base in (51580, 28580, 38580) for p in range(base, base + 8)]:
            try:
                with socket.create_connection(("127.0.0.1", port), 0.3) as s:
                    s.sendall(b"GET /info HTTP/1.1\r\nHost: localhost\r\n\r\n")
                    info = json.loads(b"".join(iter(lambda: s.recv(65536), b"")).split(b"\r\n\r\n", 1)[1])
                    seen[info["instance"]] = info["project"], info["session"]
            except OSError:
                pass
        assert seen.get(ids[0]) == ("kart", "main") and seen.get(ids[1]) == ("farm", "main"), seen
        kart.ok("session", ids[0], action="restart")
        # -- One file open in both: the second save must not quietly undo the first
        blend = os.path.join(TMP, "shared.blend")
        kart.ok("session", action="save", path=blend)
        farm.ok("session", action="open", path=blend)
        farm.ok("run", code="bl.box('Added',(1,1,1),(3,0,0))")
        farm.ok("session", "Saved", action="save")
        kart.bad("session", "saved by someone else", action="save")
        kart.ok("session", "Saved", action="save", overwrite=True)
        kart.ok("session", "Saved", action="save")
        # -- They share out the computer
        # -- Slow on purpose: otherwise the first search finds its answer and ends before the second starts
        search = {"script": "import time; time.sleep(0.5); bl.box('B',(P['a'],1,1),(5,0,0)); score=-(P['a']-2)**2", "params": {"a": [0.5, 5]}}
        n, q = kart.post("tools/call", {"name": "tune", "arguments": {**search, "seconds": 9}})
        time.sleep(3)
        farm.ok("tune", "on 1 Blenders (other chats are using the rest)", seconds=3, **search)
        assert "isError" not in q.get(timeout=60)["result"]
    finally:
        kart.close()
        farm.close()


# -- Plays the user: runs what the test writes to a file, as if they had done it by hand
USER = """
import bpy, os, sys, traceback
bpy.context.preferences.view.show_splash = False
def look():
    p = os.path.join(os.path.expanduser('~'), f'user{os.getpid()}.py')
    if os.path.exists(p):
        code = open(p).read()
        os.remove(p)
        out = 'ok'
        try:
            w = bpy.context.window_manager.windows[0]
            a = next(a for a in w.screen.areas if a.type == 'VIEW_3D')
            env = {'bpy': bpy, 'link': next(m for n, m in sys.modules.items() if n.endswith('blender_bridge.link')), 'out': 'ok'}
            with bpy.context.temp_override(window=w, area=a, region=next(r for r in a.regions if r.type == 'WINDOW')):
                exec(code, env)
            out = str(env['out'])
        except Exception:
            out = traceback.format_exc()
        open(p + '.tmp', 'w').write(out)
        os.replace(p + '.tmp', p + '.done')
    return 0.05
bpy.app.timers.register(look, persistent=True)
"""


FIRST = None


def user(code):
    """In the first window"""
    p = os.path.join(TMP, f"user{FIRST.pid}.py")
    open(p + ".new", "w").write(code)
    os.replace(p + ".new", p)
    end = time.time() + 30
    while not os.path.exists(p + ".done"):
        assert time.time() < end, "the test's user didn't answer"
        time.sleep(0.02)
    out = open(p + ".done").read()
    os.remove(p + ".done")
    assert "Traceback" not in out, out
    return out


def open_window(exe, env):
    script = os.path.join(TMP, "play_user.py")
    open(script, "w").write(USER)
    p = subprocess.Popen([exe, "--enable-event-simulate", "--no-window-focus", "--window-geometry", "80", "80", "1100", "750", "-P", script], env=env, stdout=open(os.path.join(TMP, f"window{time.time()}.log"), "w"), stderr=subprocess.STDOUT)
    end = time.time() + 40
    while not os.path.exists(os.path.join(TMP, ".blender_bridge", "windows", f"{p.pid}.json")):
        if time.time() > end or p.poll() is not None:
            p.kill()
            raise AssertionError("the window didn't open its door")
        time.sleep(0.05)
    return p


def with_addon():
    """Settings for Blender with the add-on, and where Blender is"""
    exe = next(x.split(": ", 1)[1] for x in subprocess.run([SERVER, "doctor"], capture_output=True, text=True, env=ENV).stdout.splitlines() if x.startswith("Blender: "))
    env = {**ENV, "BLENDER_USER_RESOURCES": os.path.join(TMP, "blender settings")}
    # -- Blender ignores a settings folder that doesn't exist and uses the real one, so make sure before anything is saved
    os.makedirs(os.path.join(env["BLENDER_USER_RESOURCES"], "config"), exist_ok=True)
    where = subprocess.run([exe, "-b", "--factory-startup", "--python-expr", "import bpy; print('SETTINGS', ascii(bpy.utils.user_resource('CONFIG')))"], env=env, capture_output=True, text=True).stdout
    assert os.path.basename(TMP) in where.split("SETTINGS", 1)[1].splitlines()[0], "Blender would use the real settings"
    done = subprocess.run([exe, "--command", "extension", "install-file", "-r", "user_default", "-e", ADDON], env=env, check=True, capture_output=True, text=True)
    assert "not loaded" not in done.stdout, done.stdout
    return env, exe


def window(m):
    if not ADDON:
        return print("    skipped: no --addon")
    m.bad("inspect", "No open Blender window found", session="user")
    env, exe = with_addon()
    global FIRST
    w = FIRST = open_window(exe, env)
    others = [w]
    try:
        u = {"session": "user"}
        door = json.load(open(os.path.join(TMP, ".blender_bridge", "windows", f"{w.pid}.json")))
        if os.name != "nt":
            assert os.stat(os.path.join(TMP, ".blender_bridge", "windows", f"{w.pid}.json")).st_mode & 0o77 == 0, "only the user may read the key"
        for first in (b"POST / HTTP/1.1\r\n\r\n", b'{"key":"wrong","python":"/"}\n', b"[]\n"):
            with socket.create_connection(("127.0.0.1", door["port"]), 5) as s:
                s.sendall(first)
                try:
                    assert s.recv(100) == b"", "no key, no answer"
                except ConnectionError:
                    pass
        os.remove(os.path.join(TMP, ".blender_bridge", "windows", f"{w.pid}.json"))
        time.sleep(1.5)  # the add-on puts it back
        stale = os.path.join(TMP, ".blender_bridge", "windows", "1.json")
        json.dump({"v": 1, "pid": 1, "port": 1, "key": "x", "file": ""}, open(stale, "w"))
        m.ok("session", f"Open window: user:{w.pid}", action="list")
        assert not os.path.exists(stale)
        m.ok("inspect", "Cube", "object mode, active: Cube, selected: Cube", **u)
        # -- A step, the user's own work, a failed step, undo
        m.ok("run", "+ Post", "Check:", code="bl.box('Post',(1,1,4),(4,0,0))\nbl.box('Float',(1,1,1),(4,0,9))", look={"size": 256}, **u)
        assert m.pics
        assert user("out = link.runtime.server.info['session']") == "user", "Studio finds this window by that name"
        m.bad("run", "rolled back", code="import bl\nbl.box('Half',(1,1,1))\nbpy.data.objects.remove(bpy.data.objects['Cube'])\n1/0", **u)
        assert "Half" not in m.ok("inspect", "Cube", "Post", **u)
        user("bpy.ops.object.select_all(action='DESELECT'); bpy.ops.ed.undo_push(message='Select')")
        m.ok("session", "Back to before", action="undo", **u)  # selecting something isn't a change
        assert "Post" not in m.ok("inspect", "Cube", **u)
        m.ok("run", code="bl.box('Post',(1,1,4),(4,0,0))", **u)
        user("bpy.data.objects['Cube'].location.x = -3; bpy.ops.ed.undo_push(message='Move')")
        m.bad("session", "user has changed this since: Cube", action="undo", **u)
        user("bpy.ops.ed.undo(); bpy.ops.ed.undo()")
        assert "Post" not in m.ok("inspect", "Cube", **u), "Ctrl+Z must take an agent step back"
        m.bad("session", "Only 0", action="undo", **u)
        m.bad("run", "Stopped after 1 s", "rolled back", code="bl.box('Loop',(1,1,1))\nwhile True: pass", timeout=1, **u)
        n, _ = m.post("tools/call", {"name": "run", "arguments": {"code": "bl.box('Gone',(1,1,1))\nwhile True: pass", **u}})
        time.sleep(1)
        m.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": n}})
        assert "Gone" not in m.ok("inspect", "Cube", **u)
        # -- Edit Mode is left alone
        user("bpy.context.view_layer.objects.active = bpy.data.objects['Cube']; bpy.data.objects['Cube'].select_set(True); bpy.ops.object.mode_set(mode='EDIT'); bpy.ops.ed.undo_push(message='Edit')\n"
             "bpy.ops.mesh.select_all(action='SELECT'); bpy.ops.transform.resize(value=(2,1,1)); bpy.ops.ed.undo_push(message='Resize')")
        m.ok("inspect", "Cube: mesh size (4, 2, 2)", "edit mesh mode", **u)
        m.ok("look", size=256, views=["user", "three_quarter"], **u)
        m.ok("run", code="bl.box('Post',(1,1,4),(4,0,0))", **u)
        assert user("out = bpy.context.mode") == "EDIT_MESH"
        user("bpy.ops.mesh.select_all(action='SELECT'); bpy.ops.transform.resize(value=(1,2,1)); bpy.ops.ed.undo_push(message='Resize')")
        m.bad("session", "changed this since: Cube", action="undo", **u)
        user("bpy.ops.ed.undo()")
        m.ok("inspect", "Cube: mesh size (4, 2, 2)", "Post", **u)
        m.ok("session", "Back to before", action="undo", **u)
        assert "Post" not in m.ok("inspect", "Cube: mesh size (4, 2, 2)", **u)
        user("bpy.ops.object.mode_set(mode='OBJECT'); bpy.ops.ed.undo_push(message='Object Mode')")
        # -- Nothing happens while the user drags
        user("bpy.ops.transform.translate('INVOKE_DEFAULT')")
        if "TRANSFORM" in user("out = [o.bl_idname for o in bpy.context.window.modal_operators]"):
            user("link.WAIT_FOR_USER = 3")
            m.bad("run", "The user is busy in Blender", code="bl.box('Never',(1,1,1))", **u)
            print("      (waited while dragging)")
            user("for v in ('PRESS', 'RELEASE'): bpy.context.window.event_simulate(type='ESC', value=v)")
            time.sleep(0.3)
            assert "TRANSFORM" not in user("out = [o.bl_idname for o in bpy.context.window.modal_operators]")
        else:
            raise AssertionError("couldn't start dragging")
        # -- Files, other sessions and the tools that use more Blenders
        blend = os.path.join(TMP, "user's file.blend")
        m.bad("session", "pass path", action="save", **u)
        m.ok("session", action="save", path=blend, **u)
        m.ok("run", code="bl.box('Crate',(2,2,2),(0,8,0),mat=bl.material('Red','#aa3333'))", **u)
        m.bad("session", "unsaved changes", action="open", path=blend, **u)
        m.ok("session", "Exported 1", action="export", path=os.path.join(TMP, "crate.glb"), target="Crate", **u)
        m.ok("session", "+ ", action="import", path=os.path.join(TMP, "crate.glb"), **u)
        m.ok("session", action="undo", **u)
        m.ok("run", code="bl.box('Part',(1,1,1))")
        m.ok("session", "Added 1", action="merge", source="main", **u)
        m.ok("session", "Added", action="merge", source="user")
        m.ok("session", action="undo", **u)
        m.ok("check", target="Crate", **u)
        m.ok("api", "offset", query="mesh.bevel", **u)
        m.ok("variants", "[2]", scripts=["bl.box('A',(1,1,1),(9,0,0))", "bl.box('B',(1,1,3),(9,0,0))"], **u)
        m.ok("session", "+ B", action="adopt", number=2, **u)
        m.ok("session", action="undo", **u)
        m.ok("tune", "Applied", script="bl.box('T',(P['a'],1,1),(5,0,0)); score=-(P['a']-2)**2", params={"a": [0.5, 5]}, seconds=3, **u)
        m.ok("inspect", "T: mesh size (2", "Crate", **u)
        m.ok("session", "Opened", action="open", path=blend, overwrite=True, **u)
        assert "Crate" not in m.ok("inspect", "Cube", "user's file.blend", **u)
        m.ok("run", "+ After", code="bl.box('After',(1,1,1))", **u)
        m.ok("session", "Back to before", action="undo", **u)
        m.ok("inspect", "user's file.blend", **u)
        m.bad("session", "can't be restarted", action="restart", **u)
        m.bad("session", "already sees", action="show", **u)
        # -- A second window, and a second chat in the same one
        others.append(open_window(exe, env))
        m.ok("run", "+ Other", code="bl.box('Other',(1,1,1))", session=f"user:{others[1].pid}")
        assert "Other" not in m.ok("inspect", **u)
        m2 = Client()
        m2.bad("inspect", "Several Blender windows", f"user:{w.pid}", "user's file.blend", **u)
        m2.ok("run", "+ Two", "Another agent also works in this window", code="bl.box('Two',(1,1,1))", session=f"user:{w.pid}")
        m2.ok("inspect", "user's file.blend", session=f"user:{w.pid}")
        m2.close()
        m.ok("run", "+ Three", code="bl.box('Three',(1,1,1),(3,0,0))", **u)
        m.ok("inspect", "user's file.blend", **u)
        t = time.time()
        for _ in range(20):
            m.ask("tools/call", {"name": "api", "arguments": {"query": "mesh.bevel", **u}})
        print(f"      a small call: {(time.time() - t) * 50:.0f} ms")
        # -- The user switches it off, then closes Blender
        user("import addon_utils; ap = next(a.preferences for a in bpy.context.preferences.addons if a.module.endswith('blender_bridge')); ap.agents = False")
        m.bad("inspect", session="user:" + str(w.pid))
        user_off = os.path.exists(os.path.join(TMP, ".blender_bridge", "windows", f"{w.pid}.json"))
        assert not user_off and w.poll() is None
        m.ok("session", "Disconnected", action="close", session=f"user:{others[1].pid}")
        assert others[1].poll() is None
    finally:
        for p in others:
            p.kill()
            p.wait()
    m.bad("inspect", "No open Blender window found", session="user:" + str(others[-1].pid))


GROUPS = {f.__name__: f for f in (basics, cancel, crash, sessions, files, matching, two_views, finishing, triangles, checks, pictures, chats, window)}
failed = []
for GROUP, test in GROUPS.items():
    if any(a in GROUPS for a in ARGS) and GROUP not in ARGS:
        continue
    print(GROUP, flush=True)
    m = Client()
    try:
        test(m)
        m.close()
        assert workers() == 0, "Blenders were left running"
        print("  passed", flush=True)
    except Exception as e:
        failed.append(GROUP)
        print(f"  FAILED: {type(e).__name__}: {e}", flush=True)
        m.p.kill()
        time.sleep(3)
# -- Killed, not closed: the Blenders must notice by themselves and keep unsaved work
print("killed")
before = len(glob.glob(os.path.join(TMP, ".blender_bridge", "recovered", "*")))
m = Client()
m.ok("run", code="bl.box('Unsaved',(1,1,1))")
m.p.kill()
end = time.time() + 20
while workers() and time.time() < end:
    time.sleep(0.3)
if workers() or len(glob.glob(os.path.join(TMP, ".blender_bridge", "recovered", "*"))) != before + 1:
    failed.append("killed")
shutil.rmtree(TMP, ignore_errors=True)
print("FAILED: " + ", ".join(failed) if failed else "ALL PASSED")
sys.exit(bool(failed))
