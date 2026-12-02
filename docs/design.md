# Design notes: the manifest-driven pipeline (v2)

retex began as a working-but-fragile MVP built around one reference character: an
Unreal-marketplace skeletal character delivered as an FBX mesh, skeletal animations,
`T_<slot>_<Channel>` PBR texture sets, and optional modular clothing. Getting it into
visionOS/RealityKit surfaced a long tail of non-obvious traps: a retired `usdzconvert`,
malformed UsdSkel skeletons, cross-file animation binding, RealityKit ignoring ancestor
scale on skinned meshes, a simulator that won't render idle volumetric animation, a
silently missing kilt, and more. Each one was solved and folded into a script. The result
worked, but its **correctness depended on remembering the right flags in the right
order**, and the per-asset knowledge was scattered across README prose, `retex.json`, and
constants hard-coded in the consuming app.

The v2 goal was to **onboard a new character with one config file plus its texture
folders, with no code edits, no remembered commands, and no way to ship a
green-but-broken USDZ.** This document is that plan. Each phase notes its status.

## Status at a glance

| Phase | Priority | Status |
|---|---|---|
| 1. Per-asset manifest | P0 | ✅ Shipped as `retex.sh manifest <file>`. `slot_aliases` / `ignore_materials` are still global in `retex.json`, not per-manifest. |
| 2. Mandatory RealityKit fixes on by default | P0 | ✅ Shipped. `usd-core` is checked by `doctor` but not version-pinned. |
| 3. Verification as hard gates | P0 | ✅ Shipped, except the cross-file bind check (d), which runs through `verify_usdz.sh --clip` but isn't yet wired into the manifest build. |
| 4. Modular clothing assembly | P1 | ✅ Assembly and audit shipped. Multi-layer USD is still a deliberate hard error. |
| 5. App ↔ pipeline contract | P1 | ✅ `<asset>.skin.json` is emitted, and a missing clip track fails the build. |
| 6. Golden fixture and regression harness | P1 | ✅ `retex.sh check-golden <manifest>`. macOS CI isn't set up. |
| 7. Robustness and idempotency | P2 | ✅ Shipped. |
| 8. Docs and reproducibility | P2 | ✅ Docs shipped. The optional drop-folder UI wasn't built. |

---

## Target end state

```
assets/<asset>.json  +  textures/        ──►  retex.sh manifest assets/<asset>.json
                                                │
   ┌────────────────────────────────────────────┘
   ▼  (per outfit, fully gated)
 prep → assemble modular → normalize/bake → materials → GLB → USDZ
      → skeleton-repair + prim-rename + 30fps (ALWAYS) → crush
      → RealityKit verify gate (skeleton builds, subtree anim, height, bind)
      → bundle into app + emit app contract
```

One manifest per character is the single source of truth. The reference character's
manifest serves as the **golden regression fixture**: a change to any script is proven
safe by rebuilding it and diffing its report against a committed baseline.

---

## Phase 1: Per-asset manifest (the keystone) · P0

Everything asset-specific becomes data in `assets/<name>.json`, consumed by one command
that runs prep → materials → glb → usdz → verify for every outfit variant. That
replaces every remembered command-line incantation.

The schema, as built, is documented field by field in the
[README](../README.md#manifest-reference), and a complete example is in
[`examples/character.example.json`](../examples/character.example.json). The reference
character's values, for illustration:

```jsonc
{
  "asset_id": "big_catfish",
  "source": { "blend": "…/toBlender/character.blend",
              "texture_root": "…/toBlender/textures" },
  "armature": "root",
  "fps": 30,
  "modular_pieces": [ { "fbx": "…/modular/SKM_dress.fbx", "skin_to": "root", "name": "kilt" } ],
  "scale": {
    "normalize": [ { "object": "SKM_big_catfish.001", "meters": 1.85 } ],
    "resize":    [ { "object": "SM_gitar_StaticMesh", "meters": 1.0 } ],
    "expected_height_m": [1.2, 2.5]
  },
  "bake_transforms": true,
  "props":     [ { "object": "SM_gitar_StaticMesh", "bone": "pelvis" } ],
  "prop_grip": { "object": "SM_gitar_StaticMesh", "neck_bone": "hand_l",
                 "strum_bone": "hand_r", "clip": "jamming", "frame": 60,
                 "grip_center": 0.30, "grip_out": 0.0,
                 "flip_face": true, "flip_neck": false },
  "prim_name": "Catfish",
  "master_clip": "jamming",
  "clips": [ { "track": "reaction", "role": "emote" }, { "track": "idle1", "role": "idle" },
             { "track": "attack2",  "role": "emote" }, { "track": "attack3", "role": "emote" } ],
  "outfits": [ { "id": 1, "name": "Midnight", "char_set": "character/set_1", "prop_set": "guitar/set_1" },
               { "id": 2, "name": "Neon",     "char_set": "character/set_2", "prop_set": "guitar/set_2" } ],
  "default_outfit": 2,
  "output": { "max_tex": 2048, "crush": true },
  "texture_conventions": { "fallback_expected": ["Fbx Default Material 2"] },
  "runtime": { "scale": 0.4, "position": [0, -0.28, 0], "front_align_z": 0.05 },
  "baseline": { "device_dancing_verified": "2026-07-05" }
}
```

---

## Phase 2: Mandatory RealityKit fixes, on by default and decoupled · P0

Three things are **required for any skinned RealityKit character**. They used to be
opt-in and were silently skipped when omitted, which produced USDZs that pass
`usdchecker --arkit` and the smoke render but are frozen or unbindable on device:

1. **Skeleton-joint repair** (`fix_skeleton_joints`) strips the non-joint armature prefix
   that `usdextract` bakes into `skel:joints`. Without it, RealityKit rejects the skeleton
   entirely.
2. **Root-prim rename**, so donor clips bind across files.
3. **30 fps timecode normalization.** Apple's glTF importer emits `timeCodesPerSecond=1`,
   which some players won't animate.

**As built:** the skeleton repair and the timecode normalization run **unconditionally**
for any USDZ that contains a `Skeleton`. The prim rename is applied from
`manifest.prim_name` (default `asset_id`). The skeleton repair is independent of the
rename, because a single-outfit asset with no donor clips still needs a loadable
skeleton.

**A `usd-core` python is a hard requirement, not a silent skip.** A skinned asset with no
usable `usd-core` python aborts with a clear error. `retex.sh doctor` checks for
`usd-core`, the six `/usr/bin/usd*` tools, Blender, and `swiftc`, and prints the command
to bootstrap a local `.retex-venv`. The resolved interpreter and its `usd-core` version
are recorded in `<asset>.report.json`.

---

## Phase 3: Verification as hard gates · P0

The biggest risk was that **correctness was verified by hand with throwaway probe
binaries** that weren't in the repo and weren't run by the build. `usdchecker --arkit`,
`usdrecord`, and bounding-box-framed smoke PNGs all **pass on assets that are broken in
RealityKit**: the skinned-scale bug, the malformed skeleton, and cross-file bind failure
all render fine in Hydra/usdrecord.

**As built:** `verify_usdz.swift` is a RealityKit `Entity.load` probe that runs as a
**hard gate** after packaging and checks what a real app would do:

- (a) the skeleton builds (no `Failed to create skeleton`);
- (b) the **`subtree`** animation exists and is selected the way an app should select it
  (name contains `subtree`, fallback `.last`, **not** `.first`);
- (c) the `visualBounds` height is within `manifest.scale.expected_height_m`. This is the
  **only** check that catches the 100× skinned-scale bug;
- (d) with `--clip`, a donor clip's `playAnimation` on the master returns a controller with
  `isValid && duration > 0.5`, which catches `Cannot find a BindPoint`. *Not yet run by the
  manifest build; see the [onboarding runbook](onboarding.md#6-check-donor-clip-binding).*

The other silent-success holes are also closed:

- The material rebuild is **strict**: any fallback-gray material not listed in
  `fallback_expected` fails the build, which catches a renamed or missing texture set.
- The crushed variant must **exist, be smaller than the master, and pass `--arkit`**.
  `usdcrush` failures are no longer swallowed.

Motion ("does the character actually move?") **cannot be verified in the simulator**,
which doesn't render idle volumetric animation. It stays a **tracked manual device
sign-off** recorded in `baseline.device_dancing_verified`, rather than a check that
pretends to be automated.

---

## Phase 4: Modular clothing as a first-class step · P1

The reference character's kilt was silently missing, because prep only kept and deduped
objects that were already in the `.blend`. There was **no import/merge step** for modular
clothing FBXs.

**As built:**

- `modular_pieces[]` assembly in prep imports each FBX, overlays its (identical UE)
  armature on the kept one, rebinds the mesh to the kept armature, and deletes the imported
  armature. Materials and the bake then treat the piece like any other mesh. This
  productizes the manual procedure that first added the kilt.
- A **modular audit** (`prep --modular-audit DIR`) reports which pieces are already in the
  assembled mesh and which are missing, so nothing gets silently dropped again.
- Multi-layer USD output from `usdextract` is still a **deliberate hard error** (exit 65)
  rather than a guess. Assemble everything onto one armature before export.

---

## Phase 5: The app ↔ pipeline contract · P1

The consuming app's asset contract used to be **hard-coded in Swift and disconnected from
the pipeline that produced it**: the donor clip list, the idle/emote logic, the
outfit → asset-name map, and the runtime scale/position were all constants. Renaming an NLA
track in Blender made the app log a missing clip, with no build error.

**As built:** the manifest is the single source for the clip list and roles, the outfit
map, and runtime placement. `--app-bundle` writes `<asset>.skin.json` next to the bundled
USDZs for the app to read. Any `clips[]` track missing from the blend fails the build
instead of surfacing at runtime.

---

## Phase 6: Golden fixture and regression harness · P1

Before this phase, nothing proved that a change to `prep_scene.py`, `rebuild_materials.py`
or `glb2usdz.sh` hadn't regressed a shipping character.

**As built:** `retex.sh check-golden <manifest>` rebuilds a manifest and **diffs the new
`report.json`** against `<manifest>.baseline.json`: material counts, clip count, height
band, and verify results. Every script change can now be canary-tested. Running it in
**macOS CI** is still to do: the pipeline needs `/usr/bin/usd*`, and a licensed fixture
character can't live in a public repo.

---

## Phase 7: Robustness and idempotency · P2

The audit found these specific defects. All are fixed:

- The `prep_scene.py` grip solver dereferenced the chest bone after a hard-coded UE spine
  list, with **no None guard**, so it crashed on a non-UE skeleton. It now fails with a
  clear message, and the list can be overridden with `--chest-bones`.
- The bake-check probe bones (`pelvis, hand_l, head`) silently became an empty set on a
  differently named skeleton. It now warns, and the list can be overridden with
  `--probe-bones`.
- The `glb2usdz.sh` `${CRUSH:+…}` guard was always true (`0` is non-empty). It now tests
  the flag's value.
- Three `usdzip` repackage sites used diverging globs. They now share one helper that
  enumerates from disk after transforms, root layer first.
- Re-runs are idempotent: prior master, crushed, and temp outputs are cleared before
  writing, so stale files from an earlier asset name can't leak into a ship.

---

## Phase 8: Docs and reproducibility · P2

- An onboarding runbook: [onboarding.md](onboarding.md).
- A known-gotchas reference (below, and summarized in the README).
- The reproducibility surface is documented: **macOS only**, Blender 4.3+, macOS 26+
  system USD tools, `usd-core`.
- *Not built:* an optional drop-folder or small local web UI (drag in an asset folder and
  manifest, watch the gates stream, preview renders, download the USDZ).

---

## Appendix: Known gotchas

Encoded so the next character costs hours, not days.

**Conversion and tooling**

- `xcrun usdzconvert` is **retired**. Use the macOS 26+ system USD tools
  (`usdextract`/`usdcat`/`usdzip`/`usdchecker`/`usdcrush`/`usdrecord`).
- **Only one animation clip survives glTF→USD.** The master USDZ carries one clip, and the
  rest ship as per-clip donor USDZs applied at runtime.
- Apple's glTF importer emits `timeCodesPerSecond=1`. Normalize all timeSamples to
  30 fps or Quick Look won't animate.
- `usdcrush -c widest` **skips AVIF**. `-c latest` does AVIF (usually much smaller), but it
  has a partial-rewrite bug when one texture is referenced twice, and it **breaks on `-`
  in texture filenames**. Sanitize the names and repair stale references.
- On macOS 27, `usdcrush -c latest` also compresses meshes into a codec payload that
  `usdchecker --arkit` rejects, so retex passes `--meshes 0`.

**RealityKit skeletal animation (the expensive ones)**

- RealityKit exposes **two** animations per skinned USDZ: `global scene animation` (scene
  transforms, **no skeletal deformation**) and `default subtree animation` (the real one).
  Play the **subtree** one (`.first` is wrong), on the **top-level loaded entity**.
- **Cross-file clips only bind if all the USDZs share one root prim name**, because
  RealityKit builds bind paths from it. Hence `normalize_prim.py <in> <out> <PrimName>`.
- `usdextract` writes UsdSkel `joints` with a **non-joint armature prefix** (`n156/n146…`),
  and RealityKit rejects the whole skeleton (`expected to find a parent joint`). Strip
  the prefix (`fix_skeleton_joints`). Without a skeleton there is **no skinning**, so the
  mesh is frozen whatever the animation does.
- RealityKit **doesn't compose ancestor Xform scale for skinned meshes** (only for rigid
  ones). A hierarchy-scaled rig renders its props correctly and its character 100× wrong,
  and this is **invisible to `usdrecord`/Hydra**, which compose both. Fix it by baking all
  transforms to identity (`--bake-transforms`) and gating on `visualBounds` height.
- UE FBX **keyframes the armature object's scale on every frame**. Delete the constant
  object-level fcurves before baking, or the NLA reapplies the old scale.
- In Blender's API, `obj.matrix_basis.identity()` mutates a **detached copy**. Assign
  `= Matrix.Identity(4)` instead.

**Blender and the material rebuild**

- `Emission Strength` defaults to **0.0** in Blender 4.x. Set it to 1.0 when you wire an
  emissive map, or the emission is invisible.
- glTF occlusion only exports through a node group named exactly **`glTF Material
  Output`** with an `Occlusion` input.
- Node Wrangler's principled-setup operator **fails headless**, so build the nodes
  directly.
- On Blender's command line, `--python-exit-code N` must **come before** `--python`, or
  failures exit 0.

**Rigid held props**

- Choosing the attach bone for a held prop is a hard trade-off with no clean answer. A hand
  bone locks the grip while playing, but the prop flails when the hand relaxes. `pelvis` or
  a spine bone keeps the prop on the body, but it bobs, so the hands drift off it. A static
  root-level bone (e.g. `ik_hand_gun`) can look perfect in an embedded-clip `usdrecord`
  render yet **float away on device**: the app binds donor clips across files onto the
  master, and that bone sits at a fixed offset the runtime pose doesn't match. **Validate
  the prop's attachment on device**; `pelvis` is the pragmatic default.

**Verification reality**

- The **visionOS simulator doesn't render idle volumetric-window animation** (there's no
  head motion to drive the loop), so screenshots and video read 0% motion even for a
  working asset. Motion is **device-only**. Binding correctness *is* visible in the
  simulator log (`Failed to create skeleton`, `Cannot find a BindPoint`).
- Modular clothing pieces may **not** be in the assembled main mesh (the kilt was a
  separate `SKM_dress.fbx`). Audit modular against assembled before shipping.
