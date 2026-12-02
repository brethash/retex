# Onboarding a new character

This runbook takes a new marketplace-style skeletal character all the way to verified
USDZ files in your RealityKit app. The character arrives as an FBX mesh, skeletal
animations, `T_<slot>_<Channel>` PBR texture sets, and optional modular clothing FBXs.
The whole process is **manifest-driven**: you write one JSON file and run a handful of
commands. You don't edit pipeline code or remember flags.

The [README](../README.md) covers setup, every manifest field, and the RealityKit gotchas.
[design.md](design.md) explains why each step exists.

Throughout this guide, `<asset>` is your character's id: lowercase with underscores
(e.g. `neon_shark`). It names the manifest, the build folder, every output file, and the
default USD root prim. Commands are run from the retex folder.

---

## 1. Lay out the source files and audit modular pieces

You need:

- **One `.blend`** with the main skeletal mesh, the armature to keep (UE's default is `root`),
  and **one NLA track per animation**, named after the clip (`idle`, `wave`, …). The
  simplest way to get there is to import the character FBX, then each animation FBX, then
  push each imported action onto an NLA track of the kept armature. The duplicate
  armatures and meshes from the animation imports are fine: `prep` deletes them.
- **`textures/<category>/set_<N>/`** folders: one `set_N` per outfit variant, each holding
  `T_<slot>_<Channel>.png` files. A held prop gets its own category (e.g. `guitar/set_1`).
- **`modular/SKM_*.fbx`**: modular clothing pieces that are **not** already part of the main
  mesh. Everything you want on the character must be in the main mesh or listed as a
  modular piece. This one is easy to miss: the reference character's kilt was silently
  missing until its separate `SKM_dress.fbx` was merged.

Before writing the manifest, audit the modular folder so nothing gets dropped:

```zsh
./retex.sh prep <source>.blend /tmp/audit.blend \
  --armature root --modular-audit <path>/modular
```

It imports each `SKM_*.fbx` and prints an `AUDIT` line per piece. A piece is `COVERED` when
the kept mesh already has its material and body region, `MISSING` when it has neither, and
`CHECK` when it's ambiguous. The audit never saves anything. Put every `MISSING` piece
(and any `CHECK` piece you confirm is missing) in `modular_pieces[]`.

---

## 2. Write the manifest

```zsh
mkdir -p assets
cp examples/character.example.json assets/<asset>.json
```

The fields you will change for every character:

| Field | What to set |
|---|---|
| `asset_id` | Your `<asset>` id. |
| `source.blend` / `source.texture_root` | Absolute paths from step 1. |
| `armature` | The kept armature's object name. |
| `fps` | Source animation fps (usually 30). |
| `modular_pieces[]` | One `{ "fbx": …, "name": … }` per missing piece from the audit, or `[]`. |
| `scale.normalize` / `scale.resize` | Real-world size in meters for the main mesh and any props. |
| `scale.expected_height_m` | `[min, max]` band for the character's standing height, as RealityKit measures it. **This is the only check that catches the 100× skinned-scale bug**, so keep it tight. |
| `bake_transforms` | Keep `true`. Skinned RealityKit rigs require it. |
| `props` / `prop_grip` | A held prop's parent bone and hand grip. Remove both if there's no prop. |
| `prim_name` | Shared USD root prim name. Any value works, as long as every master and clip uses the same one, and retex applies it to all of them. |
| `master_clip` | The NLA track embedded in every master: the base loop. |
| `clips[]` | Every other track your app plays, with a `role`. Track names must match the NLA track names exactly; a missing track fails the build. |
| `outfits[]` / `default_outfit` | One entry per `set_N`: `{ "id": N, "name": …, "char_set": "character/set_N", "prop_set": "guitar/set_N" }`. |
| `texture_conventions.fallback_expected` | Materials that genuinely have no textures. Any **other** untextured material fails the build. |
| `runtime` | Placement hints for your app; they're copied into the contract unchanged. |

The grip solver and the bake check look for UE mannequin bones (`spine_03`, `spine_02` and
`pelvis` for the chest; `pelvis`, `hand_l` and `head` for the bake probe). On a renamed
skeleton the grip solver **fails with a clear message**, and the bake probe **warns**. You
can override both lists with `prep --chest-bones` / `--probe-bones`, but the manifest
doesn't expose them yet.

---

## 3. Run the preflight

```zsh
./retex.sh doctor
```

This checks the `usd-core` python, the six `/usr/bin` USD tools, Blender, and `swiftc`.
Every skinned build needs `usd-core` for the skeleton-joint repair and the 30 fps conform,
so a build without it **aborts** instead of producing a frozen or unbindable USDZ. If
doctor reports it missing, create the local venv it prints the command for.

---

## 4. Build

Iterate on one outfit first:

```zsh
./retex.sh manifest assets/<asset>.json --outfit 1 --no-clips
```

When that's green, build everything:

```zsh
./retex.sh manifest assets/<asset>.json
```

This preps once (merges modular pieces, removes duplicate armatures, sets fps, normalizes
scale, bakes transforms, solves the prop grip, fills holes) and emits the donor clips
once. It then builds every outfit through materials → GLB → USDZ → crush → conform →
**RealityKit verify gate**, and writes `build/<asset>/<asset>.report.json`.

### What fails the build

| Failure | Meaning |
|---|---|
| `fell back to gray … NOT in fallback_expected` (exit 71) | A material found no textures. The texture set is renamed or missing, or the material belongs in `fallback_expected`. |
| `clip donor GLB missing for track '…'` (exit 70) | A `clips[]` track isn't an NLA track in the blend. |
| `height … above --max-height` / `below --min-height` | Scale is wrong. Check `bake_transforms` and `scale.normalize`. |
| `no skeletal (subtree/last) animation` / `skeletal content` | The skeleton wasn't built. The conform step didn't run, or the rig is malformed. |
| `skinned asset requires a usd-core python` (exit 65) | Run step 3. |
| `usdextract produced N USD layers` (exit 65) | Multi-layer extraction isn't supported. Merge the meshes into one armature first. |

A green build means the skeleton loads, the right animation is selected, and the scale is
right. It does **not** prove that the character visibly animates; that check is step 8.

---

## 5. Read the report

`build/<asset>/<asset>.report.json` has:

- per outfit: `materials_rebuilt`, `materials_fallback`, the names of fallback materials,
  and the verify result (`height`, the selected `anim`, and any failure `reasons`);
- `verify_all_pass`, `clip_count`, `clips`;
- the `usd-core` interpreter and version that were used.

Confirm that the only fallback materials are the ones you listed, and that `height` looks
like your character's real height.

---

## 6. Check donor-clip binding

The manifest build doesn't yet run the cross-file bind check, so run it once per new clip
against a shipped master:

```zsh
for clip in build/<asset>/clips/*.usdz; do
  ./verify_usdz.sh build/<asset>/<asset>_1_crushed.usdz --clip "$clip"
done
```

Every line should show `"clip_bind":true`. A `false` means RealityKit would log
`Cannot find a BindPoint`, usually because of a `prim_name` mismatch.

---

## 7. Bundle into your app

```zsh
./retex.sh manifest assets/<asset>.json --app-bundle --app-bundle-dir /path/to/MyApp/Resources/Characters
```

(Or set `output.app_bundle_dir` in the manifest.) The folder receives
`<asset>_<outfit>.usdz`, `<asset>_<track>.usdz`, and the `<asset>.skin.json` contract. Add
the folder to your app target's resources.

Load the contract instead of hard-coding clip and outfit names:

```swift
import Foundation

struct SkinContract: Decodable {
    struct Outfit: Decodable { let id: Int; let name: String?; let asset: String }
    struct Clip: Decodable { let track: String; let role: String; let asset: String }
    let assetId: String
    let primName: String
    let masterClip: String
    let outfits: [Outfit]
    let defaultOutfit: Int?
    let clips: [Clip]
}

func loadContract(_ assetID: String) throws -> SkinContract {
    let url = Bundle.main.url(forResource: "\(assetID).skin", withExtension: "json")!
    let decoder = JSONDecoder()
    decoder.keyDecodingStrategy = .convertFromSnakeCase
    return try decoder.decode(SkinContract.self, from: Data(contentsOf: url))
}
```

Then load `outfits[].asset` as the master and play each `clips[].asset` on it, as shown in
[Using the output in a RealityKit app](../README.md#using-the-output-in-a-realitykit-app).
Two rules matter:

- select the animation whose name contains `subtree` (fallback `.last`), **never** `.first`
  unconditionally;
- call `playAnimation` on the **top-level** loaded entity.

---

## 8. Smoke-check in the simulator, then sign off on device

Run the app in the simulator and watch the log. **Binding** problems show up there, even
though motion doesn't:

| Log line | Cause |
|---|---|
| `Failed to create skeleton` | The skeleton-joint repair didn't run. Rebuild with a working `usd-core` (step 3). |
| `Cannot find a BindPoint` | A donor clip didn't bind: a `prim_name` mismatch, or it was played on a descendant entity. |
| Your app's own "missing clip" message | The app's clip list drifted from `<asset>.skin.json`. |

**Don't judge motion in the simulator.** The visionOS simulator doesn't render idle
volumetric-window animation, so a perfectly working character reads as 0% motion there.

Then install on a real device and confirm, **for each outfit**, that the character moves,
idles, and plays each clip as expected. Record the date in the manifest:

```jsonc
"baseline": { "device_dancing_verified": "2026-07-06" }
```

---

## 9. Save a regression baseline

Once the full build is green and the device sign-off is done, save the report as the
regression baseline. `check-golden` reads `<manifest>.baseline.json`:

```zsh
python3 - assets/<asset>.json <<'PY'
import json, sys, pathlib
manifest = pathlib.Path(sys.argv[1])
asset = json.loads(manifest.read_text())["asset_id"]
rep = json.loads(pathlib.Path("build", asset, f"{asset}.report.json").read_text())
baseline = {
    "asset_id": asset,
    "clip_count": rep["clip_count"],
    "clips": rep["clips"],
    "height_band_m": rep["height_band_m"],
    "outfits": {
        str(o["id"]): {
            "materials_rebuilt": o["materials_rebuilt"],
            "materials_fallback": o["materials_fallback"],
            "height_band_m": o["verify"]["height_band"],
            "verify_pass": o["verify"]["pass"],
        }
        for o in rep["outfits"]
    },
}
out = manifest.with_suffix(".baseline.json")
out.write_text(json.dumps(baseline, indent=2) + "\n")
print("wrote", out)
PY
```

Make the baseline from a **full** build, with every outfit included, because
`check-golden` always rebuilds every outfit. From then on, after any change to a
pipeline script:

```zsh
./retex.sh check-golden assets/<asset>.json
```

It rebuilds the character and fails on any drift in material counts, clip count, height
band, or verify results.

---

## Quick reference

```zsh
./retex.sh prep <src>.blend /tmp/a.blend --armature root --modular-audit <modular>   # 1. audit
cp examples/character.example.json assets/<asset>.json                               # 2. manifest
./retex.sh doctor                                                                    # 3. preflight
./retex.sh manifest assets/<asset>.json --outfit 1 --no-clips                        # 4. iterate
./retex.sh manifest assets/<asset>.json                                              # 4. full build
./verify_usdz.sh build/<asset>/<asset>_1_crushed.usdz --clip build/<asset>/clips/<asset>_<track>.usdz  # 6
./retex.sh manifest assets/<asset>.json --app-bundle --app-bundle-dir <app resources>  # 7. bundle
#   simulator: check binding logs · device: confirm motion, set device_dancing_verified  # 8
./retex.sh check-golden assets/<asset>.json                                          # 9. regression
```
