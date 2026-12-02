"""retex — rebuild PBR shader graphs from texture naming conventions.

Runs headless inside Blender 4.3+:

  /Applications/Blender.app/Contents/MacOS/Blender --background --factory-startup \
    --python-exit-code 1 --python rebuild_materials.py -- \
    input.blend --config retex.json \
    --textures <set_dir> [--textures <set_dir> ...] \
    --out output.blend [--report report.json] [--strict]

For every material assigned to a mesh in the scene, derives a texture slot key
from the material name (config slot_patterns + slot_aliases), finds that slot's
maps in the given texture directories, wipes the node tree, and rebuilds the
glTF-canonical Principled BSDF graph:

  BaseColor (sRGB)      -> Base Color
  ORM (Non-Color)       -> Separate Color: G -> Roughness, B -> Metallic,
                           R -> "glTF Material Output" group (Occlusion) so the
                           glTF exporter keeps AO sharing the same packed texture
  Normal (Non-Color)    -> Normal Map -> Normal
  Emissive (sRGB)       -> Emission Color, Emission Strength = 1.0
                           (defaults to 0.0 in Blender 4.x = invisible emissive)
  Alfa (Non-Color)      -> Math ROUND -> Alpha (exports as alphaMode MASK)

Materials with no matching textures get a fallback (flagged in report): the config
neutral gray, unless --fallback-overrides supplies a hand-picked per-material color
(e.g. the catfish barbel-ring `Fbx Default Material 2`, whose UVs can't sample any
atlas — see build_fallback / srgb_to_linear).
"""

import argparse
import json
import re
import sys
from pathlib import Path

import bpy

LOG_PREFIX = "[retex]"

# channel keys build_graph knows how to wire; anything else in channel_map is a
# config error (a key without a builder would silently claim success)
SUPPORTED_CHANNELS = {"base_color", "orm", "normal", "emissive", "alpha",
                      "roughness", "metallic", "ao"}


def log(msg):
    print(f"{LOG_PREFIX} {msg}", flush=True)


def load_config(path):
    cfg = json.loads(Path(path).read_text())
    unsupported = {c: v["key"] for c, v in cfg["channel_map"].items()
                   if v["key"] not in SUPPORTED_CHANNELS}
    if unsupported:
        log(f"ERROR channel_map keys with no graph builder: {unsupported} "
            f"(supported: {sorted(SUPPORTED_CHANNELS)})")
        sys.exit(2)
    # aliases are matched against lower()-ed slot text — normalize both sides
    cfg["slot_aliases"] = {k.lower(): v.lower()
                           for k, v in cfg.get("slot_aliases", {}).items()}
    return cfg


def parse_cli():
    argv = sys.argv
    argv = argv[argv.index("--") + 1:] if "--" in argv else []
    p = argparse.ArgumentParser(prog="rebuild_materials.py")
    p.add_argument("input", help=".blend or .fbx file")
    p.add_argument("--config", required=True)
    p.add_argument("--textures", action="append", required=True,
                   help="texture set directory (repeatable)")
    p.add_argument("--out", required=True, help="output .blend path")
    p.add_argument("--report", help="write JSON report here")
    p.add_argument("--strict", action="store_true",
                   help="exit non-zero if any mesh material has no matching textures")
    p.add_argument("--fallback-overrides",
                   help="JSON {material: {color:[r,g,b] sRGB, roughness?, metallic?}} of "
                        "per-material fallback colors (resolved per outfit by the orchestrator) "
                        "baked instead of the generic gray for those materials")
    return p.parse_args(argv)


def open_input(path):
    path = Path(path).resolve()
    if not path.exists():
        raise FileNotFoundError(path)
    if path.suffix.lower() == ".blend":
        bpy.ops.wm.open_mainfile(filepath=str(path))
    elif path.suffix.lower() == ".fbx":
        bpy.ops.wm.read_factory_settings(use_empty=True)
        bpy.ops.import_scene.fbx(filepath=str(path))
    else:
        raise ValueError(f"unsupported input type: {path.suffix}")


def index_textures(roots, cfg):
    """Return {(slot_lower, channel_key): Path} plus the set of all indexed files."""
    pattern = re.compile(cfg["texture_pattern"], re.IGNORECASE)
    channel_map = cfg["channel_map"]
    index, indexed_files, collisions = {}, set(), []
    for root in roots:
        root = Path(root).resolve()
        if not root.is_dir():
            raise FileNotFoundError(f"texture dir not found: {root}")
        for f in sorted(root.rglob("*")):
            if not f.is_file():
                continue
            m = pattern.match(f.name)
            if not m:
                continue
            channel = next((c for c in channel_map if c.lower() == m.group("channel").lower()), None)
            if channel is None:
                log(f"WARNING {f.name} matched texture_pattern but channel "
                    f"'{m.group('channel')}' has no channel_map entry — skipped")
                continue
            key = (m.group("slot").lower(), channel_map[channel]["key"])
            if key in index and index[key] != f:
                collisions.append(f"{key}: {index[key]} vs {f}")
            index[key] = f
            indexed_files.add(f)
    for c in collisions:
        log(f"WARNING texture collision, last wins: {c}")
    return index, indexed_files


def slot_for_material(mat_name, cfg):
    """Derive the texture slot key from a material name, or None."""
    base = re.sub(r"\.\d+$", "", mat_name)  # strip Blender's .001 suffix
    for pat in cfg["slot_patterns"]:
        m = re.match(pat, base)
        if m:
            slot = m.group("slot").lower()
            return cfg.get("slot_aliases", {}).get(slot, slot)
    return None


def gltf_occlusion_group():
    """The glTF exporter only exports AO wired into a node group named exactly
    'glTF Material Output' with an input socket named 'Occlusion'."""
    ng = bpy.data.node_groups.get("glTF Material Output")
    if ng is None:
        ng = bpy.data.node_groups.new("glTF Material Output", "ShaderNodeTree")
        ng.interface.new_socket(name="Occlusion", in_out="INPUT",
                                socket_type="NodeSocketFloat")
        ng.nodes.new("NodeGroupInput")
    return ng


def load_image(path, colorspace):
    img = bpy.data.images.load(str(path), check_existing=True)
    img.colorspace_settings.name = colorspace
    return img


def alpha_source_socket(img):
    """'Color' or 'Alpha' — whichever channel of an Alfa map actually carries the
    mask. RGB-only images always use Color; for RGBA, probe a 64x64 downscale:
    if the alpha channel varies, the mask lives there (white-RGB convention) and
    wiring Color would export fully opaque."""
    if img.depth < 32:
        return "Color"
    probe = img.copy()
    try:
        probe.scale(64, 64)
        px = [0.0] * (64 * 64 * 4)
        probe.pixels.foreach_get(px)
        alpha = px[3::4]
        return "Alpha" if (max(alpha) - min(alpha)) > 0.01 else "Color"
    finally:
        bpy.data.images.remove(probe)


def build_graph(mat, tex, cfg):
    """tex: {channel_key: Path}. Rebuilds mat's node tree in place."""
    colorspaces = {v["key"]: v["colorspace"] for v in cfg["channel_map"].values()}
    mat.use_nodes = True
    nt = mat.node_tree
    nt.nodes.clear()

    out = nt.nodes.new("ShaderNodeOutputMaterial")
    out.location = (900, 0)
    bsdf = nt.nodes.new("ShaderNodeBsdfPrincipled")
    bsdf.location = (500, 0)
    nt.links.new(bsdf.outputs["BSDF"], out.inputs["Surface"])
    bsdf.inputs["Emission Strength"].default_value = 0.0

    def img_node(key, y):
        n = nt.nodes.new("ShaderNodeTexImage")
        n.image = load_image(tex[key], colorspaces[key])
        n.location = (-250, y)
        n.label = Path(tex[key]).stem
        return n

    if "base_color" in tex:
        n = img_node("base_color", 600)
        nt.links.new(n.outputs["Color"], bsdf.inputs["Base Color"])

    if "orm" in tex:
        n = img_node("orm", 300)
        sep = nt.nodes.new("ShaderNodeSeparateColor")
        sep.mode = "RGB"
        sep.location = (100, 300)
        nt.links.new(n.outputs["Color"], sep.inputs["Color"])
        nt.links.new(sep.outputs["Green"], bsdf.inputs["Roughness"])
        nt.links.new(sep.outputs["Blue"], bsdf.inputs["Metallic"])
        grp = nt.nodes.new("ShaderNodeGroup")
        grp.node_tree = gltf_occlusion_group()
        grp.location = (500, 500)
        nt.links.new(sep.outputs["Red"], grp.inputs["Occlusion"])
        for k in ("roughness", "metallic", "ao"):
            if k in tex:
                log(f"WARNING {mat.name}: both orm and separate {k} map matched — orm wins, {k} ignored")

    # separate grayscale maps (non-ORM conventions: _Roughness/_Metallic/_AO)
    if "roughness" in tex and "orm" not in tex:
        n = img_node("roughness", 450)
        nt.links.new(n.outputs["Color"], bsdf.inputs["Roughness"])
    if "metallic" in tex and "orm" not in tex:
        n = img_node("metallic", 150)
        nt.links.new(n.outputs["Color"], bsdf.inputs["Metallic"])
    if "ao" in tex and "orm" not in tex:
        n = img_node("ao", 750)
        grp = nt.nodes.new("ShaderNodeGroup")
        grp.node_tree = gltf_occlusion_group()
        grp.location = (500, 750)
        nt.links.new(n.outputs["Color"], grp.inputs["Occlusion"])

    if "normal" in tex:
        n = img_node("normal", -300)
        nm = nt.nodes.new("ShaderNodeNormalMap")
        nm.location = (100, -300)
        nt.links.new(n.outputs["Color"], nm.inputs["Color"])
        nt.links.new(nm.outputs["Normal"], bsdf.inputs["Normal"])

    if "emissive" in tex:
        n = img_node("emissive", 0)
        nt.links.new(n.outputs["Color"], bsdf.inputs["Emission Color"])
        bsdf.inputs["Emission Strength"].default_value = 1.0

    if "alpha" in tex:
        n = img_node("alpha", -600)
        src = alpha_source_socket(n.image)
        if src == "Alpha":
            log(f"NOTE {mat.name}: Alfa mask lives in the image's alpha channel — wiring Alpha output")
        rnd = nt.nodes.new("ShaderNodeMath")
        rnd.operation = "ROUND"
        rnd.location = (100, -600)
        nt.links.new(n.outputs[src], rnd.inputs[0])
        nt.links.new(rnd.outputs["Value"], bsdf.inputs["Alpha"])


def srgb_to_linear(c):
    """One sRGB channel [0,1] -> linear. Blender node default_values are linear, so a
    hand-picked sRGB fallback color must be converted before it is plugged into the
    Principled Base Color — matching how a BaseColor *texture* is sRGB-decoded by the
    shader. (The config's neutral-gray fallback is left as-authored for back-compat.)"""
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def fallback_params(cfg, override=None):
    """Resolve (base_color_rgba_linear, roughness, metallic) for a fallback material.
    Pure (no bpy) so it is unit-testable. Override color is sRGB and is converted to
    linear; the config's neutral gray is used as-authored for back-compat."""
    fb = cfg["fallback_material"]
    if override and override.get("color"):
        r, g, b = override["color"][:3]
        base_color = [srgb_to_linear(r), srgb_to_linear(g), srgb_to_linear(b), 1.0]
        return (base_color,
                override.get("roughness", fb["roughness"]),
                override.get("metallic", fb["metallic"]))
    return list(fb["base_color"]), fb["roughness"], fb["metallic"]


def build_fallback(mat, cfg, override=None):
    """Flat, textureless material. Default is the config's neutral gray; when an
    `override` {color:[r,g,b] sRGB, roughness?, metallic?} is supplied, that
    hand-picked color is baked instead. Used for the catfish barbel-ring
    `Fbx Default Material 2`: UE's default material on the ~350 faces where the face
    barbels root, whose UVs are scattered across the whole atlas and so cannot sample
    the head texture — a flat skin-matched color is the only in-pipeline fix (a true
    scaly-skin fix needs those faces re-UV'd or reassigned to the head slot in Blender)."""
    base_color, roughness, metallic = fallback_params(cfg, override)
    mat.use_nodes = True
    nt = mat.node_tree
    nt.nodes.clear()
    out = nt.nodes.new("ShaderNodeOutputMaterial")
    out.location = (900, 0)
    bsdf = nt.nodes.new("ShaderNodeBsdfPrincipled")
    bsdf.location = (500, 0)
    nt.links.new(bsdf.outputs["BSDF"], out.inputs["Surface"])
    bsdf.inputs["Base Color"].default_value = base_color
    bsdf.inputs["Roughness"].default_value = roughness
    bsdf.inputs["Metallic"].default_value = metallic
    bsdf.inputs["Emission Strength"].default_value = 0.0


def main():
    args = parse_cli()
    cfg = load_config(args.config)
    open_input(args.input)

    index, indexed_files = index_textures(args.textures, cfg)
    channel_keys = [v["key"] for v in cfg["channel_map"].values()]

    # per-material fallback colors resolved for this outfit by the orchestrator
    fallback_overrides = {}
    if args.fallback_overrides:
        fallback_overrides = json.loads(Path(args.fallback_overrides).read_text())
        log(f"OVERRIDES {sorted(fallback_overrides)} from {args.fallback_overrides}")

    # unique materials actually assigned to mesh objects in the scene
    materials = {}
    for obj in bpy.context.scene.objects:
        if obj.type != "MESH":
            continue
        for slot in obj.material_slots:
            if slot.material is not None:
                materials[slot.material.name] = slot.material

    report = {"materials": {}, "unused_textures": [], "texture_roots": [str(Path(r).resolve()) for r in args.textures]}
    used_files = set()
    unmatched = []

    for name in sorted(materials):
        mat = materials[name]
        if name in cfg.get("ignore_materials", []):
            report["materials"][name] = {"status": "ignored"}
            log(f"IGNORED  {name}")
            continue
        slot = slot_for_material(name, cfg)
        tex = {}
        if slot is not None:
            tex = {k: index[(slot, k)] for k in channel_keys if (slot, k) in index}
        if tex:
            build_graph(mat, tex, cfg)
            used_files.update(tex.values())
            missing = [k for k in channel_keys if k not in tex]
            report["materials"][name] = {
                "status": "rebuilt", "slot": slot,
                "textures": {k: str(v) for k, v in tex.items()},
                "channels_absent": missing,
            }
            log(f"REBUILT  {name}  (slot={slot}, maps={sorted(tex)})")
        else:
            override = (fallback_overrides.get(name)
                        or fallback_overrides.get(re.sub(r"\.\d+$", "", name)))
            build_fallback(mat, cfg, override=override)
            unmatched.append(name)
            entry = {"status": "fallback", "slot": slot}
            if override and override.get("color"):
                entry["fallback_color_srgb"] = list(override["color"][:3])
            report["materials"][name] = entry
            color_desc = (f"override color {list(override['color'][:3])}"
                          if override and override.get("color") else "generic gray")
            log(f"FALLBACK {name}  (slot={slot}, {color_desc})")

    report["unused_textures"] = sorted(str(f) for f in indexed_files - used_files)
    for f in report["unused_textures"]:
        log(f"UNUSED   {f}")

    # drop orphaned images/materials left over from the old broken graphs
    bpy.data.orphans_purge(do_recursive=True)

    out = Path(args.out).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    bpy.ops.wm.save_as_mainfile(filepath=str(out))
    log(f"SAVED    {out}")

    if args.report:
        Path(args.report).write_text(json.dumps(report, indent=2))
        log(f"REPORT   {args.report}")

    rebuilt = sum(1 for r in report["materials"].values() if r["status"] == "rebuilt")
    log(f"DONE     rebuilt={rebuilt} fallback={len(unmatched)} "
        f"ignored={sum(1 for r in report['materials'].values() if r['status'] == 'ignored')}")
    if unmatched:
        log(f"NOTE     fallback materials: {unmatched}")
        if args.strict:
            print(f"{LOG_PREFIX} ERROR strict mode: {len(unmatched)} materials had "
                  f"no matching textures: {unmatched}", file=sys.stderr, flush=True)
            sys.exit(2)


main()
