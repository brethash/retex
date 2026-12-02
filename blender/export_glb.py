"""retex — GLB export: master (materials + one clip), archive (all clips), per-clip.

Runs headless inside Blender 4.3+:

  /Applications/Blender.app/Contents/MacOS/Blender --background --factory-startup \
    --python-exit-code 1 --python export_glb.py -- \
    textured.blend --out-dir build/ --name big_catfish \
    [--armature root] [--master-clip jamming] [--skip-clips] [--skip-all]

Outputs:
  <name>.glb            materials + ONLY the master clip (this becomes the master
                        USDZ; only one clip survives glTF->USD conversion anyway,
                        so we choose which one deliberately)
  <name>_all.glb        materials + all clips (archival / web preview; NOT for USDZ)
  clips/<name>_<track>.glb
                        one clip each, placeholder materials (tiny; these become
                        the per-clip USDZs consumed by AnimationLibraryComponent)

Uses glTF Animation Mode NLA_TRACKS: each NLA track exports as a named animation
clip (clip name = track name). NOTE the 4.3 exporter ignores track.mute,
strip.mute, and is_solo for clip inclusion (verified empirically) — the ONLY way
to export a subset is to remove the other tracks. We snapshot (name, action,
start) for every track once, then rebuild the needed subset before each export.
Nothing is saved back to the .blend, so this is non-destructive.
"""

import argparse
import sys
from pathlib import Path

import bpy

LOG_PREFIX = "[retex]"


def log(msg):
    print(f"{LOG_PREFIX} {msg}", flush=True)


def parse_cli():
    argv = sys.argv
    argv = argv[argv.index("--") + 1:] if "--" in argv else []
    p = argparse.ArgumentParser(prog="export_glb.py")
    p.add_argument("input", help="textured .blend")
    p.add_argument("--out-dir", required=True)
    p.add_argument("--name", required=True, help="output basename")
    p.add_argument("--armature", default="root")
    p.add_argument("--master-clip", default=None,
                   help="NLA track for the master GLB (default: first track)")
    p.add_argument("--skip-master", action="store_true")
    p.add_argument("--skip-all", action="store_true")
    p.add_argument("--skip-clips", action="store_true")
    p.add_argument("--max-texture-size", type=int, default=0,
                   help="downscale textures larger than N px before export "
                        "(session-only; the .blend is not modified). "
                        "visionOS guidance: 1024-2048")
    return p.parse_args(argv)


def downscale_textures(limit):
    for img in bpy.data.images:
        w, h = img.size
        if img.source == "FILE" and max(w, h) > limit:
            s = limit / max(w, h)
            img.scale(max(1, round(w * s)), max(1, round(h * s)))
            log(f"downscaled {img.name} {w}x{h} -> {img.size[0]}x{img.size[1]}")


def export(filepath, materials="EXPORT"):
    bpy.ops.export_scene.gltf(
        filepath=str(filepath),
        export_format="GLB",
        export_yup=True,
        export_apply=True,
        export_animations=True,
        export_animation_mode="NLA_TRACKS",
        export_optimize_animation_size=True,
        export_def_bones=False,
        export_materials=materials,
    )
    size_mb = Path(filepath).stat().st_size / 1e6
    log(f"EXPORTED {filepath} ({size_mb:.1f} MB, materials={materials})")


def snapshot_tracks(arm):
    """[(track_name, action, strip_start)] for every track with strips."""
    snap = []
    for t in arm.animation_data.nla_tracks:
        if not t.strips:
            continue
        if len(t.strips) > 1:
            log(f"WARNING track '{t.name}' has {len(t.strips)} strips; keeping only the first")
        s = t.strips[0]
        snap.append((t.name, s.action, int(s.frame_start)))
    return snap


def rebuild_tracks(arm, snap, only=None):
    """Replace all NLA tracks with the subset named in `only` (None = all)."""
    for t in list(arm.animation_data.nla_tracks):
        arm.animation_data.nla_tracks.remove(t)
    for name, action, start in snap:
        if only is not None and name not in only:
            continue
        t = arm.animation_data.nla_tracks.new()
        t.name = name
        t.strips.new(name, start, action)


def main():
    args = parse_cli()
    bpy.ops.wm.open_mainfile(filepath=str(Path(args.input).resolve()))

    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    if args.max_texture_size:
        downscale_textures(args.max_texture_size)

    # unit sanity: a wildly small/large model exports "valid" but appears blank
    # in viewers that frame it at true scale (Xcode, Quick Look, RealityKit)
    from mathutils import Vector
    for obj in bpy.context.scene.objects:
        if obj.type != "MESH":
            continue
        corners = [obj.matrix_world @ Vector(c) for c in obj.bound_box]
        dim = max(max(c[i] for c in corners) - min(c[i] for c in corners) for i in range(3))
        if dim > 0 and (dim < 0.05 or dim > 50):
            log(f"WARNING {obj.name} largest world dimension is {dim:.4f}m — "
                f"likely a unit/scale mistake; fix with prep_scene.py --normalize/--resize")

    arm = bpy.data.objects.get(args.armature)
    if arm is not None and arm.type != "ARMATURE":
        raise RuntimeError(f"object '{args.armature}' is type {arm.type}, not ARMATURE")
    snap = snapshot_tracks(arm) if arm is not None and arm.animation_data else []

    # NLA_TRACKS mode exports one clip per NLA track on EVERY object; tracks on
    # other objects would leak into the "single-clip" master and per-clip GLBs
    strays = [o.name for o in bpy.context.scene.objects
              if o is not arm and o.animation_data and o.animation_data.nla_tracks]
    if strays:
        log(f"WARNING objects with their own NLA tracks (their clips leak into "
            f"every export): {strays}")

    if not snap:
        if args.master_clip:
            raise RuntimeError(
                f"--master-clip given but "
                + (f"armature '{args.armature}' was not found"
                   if arm is None else f"'{arm.name}' has no NLA tracks with strips"))
        log("no animation data — exporting static GLB only")
        export(out_dir / f"{args.name}.glb")
        log("DONE export_glb")
        return

    names = [n for n, _, _ in snap]
    log(f"NLA tracks: {names}")

    master = args.master_clip or names[0]
    if master not in names:
        raise RuntimeError(f"master clip '{master}' not among NLA tracks {names}")

    if not args.skip_master:
        rebuild_tracks(arm, snap, only={master})
        export(out_dir / f"{args.name}.glb")

    if not args.skip_all:
        rebuild_tracks(arm, snap)
        export(out_dir / f"{args.name}_all.glb")

    if not args.skip_clips:
        clips_dir = out_dir / "clips"
        clips_dir.mkdir(exist_ok=True)
        for name in names:
            rebuild_tracks(arm, snap, only={name})
            export(clips_dir / f"{args.name}_{name}.glb", materials="PLACEHOLDER")

    log("DONE export_glb")


main()
