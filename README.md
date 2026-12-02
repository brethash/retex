# retex

**Turn an Unreal Engine–style skeletal character into RealityKit-ready USDZ, from one manifest file.**

retex is a headless macOS pipeline that takes a marketplace-style skeletal character (a
`.blend`/FBX mesh with skeletal animations, `T_<slot>_<Channel>` PBR texture sets, and
optional modular clothing) and produces USDZ files that load, animate, and bind
correctly in RealityKit on visionOS, iOS and macOS:

- one **master USDZ per outfit** (texture-set variant) with a base animation loop embedded,
- one small **donor USDZ per extra animation clip**, which your app plays on the master at runtime,
- a **report** of material coverage and verification results, and optionally
- a **`.skin.json` contract** your app can read instead of hard-coding clip names and outfits.

The hard part of getting skinned characters into RealityKit is that the broken ones look
fine everywhere except on the device. `usdchecker --arkit`, `usdrecord`, and Quick Look
all render a character with a rejected skeleton, the wrong animation selected, or a 100×
scale error without complaint. retex fixes those problems during conversion. It then
loads every master in RealityKit itself, headless, and **fails the build** if the
skeleton isn't built, the skeletal animation is missing, or the height is wrong.

> **No sample character is included.** Marketplace characters are licensed assets that
> can't be redistributed, so you bring your own. `examples/` has an example manifest to
> start from.

## Contents

- [Requirements](#requirements)
- [Setup](#setup)
- [Quick start](#quick-start)
- [Usage examples](#usage-examples)
- [Manifest reference](#manifest-reference)
- [Texture naming conventions](#texture-naming-conventions)
- [Outputs](#outputs)
- [Using the output in a RealityKit app](#using-the-output-in-a-realitykit-app)
- [RealityKit skeletal-animation gotchas](#realitykit-skeletal-animation-gotchas)
- [How it works](#how-it-works)
- [Project layout](#project-layout)
- [Limitations](#limitations)
- [Further reading](#further-reading)
- [License](#license)

## Requirements

| Requirement | Why | Notes |
|---|---|---|
| **macOS 26 or later** | The system USD tools in `/usr/bin` (`usdextract`, `usdcat`, `usdzip`, `usdchecker`, `usdcrush`, `usdrecord`) and RealityKit for the verify gate | **macOS only.** Developed on macOS 26 and 27. |
| **Blender 4.3+** | Scene prep, material rebuild, glTF export (run headless) | Developed with Blender 4.3.2. Defaults to `/Applications/Blender.app`; set `BLENDER` to use another install. |
| **Xcode or the Command Line Tools** | `swiftc` compiles the RealityKit verify gate on first use | `xcode-select --install` |
| **Python 3** | Runs the orchestrator (standard library only) | The system or Homebrew `python3` is fine. |
| **`usd-core`** (pip) | Skeleton repair and 30 fps timecode conform for skinned assets | Installed into a local venv in [Setup](#setup). |

## Setup

```zsh
# 1. Clone
git clone https://github.com/brethash/retex.git
cd retex

# 2. Create the usd-core venv next to retex.sh (git-ignored, auto-detected by every stage)
python3 -m venv .retex-venv
.retex-venv/bin/pip install usd-core

# 3. Preflight: checks usd-core, the six /usr/bin USD tools, Blender, and swiftc
./retex.sh doctor
```

A passing preflight ends with `=== doctor: OK ===`. If it fails, it prints what's missing
and how to fix it.

**Configuration (environment variables, all optional):**

| Variable | Default | Purpose |
|---|---|---|
| `BLENDER` | `/Applications/Blender.app/Contents/MacOS/Blender` | Blender binary |
| `RETEX_USD_PYTHON` | `.retex-venv/bin/python` | A python with `usd-core` (`pxr`), if you'd rather use your own venv |
| `RETEX_CONFIG` | `retex.json` | Texture naming conventions (see [below](#texture-naming-conventions)) |

You can put `retex.sh` on your `PATH`, or call it by its full path. It finds its own
scripts relative to itself.

## Quick start

### 1. Lay out the source files

Import the character FBX and each animation FBX into **one `.blend`**. On the armature you
keep (UE's default is `root`), give each animation its own **NLA track named after the
clip** (`idle`, `wave`, …). The duplicate armatures and meshes that each animation import
leaves behind are fine: the prep stage removes them.

```
MyCharacter/
├── my_character.blend             # skeletal mesh + armature "root" + one NLA track per clip
├── modular/
│   └── SKM_jacket.fbx             # optional: clothing pieces NOT already in the main mesh
└── textures/
    ├── character/
    │   ├── set_1/                 # one folder per outfit variant
    │   │   ├── T_body_BaseColor.png
    │   │   ├── T_body_Normal.png
    │   │   ├── T_body_OcclusionRoughnessMetallic.png
    │   │   └── T_head_BaseColor.png …
    │   └── set_2/ …
    └── guitar/
        └── set_1/ …               # optional: a held prop's texture sets
```

### 2. Write a manifest

```zsh
mkdir -p assets
cp examples/character.example.json assets/my_character.json
$EDITOR assets/my_character.json
```

Set `asset_id`, the `source` paths, your object, bone and NLA track names, the outfits, and
**`scale.expected_height_m`**: the band your character's real standing height must land
in. See the [manifest reference](#manifest-reference) for every field.

### 3. Build

```zsh
./retex.sh manifest assets/my_character.json
```

This preps the scene once, emits one donor USDZ per clip, then builds every outfit
(materials → GLB → USDZ → crush → conform → RealityKit verify gate). Results land in
`build/my_character/`. A full build of a 4-outfit, 4-clip character takes roughly
15 minutes.

### 4. Check the report

```zsh
python3 -m json.tool build/my_character/my_character.report.json | less
```

Look for `"verify_all_pass": true` and, per outfit, `materials_fallback` matching what you
expect. A failing gate exits non-zero with the reason. For example:
`height 183.1204 above --max-height 2.1000` is the 100× skinned-scale bug, and
`fell back to gray … NOT in fallback_expected` means a texture set is missing or renamed.

### 5. Bundle into your app

```zsh
./retex.sh manifest assets/my_character.json --app-bundle --app-bundle-dir ~/MyApp/Resources/Characters
```

This copies the shippable masters and the donor clips there and writes
`my_character.skin.json`. You can also set `output.app_bundle_dir` in the manifest and
drop the flag.

For the full walkthrough, including the modular-clothing audit, device sign-off, and
regression baseline, see **[docs/onboarding.md](docs/onboarding.md)**.

## Usage examples

### Iterate on one outfit

```zsh
./retex.sh manifest assets/my_character.json --outfit 2 --no-clips
```

`--outfit N` builds a single texture set; `--no-clips` skips the donor clips. Together they
are the fastest loop while you tune materials or scale.

### Build somewhere else

```zsh
./retex.sh manifest assets/my_character.json --out-dir /Volumes/Scratch/my_character
```

### Convert a single GLB to USDZ

You can use the packaging stage on its own for any GLB, skinned or rigid:

```zsh
# rigid prop: system glTF→USD, ARKit check, smoke render, AVIF-crushed variant
./retex.sh usdz chair.glb out/chair.usdz --render out/chair.png --crush

# skinned character: skeleton repair + 30 fps conform happen automatically;
# also rename the root prim and gate on RealityKit height
./retex.sh usdz hero.glb out/hero.usdz --crush --prim-name Hero --expect-height 1.5:2.1
```

### Verify any USDZ in RealityKit

```zsh
./verify_usdz.sh out/hero.usdz --min-height 1.5 --max-height 2.1
# {"pass":true,"height":1.8312,"anim":"default subtree animation","clip_bind":null,"reasons":[]}

# also check that a donor clip from another file binds onto the master
./verify_usdz.sh out/hero_1.usdz --clip out/clips/hero_wave.usdz
```

Exit code `0` = pass, `2` = fail (reasons in the JSON), `64` = usage error.

### Find and close mesh holes

Some characters ship with open sockets in the mesh: for example, where a separate
whisker or hair shell attaches. They show up as dark gaps you can see into, and no texture
fix will close them. Find them with:

```zsh
./retex.sh prep my_character.blend /tmp/prepped.blend --armature root
./retex.sh holes /tmp/prepped.blend --object SKM_my_character
```

`holes` lists every open boundary loop with its size, world centroid, and bounding
materials. Pick the ones to close and add a `fill_holes` entry to the manifest, scoped by
material prefix and a world-space box so legitimate openings like the mouth and eye
sockets stay open:

```jsonc
"fill_holes": [
  { "object": "SKM_my_character", "material_prefix": "M_head",
    "box": { "zmin": 1.0, "zmax": 1.6, "ymax": -0.30 } }
]
```

Box keys are any of `xmin xmax ymin ymax zmin zmax`. To tune the box without a full
rebuild, run `./retex.sh fillholes in.blend out.blend --object … --material-prefix … --dry-run`.

### See which geometry a material covers

```zsh
./retex.sh inspect-material build/my_character/my_character_1.usdz M_head --mode highlight
./retex.sh inspect-material build/my_character/my_character_1.usdz M_head --mode hide --frame 30
```

This renders the material in emissive magenta (`highlight`) or makes it invisible
(`hide`) through a composition override. The asset itself is not modified. Use it to answer
"is that dark patch the material, or a hole behind it?"

### Regression-check a pipeline change

Once a character builds and looks right on device, save its baseline (see
[docs/onboarding.md](docs/onboarding.md#9-save-a-regression-baseline)) next to the manifest
as `assets/my_character.baseline.json`. After any change to a pipeline script:

```zsh
./retex.sh check-golden assets/my_character.json
```

This rebuilds the manifest and diffs the new report against the baseline: material
counts, clip count, height band, and verify-gate results. It exits non-zero on drift.

### Run a single stage

The orchestrator chains these. Run them directly only to debug one stage:

```zsh
./retex.sh prep      in.blend prepped.blend --armature root --fps 30 --bake-transforms [--modular X.fbx …]
./retex.sh materials prepped.blend textured.blend --textures tex/character/set_1 --textures tex/guitar/set_1 [--strict]
./retex.sh glb       textured.blend out/ my_character --master-clip idle [--skip-clips]
./retex.sh usdz      out/my_character.glb out/my_character.usdz --crush --prim-name MyCharacter
./retex.sh build     prepped.blend out/ my_character_1 --textures … --master-clip idle --crush --clips
```

Run `./retex.sh` with no arguments for the full command list. The Blender stages take
`--help` through to their scripts:
`/Applications/Blender.app/Contents/MacOS/Blender --background --python blender/prep_scene.py -- --help`.

## Manifest reference

One JSON file per character is the single source of truth. Paths in `source` and
`modular_pieces` are absolute (`~` is expanded). A complete example is in
[`examples/character.example.json`](examples/character.example.json).

| Field | Required | Meaning |
|---|---|---|
| `asset_id` | ✅ | Lowercase id (`my_character`). Prefix for every output file and the default build dir. |
| `source.blend` | ✅ | The `.blend` (or FBX) with the skeletal mesh and one NLA track per clip. |
| `source.texture_root` | ✅ | Root folder that `outfits[].char_set` / `prop_set` are relative to. |
| `armature` | ✅ | The armature object to keep: the one carrying the NLA tracks. UE default: `root`. |
| `outfits[]` | ✅ | One entry per texture variant: `{ "id": 1, "name": "Classic", "char_set": "character/set_1", "prop_set": "guitar/set_1" }`. `prop_set` is optional. |
| `default_outfit` | | Outfit id your app should show first (copied into the contract). |
| `fps` | | Scene fps to set before export (UE animations are usually 30). |
| `modular_pieces[]` | | Clothing FBXs to merge onto the armature before prep: `{ "fbx": "…/SKM_jacket.fbx", "name": "jacket" }`. |
| `scale.normalize[]` | | `{ "object": …, "meters": 1.8 }`: scales the object's top-level ancestor so the object is that tall. |
| `scale.resize[]` | | `{ "object": …, "meters": 1.0 }`: scales one object (e.g. a prop) to that size. |
| `scale.expected_height_m` | | `[min, max]` band for RealityKit `visualBounds` height. **The verify gate fails outside it.** Default `[1.2, 2.5]`. |
| `bake_transforms` | | Bake all transforms to identity. **Keep `true` for skinned characters** (see gotchas). |
| `props[]` | | `{ "object": "SM_guitar", "bone": "pelvis" }`: bone-parent a prop, keeping its world transform. |
| `prop_grip` | | Pose a held prop between two hand bones at one clip frame: `object`, `neck_bone`, `strum_bone`, `clip`, `frame`, and optionally `grip_center` (0–1 along the prop, default 0.30), `grip_out`, `flip_face`, `flip_neck`. |
| `fill_holes[]` | | Close open mesh sockets: `{ "object", "material_prefix", "box": { "zmin": …, … } }`. See [above](#find-and-close-mesh-holes). |
| `prim_name` | | Shared USD root prim name for the masters and all clips. Defaults to `asset_id`. Donor clips bind only if it matches. |
| `master_clip` | | NLA track embedded in every master: the base loop. Default `jamming`, so set it. |
| `clips[]` | | Donor clips: `{ "track": "wave", "role": "emote" }`. `track` must match an NLA track name exactly. `role` is free-form and is copied into the contract for your app. |
| `output.max_tex` | | Cap texture size (px) in the exported GLB. |
| `output.crush` | | `true` → also write an AVIF-crushed `_crushed.usdz` (usually much smaller), which becomes the shipped file. |
| `output.app_bundle_dir` | | Default destination for `--app-bundle`. Relative paths resolve against the manifest's folder. |
| `texture_conventions.fallback_expected[]` | | Material names allowed to have no textures (they get a flat fallback color). Any **other** untextured material fails the build. Leave empty for the strictest check. |
| `texture_conventions.fallback_overrides` | | Per-material, per-outfit flat colors to use instead of the gray fallback (see below). |
| `runtime` | | Free-form placement hints for your app (`scale`, `position`, `front_align_z`), copied into the contract unchanged. |
| `baseline.device_dancing_verified` | | Date you confirmed on a real device that the character animates. Recorded in the report (see gotchas: the simulator can't show this). |

**`fallback_overrides`**: for geometry that can only ever be a flat color, choose that
color per outfit instead of the default gray. The material still counts as a fallback
in the report.

```jsonc
"texture_conventions": {
  "fallback_expected": ["Fbx Default Material 2"],
  "fallback_overrides": {
    "Fbx Default Material 2": {
      "colorspace": "sRGB", "roughness": 0.85, "metallic": 0.0,
      "color_by_outfit": { "1": [0.30, 0.25, 0.23], "2": [0.27, 0.24, 0.20] }
    }
  }
}
```

## Texture naming conventions

Materials are matched to textures by name, using rules in [`retex.json`](retex.json):

| Blender material | → slot | → texture files |
|---|---|---|
| `M_body` | `body` | `T_body_BaseColor.png`, `T_body_Normal.png`, … |
| `M_body_set_2_Inst` / `M_body_set_2_Inst_1` | `body` | same |

| Channel suffix | Wired to | Color space |
|---|---|---|
| `BaseColor` | Base Color | sRGB |
| `OcclusionRoughnessMetallic` | R → occlusion, G → roughness, B → metallic (glTF-native, never repacked) | Non-Color |
| `Normal` | Normal Map | Non-Color |
| `Emissive` | Emission (strength 1.0) | sRGB |
| `Alfa` | Alpha (rounded → alpha mask) | Non-Color |

`retex.json` also holds `slot_aliases` (when a material's slot name and its texture name
differ, e.g. `"guitar": "gitar"`), `ignore_materials`, and the gray `fallback_material`.
These rules are global. If one character needs different ones, point `RETEX_CONFIG` at a
copy of `retex.json` for that build.

## Outputs

Everything is written to `build/<asset_id>/` (or `--out-dir`):

| File | What it is |
|---|---|
| `<asset>_<outfit>.usdz` | Full-resolution master for one outfit, with `master_clip` embedded |
| `<asset>_<outfit>_crushed.usdz` | AVIF-crushed variant (when `output.crush` is on). This is what ships and what gets verified. |
| `clips/<asset>_<track>.usdz` | One donor USDZ per entry in `clips[]` |
| `<asset>_<outfit>.smoke.png` | Headless smoke render. It frames the bounding box, so it **does not** prove scale. |
| `<asset>.report.json` | Per-outfit material coverage, verify-gate results, and the `usd-core` interpreter and version used |
| `<asset>_prepped.blend`, `<asset>_<outfit>.blend`, `.glb` | Intermediates, kept for debugging |

With `--app-bundle`, the destination folder receives `<asset>_<outfit>.usdz` (the shipped
variant), `<asset>_<track>.usdz` for each clip, and this contract:

```jsonc
// my_character.skin.json
{
  "asset_id": "my_character",
  "prim_name": "MyCharacter",
  "master_clip": "play_guitar",
  "outfits": [ { "id": 1, "name": "Classic", "asset": "my_character_1" },
               { "id": 2, "name": "Neon",    "asset": "my_character_2" } ],
  "default_outfit": 1,
  "clips": [ { "track": "idle", "role": "idle",  "asset": "my_character_idle" },
             { "track": "wave", "role": "emote", "asset": "my_character_wave" } ],
  "runtime": { "scale": 0.4, "position": [0, -0.28, 0], "front_align_z": 0.05 }
}
```

## Using the output in a RealityKit app

```swift
import RealityKit

/// RealityKit exposes two animations on a skinned USDZ: a "global scene animation" that
/// does NOT deform the mesh, and the skeletal "default subtree animation". Pick the
/// subtree one. Using `.first` unconditionally picks the wrong one.
func skeletalAnimation(from entity: Entity) -> AnimationResource? {
    let anims = entity.availableAnimations
    return anims.first { ($0.name ?? "").contains("subtree") } ?? anims.last
}

// Load an outfit master and loop its embedded clip.
let character = try await Entity(named: "my_character_1")
if let loop = skeletalAnimation(from: character) {
    character.playAnimation(loop.repeat())
}

// Load a donor clip and play it on the master's TOP-LEVEL entity, not a descendant.
// It binds because both files share the same root prim name (manifest `prim_name`).
let donor = try await Entity(named: "my_character_wave")
if let wave = skeletalAnimation(from: donor) {
    character.playAnimation(wave, transitionDuration: 0.2)
}
```

Read `<asset_id>.skin.json` from your bundle to get the outfit asset names, clip list,
roles and placement without hard-coding them.

## RealityKit skeletal-animation gotchas

These are the traps retex handles. None of them shows up in `usdchecker --arkit`,
`usdrecord`, or a smoke render, because Hydra composes things RealityKit won't.

- **Two animations per USDZ.** Play the `subtree` one (see the Swift above), on the
  top-level loaded entity. Playing on a descendant like `root_SkelRoot` gives
  `Cannot find a BindPoint`.
- **Only one clip survives glTF→USD.** Each master carries `master_clip`, and every other
  clip ships as its own donor USDZ.
- **Cross-file clips need a shared root prim name.** RealityKit builds bind paths from the
  root prim, so retex renames the root prim in every master and clip to `prim_name`.
- **Malformed skeleton joints.** `usdextract` prefixes the UsdSkel `joints` arrays with the
  non-joint armature node (`n156/n146/…`). RealityKit then rejects the whole skeleton
  (`Failed to create skeleton … expected to find a parent joint`), and the mesh is frozen.
  retex strips the prefix on every skinned USDZ.
- **RealityKit ignores ancestor scale on skinned meshes.** A hierarchy-scaled rig renders
  its rigid props correctly and the character 100× wrong, and only on device. retex bakes
  transforms to identity (`bake_transforms`) and gates on RealityKit's own `visualBounds`
  height (`expected_height_m`). That height gate is the only check here that catches this
  bug.
- **UE FBX keyframes the armature's scale on every frame.** The bake deletes those
  constant curves first. Otherwise the NLA reapplies the old scale.
- **Timecodes.** Apple's glTF importer writes `timeCodesPerSecond = 1`, so retex rescales
  everything to 30 fps or Quick Look won't animate it.
- **`usdcrush` quirks.** `-c widest` skips AVIF, and `-c latest` breaks on `-` in texture
  names and can leave a stale reference when one texture is used twice. retex sanitizes
  names and repairs the reference. Mesh compression is kept off because the macOS 27
  mesh codec fails the ARKit check.
- **The visionOS simulator doesn't render idle volumetric-window animation.** A working
  character reads as 0% motion in the simulator. Binding errors *do* show in the
  simulator log, but motion can only be checked on a device. Record that sign-off in
  `baseline.device_dancing_verified`.
- **Modular clothing may not be in the main mesh.** Declare every piece in
  `modular_pieces[]`, and run `prep --modular-audit` before shipping (see
  [onboarding](docs/onboarding.md#1-lay-out-the-source-files-and-audit-modular-pieces)).

More detail on each one is in [docs/design.md](docs/design.md#appendix-known-gotchas).

## How it works

```
manifest.json
   │
   ▼
prep (once) ─ merge modular pieces · drop duplicate armatures · dedupe materials · fps
   │          normalize/resize scale · bone-parent + grip-solve props · bake transforms
   ├─ fill_holes (optional)
   │
   ├─ donor clips (once) ─ GLB per NLA track ─► USDZ ─► conform (skeleton fix · 30 fps · prim rename)
   │
   └─ per outfit ─ rebuild materials (strict coverage) ─► GLB (master clip only)
                   ─► USDZ (usdextract · localize refs · usdzip · usdchecker --arkit · smoke render)
                   ─► usdcrush (AVIF) ─► conform ─► RealityKit verify gate
                   │
                   ▼
            report.json  ──(--app-bundle)──►  app folder: masters + clips + <asset>.skin.json
```

The verify gate (`verify_usdz.swift`) loads the shipped file with `Entity.load`. It checks
that a skeleton was built, that the `subtree` animation exists and is selected the way an
app would select it, and that the `visualBounds` height falls inside
`expected_height_m`. `verify_usdz.sh --clip` adds a cross-file bind check (a donor clip
must `playAnimation` on the master with a valid controller), but the manifest build
doesn't run that check yet, so run it by hand after adding new clips.

## Project layout

| Path | Role |
|---|---|
| `retex.sh` | Entry point: `doctor`, `manifest`, `check-golden`, diagnostics, and the single-stage commands |
| `retex_build.py` | Manifest orchestrator: prep → clips → per-outfit masters → verify → report → app bundle |
| `retex.json` | Texture naming conventions |
| `blender/prep_scene.py` | Scene cleanup, modular assembly, scale, prop grip, transform bake |
| `blender/rebuild_materials.py` | Rebuilds Principled BSDF graphs from texture folders |
| `blender/export_glb.py` | Master, archive and per-clip GLB export (NLA-track subsetting) |
| `blender/fill_sockets.py` | `fill_holes`: closes open boundary loops in a scoped region |
| `blender/report_holes.py` | `holes` diagnostic |
| `glb2usdz.sh` | GLB → USDZ with the system USD tools: crush, conform, height gate |
| `normalize_prim.py` | Root-prim rename and skeleton-joint repair (needs `usd-core`) |
| `verify_usdz.swift`, `verify_usdz.sh` | RealityKit verify gate, compiled and cached on first use |
| `inspect_material.sh` | `inspect-material` diagnostic |
| `examples/` | Example manifest |
| `docs/` | Onboarding runbook, design notes, test plan |

## Limitations

- **macOS only.** The pipeline depends on Apple's `/usr/bin` USD tools and RealityKit.
- **Unreal-style conventions.** It assumes `M_<slot>` materials, `T_<slot>_<Channel>`
  textures, and the UE mannequin bone names (`pelvis`, `spine_0x`, `hand_l/r`, `head`) for
  the prop grip and bake check. Other rigs work, but you may need to adjust
  `retex.json`, and you can override the bone lists through `prep --chest-bones` /
  `--probe-bones`. The manifest doesn't expose those two yet.
- **One USD layer per GLB.** If `usdextract` produces more than one layer, the build stops
  with an error instead of guessing.
- **Motion is device-verified.** The gate proves the skeleton loads, the right clip is
  selected, and the scale is right. It can't prove the character visibly animates.

## Further reading

- [docs/onboarding.md](docs/onboarding.md): add a new character end to end, step by step
- [docs/design.md](docs/design.md): why the pipeline is shaped this way, and the full gotchas reference
- [docs/testing.md](docs/testing.md): what each gate proves and how to exercise it

## License

[MIT](LICENSE). Blender and `usd-core` are separate projects under their own licenses,
and character assets you process keep theirs.
