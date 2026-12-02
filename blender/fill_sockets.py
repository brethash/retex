"""retex — fill boundary-loop holes in a mesh region (e.g. barbel-root sockets).

Runs headless inside Blender:

  Blender --background --factory-startup --python-exit-code 1 \
    --python fill_sockets.py -- in.blend --out out.blend \
    --object SKM_big_catfish.001 --material-prefix M_head \
    --zmin 1.0 --zmax 1.6 --ymax -0.30

Closes every boundary loop (open hole) whose bounding faces use a material whose
name starts with --material-prefix AND whose loop centroid falls inside the given
world-space box. New faces inherit that material slot and copy their UVs from the
socket rim, so the patch reads as continuous textured surface.

Motivation: the Big Catfish head mesh has open sockets on the chin where the face
barbels root. The barbels (a separate, thin, untextured shell) don't cover them, so
each root shows a dark hole into the hollow head. The mouth / eye sockets / antenna
mounts are ALSO open holes, so we scope the fill by material (head only) + a tight
chin box to leave those intact.
"""

import argparse
import sys
from collections import defaultdict

import bpy
import bmesh
from mathutils import Vector

LOG = "[retex]"


def log(m):
    print(f"{LOG} {m}", flush=True)


def parse_cli():
    argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
    p = argparse.ArgumentParser(prog="fill_sockets.py")
    p.add_argument("input")
    p.add_argument("--out", required=True)
    p.add_argument("--object", required=True, help="mesh object name to repair")
    p.add_argument("--material-prefix", required=True,
                   help="only fill holes bounded by faces whose material name starts with this")
    for b in ("xmin", "xmax", "ymin", "ymax", "zmin", "zmax"):
        p.add_argument(f"--{b}", type=float, default=None)
    p.add_argument("--max-verts", type=int, default=None,
                   help="only fill loops with at most this many verts (skip big openings)")
    p.add_argument("--dry-run", action="store_true",
                   help="report which loops would be filled; do not modify the blend")
    return p.parse_args(argv)


def in_box(w, a):
    return ((a.xmin is None or w.x >= a.xmin) and (a.xmax is None or w.x <= a.xmax) and
            (a.ymin is None or w.y >= a.ymin) and (a.ymax is None or w.y <= a.ymax) and
            (a.zmin is None or w.z >= a.zmin) and (a.zmax is None or w.z <= a.zmax))


def main():
    a = parse_cli()
    bpy.ops.wm.open_mainfile(filepath=a.input)
    obj = bpy.data.objects.get(a.object)
    if obj is None or obj.type != "MESH":
        log(f"ERROR object '{a.object}' not found or not a mesh")
        sys.exit(2)
    me, M = obj.data, obj.matrix_world
    slots = {i for i, s in enumerate(obj.material_slots)
             if s.material and s.material.name.startswith(a.material_prefix)}
    if not slots:
        log(f"ERROR no material slot on '{a.object}' starts with '{a.material_prefix}'")
        sys.exit(2)
    fill_slot = min(slots)

    bm = bmesh.new()
    bm.from_mesh(me)
    bm.verts.ensure_lookup_table()
    bm.faces.ensure_lookup_table()
    uv = bm.loops.layers.uv.active
    # snapshot each vert's UV so fill faces stay continuous with the surrounding skin
    vuv = {}
    for f in bm.faces:
        for l in f.loops:
            vuv.setdefault(l.vert, l[uv].uv.copy())

    # boundary edges bounded by a target-material face
    bnd = [e for e in bm.edges
           if len(e.link_faces) == 1 and e.link_faces[0].material_index in slots]
    adj = defaultdict(list)
    for e in bnd:
        adj[e.verts[0]].append(e)
        adj[e.verts[1]].append(e)
    seen, loops = set(), []
    for e0 in bnd:
        if e0 in seen:
            continue
        stack, comp = [e0], []
        while stack:
            e = stack.pop()
            if e in seen:
                continue
            seen.add(e)
            comp.append(e)
            for v in e.verts:
                for e2 in adj[v]:
                    if e2 not in seen:
                        stack.append(e2)
        loops.append(comp)

    targets = []
    for comp in loops:
        vs = {v for e in comp for v in e.verts}
        if a.max_verts is not None and len(vs) > a.max_verts:
            continue
        cen = sum((M @ v.co for v in vs), Vector()) / len(vs)
        if in_box(cen, a):
            targets.append(comp)
    log(f"{a.material_prefix} boundary loops={len(loops)}; matched={len(targets)}")

    if a.dry_run:
        for comp in sorted(targets, key=lambda c: -len({v for e in c for v in e.verts})):
            vs = {v for e in comp for v in e.verts}
            cen = sum((M @ v.co for v in vs), Vector()) / len(vs)
            log(f"  WOULD fill n={len(vs)} X{cen.x:+.2f} Y{cen.y:+.2f} Z{cen.z:.2f}")
        log("dry-run: no changes written")
        bm.free()
        return

    new_faces = []
    for comp in targets:
        new_faces += bmesh.ops.holes_fill(bm, edges=comp, sides=0).get("faces", [])
    for f in new_faces:
        f.material_index = fill_slot
        f.smooth = True
        for l in f.loops:
            if l.vert in vuv:
                l[uv].uv = vuv[l.vert]
    if new_faces:
        bmesh.ops.recalc_face_normals(bm, faces=new_faces)
    log(f"filled {len(targets)} holes ({len(new_faces)} faces) with slot {fill_slot}")

    bm.to_mesh(me)
    bm.free()
    bpy.ops.wm.save_as_mainfile(filepath=a.out)
    log(f"SAVED {a.out}")


main()
