"""retex — one-time scene cleanup before material rebuild + export.

Runs headless inside Blender 4.3+:

  /Applications/Blender.app/Contents/MacOS/Blender --background --factory-startup \
    --python-exit-code 1 --python prep_scene.py -- \
    input.blend --out prepped.blend \
    [--armature root] [--fps 30] [--prop SM_gitar_StaticMesh:pelvis] [--report report.json]

What it does:
  0. Optionally assembles modular clothing (--modular FBX, repeatable) BEFORE
     dedup: imports each modular FBX, aligns its (identical UE) armature onto the
     kept armature, repoints the mesh's Armature modifier to the kept armature,
     reparents the mesh keeping its world transform, deletes the imported armature
     + empties, and renames the mesh distinctly. Running before dedup is essential
     — the mesh is now bound to the KEPT armature, so dedup keeps it instead of
     treating it as a duplicate to delete.
  1. Keeps the named armature (default "root") — the one carrying the NLA
     animation library — and deletes every OTHER armature object plus any mesh
     bound to a deleted armature (Armature modifier target or parent chain).
     Repeated animation-FBX imports leave one full duplicate mesh+armature set
     per clip; this removes them all in one pass.
  2. Remaps duplicate materials (Foo.001, Foo.002, ...) to one canonical
     material per base name and renames it to the base name.
  3. Optionally bone-parents a prop mesh (e.g. the guitar) to a bone of the
     kept armature, preserving its current world transform.
  4. Optionally sets scene fps (UE animations are typically 30 fps; a stray
     25 fps scene plays everything 17% slow and mistimes glTF export).
  5. Purges all orphaned data and saves to --out (input is never overwritten).
"""

import argparse
import json
import os
import re
import sys
from pathlib import Path

import bpy

LOG_PREFIX = "[retex]"


def log(msg):
    print(f"{LOG_PREFIX} {msg}", flush=True)


def parse_bone_list(spec):
    """'a, b ,c' -> ['a','b','c'] (drops blanks)."""
    return [b.strip() for b in spec.split(",") if b.strip()]


def parse_cli():
    argv = sys.argv
    argv = argv[argv.index("--") + 1:] if "--" in argv else []
    p = argparse.ArgumentParser(prog="prep_scene.py")
    p.add_argument("input", help=".blend file")
    p.add_argument("--out", required=True)
    p.add_argument("--armature", default="root", help="armature object to keep")
    p.add_argument("--fps", type=int, help="set scene fps (e.g. 30)")
    p.add_argument("--modular", action="append", default=[], metavar="FBX",
                   help="import a modular clothing FBX (repeatable), align its "
                        "imported armature onto the kept --armature (same UE "
                        "skeleton), repoint the mesh's Armature modifier to the "
                        "kept armature, reparent keeping world transform, delete "
                        "the imported armature+empties, and rename the mesh "
                        "distinctly. Runs BEFORE dedup so the rebound piece "
                        "survives and is treated uniformly by materials + bake")
    p.add_argument("--modular-audit", metavar="DIR",
                   help="AUDIT-ONLY: import each SKM_*.fbx in DIR and report which "
                        "pieces' regions are already covered by the kept mesh vs "
                        "likely-missing (by material + bbox z-region); print "
                        "[retex] AUDIT lines and exit 0 WITHOUT saving anything")
    p.add_argument("--chest-bones", metavar="a,b,c", default="spine_03,spine_02,pelvis",
                   help="comma-separated body-forward chest-bone search order for "
                        "the --prop-grip solver (default spine_03,spine_02,pelvis); "
                        "the first bone present on the kept armature is used. If "
                        "none are present the build FAILS with a clear message")
    p.add_argument("--probe-bones", metavar="a,b,c", default="pelvis,hand_l,head",
                   help="comma-separated probe bones for the transform-bake "
                        "verification (default pelvis,hand_l,head); WARNs (does not "
                        "crash) if none of them are present on the kept armature")
    p.add_argument("--prop", action="append", default=[],
                   help="OBJECT:BONE — bone-parent prop to kept armature, keeping world transform")
    p.add_argument("--normalize", action="append", default=[],
                   help="OBJECT=METERS — scale OBJECT's topmost ancestor so OBJECT's largest "
                        "world dimension equals METERS (fixes whole-rig unit mistakes, e.g. "
                        "compounded 0.01 FBX import scales leaving a 2cm character)")
    p.add_argument("--resize", action="append", default=[],
                   help="OBJECT=METERS — scale OBJECT's OWN object scale so its largest world "
                        "dimension equals METERS (fixes an individual prop inside a rig)")
    p.add_argument("--prop-grip",
                   help="OBJ:NECK_BONE:STRUM_BONE:CLIP:FRAME — pose the prop into a "
                        "two-hand grip (e.g. a guitar) evaluated at CLIP's FRAME: its "
                        "long axis runs from the strum hand toward the neck hand, its "
                        "face points away from the body. Applied while the prop is "
                        "bone-parented, so it stays rigidly attached afterwards")
    p.add_argument("--grip-center", type=float, default=0.30,
                   help="prop center along the neck axis from the strum hand, as a "
                        "fraction of prop length (default 0.30)")
    p.add_argument("--grip-out", type=float, default=0.0,
                   help="outward offset from the body in meters (default 0.0 keeps "
                        "the prop at the hand plane; positive pushes it forward, "
                        "which can leave the hands behind the prop)")
    p.add_argument("--grip-flip-neck", action="store_true",
                   help="flip which end of the prop points at the neck hand")
    p.add_argument("--grip-flip-face", action="store_true",
                   help="flip which face of the prop points away from the body")
    p.add_argument("--bake-transforms", action="store_true",
                   help="bake all object scales/rotations into geometry and bone rest "
                        "data (and rescale pose-location keyframes to match) so the "
                        "export has identity node transforms. REQUIRED for skinned "
                        "rigs bound for RealityKit: it composes ancestor Xform scales "
                        "for rigid meshes but NOT for skinned ones, so a rig that "
                        "relies on hierarchy scale renders at the wrong size in "
                        "Quick Look/RealityKit while looking correct in usdrecord")
    p.add_argument("--report", help="write JSON report here")
    return p.parse_args(argv)


def apply_prop_grip(keep_arm, args, report):
    from mathutils import Matrix, Vector

    obj_name, neck_bone, strum_bone, clip, frame = args.prop_grip.split(":")
    obj = bpy.data.objects.get(obj_name)
    if obj is None:
        raise RuntimeError(f"--prop-grip object '{obj_name}' not found")
    for b in (neck_bone, strum_bone):
        if b not in keep_arm.pose.bones:
            raise RuntimeError(f"--prop-grip bone '{b}' not in {keep_arm.name}")
    ad = keep_arm.animation_data
    tracks = list(ad.nla_tracks) if ad else []
    if clip not in [t.name for t in tracks]:
        raise RuntimeError(f"--prop-grip clip '{clip}' not among NLA tracks")

    prev_mute = {t.name: t.mute for t in tracks}
    prev_frame = bpy.context.scene.frame_current
    try:
        for t in tracks:
            t.mute = t.name != clip
        bpy.context.scene.frame_set(int(frame))
        bpy.context.view_layer.update()

        aw = keep_arm.matrix_world
        hl = aw @ keep_arm.pose.bones[neck_bone].head    # fret hand
        hr = aw @ keep_arm.pose.bones[strum_bone].head   # strum hand
        chest_candidates = parse_bone_list(args.chest_bones)
        chest_bone = next((b for b in chest_candidates
                           if b in keep_arm.pose.bones), None)
        if chest_bone is None:
            # Guard: without a body-forward chest reference the grip solver used to
            # index pose.bones[None] and crash. Fail loudly and actionably instead.
            sys.exit(
                f"{LOG_PREFIX} ERROR no chest bone found on '{keep_arm.name}' — "
                f"tried {chest_candidates}; the --prop-grip solver needs a "
                f"body-forward reference bone. Override with "
                f"--chest-bones a,b,c (pose bones present: "
                f"{sorted(pb.name for pb in keep_arm.pose.bones)[:20]}...)")
        chest = aw @ keep_arm.pose.bones[chest_bone].head
        log(f"grip: using chest bone '{chest_bone}' (from {chest_candidates})")

        # canonical prop frame from its local geometry
        bb = [Vector(c) for c in obj.bound_box]
        bb_min = Vector((min(c[i] for c in bb) for i in range(3)))
        bb_max = Vector((max(c[i] for c in bb) for i in range(3)))
        ext = bb_max - bb_min
        center_local = (bb_min + bb_max) / 2
        axes = sorted(range(3), key=lambda i: ext[i])
        i_face, i_long = axes[0], axes[2]

        # headstock = the narrower end along the long axis
        coords = [v.co for v in obj.data.vertices]
        lo, hi = bb_min[i_long], bb_max[i_long]
        span = hi - lo

        def end_spread(sel):
            pts = [c for c in coords if sel(c[i_long])]
            if not pts:
                return 0.0
            return max(max(p[i] for p in pts) - min(p[i] for p in pts)
                       for i in range(3) if i != i_long)

        top = end_spread(lambda v: v > hi - 0.2 * span)
        bot = end_spread(lambda v: v < lo + 0.2 * span)
        long_sign = 1.0 if top < bot else -1.0     # +long points at headstock
        if args.grip_flip_neck:
            long_sign = -long_sign

        e = [Vector((1 if i == j else 0 for i in range(3))) for j in range(3)]
        l_loc = e[i_long] * long_sign
        # flip-face negates the LOCAL face axis (rolls the prop 180° about its
        # neck axis in place) — never the world outward direction, which would
        # relocate the prop behind the body
        f_loc = e[i_face] * (-1.0 if args.grip_flip_face else 1.0)
        basis_loc = Matrix((l_loc, f_loc, l_loc.cross(f_loc))).transposed()

        # target frame from the hands
        neck_dir = (hl - hr).normalized()
        mid = (hl + hr) / 2
        fwd = mid - chest
        fwd -= fwd.dot(Vector((0, 0, 1))) * Vector((0, 0, 1))
        fwd.normalize()
        face_t = (fwd - fwd.dot(neck_dir) * neck_dir).normalized()
        basis_t = Matrix((neck_dir, face_t, neck_dir.cross(face_t))).transposed()

        R = basis_t @ basis_loc.inverted()
        s = obj.matrix_world.to_scale().x
        prop_len = ext[i_long] * s
        center_t = hr + neck_dir * (args.grip_center * prop_len) + face_t * args.grip_out

        W = (Matrix.Translation(center_t) @ R.to_4x4()
             @ Matrix.Scale(s, 4) @ Matrix.Translation(-center_local))
        obj.matrix_world = W
        bpy.context.view_layer.update()
        log(f"grip: {obj_name} posed between {strum_bone} {tuple(round(v, 3) for v in hr)} "
            f"and {neck_bone} {tuple(round(v, 3) for v in hl)} at {clip}[{frame}] "
            f"(len {prop_len:.2f}m, center_fract {args.grip_center}, out {args.grip_out}m)")
        report["grip"] = {"object": obj_name, "clip": clip, "frame": int(frame),
                          "neck_hand": tuple(round(v, 4) for v in hl),
                          "strum_hand": tuple(round(v, 4) for v in hr),
                          "prop_len_m": round(prop_len, 4)}
    finally:
        for t in tracks:
            t.mute = prev_mute[t.name]
        bpy.context.scene.frame_set(prev_frame)
        bpy.context.view_layer.update()


def sample_world_positions(arm, frames, probe_bones=("pelvis", "hand_l", "head")):
    """World positions of a few probe points at given frames — used to verify the
    transform bake did not move anything.

    probe_bones names the armature bones to sample; MESH bbox centers are always
    sampled too. If none of the requested bones are present on the armature the
    caller should already have warned (see resolve_probe_bones)."""
    out = []
    scene = bpy.context.scene
    probes = [b for b in probe_bones if arm and b in arm.pose.bones]
    for f in frames:
        scene.frame_set(f)
        bpy.context.view_layer.update()
        for b in probes:
            v = arm.matrix_world @ arm.pose.bones[b].head
            out.append((f, b, tuple(v)))
        for o in bpy.context.scene.objects:
            if o.type == "MESH":
                # bbox center, not origin — a transform bake legitimately moves
                # origins while leaving the visible geometry in place
                from mathutils import Vector
                corners = [o.matrix_world @ Vector(c) for c in o.bound_box]
                center = sum(corners, Vector()) / 8.0
                out.append((f, o.name, tuple(center)))
    return out


def bake_transforms(keep_arm, report, probe_bones=("pelvis", "hand_l", "head")):
    """Bake all transforms into geometry/bone data so every object exports with
    identity TRS, and convert bone-parented props to rigid skinning.

    Pure data math (no bpy.ops — transform_apply misbehaves headless with stale
    parent evaluations). After this: armature world = identity, rest bones and
    vertices in world units (meters), pose-location keyframes rescaled to match,
    props follow their bone via a weight-1.0 vertex group + Armature modifier.
    RealityKit needs this: it composes ancestor Xform scales for rigid meshes
    but NOT for skinned ones, so hierarchy-scale rigs render at the wrong size."""
    from mathutils import Matrix

    if keep_arm is None:
        log("bake: no armature — nothing to bake")
        return

    present = [b for b in probe_bones if b in keep_arm.pose.bones]
    if not present:
        msg = (f"transform-bake probe bones {list(probe_bones)} are NONE present on "
               f"'{keep_arm.name}' — bone position safety check skipped (only mesh "
               f"bbox centers will be verified). Override with --probe-bones a,b,c")
        log(f"WARNING {msg}")
        report["warnings"].append(msg)
    else:
        log(f"bake: probe bones {present} (of requested {list(probe_bones)})")

    before = sample_world_positions(keep_arm, [1, 45], probe_bones)

    # evaluate everything in REST pose so captured transforms are pose-independent
    keep_arm.data.pose_position = "REST"
    bpy.context.view_layer.update()

    meshes = [o for o in bpy.context.scene.objects if o.type == "MESH"]
    rest_worlds = {o.name: o.matrix_world.copy() for o in meshes}

    M_arm = keep_arm.matrix_world.copy()
    sx, sy, sz = M_arm.to_scale()
    if abs(sx - sy) > 0.01 * sx or abs(sx - sz) > 0.01 * sx:
        raise RuntimeError(f"non-uniform armature world scale ({sx:.4f},{sy:.4f},{sz:.4f}) "
                           f"— cannot bake safely")
    factor = sx

    ancestors = []
    p = keep_arm.parent
    while p is not None:
        ancestors.append(p)
        p = p.parent

    # 1. clean the actions FIRST — Unreal-imported takes keyframe the armature
    #    OBJECT's transform (constant scale=0.01 etc. on every frame), so the NLA
    #    rewrites the object basis on every evaluation and silently undoes any
    #    bake. Constant object-level channels are exactly what we're baking into
    #    the data, so drop them; rescale bone-local pose translations to the new
    #    rest units; keep (rescaled) varying object location as root motion.
    n_removed = n_curves = 0
    for act in bpy.data.actions:
        for fc in list(act.fcurves):
            if fc.data_path.startswith("pose.bones"):
                if fc.data_path.endswith(".location"):
                    for kp in fc.keyframe_points:
                        kp.co[1] *= factor
                        kp.handle_left[1] *= factor
                        kp.handle_right[1] *= factor
                    fc.update()
                    n_curves += 1
                continue
            values = {round(kp.co[1], 6) for kp in fc.keyframe_points}
            if len(values) <= 1:
                act.fcurves.remove(fc)
                n_removed += 1
            elif fc.data_path == "location":
                for kp in fc.keyframe_points:
                    kp.co[1] *= factor
                    kp.handle_left[1] *= factor
                    kp.handle_right[1] *= factor
                fc.update()
                log(f"bake: kept varying object-level root motion in {act.name} (rescaled)")
            else:
                msg = (f"action '{act.name}' has VARYING object-level '{fc.data_path}' "
                       f"animation — bake cannot absorb it; result may be wrong")
                log(f"WARNING {msg}")
                report["warnings"].append(msg)
    log(f"bake: removed {n_removed} constant object-level fcurves; "
        f"rescaled {n_curves} pose-location fcurves across {len(bpy.data.actions)} actions")

    # 2. bake the armature's full world transform into its rest bones
    #    (NB: matrix_basis.identity() mutates a detached copy — must assign)
    keep_arm.data.transform(M_arm)
    keep_arm.parent = None
    keep_arm.matrix_parent_inverse = Matrix.Identity(4)
    keep_arm.matrix_basis = Matrix.Identity(4)
    bpy.context.view_layer.update()
    log(f"bake: armature world scale {factor:.5f} baked into rest bones")
    report["bake"] = {"armature_scale": round(factor, 6),
                      "location_fcurves": n_curves,
                      "removed_object_fcurves": n_removed}

    # 3. every mesh: bake its rest-pose world transform into the vertices, then
    #    sit at identity directly under the armature. Bone-parented props become
    #    rigid-skinned (weight-1.0 vertex group + Armature modifier) so they ride
    #    the same skinning path as the body in every runtime.
    for o in meshes:
        bone = o.parent_bone if (o.parent is keep_arm and o.parent_type == "BONE") else None
        o.data.transform(rest_worlds[o.name])

        if bone:
            o.vertex_groups.clear()
            vg = o.vertex_groups.new(name=bone)
            vg.add(range(len(o.data.vertices)), 1.0, "REPLACE")
            if not any(m.type == "ARMATURE" for m in o.modifiers):
                mod = o.modifiers.new("Armature", "ARMATURE")
                mod.object = keep_arm
            log(f"bake: {o.name} converted from bone-parent to rigid skin on '{bone}'")

        o.parent = keep_arm
        o.parent_type = "OBJECT"
        o.matrix_parent_inverse = Matrix.Identity(4)
        o.matrix_basis = Matrix.Identity(4)
        bpy.context.view_layer.update()
        s = o.matrix_world.to_scale()
        log(f"bake: {o.name} world scale now ({s.x:.4f}, {s.y:.4f}, {s.z:.4f})")

    keep_arm.data.pose_position = "POSE"
    bpy.context.view_layer.update()

    for e in ancestors:
        if not e.children:
            log(f"bake: removing empty ancestor {e.name}")
            bpy.data.objects.remove(e)

    after = sample_world_positions(keep_arm, [1, 45], probe_bones)
    worst = 0.0
    for (f1, n1, v1), (f2, n2, v2) in zip(before, after):
        d = max(abs(v1[i] - v2[i]) for i in range(3))
        if d > 0.02:
            log(f"bake: probe '{n1}' frame {f1} moved {d * 100:.1f} cm "
                f"({tuple(round(x, 3) for x in v1)} -> {tuple(round(x, 3) for x in v2)})")
        worst = max(worst, d)
    log(f"bake: verification — max world-position deviation {worst * 100:.2f} cm "
        f"across {len(before)} probe samples")
    report["bake"]["max_deviation_cm"] = round(worst * 100, 3)
    if worst > 0.02:
        report["warnings"].append(
            f"transform bake moved probe points by up to {worst * 100:.1f} cm — inspect visually")


def world_max_dim(obj):
    """Largest world-space dimension of obj's local bounding box."""
    from mathutils import Vector
    bpy.context.view_layer.update()
    corners = [obj.matrix_world @ Vector(c) for c in obj.bound_box]
    dims = [max(c[i] for c in corners) - min(c[i] for c in corners) for i in range(3)]
    return max(dims)


def top_ancestor(obj):
    while obj.parent is not None:
        obj = obj.parent
    return obj


def apply_size_spec(spec, scale_self, report):
    obj_name, _, meters = spec.partition("=")
    obj = bpy.data.objects.get(obj_name)
    if obj is None:
        report["warnings"].append(f"size target '{obj_name}' not found — skipped")
        return
    target = float(meters)
    current = world_max_dim(obj)
    if current <= 0:
        report["warnings"].append(f"'{obj_name}' has zero-size bounds — cannot scale")
        return
    factor = target / current
    holder = obj if scale_self else top_ancestor(obj)
    holder.scale = [s * factor for s in holder.scale]
    bpy.context.view_layer.update()
    verb = "resize" if scale_self else "normalize"
    log(f"{verb} {obj_name}: {current:.4f}m -> {world_max_dim(obj):.4f}m "
        f"(x{factor:.4g} on {'itself' if scale_self else holder.name})")
    report.setdefault("scale_fixes", []).append(
        {"object": obj_name, "was_m": round(current, 5), "now_m": round(target, 5),
         "factor": round(factor, 5), "scaled": holder.name})


def armature_of(obj):
    """The armature driving this mesh via modifier or parent chain, if any."""
    for mod in getattr(obj, "modifiers", []):
        if mod.type == "ARMATURE" and mod.object is not None:
            return mod.object
    p = obj.parent
    while p is not None:
        if p.type == "ARMATURE":
            return p
        p = p.parent
    return None


def _unique_mesh_name(stem):
    """A distinct, collision-free mesh name derived from the FBX stem so a modular
    piece is easy to spot in reports and never clashes with an existing object."""
    base = f"{stem}_modular"
    name = base
    i = 1
    while bpy.data.objects.get(name) is not None:
        name = f"{base}.{i:03d}"
        i += 1
    return name


def import_modular_piece(fbx_path, keep_arm, report):
    """Productized kilt integration: import a modular clothing FBX and rebind its
    mesh(es) onto the kept armature (the UE modular pieces all ship the SAME
    skeleton, so overlaying the armatures aligns everything), then discard the
    imported armature + empties. Must run BEFORE dedup so the rebound mesh — now
    bound to the KEPT armature — survives dedup and is treated uniformly by the
    material canonicalizer and the transform bake.

    Mirrors the manual procedure first used to add the reference character's kilt:
      1. import the FBX;
      2. imported_armature.matrix_world = keep_arm.matrix_world (overlay skeletons);
      3. repoint each imported mesh's Armature modifier -> keep_arm;
      4. reparent the mesh to keep_arm, preserving world transform;
      5. delete the imported armature + empties;
      6. rename the mesh distinctly.
    """
    from mathutils import Matrix

    src = Path(fbx_path)
    if not src.exists():
        raise RuntimeError(f"--modular FBX not found: {src}")
    if keep_arm is None:
        raise RuntimeError(
            f"--modular {src.name} requires a kept armature to rebind onto, "
            f"but none was resolved (see --armature)")

    before = {o.name for o in bpy.data.objects}
    bpy.ops.import_scene.fbx(filepath=str(src.resolve()))
    new = [bpy.data.objects[n] for n in ({o.name for o in bpy.data.objects} - before)]
    imported_meshes = [o for o in new if o.type == "MESH"]
    imported_arms = [o for o in new if o.type == "ARMATURE"]
    extras = [o for o in new if o.type not in ("MESH", "ARMATURE")]

    if not imported_meshes:
        # nothing to keep; clean up whatever came in and warn
        if new:
            bpy.data.batch_remove(new)
        msg = f"--modular {src.name}: no MESH imported — skipped"
        log(f"WARNING {msg}")
        report["warnings"].append(msg)
        return

    # overlay each imported armature onto the kept armature (same UE skeleton) so
    # the imported mesh's bind aligns with the kept armature's rest pose
    for darm in imported_arms:
        darm.matrix_world = keep_arm.matrix_world.copy()
    bpy.context.view_layer.update()

    renamed = []
    for dmesh in imported_meshes:
        world = dmesh.matrix_world.copy()
        # repoint every Armature modifier to the kept armature; add one if the
        # imported mesh somehow shipped without an armature modifier
        arm_mods = [m for m in dmesh.modifiers if m.type == "ARMATURE"]
        if arm_mods:
            for m in arm_mods:
                m.object = keep_arm
        else:
            mod = dmesh.modifiers.new("Armature", "ARMATURE")
            mod.object = keep_arm
        # reparent to the kept armature keeping the world transform
        dmesh.parent = keep_arm
        dmesh.parent_type = "OBJECT"
        dmesh.matrix_parent_inverse = keep_arm.matrix_world.inverted()
        dmesh.matrix_world = world
        new_name = _unique_mesh_name(src.stem)
        old_name = dmesh.name
        dmesh.name = new_name
        renamed.append((old_name, new_name))
        bpy.context.view_layer.update()

    # discard the imported armature(s) + empties — the kept armature drives it now.
    # Capture names BEFORE batch_remove: afterwards the Python refs are dead and
    # touching o.name raises ReferenceError (StructRNA removed).
    to_remove = imported_arms + extras
    removed_names = [o.name for o in to_remove]
    if to_remove:
        bpy.data.batch_remove(to_remove)

    for old_name, new_name in renamed:
        mesh = bpy.data.objects.get(new_name)
        mats = [s.material.name if s.material else None
                for s in (mesh.material_slots if mesh else [])]
        log(f"modular: {src.name} '{old_name}' -> '{new_name}' rebound to "
            f"{keep_arm.name} (materials {mats})")
    report.setdefault("modular_pieces", []).append(
        {"fbx": str(src), "meshes": [n for _, n in renamed],
         "removed": removed_names})


def _mesh_slot_zregions(mesh):
    """Per-material-slot world-Z coverage of a mesh:
       [{slot, material, faces, z_min, z_max}] for slots with geometry.
    Used by the modular audit to compare a modular piece's region against what the
    kept mesh already covers."""
    from mathutils import Vector
    me = mesh.data
    zmin, zmax, cnt = {}, {}, {}
    mw = mesh.matrix_world
    world_z = [(mw @ v.co).z for v in me.vertices]
    for p in me.polygons:
        si = p.material_index
        cnt[si] = cnt.get(si, 0) + 1
        for vi in p.vertices:
            z = world_z[vi]
            zmin[si] = min(zmin.get(si, 1e9), z)
            zmax[si] = max(zmax.get(si, -1e9), z)
    out = []
    for i, slot in enumerate(mesh.material_slots):
        if cnt.get(i):
            out.append({"slot": i,
                        "material": slot.material.name if slot.material else None,
                        "faces": cnt[i],
                        "z_min": round(zmin[i], 4), "z_max": round(zmax[i], 4)})
    return out


def modular_audit(directory, kept_meshes, report):
    """Import each SKM_*.fbx in DIR and report — WITHOUT saving — which pieces are
    likely already covered by the kept mesh(es) vs likely-missing, by comparing
    material name and bbox z-region. Prints [retex] AUDIT lines and returns a list
    of per-piece dicts (also stashed in report['modular_audit']).

    Coverage heuristic (deliberately conservative — the point is to never silently
    drop a piece like the kilt again):
      * material match  — a kept slot shares the piece's material name (or base
        name) => the piece's textures are already in the assembled mesh;
      * z-region overlap — the piece's world-Z span overlaps a kept slot's span.
    A piece is 'COVERED' only when its material matches AND its z-region overlaps;
    'MISSING' when neither holds; 'CHECK' for the ambiguous middle.
    """
    from mathutils import Vector

    d = Path(directory)
    if not d.is_dir():
        raise RuntimeError(f"--modular-audit DIR not a directory: {d}")
    fbxs = sorted(d.glob("SKM_*.fbx"))
    log(f"AUDIT scanning {d} — {len(fbxs)} SKM_*.fbx piece(s)")

    # snapshot the kept mesh coverage (material names + z-regions) BEFORE we clobber
    # the scene with factory reads for each imported piece
    kept_cov = []
    for m in kept_meshes:
        for r in _mesh_slot_zregions(m):
            kept_cov.append({"mesh": m.name, **r})
    kept_mat_names = {base_name(c["material"]) for c in kept_cov if c["material"]}
    log(f"AUDIT kept meshes: {[m.name for m in kept_meshes]} "
        f"({len(kept_cov)} textured slots, {len(kept_mat_names)} distinct materials)")
    for c in kept_cov:
        log(f"AUDIT   kept {c['mesh']} slot{c['slot']} {c['material']}: "
            f"faces={c['faces']} z=[{c['z_min']:.2f}..{c['z_max']:.2f}]")

    results = []
    for fbx in fbxs:
        name = fbx.stem
        bpy.ops.wm.read_factory_settings(use_empty=True)
        try:
            bpy.ops.import_scene.fbx(filepath=str(fbx.resolve()))
        except Exception as exc:  # noqa: BLE001 — audit must never abort the batch
            log(f"AUDIT {name}: IMPORT FAILED ({exc}) — skipped")
            results.append({"piece": name, "status": "IMPORT_FAILED", "error": str(exc)})
            continue
        mesh = next((o for o in bpy.context.scene.objects if o.type == "MESH"), None)
        if mesh is None:
            log(f"AUDIT {name}: no MESH — skipped")
            results.append({"piece": name, "status": "NO_MESH"})
            continue

        mats = [s.material.name for s in mesh.material_slots if s.material]
        bb = [mesh.matrix_world @ Vector(c) for c in mesh.bound_box]
        pz_min = min(c.z for c in bb)
        pz_max = max(c.z for c in bb)
        mat_match = any(base_name(m) in kept_mat_names for m in mats)
        z_overlap = any(not (pz_max < c["z_min"] or pz_min > c["z_max"]) for c in kept_cov)

        if mat_match and z_overlap:
            status = "COVERED"
        elif not mat_match and not z_overlap:
            status = "MISSING"
        else:
            status = "CHECK"
        log(f"AUDIT {name}: {status} verts={len(mesh.data.vertices)} "
            f"z=[{pz_min:.2f}..{pz_max:.2f}] mat_match={mat_match} "
            f"z_overlap={z_overlap} materials={mats}")
        results.append({"piece": name, "status": status,
                        "materials": mats, "verts": len(mesh.data.vertices),
                        "z_min": round(pz_min, 4), "z_max": round(pz_max, 4),
                        "mat_match": mat_match, "z_overlap": z_overlap})

    covered = [r["piece"] for r in results if r["status"] == "COVERED"]
    missing = [r["piece"] for r in results if r["status"] == "MISSING"]
    check = [r["piece"] for r in results if r["status"] == "CHECK"]
    log(f"AUDIT summary: covered={covered} missing={missing} check={check}")
    report["modular_audit"] = {"dir": str(d), "pieces": results,
                               "covered": covered, "missing": missing, "check": check}
    return results


def base_name(n):
    """Strip a Blender numeric duplicate suffix (Foo.001 -> Foo)."""
    return re.sub(r"\.\d+$", "", n) if n else n


def main():
    args = parse_cli()
    report = {"deleted_objects": [], "kept_meshes": [], "material_remaps": {},
              "nla_tracks": [], "warnings": []}

    bpy.ops.wm.open_mainfile(filepath=str(Path(args.input).resolve()))

    keep_arm = bpy.data.objects.get(args.armature)
    scene_arms = [o.name for o in bpy.context.scene.objects if o.type == "ARMATURE"]
    if keep_arm is not None and keep_arm.type != "ARMATURE":
        raise RuntimeError(
            f"object '{args.armature}' exists but is type {keep_arm.type}, not ARMATURE")
    if keep_arm is None:
        if args.armature != "root" or scene_arms:
            raise RuntimeError(
                f"armature object '{args.armature}' not found; armatures in scene: "
                f"{scene_arms or 'none'} ('root' is the default — override with --armature)")
        log("no armature in scene — skipping armature dedupe, prop parenting, NLA report")

    # --- 0a. modular audit (report-only; runs before dedup, never saves) -----
    if args.modular_audit:
        # audit against the CURRENT kept meshes — those bound to the kept armature
        # (or every mesh when there's no armature, matching what prep would keep)
        if keep_arm is not None:
            audit_meshes = [o for o in bpy.context.scene.objects
                            if o.type == "MESH" and armature_of(o) is keep_arm]
        else:
            audit_meshes = [o for o in bpy.context.scene.objects if o.type == "MESH"]
        modular_audit(args.modular_audit, audit_meshes, report)
        log("AUDIT complete — exiting without saving (--modular-audit is report-only)")
        if args.report:
            Path(args.report).write_text(json.dumps(report, indent=2))
            log(f"REPORT {args.report}")
        return

    # --- 0b. assemble modular clothing (before dedup so pieces survive) -------
    if args.modular:
        if keep_arm is None:
            raise RuntimeError(
                "--modular requires a kept armature to rebind onto, but the scene "
                "has no armature (see --armature)")
        for fbx in args.modular:
            import_modular_piece(fbx, keep_arm, report)

    # --- 1. delete duplicate armatures and everything bound to them ---------
    doomed = set()
    if keep_arm is not None:
        for obj in bpy.context.scene.objects:
            if obj.type == "ARMATURE" and obj is not keep_arm:
                doomed.add(obj)
        for obj in bpy.context.scene.objects:
            if obj.type == "MESH" and armature_of(obj) in doomed:
                doomed.add(obj)

        def chain_hits_doomed(obj):
            p = obj.parent
            while p is not None:
                if p in doomed:
                    return True
                p = p.parent
            return False

        # non-mesh members of doomed hierarchies (empties etc.) go too
        for obj in bpy.context.scene.objects:
            if obj not in doomed and obj.type not in ("ARMATURE", "MESH") and chain_hits_doomed(obj):
                doomed.add(obj)

        # survivors directly parented to a doomed object keep their world transform
        # (deletion nulls the parent pointer without compensating)
        reparented = [(o, o.matrix_world.copy())
                      for o in bpy.context.scene.objects
                      if o not in doomed and o.parent in doomed]

        for obj in doomed:
            report["deleted_objects"].append(f"{obj.name} ({obj.type})")
        log(f"deleting {len(doomed)} duplicate objects "
            f"({sum(1 for o in doomed if o.type == 'ARMATURE')} armatures, "
            f"{sum(1 for o in doomed if o.type == 'MESH')} meshes, "
            f"{sum(1 for o in doomed if o.type not in ('ARMATURE', 'MESH'))} other)")
        bpy.data.batch_remove(doomed)

        for obj, world in reparented:
            bpy.context.view_layer.update()
            obj.matrix_world = world
            log(f"preserved world transform of {obj.name} (its parent was deleted)")

    # --- 2. canonicalize duplicate materials --------------------------------
    def base_name(n):
        return re.sub(r"\.\d+$", "", n)

    def image_set(mat):
        if not mat.use_nodes:
            return set()
        return {n.image.filepath for n in mat.node_tree.nodes
                if n.type == "TEX_IMAGE" and n.image is not None}

    canonical = {}
    for obj in bpy.context.scene.objects:
        if obj.type != "MESH":
            continue
        for slot in obj.material_slots:
            if slot.material is None:
                continue
            b = base_name(slot.material.name)
            canon = canonical.setdefault(b, slot.material)
            if slot.material is not canon:
                log(f"MERGED {slot.material.name} -> {canon.name}")
                if image_set(slot.material) != image_set(canon):
                    msg = (f"merged materials '{slot.material.name}' and '{canon.name}' "
                           f"reference different images — same-name collision of "
                           f"genuinely different materials?")
                    log(f"WARNING {msg}")
                    report["warnings"].append(msg)
                report["material_remaps"][slot.material.name] = canon.name
                slot.material = canon

    bpy.data.orphans_purge(do_recursive=True)

    for b, mat in canonical.items():
        if mat.name != b:
            old = mat.name
            existing = bpy.data.materials.get(b)
            if existing is not None and existing is not mat:
                report["warnings"].append(
                    f"cannot rename {old} -> {b}: name still taken by a used material")
            else:
                mat.name = b
                report["material_remaps"][old] = b

    # --- 3. bone-parent props ------------------------------------------------
    if args.prop and keep_arm is None:
        report["warnings"].append("--prop given but scene has no armature — skipped")
    for spec in args.prop if keep_arm is not None else []:
        obj_name, _, bone = spec.partition(":")
        obj = bpy.data.objects.get(obj_name)
        if obj is None:
            report["warnings"].append(f"prop '{obj_name}' not found — skipped")
            continue
        if bone not in keep_arm.data.bones:
            report["warnings"].append(f"bone '{bone}' not in {keep_arm.name} — skipped")
            continue
        if obj.parent is keep_arm and obj.parent_type == "BONE" and obj.parent_bone == bone:
            log(f"prop {obj_name} already bone-parented to {bone}")
            continue
        world = obj.matrix_world.copy()
        obj.parent = keep_arm
        obj.parent_type = "BONE"
        obj.parent_bone = bone
        bpy.context.view_layer.update()
        obj.matrix_world = world
        log(f"prop {obj_name} bone-parented to {keep_arm.name}:{bone} (world transform preserved)")

    # --- 3.5 scale normalization ----------------------------------------------
    for spec in args.normalize:
        apply_size_spec(spec, scale_self=False, report=report)
    for spec in args.resize:
        apply_size_spec(spec, scale_self=True, report=report)

    # --- 3.55 two-hand grip posing ----------------------------------------------
    if args.prop_grip:
        if keep_arm is None:
            report["warnings"].append("--prop-grip given but no armature — skipped")
        else:
            apply_prop_grip(keep_arm, args, report)

    # --- 3.6 transform bake -----------------------------------------------------
    if args.bake_transforms:
        bake_transforms(keep_arm, report, parse_bone_list(args.probe_bones))

    # --- 4. fps ---------------------------------------------------------------
    old_fps = bpy.context.scene.render.fps
    if args.fps and args.fps != old_fps:
        bpy.context.scene.render.fps = args.fps
        log(f"scene fps {old_fps} -> {args.fps}")
        report["fps"] = {"old": old_fps, "new": args.fps}
    else:
        report["fps"] = {"old": old_fps, "new": old_fps}

    # --- 5. report + save ------------------------------------------------------
    if keep_arm is not None:
        ad = keep_arm.animation_data
        if ad:
            for track in ad.nla_tracks:
                for strip in track.strips:
                    report["nla_tracks"].append(
                        f"{track.name}: {strip.name} [{int(strip.frame_start)}-{int(strip.frame_end)}]"
                        f"{' MUTED' if track.mute else ''}")
        if not report["nla_tracks"]:
            report["warnings"].append(f"{keep_arm.name} has NO NLA tracks — nothing will export as animation")

    kept_meshes = [o for o in bpy.context.scene.objects if o.type == "MESH"]
    skinned = [o.name for o in kept_meshes
               if any(m.type == "ARMATURE" and m.object is keep_arm for m in o.modifiers)]
    report["kept_meshes"] = [f"{o.name}{' (skinned)' if o.name in skinned else ''}" for o in kept_meshes]
    if len(skinned) > 1:
        report["warnings"].append(
            f"multiple meshes still skinned to {keep_arm.name}: {skinned} — overlapping duplicates?")

    out = Path(args.out).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    bpy.ops.wm.save_as_mainfile(filepath=str(out))
    log(f"SAVED {out}")

    for w in report["warnings"]:
        log(f"WARNING {w}")
    log(f"kept meshes: {report['kept_meshes']}")
    if keep_arm is not None:
        log(f"NLA library on {keep_arm.name}: {len(report['nla_tracks'])} strips")

    if args.report:
        Path(args.report).write_text(json.dumps(report, indent=2))
        log(f"REPORT {args.report}")


# Run as a Blender --python script; skip when imported for unit tests
# (RETEX_NO_MAIN=1) so helpers like import_modular_piece/modular_audit can be
# exercised in isolation.
if os.environ.get("RETEX_NO_MAIN") != "1":
    main()
