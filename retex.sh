#!/bin/zsh
# retex — automated texture/material remap pipeline driver.
#
#   retex.sh prep      <in.blend> <out.blend> [prep_scene.py args...]
#   retex.sh fillholes <in.blend> <out.blend> --object NAME --material-prefix P [--zmin.. --zmax.. --ymax.. --max-verts N --dry-run]
#   retex.sh materials <in.blend|in.fbx> <out.blend> --textures DIR [--textures DIR ...] [args...]
#   retex.sh glb       <in.blend> <out_dir> <name> [export_glb.py args...]
#   retex.sh usdz      <in.glb> <out.usdz> [--render PNG] [--crush] [--prim-name NAME] [--expect-height MIN:MAX]
#   retex.sh build     <prepped.blend> <out_dir> <name> --textures DIR [--textures DIR ...]
#                      [--master-clip NAME] [--crush] [--clips] [--max-tex N] [--prim-name NAME]
#   retex.sh manifest  <manifest.json> [--outfit N] [--no-clips] [--out-dir DIR]
#                      [--app-bundle [--app-bundle-dir DIR]]
#   retex.sh holes     <in.blend> [--object NAME] [--json]            # diagnostic: list open holes
#   retex.sh inspect-material <in.usdz> <MatPrim> [--mode highlight|hide] [--frame N]  # diagnostic
#   retex.sh doctor
#   retex.sh check-golden <manifest.json>       # baseline: <manifest>.baseline.json
#
# `build` chains materials -> glb -> usdz (+ optional per-clip USDZs).
# Config defaults to retex.json next to this script; override with RETEX_CONFIG.
# Blender binary defaults to /Applications/Blender.app; override with BLENDER.
set -euo pipefail

HERE=${0:A:h}
BLENDER=${BLENDER:-/Applications/Blender.app/Contents/MacOS/Blender}
CONFIG=${RETEX_CONFIG:-$HERE/retex.json}

blender_run() {  # script, args...
  local script=$1; shift
  "$BLENDER" --background --factory-startup --python-exit-code 1 \
    --python "$HERE/blender/$script" -- "$@"
}

cmd=${1:-help}; [[ $# -gt 0 ]] && shift
case $cmd in
  prep)
    in=$1; out=$2; shift 2
    blender_run prep_scene.py "$in" --out "$out" "$@"
    ;;
  fillholes)
    in=$1; out=$2; shift 2
    blender_run fill_sockets.py "$in" --out "$out" "$@"
    ;;
  holes)
    # diagnostic: list open boundary-loop holes in a mesh (informs fill_holes)
    in=$1; shift
    blender_run report_holes.py "$in" "$@"
    ;;
  inspect-material)
    # diagnostic: highlight/hide one material in a USDZ to see what geometry it covers
    "$HERE/inspect_material.sh" "$@"
    ;;
  materials)
    in=$1; out=$2; shift 2
    blender_run rebuild_materials.py "$in" --config "$CONFIG" --out "$out" "$@"
    ;;
  glb)
    in=$1; outdir=$2; name=$3; shift 3
    blender_run export_glb.py "$in" --out-dir "$outdir" --name "$name" "$@"
    ;;
  usdz)
    "$HERE/glb2usdz.sh" "$@"
    ;;
  build)
    in=$1; outdir=$2; name=$3; shift 3
    typeset -a texargs rest maxtex primname
    master_clip=jamming; crush=(); clips=0
    while [[ $# -gt 0 ]]; do
      case $1 in
        --textures)    texargs+=(--textures "$2"); shift 2 ;;
        --master-clip) master_clip=$2; shift 2 ;;
        --crush)       crush=(--crush); shift ;;
        --clips)       clips=1; shift ;;
        --max-tex)     maxtex=(--max-texture-size "$2"); shift 2 ;;
        --prim-name)   primname=(--prim-name "$2"); shift 2 ;;
        *)             rest+=("$1"); shift ;;
      esac
    done
    (( ${#texargs} )) || { echo "[retex] build requires --textures DIR" >&2; exit 64; }
    mkdir -p "$outdir"

    echo "[retex] === materials ==="
    blender_run rebuild_materials.py "$in" --config "$CONFIG" \
      "${texargs[@]}" --out "$outdir/$name.blend" --report "$outdir/$name.report.json" "${rest[@]}"

    echo "[retex] === glb (master: $master_clip) ==="
    if (( clips )); then
      blender_run export_glb.py "$outdir/$name.blend" --out-dir "$outdir" --name "$name" \
        --master-clip "$master_clip" --skip-all "${maxtex[@]}"
    else
      blender_run export_glb.py "$outdir/$name.blend" --out-dir "$outdir" --name "$name" \
        --master-clip "$master_clip" --skip-all --skip-clips "${maxtex[@]}"
    fi

    echo "[retex] === usdz ==="
    "$HERE/glb2usdz.sh" "$outdir/$name.glb" "$outdir/$name.usdz" \
      --render "$outdir/$name.smoke.png" "${crush[@]}" "${primname[@]}"

    if (( clips )); then
      for clip in "$outdir"/clips/${name}_*.glb(N); do
        "$HERE/glb2usdz.sh" "$clip" "${clip:r}.usdz" "${primname[@]}"
      done
    fi
    echo "[retex] === build done: $outdir/$name.usdz ==="
    ;;
  manifest)
    # manifest <file> [--outfit N] [--no-clips] [--out-dir DIR] [--app-bundle …] -> orchestrator
    [[ $# -ge 1 ]] || { echo "[retex] manifest requires <manifest.json>" >&2; exit 64; }
    exec /usr/bin/env python3 "$HERE/retex_build.py" "$@"
    ;;
  doctor)
    # preflight: usd-core python, the six /usr/bin usd* tools, Blender.
    echo "[retex] === doctor ==="
    fail=0
    # RETEX_USD_PYTHON first, then the tool-local venv (auto-detected by every stage)
    LOCAL_VENV_PY="$HERE/.retex-venv/bin/python"

    usd_py=""
    if [[ -n ${RETEX_USD_PYTHON:-} && -x ${RETEX_USD_PYTHON:-} ]]; then
      usd_py=$RETEX_USD_PYTHON
    elif [[ -x $LOCAL_VENV_PY ]]; then
      usd_py=$LOCAL_VENV_PY
    fi
    if [[ -n $usd_py ]] && ver=$("$usd_py" -c "from pxr import Usd; print('.'.join(str(x) for x in Usd.GetVersion()))" 2>/dev/null); then
      echo "[retex] OK  usd-core python: $usd_py (usd-core $ver)"
    else
      echo "[retex] FAIL usd-core python not found." >&2
      echo "[retex]      bootstrap: python3 -m venv $HERE/.retex-venv && $HERE/.retex-venv/bin/pip install usd-core" >&2
      echo "[retex]      or: export RETEX_USD_PYTHON=/path/to/python-with-pxr" >&2
      fail=1
    fi

    for tool in usdextract usdcat usdzip usdchecker usdcrush usdrecord; do
      if [[ -x /usr/bin/$tool ]]; then
        echo "[retex] OK  /usr/bin/$tool"
      else
        echo "[retex] FAIL /usr/bin/$tool missing (macOS 26+ system USD tools required)" >&2
        fail=1
      fi
    done

    if [[ -x $BLENDER ]]; then
      echo "[retex] OK  Blender: $BLENDER"
    else
      echo "[retex] FAIL Blender not found at $BLENDER (set BLENDER=/path/to/Blender)" >&2
      fail=1
    fi

    # verify gate: a cached binary, or swiftc to build it from verify_usdz.swift
    if [[ -x $HERE/verify_usdz && ! $HERE/verify_usdz.swift -nt $HERE/verify_usdz ]]; then
      echo "[retex] OK  verify gate: $HERE/verify_usdz"
    elif command -v swiftc >/dev/null 2>&1; then
      echo "[retex] OK  swiftc: $(command -v swiftc) (verify gate compiles on first use)"
    else
      echo "[retex] FAIL swiftc not found — install Xcode or the Command Line Tools (xcode-select --install)" >&2
      fail=1
    fi

    if (( fail )); then
      echo "[retex] === doctor: FAILED ===" >&2
      exit 1
    fi
    echo "[retex] === doctor: OK ==="
    ;;
  check-golden)
    # rebuild a manifest and diff its report vs <manifest>.baseline.json.
    [[ $# -ge 1 ]] || { echo "[retex] check-golden requires <manifest.json>" >&2; exit 64; }
    manifest=$1
    baseline=${manifest:r}.baseline.json
    [[ -f $manifest ]] || { echo "[retex] manifest not found: $manifest" >&2; exit 66; }
    [[ -f $baseline ]] || { echo "[retex] baseline not found: $baseline" >&2; exit 66; }
    echo "[retex] === check-golden: rebuilding $manifest ==="
    /usr/bin/env python3 "$HERE/retex_build.py" "$manifest"
    asset_id=$(/usr/bin/env python3 -c "import json,sys; print(json.load(open(sys.argv[1]))['asset_id'])" "$manifest")
    report="$HERE/build/$asset_id/$asset_id.report.json"
    echo "[retex] === check-golden: diffing $report vs $baseline ==="
    /usr/bin/env python3 - "$report" "$baseline" <<'PY'
import json, sys
report_path, baseline_path = sys.argv[1], sys.argv[2]
try:
    rep = json.load(open(report_path))
except FileNotFoundError:
    print(f"[retex] FAIL report not found: {report_path}", file=sys.stderr); sys.exit(2)
base = json.load(open(baseline_path))
drift = []

if rep.get("clip_count") != base.get("clip_count"):
    drift.append(f"clip_count {rep.get('clip_count')} != baseline {base.get('clip_count')}")
if rep.get("height_band_m") != base.get("height_band_m"):
    drift.append(f"height_band_m {rep.get('height_band_m')} != baseline {base.get('height_band_m')}")

base_outfits = base.get("outfits", {})
rep_outfits = {str(o["id"]): o for o in rep.get("outfits", [])}
for oid, bexp in base_outfits.items():
    got = rep_outfits.get(oid)
    if got is None:
        drift.append(f"outfit {oid} missing from report")
        continue
    if got.get("materials_rebuilt") != bexp.get("materials_rebuilt"):
        drift.append(f"outfit {oid} materials_rebuilt {got.get('materials_rebuilt')} != {bexp.get('materials_rebuilt')}")
    if got.get("materials_fallback") != bexp.get("materials_fallback"):
        drift.append(f"outfit {oid} materials_fallback {got.get('materials_fallback')} != {bexp.get('materials_fallback')}")
    if bexp.get("height_band_m") is not None and got.get("verify", {}).get("height_band") != bexp.get("height_band_m"):
        drift.append(f"outfit {oid} verify height_band {got.get('verify', {}).get('height_band')} != {bexp.get('height_band_m')}")
    vp = got.get("verify", {}).get("pass")
    if bexp.get("verify_pass") is not None and vp != bexp.get("verify_pass"):
        drift.append(f"outfit {oid} verify_pass {vp} != {bexp.get('verify_pass')}")

if drift:
    print("[retex] === check-golden: DRIFT ===", file=sys.stderr)
    for d in drift:
        print(f"[retex]   {d}", file=sys.stderr)
    sys.exit(1)
print("[retex] === check-golden: OK (no drift) ===")
PY
    ;;
  *)
    sed -n '2,17p' "$0" | sed 's/^# \{0,1\}//'
    exit 64
    ;;
esac
