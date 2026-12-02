#!/bin/zsh
# retex — visualize which geometry a material covers in a (retex-built) USDZ.
#
#   inspect_material.sh <in.usdz> <MaterialPrimName> [--mode highlight|hide]
#                       [--out PNG] [--frame N] [--width PX]
#
# Writes a composition-override layer that sub-layers the USDZ and `over`-rides just
# that material's UsdPreviewSurface, then renders with usdrecord:
#   highlight (default) -> emissive magenta (the bound geometry glows, unmistakable)
#   hide                -> opacity 0 (the geometry disappears, revealing what's behind)
#
# This is how you answer "which mesh actually uses Fbx Default Material 2?" or
# "is that dark thing the material, or a hole behind it?" without editing the asset.
# Assumes retex's material layout: /<defaultPrim>/Materials/<name>/UsdPreviewSurface/
# UsdPreviewSurface. Pass the sanitized prim name (spaces -> underscores).
# no pipefail: usdcat | (early-exit grep) SIGPIPEs usdcat, which would abort under it
set -eu

usdz=$1; mat=$2; shift 2
mode=highlight; out=""; frame=""; width=1400
while [[ $# -gt 0 ]]; do
  case $1 in
    --mode)  mode=$2; shift 2 ;;
    --out)   out=$2; shift 2 ;;
    --frame) frame=$2; shift 2 ;;
    --width) width=$2; shift 2 ;;
    *) echo "[retex] unknown arg: $1" >&2; exit 64 ;;
  esac
done
[[ -f $usdz ]] || { echo "[retex] not found: $usdz" >&2; exit 66 }
[[ -z $out ]] && out="${usdz:r}.${mat}.${mode}.png"

root=$(/usr/bin/usdcat "$usdz" 2>/dev/null | awk -F'"' '/defaultPrim/{print $2; exit}')
[[ -n $root ]] || { echo "[retex] no defaultPrim in $usdz" >&2; exit 65 }

case $mode in
  highlight) body='color3f inputs:diffuseColor = (1, 0, 1)
                    color3f inputs:emissiveColor = (1, 0, 1)' ;;
  hide)      body='float inputs:opacity = 0' ;;
  *) echo "[retex] --mode must be highlight or hide" >&2; exit 64 ;;
esac

ovr=$(mktemp -t retex_inspect).usda
cat > "$ovr" <<EOF
#usda 1.0
( subLayers = [@${usdz:a}@] )
over "$root" { over "Materials" { over "$mat" {
  over "UsdPreviewSurface" { over "UsdPreviewSurface" {
    $body
  } } } } }
EOF
frameargs=()
[[ -n $frame ]] && frameargs=(--frames "$frame")
/usr/bin/usdrecord --imageWidth "$width" "${frameargs[@]}" "$ovr" "$out" 2>&1 | grep -iv OpenColorIO || true
rm -f "$ovr"
echo "[retex] wrote $out  (material '$mat' $mode on prim /$root)"
