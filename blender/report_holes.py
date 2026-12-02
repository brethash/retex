"""retex — report open boundary-loop holes in a mesh (diagnostic for `fill_holes`).

  Blender --background --factory-startup --python-exit-code 1 \
    --python report_holes.py -- in.blend [--object NAME] [--json]

An open hole is a ring of edges each used by only one face. Lists every such loop
with its vertex count, world centroid, and the material(s) of its bounding faces —
which is exactly what you need to choose a `fill_holes` entry (object +
material_prefix + a box around the loops you want closed). Legitimate openings (an
open mouth, eye/insert sockets, sleeve cuffs) show up here too, so read the list and
scope the fill; don't blindly fill everything.

Read-only: never writes the blend.
"""

import argparse
import json
import sys
from collections import defaultdict

import bpy
import bmesh
from mathutils import Vector


def parse_cli():
    argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
    p = argparse.ArgumentParser(prog="report_holes.py")
    p.add_argument("input")
    p.add_argument("--object", default=None, help="limit to this mesh object")
    p.add_argument("--json", action="store_true", help="emit JSON instead of a table")
    return p.parse_args(argv)


def boundary_loops(bm):
    """List of loops; each loop is a list of BMVert on an open boundary."""
    adj = defaultdict(list)
    bnd = [e for e in bm.edges if len(e.link_faces) == 1]
    for e in bnd:
        adj[e.verts[0]].append(e)
        adj[e.verts[1]].append(e)
    seen, loops = set(), []
    for e0 in bnd:
        if e0 in seen:
            continue
        stack, comp = [e0], set()
        while stack:
            e = stack.pop()
            if e in seen:
                continue
            seen.add(e)
            comp.update(e.verts)
            for v in e.verts:
                for e2 in adj[v]:
                    if e2 not in seen:
                        stack.append(e2)
        loops.append(list(comp))
    return bnd, loops


def main():
    a = parse_cli()
    bpy.ops.wm.open_mainfile(filepath=a.input)
    objs = [bpy.data.objects[a.object]] if a.object else \
        [o for o in bpy.data.objects if o.type == "MESH"]
    out = {}
    for obj in objs:
        if obj.type != "MESH":
            continue
        M = obj.matrix_world
        matnames = [s.material.name if s.material else None for s in obj.material_slots]
        bm = bmesh.new()
        bm.from_mesh(obj.data)
        bnd, loops = boundary_loops(bm)
        rows = []
        for comp in loops:
            cen = sum((M @ v.co for v in comp), Vector()) / len(comp)
            # materials of the faces bounding this loop
            vs = set(comp)
            mats = set()
            for f in bm.faces:
                if any(v in vs for v in f.verts):
                    mats.add(matnames[f.material_index] if f.material_index < len(matnames) else None)
            rows.append({"verts": len(comp),
                         "centroid": [round(cen.x, 3), round(cen.y, 3), round(cen.z, 3)],
                         "materials": sorted(m for m in mats if m)})
        rows.sort(key=lambda r: -r["verts"])
        out[obj.name] = {"boundary_edges": len(bnd), "loops": rows}
        bm.free()
    if a.json:
        print(json.dumps(out, indent=2))
    else:
        for name, d in out.items():
            print(f"[retex] {name}: {len(d['loops'])} open loops, {d['boundary_edges']} boundary edges")
            for r in d["loops"]:
                c = r["centroid"]
                print(f"[retex]   n={r['verts']:<4d} X{c[0]:+.2f} Y{c[1]:+.2f} Z{c[2]:.2f}  "
                      f"[{', '.join(r['materials'])}]")


main()
