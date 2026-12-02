#!/bin/zsh
# retex — GLB -> USDZ using the macOS 26+ system USD tools (usdzconvert is dead).
#
#   glb2usdz.sh in.glb out.usdz [--render smoke.png] [--crush]
#                               [--prim-name NAME] [--expect-height MIN:MAX]
#
# Pipeline: usdextract (system glTF->USD, ideal UsdPreviewSurface ORM wiring)
#        -> usdcat to .usda + localize texture refs (@...glb[TEX]@ -> @TEX@)
#        -> usdzip -> usdchecker --arkit (hard gate)
#        -> optional usdrecord smoke render
#        -> optional usdcrush -c latest (AVIF textures + mesh compression;
#           'widest' skips AVIF entirely — fine for visionOS 26+ targets)
#        -> CONFORM (skinned assets, ALWAYS): fix_skeleton_joints + 30fps
#           timecode normalization + optional root-prim rename
#        -> optional --expect-height verify gate (RealityKit load + bounds)
#
# CONFORMANCE CONTRACT
#   A skinned USDZ (one containing a UsdSkel Skeleton) is UNCONDITIONALLY
#   conformed: joint-prefix repair + 30fps normalization run whether or not
#   --prim-name is passed. --prim-name additionally renames the root prim so
#   cross-file donor clips bind. Conformance requires a usd-core python
#   (RETEX_USD_PYTHON, else .retex-venv next to this script); if the asset is
#   skinned and no such python is found, the build FAILS rather than shipping a
#   green-but-broken package.
set -euo pipefail

usage() {
  echo "usage: glb2usdz.sh in.glb out.usdz [--render smoke.png] [--crush] [--prim-name NAME] [--expect-height MIN:MAX]" >&2
}

[[ $# -ge 2 ]] || { usage; exit 64; }
GLB=$1
OUT=$2
shift 2
RENDER=""
CRUSH=0
PRIM_NAME=""
EXPECT_HEIGHT=""
while [[ $# -gt 0 ]]; do
  case $1 in
    --render)        RENDER=$2; shift 2 ;;
    --crush)         CRUSH=1; shift ;;
    --prim-name)     PRIM_NAME=$2; shift 2 ;;
    --expect-height) EXPECT_HEIGHT=$2; shift 2 ;;
    *) echo "[retex] unknown arg: $1" >&2; usage; exit 64 ;;
  esac
done

[[ -f $GLB ]] || { echo "[retex] not found: $GLB" >&2; exit 66; }
GLB=${GLB:A}; OUT=${OUT:A}
HERE=${0:A:h}
CRUSHED="${OUT:r}_crushed.usdz"

# Parse --expect-height MIN:MAX up front so we fail fast on a malformed value.
MIN_H=""; MAX_H=""
if [[ -n $EXPECT_HEIGHT ]]; then
  if [[ $EXPECT_HEIGHT != *:* ]]; then
    echo "[retex] ERROR --expect-height expects MIN:MAX, got '$EXPECT_HEIGHT'" >&2; exit 64
  fi
  MIN_H=${EXPECT_HEIGHT%%:*}
  MAX_H=${EXPECT_HEIGHT##*:}
  if [[ -z $MIN_H || -z $MAX_H ]]; then
    echo "[retex] ERROR --expect-height expects MIN:MAX, got '$EXPECT_HEIGHT'" >&2; exit 64
  fi
fi

# Idempotency: clear prior master / crushed / stray normalize temps before we
# write anything, so a stale output from a previous asset name or a previous
# --crush run can't leak into this ship.
rm -f "$OUT" "$CRUSHED" "${OUT:r}.retexnorm.usdz" "${CRUSHED:r}.retexnorm.usdz"

WORK=$(mktemp -d /tmp/retex-usdz.XXXXXX)
trap 'rm -rf "$WORK"' EXIT

# --- USD python (usd-core) resolution -------------------------------------
# A skinned asset MUST be conformed with pxr; detection below decides whether
# its absence is fatal.
USDPY=""
if [[ -n ${RETEX_USD_PYTHON:-} && -x ${RETEX_USD_PYTHON:-} ]]; then
  USDPY=$RETEX_USD_PYTHON
elif [[ -x $HERE/.retex-venv/bin/python ]]; then
  USDPY=$HERE/.retex-venv/bin/python
fi

# --- repackage helper -----------------------------------------------------
# Unified usdzip repackager (was 3 divergent call sites). Enumerates from the
# current working dir POST-transform: the given root .usd* layer FIRST, then
# every non-USD asset discovered on disk. Run inside a subshell that has cd'd
# into the work dir. $1 = output .usdz path (MUST end in .usdz), $2 = root
# layer basename relative to cwd.
repackage() {  # out.usdz  root_layer_basename
  local out=$1 root=$2
  local -a files
  files=("$root")
  local f
  while IFS= read -r f; do files+=("${f#./}"); done \
    < <(find . -type f ! -name '.*' ! -name '*.usd' ! -name '*.usda' ! -name '*.usdc' | sort)
  rm -f "$out"
  /usr/bin/usdzip "$out" "${files[@]}" >/dev/null
}

echo "[retex] extracting $GLB"
/usr/bin/usdextract "$GLB" -o "$WORK" >/dev/null

typeset -a LAYERS
while IFS= read -r f; do LAYERS+=("$f"); done \
  < <(find "$WORK" -type f \( -name '*.usdc' -o -name '*.usd' \) | sort)
if (( ${#LAYERS} == 0 )); then
  echo "[retex] usdextract produced no .usd/.usdc in $WORK" >&2; find "$WORK" -type f >&2; exit 65
elif (( ${#LAYERS} > 1 )); then
  echo "[retex] usdextract produced ${#LAYERS} USD layers — multi-layer extraction is not handled:" >&2
  printf '  %s\n' "${LAYERS[@]}" >&2; exit 65
fi
USDC=${LAYERS[1]}

/usr/bin/usdcat "$USDC" -o "$WORK/model.usda"

# --- skinned detection (no python required) -------------------------------
# Detect a UsdSkel Skeleton from the flattened text so we can decide whether
# conformance is mandatory BEFORE we know if RETEX_USD_PYTHON exists. usdcat is
# a system tool and needs no pxr. Grep the already-flattened .usda FILE (not a
# `usdcat | grep -q` pipe): under `set -o pipefail`, grep -q's early exit sends
# SIGPIPE to usdcat, making the pipeline exit 141 and the whole detection
# silently read as "not skinned" — which would defeat the hard gate.
SKINNED=0
if grep -q 'def Skeleton' "$WORK/model.usda"; then
  SKINNED=1
  echo "[retex] skinned asset (UsdSkel Skeleton present) — conformance is mandatory"
fi

# HARD GATE: never ship a green-but-broken skinned USDZ. If the asset is
# skinned but there is no usable usd-core python, the joint-prefix repair and
# 30fps normalization cannot run, so abort now with a clear message.
if (( SKINNED )) && [[ -z $USDPY ]]; then
  echo "[retex] ERROR skinned asset requires a usd-core python for skeleton-joint" >&2
  echo "[retex]       repair + 30fps conformance, but RETEX_USD_PYTHON is unset or" >&2
  echo "[retex]       not executable ('${RETEX_USD_PYTHON:-<unset>}') and there is no" >&2
  echo "[retex]       $HERE/.retex-venv. Run 'retex.sh doctor' for the bootstrap command," >&2
  echo "[retex]       or point RETEX_USD_PYTHON at a python with pxr (usd-core), and rerun." >&2
  exit 65
fi

# Localize container refs (@anything.glb[path/tex.png]@ -> @path/tex.png@) and
# sanitize asset filenames: usdcrush derives USD identifiers from texture names,
# so characters like '-' (e.g. the glTF exporter's synthesized
# BaseColor-Alfa alpha composite) break it with 'Ill-formed SdfPath'.
python3 - "$WORK/model.usda" <<'PY'
import re, sys, pathlib
p = pathlib.Path(sys.argv[1])
base = p.parent.resolve()
def escapes(ref):
    """True if a file ref could reach outside the extraction dir (absolute, '..', or a
    symlink out). The input asset must never make retex read, move or package a file
    elsewhere on disk."""
    pp = pathlib.PurePath(ref)
    if pp.is_absolute() or ".." in pp.parts:
        return True
    try:
        return not (p.parent / ref).resolve().is_relative_to(base)
    except (OSError, RuntimeError):
        return True
text = p.read_text()
text, n = re.subn(r"@[^@\[]*\.gl(?:b|tf)\[([^\]]+)\]@", r"@\1@", text, flags=re.IGNORECASE)
print(f"[retex] localized {n} texture refs")
leftover = re.findall(r"@[^@]*\.gl(?:b|tf)\[[^\]]*\]@", text, flags=re.IGNORECASE)
if leftover:
    print("[retex] ERROR container refs survived localization (pattern mismatch?):",
          *leftover[:5], sep="\n  ", file=sys.stderr)
    sys.exit(65)
file_refs = {r for r in re.findall(r"@([^@]+)@", text) if "://" not in r}
outside = sorted(r for r in file_refs if escapes(r))
if outside:
    print("[retex] ERROR asset refs point outside the extracted package:",
          *outside[:5], sep="\n  ", file=sys.stderr)
    sys.exit(65)
for ref in file_refs:
    if ref.endswith((".usd", ".usda", ".usdc")):
        continue
    src = p.parent / ref
    clean = re.sub(r"[^A-Za-z0-9_./]", "_", ref)
    if clean != ref and src.exists():
        dst = p.parent / clean
        dst.parent.mkdir(parents=True, exist_ok=True)
        src.rename(dst)
        text = text.replace(f"@{ref}@", f"@{clean}@")
        print(f"[retex] sanitized asset name {ref} -> {clean}")
p.write_text(text)
# every remaining file ref must resolve relative to the usda
missing = [m for m in re.findall(r"@([^@]+)@", text)
           if "://" not in m and not (p.parent / m).exists()]
if missing:
    print("[retex] ERROR unresolved asset refs:", *missing, sep="\n  ", file=sys.stderr)
    sys.exit(65)
PY

echo "[retex] packaging $OUT"
mkdir -p "${OUT:h}"
(
  cd "$WORK"
  rm -f "$USDC"  # only the flattened .usda goes in the package
  # package the flattened layer plus EVERY other extracted asset (textures in
  # any format usdextract emitted — a whitelist here turns unsupported formats
  # into confusing usdchecker errors two stages later)
  repackage "$OUT" model.usda
)

echo "[retex] usdchecker --arkit"
/usr/bin/usdchecker --arkit "$OUT"

if [[ -n $RENDER ]]; then
  echo "[retex] smoke render -> $RENDER"
  /usr/bin/usdrecord "$OUT" "$RENDER" >/dev/null
fi

# --- CONFORM: skeleton repair + 30fps normalization (+ optional rename) ----
# ALWAYS run for a skinned asset, decoupled from --prim-name. normalize_prim.py
# does the joint-prefix repair unconditionally; with a real prim name it also
# renames the root prim, with '-' it repairs only. We run it on the master and
# (if produced) the crushed variant.
#
# 30fps timecode normalization is applied to the flattened .usda BEFORE
# packaging so it lands in both the master and (subsequently) the crushed
# variant — but the master is already packaged above, so instead we normalize
# the package's layer via normalize_prim's repackage. To keep timecode
# normalization independent of the pxr rename path, we run it as its own step
# on the extracted layer prior to conformance packaging. (Implemented below.)

conform_pkg() {  # file.usdz  prim_or_dash
  local file=$1 prim=$2
  [[ -f $file ]] || return 0
  local tmp="${file:r}.retexnorm.usdz"
  rm -f "$tmp"
  "$USDPY" "$HERE/normalize_prim.py" "$file" "$tmp" "$prim"
  mv "$tmp" "$file"
  /usr/bin/usdchecker --arkit "$file" >/dev/null
}

# 30fps timecode normalization, applied to a packaged USDZ in place. Extracts,
# rescales all timeSamples to 30fps, repackages (root layer first).
normalize_fps() {  # file.usdz
  local file=$1
  [[ -f $file ]] || return 0
  local nwork
  nwork=$(mktemp -d /tmp/retex-fps.XXXXXX)
  unzip -q "$file" -d "$nwork"
  local nroot
  nroot=$(cd "$nwork" && find . -type f \( -name '*.usd' -o -name '*.usda' -o -name '*.usdc' \) -print -quit)
  nroot=${nroot#./}
  "$USDPY" - "$nwork/$nroot" <<'PY'
import sys
from pxr import Sdf
layer = Sdf.Layer.FindOrOpen(sys.argv[1])
tcps = layer.timeCodesPerSecond if layer.HasTimeCodesPerSecond() else 24.0
TARGET = 30.0
scale = TARGET / tcps
if abs(scale - 1.0) > 1e-9:
    items = []
    def cb(p):
        if p.IsPropertyPath():
            times = layer.ListTimeSamplesForPath(p)
            if times:
                items.append((p, [(t, layer.QueryTimeSample(p, t)) for t in times]))
    layer.Traverse("/", cb)
    n = 0
    for p, samples in items:
        for t, _ in samples:
            layer.EraseTimeSample(p, t)
        for t, v in samples:
            layer.SetTimeSample(p, t * scale, v)
            n += 1
    if layer.HasStartTimeCode():
        layer.startTimeCode = layer.startTimeCode * scale
    if layer.HasEndTimeCode():
        layer.endTimeCode = layer.endTimeCode * scale
    layer.timeCodesPerSecond = TARGET
    layer.framesPerSecond = TARGET
    layer.Save()
    print(f"[retex] normalized timecodes x{scale:g} -> {TARGET:g} fps ({n} samples across {len(items)} attrs)")
else:
    print("[retex] timecodes already standard")
PY
  # repackage in place (root .usd* layer first, then discovered assets)
  local out2="${file}"
  (
    cd "$nwork"
    repackage "$out2" "$nroot"
  )
  rm -rf "$nwork"
}

# --- CRUSH ----------------------------------------------------------------
# NOTE: (( CRUSH )) tests the flag VALUE. The old ${CRUSH:+...} expansion was
# always-true because CRUSH is 0 or 1 and both are non-empty.
if (( CRUSH )); then
  echo "[retex] usdcrush -c latest -> $CRUSHED"
  # Surface a REAL usdcrush failure. The tool has a known partial-rewrite bug
  # (a texture referenced twice ends up with one stale ref) that we repair
  # below, but that still produces a $CRUSHED file — so a MISSING output means
  # a genuine failure, not the partial-rewrite case.
  # --meshes 0: since macOS 27, `-c latest` also compresses meshes into a
  # model.usdc.aaplmeshcodec/*.pmc payload, which the `usdchecker --arkit` gate
  # below rejects and older visionOS targets may not read. Textures still crush.
  if ! /usr/bin/usdcrush "$OUT" -o "$CRUSHED" -c latest --meshes 0 >/dev/null 2>&1; then
    if [[ ! -f $CRUSHED ]]; then
      echo "[retex] ERROR usdcrush failed and produced no output for $OUT" >&2
      exit 65
    fi
    echo "[retex] usdcrush returned non-zero but wrote $CRUSHED — attempting stale-ref repair" >&2
  fi
  [[ -f $CRUSHED ]] || { echo "[retex] ERROR usdcrush produced no output for $OUT" >&2; exit 65; }

  # usdcrush partial-rewrite bug: when one texture is referenced twice (e.g. a
  # BaseColor+Alfa composite read by both diffuse and opacity), it AVIF-converts
  # the file but leaves one ref pointing at the old .png name. Repair: remap any
  # stale ref to the same-stem file that IS in the package, then re-gate.
  CWORK=$(mktemp -d /tmp/retex-crush.XXXXXX)
  unzip -q "$CRUSHED" -d "$CWORK"
  CROOT=$(cd "$CWORK" && find . -type f \( -name '*.usd' -o -name '*.usda' -o -name '*.usdc' \) -print -quit)
  CROOT=${CROOT#./}
  /usr/bin/usdcat "$CWORK/$CROOT" -o "$CWORK/retex_repair.usda"
  if python3 - "$CWORK/retex_repair.usda" <<'PY'
import re, sys, pathlib
p = pathlib.Path(sys.argv[1])
base = p.parent.resolve()
text = p.read_text()
by_stem = {f.stem: f.name for f in p.parent.iterdir() if not f.name.startswith("retex_repair")}
fixed = 0
for ref in set(re.findall(r"@([^@]+)@", text)):
    if "://" in ref:
        continue
    pp = pathlib.PurePath(ref)
    if pp.is_absolute() or ".." in pp.parts or not (p.parent / ref).resolve().is_relative_to(base):
        print(f"[retex] ERROR crushed package ref '{ref}' points outside the package", file=sys.stderr)
        sys.exit(65)
    if (p.parent / ref).exists():
        continue
    repl = by_stem.get(pathlib.PurePath(ref).stem)
    if repl is None:
        print(f"[retex] ERROR crushed package ref '{ref}' has no same-stem replacement", file=sys.stderr)
        sys.exit(65)
    text = text.replace(f"@{ref}@", f"@{repl}@")
    print(f"[retex] repaired stale crushed ref {ref} -> {repl}")
    fixed += 1
p.write_text(text)
sys.exit(3 if fixed else 0)   # 3 = repaired, repackage needed
PY
  then :; else
    rc=$?
    if (( rc == 3 )); then
      # Convert the repaired text back into the crushed root layer, then
      # repackage (root layer first, then discovered assets).
      /usr/bin/usdcat "$CWORK/retex_repair.usda" -o "$CWORK/$CROOT"
      rm -f "$CWORK/retex_repair.usda"
      (
        cd "$CWORK"
        repackage "$CRUSHED" "$CROOT"
      )
    else
      rm -rf "$CWORK"
      exit $rc
    fi
  fi
  rm -rf "$CWORK"

  echo "[retex] usdchecker --arkit (crushed)"
  /usr/bin/usdchecker --arkit "$CRUSHED"

  # Assert the crushed variant is genuinely smaller than the master. usdcrush
  # can silently produce a same-or-larger file on a degenerate input; that is a
  # failure, not a ship.
  master_sz=$(/usr/bin/stat -f%z "$OUT")
  crush_sz=$(/usr/bin/stat -f%z "$CRUSHED")
  if (( crush_sz >= master_sz )); then
    echo "[retex] ERROR crushed $crush_sz bytes >= master $master_sz bytes (no size reduction)" >&2
    exit 65
  fi
  ls -lh "$OUT" "$CRUSHED" | awk '{print "[retex]  " $5 "  " $9}'
fi

# --- CONFORMANCE (skinned assets) -----------------------------------------
# Run AFTER crush so both the master and the crushed variant get the same
# joint-prefix repair, 30fps normalization, and optional root-prim rename.
if (( SKINNED )); then
  # prim arg: real name renames + skel-fixes; '-' means skel-fix only.
  if [[ -n $PRIM_NAME ]]; then
    prim_arg=$PRIM_NAME
  else
    prim_arg="-"
  fi
  for f in "$OUT" "$CRUSHED"; do
    [[ -f $f ]] || continue
    normalize_fps "$f"
    conform_pkg "$f" "$prim_arg"
    if [[ $prim_arg == "-" ]]; then
      echo "[retex] conformed (skel-fix + 30fps): $f"
    else
      echo "[retex] conformed (skel-fix + 30fps, root prim -> $PRIM_NAME): $f"
    fi
  done
elif [[ -n $PRIM_NAME ]]; then
  # Non-skinned asset but a rename was requested (rigid prop packaging). No
  # skeleton to repair; still rename the root prim if a usd-core python exists.
  if [[ -n $USDPY ]]; then
    for f in "$OUT" "$CRUSHED"; do
      [[ -f $f ]] || continue
      conform_pkg "$f" "$PRIM_NAME"
      echo "[retex] root prim -> $PRIM_NAME: $f"
    done
  else
    echo "[retex] NOTE --prim-name given but RETEX_USD_PYTHON unset — skipping root-prim rename (asset is not skinned)" >&2
  fi
fi

# --- HEIGHT VERIFY GATE ----------------------------------------------------
# After packaging AND after crush/conformance, run the RealityKit verify gate
# (verify_usdz). It loads the USDZ in RealityKit and asserts visualBounds height is
# within [MIN,MAX] — the only check that catches the 100x skinned-scale bug.
# Fail the build on non-zero.
if [[ -n $EXPECT_HEIGHT ]]; then
  VERIFY="$HERE/verify_usdz.sh"
  if [[ ! -x $VERIFY && ! -f $VERIFY ]]; then
    echo "[retex] ERROR --expect-height given but verify gate not found: $VERIFY" >&2
    exit 65
  fi
  # Prefer the crushed variant if we produced one — it is what ships.
  GATE_TARGET=$OUT
  (( CRUSH )) && [[ -f $CRUSHED ]] && GATE_TARGET=$CRUSHED
  echo "[retex] verify gate: $VERIFY $GATE_TARGET --min-height $MIN_H --max-height $MAX_H"
  if ! /bin/zsh "$VERIFY" "$GATE_TARGET" --min-height "$MIN_H" --max-height "$MAX_H"; then
    echo "[retex] ERROR verify gate FAILED for $GATE_TARGET (expected height $MIN_H..$MAX_H m)" >&2
    exit 65
  fi
  echo "[retex] verify gate passed: $GATE_TARGET"
fi

echo "[retex] OK $OUT"
