"""retex — make a skinned USDZ RealityKit-conformant.

Two fixes, both required for RealityKit skeletal playback:

1. SKELETON JOINTS (ALWAYS). Apple's glTF->USD (usdextract) emits a UsdSkel
   whose joint paths carry a non-joint ancestor prefix (the armature node, e.g.
   "n156/n146"), so RealityKit rejects the skeleton: "expected to find a parent
   joint 'n156'". We strip that common non-joint prefix from the Skeleton and
   SkelAnimation joint arrays, leaving valid root joints. Bind/rest transforms
   and joint indices are index-aligned and untouched, so poses are preserved
   (the armature node's transform is identity after the transform bake). This
   repair runs for EVERY skinned USDZ regardless of whether the root prim is
   being renamed — a single-outfit asset with no donor clips still needs a
   loadable skeleton.

2. ROOT PRIM NAME (OPTIONAL). RealityKit builds skeletal-animation bind paths
   from the USD root prim name (e.g. "big_catfish_2.root.pelvis"). For a donor
   animation from one USDZ to bind onto a character loaded from another, both
   must share that root name. We rewrite every reference to the root prim (its
   def, defaultPrim, and all skel/material relationship-target paths) to a
   shared name.

  python normalize_prim.py in.usdz out.usdz NewRootName   # skel-fix + rename
  python normalize_prim.py in.usdz out.usdz -             # skel-fix only
  python normalize_prim.py in.usdz out.usdz ""            # skel-fix only

A prim name of "-" or "" (or omitted) means "repair the skeleton, keep the
current root prim name". Any other value renames the root prim to it.

Requires a python with pxr (usd-core). Run via the retex usd venv.
"""

import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path, PurePosixPath

from pxr import Sdf, Usd, UsdSkel  # noqa: F401  (UsdSkel kept for type registration)


def _strip_nonjoint_prefix(joints):
    """Remove leading path components shared by all joints that are not
    themselves joints (the non-joint armature ancestor RealityKit rejects)."""
    joints = list(joints)
    while True:
        firsts = {j.split("/", 1)[0] for j in joints}
        if len(firsts) != 1:
            break
        pfx = next(iter(firsts))
        if pfx in set(joints):        # prefix is itself a joint — keep it
            break
        joints = [j[len(pfx) + 1:] if j.startswith(pfx + "/") else j for j in joints]
    return joints


def fix_skeleton_joints(usd_path):
    stage = Usd.Stage.Open(usd_path)
    changed = 0
    for prim in stage.Traverse():
        if prim.GetTypeName() not in ("Skeleton", "SkelAnimation"):
            continue
        attr = prim.GetAttribute("joints")
        cur = attr.Get() if attr else None
        if not cur:
            continue
        new = _strip_nonjoint_prefix(cur)
        if new != list(cur):
            attr.Set(new)
            changed += 1
    if changed:
        stage.GetRootLayer().Save()
    return changed


def _check_members(names, work):
    """Reject a package whose member names could reach outside `work` (absolute paths
    or '..'). The names are reused as usdzip arguments with cwd=work, so an unchecked
    '../x' member would pull a file from elsewhere on disk into the output package."""
    base = Path(work).resolve()
    for n in names:
        pp = PurePosixPath(n)
        if pp.is_absolute() or ".." in pp.parts or \
                not (base / n).resolve().is_relative_to(base):
            print(f"[retex] ERROR unsafe member path in package: {n!r}", file=sys.stderr)
            sys.exit(1)


def _repackage(dst, work, root_member, names, root_rel):
    """Package the transformed root layer FIRST, then every original non-USD
    asset (textures). The original root layer(s) are excluded.

    GOTCHA: the root .usd* layer MUST be the first file in the package (usdzip
    orders by argument order) and `dst` MUST already end in .usdz or usdzip
    appends .usdz. Callers pass a .usdz `dst`.
    """
    assets = [n for n in names if n != root_rel and not n.endswith("/")
              and not n.lower().endswith((".usd", ".usda", ".usdc"))]
    ordered = [root_member] + assets
    Path(dst).unlink(missing_ok=True)
    subprocess.run(["/usr/bin/usdzip", dst, *ordered], cwd=work, check=True,
                   stdout=subprocess.DEVNULL)


def main():
    src, dst = sys.argv[1], sys.argv[2]
    # Prim name is optional: "-" or "" (or omitted) => skel-fix only, no rename.
    new_name = sys.argv[3] if len(sys.argv) > 3 else ""
    rename = new_name not in ("", "-")

    work = Path(tempfile.mkdtemp(prefix="retex-norm-"))
    try:
        with zipfile.ZipFile(src) as z:
            names = z.namelist()
            _check_members(names, work)
            z.extractall(work)
        root_rel = next(n for n in names if n.lower().endswith((".usd", ".usda", ".usdc")))
        root = work / root_rel

        layer = Sdf.Layer.FindOrOpen(str(root))
        old = layer.defaultPrim or (layer.rootPrims[0].name if layer.rootPrims else "")
        if not old:
            print("[retex] ERROR no root prim found", file=sys.stderr)
            sys.exit(1)

        if not rename or old == new_name:
            # Skel-fix only (no rename requested, or prim already correctly
            # named) — still repair the skeleton, then repackage.
            root_usdc = work / "_retex_norm.usdc"
            subprocess.run(["/usr/bin/usdcat", str(root), "-o", str(root_usdc)],
                           check=True, stdout=subprocess.DEVNULL)
            nfixed = fix_skeleton_joints(str(root_usdc))
            if rename:
                print(f"[retex] root prim already '{new_name}'; "
                      f"repaired {nfixed} skel joint array(s)")
            else:
                print(f"[retex] skel-fix only (root prim kept as '{old}'); "
                      f"repaired {nfixed} skel joint array(s)")
            _repackage(dst, work, "_retex_norm.usdc", names, root_rel)
            print(f"[retex] wrote {dst}")
            return

        # Flatten to text so every path reference is rewritable in one pass.
        # Use distinct names so nothing collides with the original root layer.
        usda = work / "_retex_norm.usda"
        subprocess.run(["/usr/bin/usdcat", str(root), "-o", str(usda)],
                       check=True, stdout=subprocess.DEVNULL)
        text = usda.read_text()

        # Guard: the old name must not appear inside any @asset@ reference.
        for ref in re.findall(r"@([^@]*)@", text):
            if old in ref:
                print(f"[retex] ERROR root name '{old}' appears in asset ref '{ref}' "
                      f"— unsafe to substitute", file=sys.stderr)
                sys.exit(1)

        # Rewrite: quoted name (def / defaultPrim) and every path component.
        n1 = text.count(f'"{old}"')
        text = text.replace(f'"{old}"', f'"{new_name}"')
        text, n2 = re.subn(rf'(?<=[</]){re.escape(old)}(?=[/>])', new_name, text)
        usda.write_text(text)
        # Convert back to compact binary — skeletal keyframes are far smaller as
        # .usdc than as .usda text (avoids a ~2x package-size regression).
        usdc = work / "_retex_norm.usdc"
        subprocess.run(["/usr/bin/usdcat", str(usda), "-o", str(usdc)],
                       check=True, stdout=subprocess.DEVNULL)
        print(f"[retex] rewrote root '{old}' -> '{new_name}' ({n1} names, {n2} path refs)")

        # Repair the UsdSkel joint arrays so RealityKit accepts the skeleton.
        nfixed = fix_skeleton_joints(str(usdc))
        if nfixed:
            print(f"[retex] stripped non-joint prefix from {nfixed} skel joint array(s)")

        _repackage(dst, work, "_retex_norm.usdc", names, root_rel)
        print(f"[retex] wrote {dst}")
    finally:
        shutil.rmtree(work, ignore_errors=True)


main()
