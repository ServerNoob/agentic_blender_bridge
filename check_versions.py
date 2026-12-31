"""Run before every release: python3 check_versions.py. Fails when a part changed but its version number didn't go up, when a number
differs between two places, when blender_bridge.zip isn't what's in addon/, or when the Windows program is older than its source.
A Mac program that is older only gives a warning, as it can only be built on a Mac."""

import io
import os
import re
import subprocess
import sys
import zipfile

ROOT = os.path.dirname(os.path.abspath(__file__))
SOURCE = ["mcp/src", "mcp/blender", "mcp/Cargo.toml", "mcp/Cargo.lock"]
# -- name, its files, where its number is, and where else the same number has to be
PARTS = [
    ("Blender add-on", ["addon"], ("addon/blender_manifest.toml", r'^version = "(.+?)"'),
     [("addon/__init__.py", r'"version": \((.+?)\)'), ("README.md", r"Blender add-on / extension \(v(.+?)\)")]),
    ("MCP server", SOURCE, ("mcp/Cargo.toml", r'^version = "(.+?)"'),
     [("mcp/Cargo.lock", r'name = "blender-roblox-mcp"\nversion = "(.+?)"'), ("README.md", r"Blender MCP server \(v(.+?)\)")]),
    ("Studio plugin", ["BlenderBridge.rbxmx"], ("BlenderBridge.rbxmx", r'^\tVERSION = "(.+?)"'), [("README.md", r"Roblox Studio plugin \(v(.+?)\)")]),
    ("Whole plugin", [".claude-plugin", "BlenderBridge.rbxmx", "blender_bridge.zip", "programs", "skills"], (".claude-plugin/plugin.json", r'"version": "(.+?)"'), []),
]
problems, warnings = [], []


def git(*args):
    return subprocess.run(["git", "-C", ROOT, "-c", "core.quotepath=off", *args], capture_output=True, check=True).stdout


def plain(data):
    # -- Git may have changed the line ends in this copy
    return data.replace(b"\r\n", b"\n")


def read(path):
    with open(os.path.join(ROOT, path), "rb") as f:
        return plain(f.read())


def number(data, pattern):
    m = re.search(pattern, data.decode("utf-8"), re.M)
    return m[1].replace(", ", ".") if m else None


def order(version):
    return [int(n) for n in re.findall(r"\d+", version or "")]


def changed(since, paths):
    """Files that differ from that commit, new ones too"""
    names = git("diff", "--name-only", since, "--", *paths) + git("ls-files", "--others", "--exclude-standard", "--", *paths)
    return sorted(set(names.decode().split("\n")) - {""})


def raised(path, pattern, now):
    """The commit that gave the part the number it has now, and the number before. None if that isn't committed yet"""
    commit = None
    for c in git("log", "--format=%H", "--", path).decode().split():
        there = path in git("ls-tree", "-r", "--name-only", c, "--", path).decode().split("\n")
        then = number(git("show", f"{c}:{path}"), pattern) if there else None
        if then != now:
            return commit, then
        commit = c
    return commit, None


def check_parts():
    for name, files, (path, pattern), others in PARTS:
        now = number(read(path), pattern)
        print(f"{name}: {now}")
        for place, where in others:
            found = number(read(place), where)
            if found != now:
                problems.append(f"{name}: {path} says {now}, but {place} says {found}")
        commit, before = raised(path, pattern, now)
        if before and order(now) <= order(before):
            problems.append(f"{name}: {now} isn't higher than {before}")
        late = changed(commit, files) if commit else []
        if late:
            problems.append(f"{name}: still {now}, but changed since that number was given ({commit[:7]}): {', '.join(late[:6])}{' ...' if len(late) > 6 else ''}")


def check_zip():
    with zipfile.ZipFile(io.BytesIO(open(os.path.join(ROOT, "blender_bridge.zip"), "rb").read())) as z:
        packed = {n: plain(z.read(n)) for n in z.namelist() if not n.endswith("/")}
    names = git("ls-files", "--cached", "--others", "--exclude-standard", "--", "addon").decode().split("\n")
    source = {n[len("addon/"):]: read(n) for n in names if n and "__pycache__" not in n and os.path.exists(os.path.join(ROOT, n))}
    wrong = sorted(n for n in packed.keys() | source.keys() if packed.get(n) != source.get(n))
    if wrong:
        problems.append(f"blender_bridge.zip isn't what's in addon/: {', '.join(wrong)}. Build it again")


def check_programs():
    now = number(read("mcp/Cargo.toml"), r'^version = "(.+?)"')
    scripts = [f"mcp/blender/{n}" for n in re.findall(r'include_str!\("\.\./blender/(.+?)"\)', read("mcp/src/blender.rs").decode())]
    for path, where in (("programs/blender-roblox-mcp.exe", problems), ("programs/blender-roblox-mcp", warnings)):
        with open(os.path.join(ROOT, path), "rb") as f:
            program = f.read()
        # -- The Python is in there as it is. Rust isn't, so for that: what changed since the program was committed
        old = [s for s in scripts if read(s) not in program]
        if now.encode() not in program:
            old.append(f"the number {now}")
        if not changed("HEAD", [path]):
            old += [f for f in changed(git("log", "-1", "--format=%H", "--", path).decode().strip(), SOURCE) if f not in old]
        if old:
            where.append(f"{path} is older than its source: it lacks {', '.join(old)}. Run mcp/build.sh{' on a Mac' if where is warnings else ''}")
        elif "Mac program is still" in read("README.md").decode() and where is warnings:
            problems.append("README.md says the Mac program is older, but it's up to date")


check_parts()
check_zip()
check_programs()
for w in warnings:
    print("WARNING:", w)
for p in problems:
    print("PROBLEM:", p)
print("Not ready to release" if problems else "Ready to release" + (", with warnings" if warnings else ""))
sys.exit(bool(problems))
