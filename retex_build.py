#!/usr/bin/env python3
"""retex_build — manifest-driven orchestrator for the retex asset pipeline (v2).

Single source of truth is the per-asset manifest (schema in STANDARDIZATION_PLAN.md).
This driver:

  1. runs prep ONCE  (scale normalize/resize + props + prop-grip + bake + modular + fps)
  2. emits per-clip donor USDZs ONCE  (glb --skip-master --skip-all, then glb2usdz each
     clip with --prim-name so cross-file skeletal binding works)
  3. builds each outfit master  (materials[--strict] -> glb -> usdz --crush --prim-name)
  4. runs the RealityKit verify gate on every master  (--expect-height band)
  5. writes <asset>.report.json  (per-outfit material coverage, clip list, verify
     results, resolved usd-core version)
  6. with --app-bundle: copies crushed masters + clips into the app's skin dir
     (--app-bundle-dir / manifest output.app_bundle_dir) and emits the app contract
     <asset_id>.skin.json there.

Usage:
    python3 retex_build.py <manifest.json> [--outfit N] [--no-clips] [--out-dir DIR]
                           [--app-bundle [--app-bundle-dir DIR]]

    --outfit N            build only outfit id N (default: all outfits in the manifest)
    --no-clips            skip the per-clip donor USDZs (emitted by default)
    --out-dir DIR         build output dir (default: <retex>/build/<asset_id>)
    --app-bundle          copy outputs into your app's resource dir + emit the
                          .skin.json contract there
    --app-bundle-dir DIR  that resource dir (else manifest output.app_bundle_dir)

Stage interfaces: blender/prep_scene.py flags, glb2usdz.sh conform behavior +
--expect-height, and the verify_usdz RealityKit probe.
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

LOG_PREFIX = "[retex]"

HERE = Path(__file__).resolve().parent
RETEX_SH = HERE / "retex.sh"
GLB2USDZ = HERE / "glb2usdz.sh"
VERIFY = HERE / "verify_usdz"
VERIFY_SH = HERE / "verify_usdz.sh"
LOCAL_VENV = HERE / ".retex-venv"


def log(msg):
    print(f"{LOG_PREFIX} {msg}", flush=True)


def die(msg, code=1):
    print(f"{LOG_PREFIX} ERROR {msg}", file=sys.stderr, flush=True)
    sys.exit(code)


def run(cmd, **kw):
    """Run a command, streaming output; raise on non-zero."""
    log("RUN " + " ".join(str(c) for c in cmd))
    return subprocess.run([str(c) for c in cmd], check=True, **kw)


# --------------------------------------------------------------------------- #
# manifest access helpers                                                      #
# --------------------------------------------------------------------------- #

def load_manifest(path):
    p = Path(path).resolve()
    if not p.is_file():
        die(f"manifest not found: {p}", 66)
    try:
        m = json.loads(p.read_text())
    except json.JSONDecodeError as e:
        die(f"manifest is not valid JSON: {e}", 65)
    for req in ("asset_id", "source", "armature", "outfits"):
        if req not in m:
            die(f"manifest missing required field '{req}'", 65)
    if "blend" not in m["source"] or "texture_root" not in m["source"]:
        die("manifest.source needs both 'blend' and 'texture_root'", 65)
    # Fail before any stage runs if the source paths are still placeholders or wrong.
    if not Path(m["source"]["blend"]).expanduser().is_file():
        die(f"manifest source.blend not found: {m['source']['blend']}", 66)
    if not Path(m["source"]["texture_root"]).expanduser().is_dir():
        die(f"manifest source.texture_root not a directory: {m['source']['texture_root']}", 66)
    for piece in m.get("modular_pieces", []):
        if not Path(piece["fbx"]).expanduser().is_file():
            die(f"manifest modular_pieces fbx not found: {piece['fbx']}", 66)
    return m, p


def resolve_usd_python():
    """Resolve the usd-core python: env RETEX_USD_PYTHON, else a `.retex-venv` next to
    the tool (create it with `retex.sh doctor`'s printed bootstrap command)."""
    env = os.environ.get("RETEX_USD_PYTHON", "")
    if env and Path(env).exists() and os.access(env, os.X_OK):
        return env
    venv = LOCAL_VENV / "bin" / "python"
    if venv.exists() and os.access(venv, os.X_OK):
        return str(venv)
    return None


def usd_core_version(py):
    if not py:
        return None
    try:
        out = subprocess.run(
            [py, "-c", "from pxr import Usd; print('.'.join(str(x) for x in Usd.GetVersion()))"],
            capture_output=True, text=True, timeout=30)
        if out.returncode == 0:
            return out.stdout.strip()
    except Exception:
        pass
    return None


# --------------------------------------------------------------------------- #
# path resolution                                                              #
# --------------------------------------------------------------------------- #

def texture_dir(m, subpath):
    """char_set / prop_set are relative to source.texture_root."""
    return Path(m["source"]["texture_root"]) / subpath


def prep_args(m):
    """Assemble the prep_scene.py arg list from the manifest."""
    args = []
    if m.get("fps"):
        args += ["--fps", str(m["fps"])]
    args += ["--armature", m["armature"]]
    for p in m.get("props", []):
        args += ["--prop", f"{p['object']}:{p['bone']}"]
    for n in m.get("scale", {}).get("normalize", []):
        args += ["--normalize", f"{n['object']}={n['meters']}"]
    for r in m.get("scale", {}).get("resize", []):
        args += ["--resize", f"{r['object']}={r['meters']}"]
    g = m.get("prop_grip")
    if g:
        args += ["--prop-grip",
                 f"{g['object']}:{g['neck_bone']}:{g['strum_bone']}:{g['clip']}:{g['frame']}"]
        if "grip_center" in g:
            args += ["--grip-center", str(g["grip_center"])]
        if "grip_out" in g:
            args += ["--grip-out", str(g["grip_out"])]
        if g.get("flip_face"):
            args += ["--grip-flip-face"]
        if g.get("flip_neck"):
            args += ["--grip-flip-neck"]
    if m.get("bake_transforms"):
        args += ["--bake-transforms"]
    for piece in m.get("modular_pieces", []):
        args += ["--modular", piece["fbx"]]
    return args


# --------------------------------------------------------------------------- #
# pipeline stages                                                              #
# --------------------------------------------------------------------------- #

def stage_prep(m, out_dir):
    prepped = out_dir / f"{m['asset_id']}_prepped.blend"
    cmd = [RETEX_SH, "prep", m["source"]["blend"], str(prepped)] + prep_args(m)
    run(cmd)
    if not prepped.is_file():
        die(f"prep did not produce {prepped}", 70)
    # Optional geometry repair: close open boundary-loop holes in a region (e.g. the
    # catfish's chin barbel-root sockets, which otherwise show as dark gaps at the
    # whisker bases). Runs in-place on the prepped blend so all outfits inherit it.
    for spec in m.get("fill_holes", []):
        fc = [RETEX_SH, "fillholes", str(prepped), str(prepped),
              "--object", spec["object"], "--material-prefix", spec["material_prefix"]]
        for k, v in spec.get("box", {}).items():
            fc += [f"--{k}", str(v)]
        run(fc)
    return prepped


def stage_clip_donors(m, prepped, out_dir, prim_name):
    """Emit per-clip donor USDZs ONCE.

    glb --skip-master --skip-all produces clips/<asset>_<track>.glb (placeholder
    materials). Each is packaged with --prim-name so it binds cross-file onto a
    master loaded from a different USDZ.
    """
    asset = m["asset_id"]
    run([RETEX_SH, "glb", str(prepped), str(out_dir), asset,
         "--armature", m["armature"], "--skip-master", "--skip-all"])

    clips_dir = out_dir / "clips"
    tracks = [c["track"] for c in m.get("clips", [])]
    donors = {}
    for track in tracks:
        glb = clips_dir / f"{asset}_{track}.glb"
        if not glb.is_file():
            die(f"clip donor GLB missing for track '{track}': {glb} "
                f"(is it an NLA track in the blend?)", 70)
        usdz = clips_dir / f"{asset}_{track}.usdz"
        run([GLB2USDZ, str(glb), str(usdz), "--prim-name", prim_name])
        if not usdz.is_file():
            die(f"clip donor USDZ not produced: {usdz}", 70)
        donors[track] = usdz
    return donors


def resolve_fallback_overrides(m, outfit):
    """Per-material fallback colors for THIS outfit, from
    manifest.texture_conventions.fallback_overrides.

    Each outfit's char_set has its own skin texture, so a material that can only be
    given a flat color (no usable UVs — e.g. the catfish barbel-ring
    'Fbx Default Material 2') needs a color matched to *that* outfit's face. Colors are
    therefore keyed per outfit id. Returns {material: {color:[r,g,b] sRGB, roughness?,
    metallic?}}, empty if the manifest declares none. Passed to rebuild_materials.py via
    --fallback-overrides; the material still reports as a 'fallback' (just not gray)."""
    specs = m.get("texture_conventions", {}).get("fallback_overrides", {})
    resolved = {}
    oid = str(outfit["id"])
    for mat_name, spec in specs.items():
        color = spec.get("color_by_outfit", {}).get(oid)
        if color is None:
            log(f"WARNING fallback_override '{mat_name}' has no color for outfit {oid} "
                f"— it will use the generic gray fallback")
            continue
        entry = {"color": color}
        if spec.get("roughness") is not None:
            entry["roughness"] = spec["roughness"]
        if spec.get("metallic") is not None:
            entry["metallic"] = spec["metallic"]
        resolved[mat_name] = entry
    return resolved


def read_material_report(report_path):
    """Summarize a rebuild_materials.py report into rebuilt/fallback/ignored counts."""
    summary = {"rebuilt": 0, "fallback": 0, "ignored": 0,
               "fallback_materials": [], "rebuilt_materials": []}
    if not report_path.is_file():
        return summary
    try:
        rep = json.loads(report_path.read_text())
    except json.JSONDecodeError:
        return summary
    for name, entry in rep.get("materials", {}).items():
        st = entry.get("status")
        if st == "rebuilt":
            summary["rebuilt"] += 1
            summary["rebuilt_materials"].append(name)
        elif st == "fallback":
            summary["fallback"] += 1
            summary["fallback_materials"].append(name)
        elif st == "ignored":
            summary["ignored"] += 1
    summary["rebuilt_materials"].sort()
    summary["fallback_materials"].sort()
    return summary


def stage_master(m, prepped, out_dir, outfit, prim_name):
    """Build one outfit master: materials(strict) -> glb -> usdz --crush --prim-name,
    then the verify gate. Returns the per-outfit report dict."""
    asset = m["asset_id"]
    name = f"{asset}_{outfit['id']}"
    # char_set is required; prop_set is optional (characters without a held prop)
    tex_dirs = [texture_dir(m, outfit["char_set"])]
    if outfit.get("prop_set"):
        tex_dirs.append(texture_dir(m, outfit["prop_set"]))
    out_cfg = m.get("output", {})
    master_clip = m.get("master_clip", "jamming")

    # Expected/known-untextured slots (e.g. 'Fbx Default Material 2') that are
    # allowed to fall back to gray. --strict in rebuild_materials.py hard-exits on
    # ANY fallback, so only forward it when the asset declares no expected
    # fallbacks; otherwise the strict coverage gate is enforced here (below)
    # against manifest.texture_conventions.fallback_expected.
    expected_fallback = set(
        m.get("texture_conventions", {}).get("fallback_expected", []))

    cmd = [RETEX_SH, "build", str(prepped), str(out_dir), name]
    for d in tex_dirs:
        cmd += ["--textures", str(d)]
    cmd += ["--master-clip", master_clip, "--prim-name", prim_name]
    if not expected_fallback:
        cmd += ["--strict"]
    if out_cfg.get("max_tex"):
        cmd += ["--max-tex", str(out_cfg["max_tex"])]
    if out_cfg.get("crush"):
        cmd += ["--crush"]

    # Hand-picked per-outfit fallback colors (e.g. the barbel-ring 'Fbx Default
    # Material 2', matched to this outfit's face). Forwarded to rebuild_materials.py,
    # which bakes them instead of gray; the material still reports as 'fallback'.
    fb_overrides = resolve_fallback_overrides(m, outfit)
    if fb_overrides:
        ov_path = out_dir / f"{name}.fallback_overrides.json"
        ov_path.write_text(json.dumps(fb_overrides, indent=2))
        cmd += ["--fallback-overrides", str(ov_path)]

    run(cmd)

    master = out_dir / f"{name}.usdz"
    crushed = out_dir / f"{name}_crushed.usdz"
    if not master.is_file():
        die(f"master USDZ not produced for outfit {outfit['id']}: {master}", 70)

    mat_report = out_dir / f"{name}.report.json"
    coverage = read_material_report(mat_report)

    # strict coverage gate (orchestrator side): any fallback material NOT in the
    # manifest's declared fallback_expected set is a renamed/missing texture set
    # and must fail the build rather than ship gray.
    unexpected = [f for f in coverage["fallback_materials"]
                  if f not in expected_fallback]
    if unexpected:
        die(f"outfit {outfit['id']}: {len(unexpected)} material(s) fell back to gray "
            f"and are NOT in texture_conventions.fallback_expected: {unexpected} "
            f"(char_set={outfit['char_set']} prop_set={outfit.get('prop_set')} — "
            f"likely a renamed/missing texture set)", 71)

    # verify the shippable artifact — the crushed variant if crush ran, else master
    gate_target = crushed if crushed.is_file() else master
    band = m.get("scale", {}).get("expected_height_m", [1.2, 2.5])
    verify = run_verify(gate_target, band)

    return {
        "id": outfit["id"],
        "name": outfit.get("name"),
        "char_set": outfit["char_set"],
        "prop_set": outfit.get("prop_set"),
        "asset": name,
        "master_usdz": str(master),
        "crushed_usdz": str(crushed) if crushed.is_file() else None,
        "shipped_usdz": str(gate_target),
        "materials_rebuilt": coverage["rebuilt"],
        "materials_fallback": coverage["fallback"],
        "materials_ignored": coverage["ignored"],
        "fallback_materials": coverage["fallback_materials"],
        "verify": verify,
    }


def run_verify(target, band):
    """Invoke the RealityKit verify gate. Prefer the compiled binary; fall back to the
    build-and-run wrapper. Returns {pass: bool, height_band: [..], raw: ...}."""
    lo, hi = band[0], band[1]
    if VERIFY.exists() and os.access(VERIFY, os.X_OK):
        exe = [str(VERIFY)]
    elif VERIFY_SH.exists():
        exe = [str(VERIFY_SH)]
    else:
        die(f"verify gate not found (looked for {VERIFY} and {VERIFY_SH})", 72)
    cmd = exe + [str(target), "--min-height", str(lo), "--max-height", str(hi)]
    log("RUN " + " ".join(cmd))
    proc = subprocess.run(cmd, capture_output=True, text=True)
    raw = (proc.stdout or "").strip().splitlines()
    parsed = None
    for line in reversed(raw):
        line = line.strip()
        if line.startswith("{"):
            try:
                parsed = json.loads(line)
                break
            except json.JSONDecodeError:
                continue
    passed = proc.returncode == 0
    result = {"pass": passed, "exit_code": proc.returncode,
              "height_band": [lo, hi], "target": str(target)}
    if parsed is not None:
        result["result"] = parsed
    if not passed:
        result["stderr"] = (proc.stderr or "").strip()[-2000:]
    return result


# --------------------------------------------------------------------------- #
# app bundling + contract emission                                             #
# --------------------------------------------------------------------------- #

def emit_app_bundle(m, out_dir, outfit_reports, donors, app_dir):
    """Copy crushed masters + clips into the consuming app's resource dir (`app_dir`)
    and write the .skin.json app contract there. `app_dir` is chosen by the caller
    (CLI --app-bundle-dir or manifest output.app_bundle_dir) so the tool itself stays
    app-agnostic."""
    asset = m["asset_id"]
    app_dir = Path(app_dir)
    app_dir.mkdir(parents=True, exist_ok=True)

    for rep in outfit_reports:
        src = Path(rep["shipped_usdz"])
        dst = app_dir / f"{asset}_{rep['id']}.usdz"
        shutil.copy2(src, dst)
        log(f"BUNDLE outfit {rep['id']} -> {dst}")

    for track, usdz in donors.items():
        dst = app_dir / f"{asset}_{track}.usdz"
        shutil.copy2(usdz, dst)
        log(f"BUNDLE clip {track} -> {dst}")

    contract = build_skin_contract(m, outfit_reports)
    skin_path = app_dir / f"{asset}.skin.json"
    skin_path.write_text(json.dumps(contract, indent=2) + "\n")
    log(f"CONTRACT {skin_path}")
    return skin_path


def resolve_app_bundle_dir(m, cli_dir, manifest_path):
    """Where `--app-bundle` copies outputs. Precedence: CLI --app-bundle-dir, then
    manifest output.app_bundle_dir (relative paths resolve against the manifest's
    dir). One of the two is required."""
    if cli_dir:
        return Path(cli_dir).expanduser().resolve()
    md = m.get("output", {}).get("app_bundle_dir")
    if md:
        p = Path(md).expanduser()
        return p if p.is_absolute() else (Path(manifest_path).parent / p).resolve()
    die("--app-bundle needs a destination: pass --app-bundle-dir DIR or set "
        "output.app_bundle_dir in the manifest", 64)


def build_skin_contract(m, outfit_reports):
    asset = m["asset_id"]
    outfits = [{"id": r["id"], "name": r["name"], "asset": r["asset"]}
               for r in outfit_reports]
    clips = [{"track": c["track"], "role": c["role"],
              "asset": f"{asset}_{c['track']}"} for c in m.get("clips", [])]
    rt = m.get("runtime", {})
    return {
        "asset_id": asset,
        "prim_name": m.get("prim_name", asset),
        "master_clip": m.get("master_clip", "jamming"),
        "outfits": outfits,
        "default_outfit": m.get("default_outfit"),
        "clips": clips,
        "runtime": {
            "scale": rt.get("scale"),
            "position": rt.get("position"),
            "front_align_z": rt.get("front_align_z"),
        },
    }


# --------------------------------------------------------------------------- #
# main                                                                         #
# --------------------------------------------------------------------------- #

def main():
    ap = argparse.ArgumentParser(prog="retex_build.py")
    ap.add_argument("manifest")
    ap.add_argument("--outfit", type=int, default=None,
                    help="build only this outfit id (default: all)")
    ap.add_argument("--app-bundle", action="store_true",
                    help="copy masters+clips into the app's skin dir and emit .skin.json")
    ap.add_argument("--app-bundle-dir", default=None,
                    help="destination dir for --app-bundle (else manifest "
                         "output.app_bundle_dir)")
    ap.add_argument("--clips", action="store_true", default=True,
                    help="emit per-clip donor USDZs (default on)")
    ap.add_argument("--no-clips", dest="clips", action="store_false",
                    help="skip per-clip donor emission")
    ap.add_argument("--out-dir", default=None,
                    help="build output dir (default: <retex>/build/<asset_id>)")
    args = ap.parse_args()

    m, manifest_path = load_manifest(args.manifest)
    asset = m["asset_id"]
    prim_name = m.get("prim_name", asset)

    # default build dir is <retex>/build/<asset> (matches retex.sh check-golden)
    out_dir = Path(args.out_dir).resolve() if args.out_dir \
        else (HERE / "build" / asset)
    out_dir.mkdir(parents=True, exist_ok=True)

    # skinned/animated asset => usd-core python is a hard requirement (the conform
    # step fails without it; surface it here up front so we don't run prep for nothing)
    usd_py = resolve_usd_python()
    usd_ver = usd_core_version(usd_py)
    if m.get("clips") or m.get("prim_name"):
        if usd_py is None or usd_ver is None:
            die("this asset is skinned/animated (has clips/prim_name) but no valid "
                "usd-core python was found. Set RETEX_USD_PYTHON or bootstrap the "
                f"local venv:\n  python3 -m venv {LOCAL_VENV} && "
                f"{LOCAL_VENV}/bin/pip install usd-core", 69)
    log(f"usd-core python: {usd_py} (version {usd_ver})")

    # Propagate the resolved python to child stages, so every stage uses the exact
    # interpreter this upfront check validated.
    if usd_py and not os.environ.get("RETEX_USD_PYTHON"):
        os.environ["RETEX_USD_PYTHON"] = usd_py
        log(f"exported RETEX_USD_PYTHON={usd_py} for child stages")

    # 1) prep once
    prepped = stage_prep(m, out_dir)

    # 2) per-clip donor USDZs once
    donors = {}
    if args.clips:
        donors = stage_clip_donors(m, prepped, out_dir, prim_name)

    # 3) per-outfit masters (+ verify gate each)
    outfits = m["outfits"]
    if args.outfit is not None:
        outfits = [o for o in outfits if o["id"] == args.outfit]
        if not outfits:
            die(f"--outfit {args.outfit} not in manifest outfits "
                f"{[o['id'] for o in m['outfits']]}", 64)

    outfit_reports = []
    for outfit in outfits:
        log(f"=== outfit {outfit['id']} ({outfit.get('name')}) ===")
        outfit_reports.append(stage_master(m, prepped, out_dir, outfit, prim_name))

    # 4) report
    all_verify_pass = all(r["verify"]["pass"] for r in outfit_reports)
    report = {
        "asset_id": asset,
        "prim_name": prim_name,
        "manifest": str(manifest_path),
        "usd_core_python": usd_py,
        "usd_core_version": usd_ver,
        "clip_count": len(m.get("clips", [])),
        "clips": [c["track"] for c in m.get("clips", [])],
        "height_band_m": m.get("scale", {}).get("expected_height_m", [1.2, 2.5]),
        "outfits": outfit_reports,
        "verify_all_pass": all_verify_pass,
        "device_dancing_verified": m.get("baseline", {}).get("device_dancing_verified"),
    }
    report_path = out_dir / f"{asset}.report.json"
    report_path.write_text(json.dumps(report, indent=2) + "\n")
    log(f"REPORT {report_path}")

    # 5) app bundle + contract
    if args.app_bundle:
        app_dir = resolve_app_bundle_dir(m, args.app_bundle_dir, manifest_path)
        emit_app_bundle(m, out_dir, outfit_reports, donors, app_dir)

    if not all_verify_pass:
        die("one or more outfits failed the verify gate", 71)
    log(f"=== build done: {asset} ({len(outfit_reports)} outfit(s)) ===")


if __name__ == "__main__":
    main()
